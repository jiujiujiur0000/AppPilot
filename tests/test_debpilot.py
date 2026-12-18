#!/usr/bin/env python3
"""Automated unit & integration tests for DebPilot."""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
import base64
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "libexec" / "debpilot-root-helper"
GUI_PATH = REPO_ROOT / "bin" / "debpilot"

helper = SourceFileLoader("debpilot_root_helper", str(HELPER_PATH)).load_module()
gui = SourceFileLoader("debpilot_gui", str(GUI_PATH)).load_module()


# 1x1 transparent PNG
SAMPLE_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
SAMPLE_SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><circle cx="32" cy="32" r="28" fill="#3584e4"/></svg>'


def build_test_deb(
    tmpdir: str | Path,
    package: str = "demo-test",
    version: str = "1.2.3",
    files: dict[str, bytes] | None = None,
    symlinks: dict[str, str] | None = None,
    installed_size: int | None = 16,
) -> Path:
    pkg_root = Path(tmpdir) / f"{package}_{version}"
    (pkg_root / "DEBIAN").mkdir(parents=True, exist_ok=True)
    (pkg_root / "usr" / "bin").mkdir(parents=True, exist_ok=True)
    size_line = f"Installed-Size: {installed_size}\n" if installed_size is not None else ""
    (pkg_root / "DEBIAN" / "control").write_text(
        f"Package: {package}\n"
        f"Version: {version}\n"
        "Architecture: all\n"
        "Maintainer: Tester <test@example.com>\n"
        f"{size_line}"
        "Description: Short summary line\n"
        " Extended details line\n",
        encoding="utf-8",
    )
    for rel, data in (files or {}).items():
        target = pkg_root / rel.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for rel, link_target in (symlinks or {}).items():
        target = pkg_root / rel.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(link_target, target)
    deb_file = Path(tmpdir) / f"{package}_{version}_all.deb"
    subprocess.run(["dpkg-deb", "--build", str(pkg_root), str(deb_file)], check=True, capture_output=True)
    return deb_file


class TestDebPilotBackend(unittest.TestCase):
    def test_split_debconf_choices(self) -> None:
        self.assertEqual(helper.split_debconf_choices(r"A, B\, C, D"), ["A", "B, C", "D"])
        self.assertEqual(helper.split_debconf_choices(r"Option\ 1, Option 2"), ["Option 1", "Option 2"])
        self.assertEqual(helper.split_debconf_choices(""), [])

    def test_debconf_server_with_perl_passthrough(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = os.path.join(tmpdir, "dc.sock")
            srv = helper.DebconfServer(sock_path)
            captured_reqs: list[dict] = []
            orig_emit = helper.emit
            helper.emit = lambda p: captured_reqs.append(p)

            perl_code = r"""
use Debconf::FrontEnd::Passthrough;
my $fe = Debconf::FrontEnd::Passthrough->new();
$fe->capb_backup(1);
$fe->title("EULA Test");
my ($ret, $cap) = $fe->talk("CAPB");
$fe->talk("DATA", "test/eula", "type", "boolean");
$fe->talk("DATA", "test/eula", "description", 'Do you accept ${PRODUCT}?');
$fe->talk("DATA", "test/eula", "extended_description", 'Line 1\nLine 2');
$fe->talk("SUBST", "test/eula", "PRODUCT", "DebPilot");
$fe->talk("SET", "test/eula", "false");
$fe->talk("INPUT", "high", "test/eula");
my $go_ret = $fe->talk("GO");
my ($gret, $gval) = $fe->talk("GET", "test/eula");
print "PERL_OK:$cap:$go_ret:$gval\n";
"""
            env = os.environ.copy()
            env["DEBCONF_PIPE"] = sock_path
            proc = subprocess.Popen(
                ["perl", "-e", perl_code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )

            sel = selectors.DefaultSelector()
            sel.register(srv.server.fileno(), selectors.EVENT_READ, data="accept")
            replied = False
            try:
                while proc.poll() is None or srv.clients:
                    for key, _ in sel.select(timeout=0.05):
                        if key.data == "accept":
                            cs, _ = srv.server.accept()
                            cs.setblocking(False)
                            srv.clients[cs.fileno()] = (cs, bytearray())
                            sel.register(cs.fileno(), selectors.EVENT_READ, data=("client", cs.fileno()))
                        else:
                            cfd = key.data[1]
                            cs, cbuf = srv.clients[cfd]
                            chunk = cs.recv(4096)
                            if not chunk:
                                sel.unregister(cfd)
                                cs.close()
                                srv.clients.pop(cfd, None)
                            else:
                                cbuf.extend(chunk)
                                while b"\n" in cbuf:
                                    ln, _, rest = cbuf.partition(b"\n")
                                    cbuf[:] = rest
                                    srv.handle_command(cs, ln.decode())
                                    if srv.waiting_go and not replied:
                                        req = captured_reqs[-1]
                                        self.assertEqual(req["questions"][0]["description"], "Do you accept DebPilot?")
                                        self.assertEqual(req["questions"][0]["extended_description"], "Line 1\nLine 2")
                                        srv.complete_go(req["id"], 0, {"test/eula": "true"})
                                        replied = True
                out, err = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, err)
                self.assertEqual(out.strip(), "PERL_OK:backup:0:true")
            finally:
                sel.close()
                srv.close()
                helper.emit = orig_emit

    def test_pty_partial_prompt_and_tty_input(self) -> None:
        captured: list[dict] = []
        orig_emit = helper.emit
        helper.emit = lambda p: captured.append(p)
        orig_stdin = os.dup(0)
        r_in, w_in = os.pipe()
        os.dup2(r_in, 0)
        os.close(r_in)

        def feed() -> None:
            time.sleep(0.3)
            os.write(w_in, (json.dumps({"type": "tty_input", "data": "yes\n"}) + "\n").encode())
            time.sleep(0.2)
            os.close(w_in)

        try:
            threading.Thread(target=feed, daemon=True).start()
            rc, tail = helper.run_cmd(
                ["bash", "-c", 'read -p "Proceed? [y/N] " ans; echo "REPLY=$ans"'],
                os.environ.copy(),
                use_status_fd=False,
            )
            self.assertEqual(rc, 0, tail)
            self.assertIn("REPLY=yes", tail)
            self.assertTrue(
                any(m.get("type") == "log" and not m.get("newline") and "Proceed?" in m.get("text", "") for m in captured)
            )
        finally:
            os.dup2(orig_stdin, 0)
            os.close(orig_stdin)
            helper.emit = orig_emit

    def test_inspect_real_built_deb_structure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            deb_file = build_test_deb(tmpdir)
            info = gui.inspect_deb(str(deb_file))
            self.assertEqual(info.package, "demo-test")
            self.assertEqual(info.version, "1.2.3")
            self.assertEqual(info.summary, "Short summary line")
            self.assertEqual(info.description, "Extended details line")
            self.assertEqual(info.relation, "new")
            self.assertTrue(info.installed_size_known)
            self.assertEqual(info.installed_size_bytes, 16 * 1024)

            no_size_deb = build_test_deb(
                tmpdir,
                package="no-size-pkg",
                installed_size=None,
                files={"usr/share/no-size/blob.bin": b"x" * 4096},
            )
            no_size_info = gui.inspect_deb(str(no_size_deb))
            self.assertFalse(no_size_info.installed_size_known)
            self.assertIsNone(no_size_info.installed_size_bytes)
            icon, unpacked = gui.inspect_deb_payload(str(no_size_deb), "no-size-pkg")
            self.assertIsNone(icon)
            self.assertEqual(unpacked, 4096)

    def test_parse_deb_description_and_simulate_excludes_self(self) -> None:
        # Single-line description should not duplicate into extended description
        s1, d1 = gui._parse_deb_description("Single summary only")
        self.assertEqual(s1, "Single summary only")
        self.assertEqual(d1, "")

        # Multi-paragraph description joins soft wraps and omits summary line
        s2, d2 = gui._parse_deb_description("Summary line\n Para one line A\n Para one line B\n .\n Para two\n")
        self.assertEqual(s2, "Summary line")
        self.assertEqual(d2, "Para one line A Para one line B\n\nPara two")

        # simulate_apt must exclude target package itself from sim_upgrade / sim_install
        info = gui.DebInfo(
            path="/tmp/splayer-next.deb",
            package="splayer-next",
            version="1.2.1",
            arch="amd64",
            maintainer="imsyy.top",
            homepage="",
            installed_size="318.9 MB",
            file_size="105.1 MB",
            summary="Music player",
            description="",
            depends="",
            installed_version="1.2.1",
            installed_status="ii",
            relation="same",
        )
        fake_stdout = (
            "Inst splayer-next [1.2.1] (1.2.1 local-deb [amd64])\n"
            "Inst libfoo1 (1.0-1 ubuntu [amd64])\n"
            "Inst libbar2 [0.9] (1.0 ubuntu [amd64])\n"
        )
        with mock.patch.object(
            gui.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["apt-get"], 0, stdout=fake_stdout, stderr=""),
        ):
            updated = gui.simulate_apt(info)
        self.assertTrue(updated.sim_ok)
        self.assertEqual(updated.sim_install, ["libfoo1"])
        self.assertEqual(updated.sim_upgrade, ["libbar2"])

    def test_inspect_deb_rc_and_un_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            deb_file = build_test_deb(tmpdir, package="rc-demo", version="2.0.0")
            orig_run = gui.subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "dpkg-query":
                    return subprocess.CompletedProcess(cmd, 0, stdout="rc \t1.9.0\n", stderr="")
                return orig_run(cmd, *args, **kwargs)

            with mock.patch.object(gui.subprocess, "run", side_effect=fake_run):
                info = gui.inspect_deb(str(deb_file))
            self.assertEqual(info.relation, "rc")
            self.assertEqual(info.installed_version, "1.9.0")

            def fake_run_un(cmd, *args, **kwargs):
                if cmd and cmd[0] == "dpkg-query":
                    return subprocess.CompletedProcess(cmd, 0, stdout="un \t\n", stderr="")
                return orig_run(cmd, *args, **kwargs)

            with mock.patch.object(gui.subprocess, "run", side_effect=fake_run_un):
                info_un = gui.inspect_deb(str(deb_file))
            self.assertEqual(info_un.relation, "new")
            self.assertIsNone(info_un.installed_version)

    def test_extract_icon_from_desktop_prefers_scalable_over_small_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            deb_file = build_test_deb(
                tmpdir,
                package="cool-player",
                files={
                    "usr/share/applications/cool.desktop": (
                        "[Desktop Entry]\n"
                        "Type=Application\n"
                        "Name=Cool Player\n"
                        "Icon=cool-brand\n"
                    ).encode("utf-8"),
                    "usr/share/icons/hicolor/16x16/apps/cool-brand.png": SAMPLE_PNG,
                    "usr/share/icons/hicolor/scalable/apps/cool-brand.svg": SAMPLE_SVG,
                },
            )
            icon = gui.extract_deb_icon(str(deb_file), "cool-player")
            self.assertIsNotNone(icon)
            assert icon is not None
            self.assertEqual(icon.ext, ".svg")
            self.assertEqual(icon.data, SAMPLE_SVG)
            self.assertEqual(icon.source_path, "usr/share/icons/hicolor/scalable/apps/cool-brand.svg")

    def test_extract_icon_absolute_path_and_symlink_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            deb_file = build_test_deb(
                tmpdir,
                package="vendor-app",
                files={
                    "opt/vendor/assets/logo.png": SAMPLE_PNG,
                    "usr/share/applications/vendor.desktop": (
                        "[Desktop Entry]\n"
                        "Type=Application\n"
                        "Name=Vendor\n"
                        'Icon="/opt/vendor/assets/logo.png"\n'
                    ).encode("utf-8"),
                },
            )
            icon = gui.extract_deb_icon(str(deb_file), "vendor-app")
            self.assertIsNotNone(icon)
            assert icon is not None
            self.assertEqual(icon.ext, ".png")
            self.assertEqual(icon.data, SAMPLE_PNG)
            self.assertEqual(icon.source_path, "opt/vendor/assets/logo.png")

            # Also verify symlink inside hicolor pointing to /opt/
            deb_sym = build_test_deb(
                tmpdir,
                package="sym-app",
                files={
                    "opt/sym/raw.svg": SAMPLE_SVG,
                    "usr/share/applications/sym.desktop": b"[Desktop Entry]\nType=Application\nIcon=sym-icon\n",
                },
                symlinks={
                    "usr/share/icons/hicolor/scalable/apps/sym-icon.svg": "../../../../../../opt/sym/raw.svg",
                },
            )
            sym_icon = gui.extract_deb_icon(str(deb_sym), "sym-app")
            self.assertIsNotNone(sym_icon)
            assert sym_icon is not None
            self.assertEqual(sym_icon.ext, ".svg")
            self.assertEqual(sym_icon.data, SAMPLE_SVG)

    def test_extract_icon_fallback_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            # No .desktop, icon matches normalized package name in pixmaps
            deb_pix = build_test_deb(
                tmpdir,
                package="my-tool",
                files={"usr/share/pixmaps/My_Tool.png": SAMPLE_PNG},
            )
            icon = gui.extract_deb_icon(str(deb_pix), "my-tool")
            self.assertIsNotNone(icon)
            assert icon is not None
            self.assertEqual(icon.data, SAMPLE_PNG)

            # .desktop points to a system theme icon not shipped inside .deb
            deb_theme = build_test_deb(
                tmpdir,
                package="term-tool",
                files={"usr/share/applications/term.desktop": b"[Desktop Entry]\nType=Application\nIcon=utilities-terminal\n"},
            )
            theme_icon = gui.extract_deb_icon(str(deb_theme), "term-tool")
            self.assertIsNotNone(theme_icon)
            assert theme_icon is not None
            self.assertIsNone(theme_icon.data)
            self.assertEqual(theme_icon.theme_name, "utilities-terminal")

            # Pure CLI / library deb without .desktop or icons
            deb_none = build_test_deb(tmpdir, package="libnothing")
            self.assertIsNone(gui.extract_deb_icon(str(deb_none), "libnothing"))

    def test_collect_deb_paths_and_batch_inspection(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            debs_dir = root / "bundle" / "DEBS"
            deb_a = build_test_deb(debs_dir, package="app-a", version="2.0.0")
            deb_b = build_test_deb(debs_dir, package="app-b", version="1.0.0")

            # Direct DEBS folder and parent wrapper folder both resolve cleanly
            paths1, src1 = gui.collect_deb_paths([str(debs_dir)])
            self.assertEqual(paths1, sorted([str(deb_a.resolve()), str(deb_b.resolve())]))
            self.assertEqual(src1, str(debs_dir.resolve()))

            paths2, src2 = gui.collect_deb_paths([str(root / "bundle")])
            self.assertEqual(paths2, paths1)
            self.assertEqual(src2, str(debs_dir.resolve()))

            empty_dir = root / "empty"
            empty_dir.mkdir()
            with self.assertRaises(ValueError):
                gui.collect_deb_paths([str(empty_dir)])

            orig_run = gui.subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if cmd and cmd[0] == "dpkg-query":
                    return subprocess.CompletedProcess(
                        cmd,
                        1,
                        stdout="app-a\tii \t1.5.0\n",
                        stderr="dpkg-query: no packages found matching app-b\n",
                    )
                if cmd and cmd[:2] == ["apt-get", "--simulate"]:
                    stdout = (
                        "Inst app-a [1.5.0] (2.0.0 local-deb [all])\n"
                        "Inst app-b (1.0.0 local-deb [all])\n"
                        "Inst extra-lib (3.0 ubuntu [all])\n"
                    )
                    return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")
                return orig_run(cmd, *args, **kwargs)

            with mock.patch.object(gui.subprocess, "run", side_effect=fake_run):
                items = gui.inspect_deb_batch(paths1)
                self.assertEqual([i.package for i in items], ["app-a", "app-b"])
                self.assertEqual(items[0].relation, "upgrade")
                self.assertEqual(items[0].installed_version, "1.5.0")
                self.assertEqual(items[1].relation, "new")
                ok, inst, upg, remv, err = gui.simulate_apt_batch(items)
                self.assertTrue(ok)
                self.assertEqual(inst, ["extra-lib"])
                self.assertEqual(upg, [])
                self.assertEqual(remv, [])
                self.assertEqual(err, "")

            # Test debpilot-cli simulation over folder
            res_cli = subprocess.run(
                [str(REPO_ROOT / "bin" / "debpilot-cli"), "--simulate", "--no-pause", str(root / "bundle")],
                capture_output=True,
                text=True,
                env={**os.environ, "LC_ALL": "C.UTF-8"},
            )
            self.assertEqual(res_cli.returncode, 0)
            self.assertIn("Packages: 2", res_cli.stdout)

    def test_root_helper_purge_dispatch_and_validation(self) -> None:
        captured_emit: list[dict] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            deb1 = build_test_deb(tmpdir, package="pkg-one")
            deb2 = build_test_deb(tmpdir, package="pkg-two")
            with mock.patch.object(helper, "emit", side_effect=captured_emit.append):
                with mock.patch.object(sys, "argv", ["debpilot-root-helper", "purge", "bad pkg!"]):
                    rc_bad = helper.main()
                self.assertEqual(rc_bad, 2)

                with mock.patch.object(helper, "run_cmd", return_value=(0, "")) as mock_run:
                    with mock.patch.object(sys, "argv", ["debpilot-root-helper", "purge", "demo-pkg"]):
                        rc_ok = helper.main()
                self.assertEqual(rc_ok, 0)
                self.assertEqual(mock_run.call_args[0][0], ["apt-get", "purge", "-y", "demo-pkg"])

                # Multi-deb install and multi-pkg remove
                with mock.patch.object(helper, "run_cmd", return_value=(0, "")) as mock_run_multi:
                    with mock.patch.object(
                        sys, "argv", ["debpilot-root-helper", "install", str(deb1), str(deb2)]
                    ):
                        rc_multi = helper.main()
                self.assertEqual(rc_multi, 0)
                self.assertEqual(mock_run_multi.call_args[0][0], ["apt-get", "install", "-y", str(deb1), str(deb2)])

                with mock.patch.object(helper, "run_cmd", return_value=(0, "")) as mock_run_bad_multi:
                    with mock.patch.object(
                        sys, "argv", ["debpilot-root-helper", "install", str(deb1), "/nonexistent/two.deb"]
                    ):
                        rc_bad_multi = helper.main()
                self.assertEqual(rc_bad_multi, 2)
                mock_run_bad_multi.assert_not_called()

                with mock.patch.object(helper, "run_cmd", return_value=(0, "")) as mock_run_rm:
                    with mock.patch.object(
                        sys, "argv", ["debpilot-root-helper", "remove", "pkg-one", "pkg-two"]
                    ):
                        rc_rm = helper.main()
                self.assertEqual(rc_rm, 0)
                self.assertEqual(mock_run_rm.call_args[0][0], ["apt-get", "remove", "-y", "pkg-one", "pkg-two"])

                try:
                    captured_emit.clear()
                    with mock.patch.object(helper, "run_cmd", return_value=(0, "")):
                        with mock.patch.object(sys, "argv", ["debpilot-root-helper", "--lang=ja", "purge", "demo-pkg"]):
                            rc_ja = helper.main()
                    self.assertEqual(rc_ja, 0)
                    phases = [m["text"] for m in captured_emit if m.get("type") == "phase"]
                    self.assertTrue(any("完全削除" in p for p in phases), phases)
                finally:
                    helper.set_language()

    def test_postinst_and_postrm_mimeapps_lifecycle(self) -> None:
        postinst_src = (REPO_ROOT / "debian" / "debpilot.postinst").read_text(encoding="utf-8")
        postrm_src = (REPO_ROOT / "debian" / "debpilot.postrm").read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            mime_file = tmp / "etc" / "xdg" / "mimeapps.list"
            mime_file.parent.mkdir(parents=True)

            # Stub debconf confmodule so we can execute the exact maintainer scripts safely
            stub = tmp / "confmodule.sh"
            stub.write_text('db_get() { RET="${TEST_DB_RET:-true}"; return 0; }\n', encoding="utf-8")

            p_inst = tmp / "postinst.sh"
            p_inst.write_text(
                postinst_src.replace("/usr/share/debconf/confmodule", str(stub))
                .replace("/etc/xdg/mimeapps.list", str(mime_file))
                .replace("mkdir -p /etc/xdg", f"mkdir -p {mime_file.parent}"),
                encoding="utf-8",
            )
            p_rm = tmp / "postrm.sh"
            p_rm.write_text(
                postrm_src.replace("/etc/xdg/mimeapps.list", str(mime_file)),
                encoding="utf-8",
            )

            # 1. Existing mimeapps.list with other sections and unrelated defaults
            mime_file.write_text(
                "[Default Applications]\n"
                "text/html=firefox.desktop\n"
                "application/x-deb=old.desktop\n\n"
                "[Added Associations]\n"
                "text/plain=gedit.desktop;\n",
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["TEST_DB_RET"] = "true"
            subprocess.run(["sh", str(p_inst), "configure"], check=True, env=env)
            content = mime_file.read_text(encoding="utf-8")
            self.assertIn("text/html=firefox.desktop", content)
            self.assertIn("application/x-deb=dev.debpilot.DebPilot.desktop", content)
            self.assertIn("application/vnd.debian.binary-package=dev.debpilot.DebPilot.desktop", content)
            self.assertIn("text/plain=gedit.desktop;", content)
            self.assertEqual(mime_file.stat().st_mode & 0o777, 0o644)

            # 2. Removing package preserves unrelated entries
            subprocess.run(["sh", str(p_rm), "remove"], check=True, env=env)
            after_rm = mime_file.read_text(encoding="utf-8")
            self.assertIn("text/html=firefox.desktop", after_rm)
            self.assertNotIn("dev.debpilot.DebPilot.desktop", after_rm)

            # 3. Fresh file created when absent, then deleted completely on purge
            mime_file.unlink()
            subprocess.run(["sh", str(p_inst), "configure"], check=True, env=env)
            self.assertTrue(mime_file.exists())
            subprocess.run(["sh", str(p_rm), "purge"], check=True, env=env)
            self.assertFalse(mime_file.exists())

    def test_translations_all_locales_and_cli(self) -> None:
        linguas = [
            line.strip()
            for line in (REPO_ROOT / "po" / "LINGUAS").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertGreaterEqual(len(linguas), 9)
        for lang in ("zh_CN", "zh_TW", "ja", "ko", "fr", "de", "es", "ru", "pt_BR"):
            self.assertIn(lang, linguas)
            mo_path = REPO_ROOT / "build" / "locale" / lang / "LC_MESSAGES" / "debpilot.mo"
            if not mo_path.is_file():
                mo_path.parent.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    ["msgfmt", "--check", "-o", str(mo_path), str(REPO_ROOT / "po" / f"{lang}.po")],
                    check=True,
                )

        gui.LOCALE_DIR = gui._resolve_locale_dir()
        helper.LOCALE_DIR = helper._resolve_locale_dir()

        try:
            gui.set_language("C")
            helper.set_language("C")
            self.assertEqual(gui._("Install"), "Install")
            self.assertEqual(gui._("Purge Completely"), "Purge Completely")
            self.assertEqual(helper._("Package Configuration"), "Package Configuration")

            for lang in linguas:
                gui.set_language(lang)
                helper.set_language(lang)
                self.assertNotEqual(gui._("Install"), "Install", f"{lang} missing 'Install'")
                self.assertNotEqual(gui._("Uninstall Only"), "Uninstall Only", f"{lang} missing 'Uninstall Only'")
                self.assertNotEqual(gui._("Completed"), "Completed", f"{lang} missing 'Completed'")
                self.assertNotEqual(
                    gui._("Refreshing package sources: {msg}"),
                    "Refreshing package sources: {msg}",
                    f"{lang} missing 'Refreshing package sources'",
                )
                self.assertNotEqual(helper._("Unknown process"), "Unknown process", f"{lang} missing helper msg")

            env_en = os.environ.copy()
            env_en["LC_ALL"] = "C.UTF-8"
            env_en.pop("LANGUAGE", None)
            res_en = subprocess.run(
                [str(REPO_ROOT / "bin" / "debpilot-cli"), "--no-pause", "/nonexistent/demo.deb"],
                capture_output=True,
                text=True,
                env=env_en,
            )
            self.assertNotEqual(res_en.returncode, 0)
            self.assertIn("File not found:", res_en.stdout)

            # Verify CLI picks up compiled catalog when system has a non-C UTF-8 locale installed
            avail_locales = subprocess.run(["locale", "-a"], capture_output=True, text=True).stdout.splitlines()
            utf8_locale = next(
                (loc.strip() for loc in avail_locales if "utf" in loc.lower() and not loc.lower().startswith("c.")),
                None,
            )
            if utf8_locale:
                env_zh = os.environ.copy()
                env_zh["LC_ALL"] = utf8_locale
                env_zh["LANGUAGE"] = "zh_CN"
                res_zh = subprocess.run(
                    [str(REPO_ROOT / "bin" / "debpilot-cli"), "--no-pause", "/nonexistent/demo.deb"],
                    capture_output=True,
                    text=True,
                    env=env_zh,
                )
                self.assertIn("找不到文件:", res_zh.stdout)
        finally:
            gui.set_language()
            helper.set_language()

    def test_root_helper_diagnostics_locale_independent(self) -> None:
        emitted: list[dict] = []
        with mock.patch.object(helper, "emit", side_effect=emitted.append):
            with mock.patch.object(
                helper, "find_lock_holders", return_value=[{"pid": "999", "comm": "apt", "lock": "/var/lib/dpkg/lock"}]
            ), mock.patch.object(helper, "is_dpkg_interrupted", return_value=False):
                emitted.clear()
                helper.emit_diagnostics(100, "E: Impossible d'obtenir le verrou /var/lib/dpkg/lock-frontend")
                self.assertEqual(emitted[-1]["kind"], "lock_held")
                self.assertEqual(emitted[-1]["holders"][0]["pid"], "999")

            with mock.patch.object(helper, "find_lock_holders", return_value=[]), mock.patch.object(
                helper, "is_dpkg_interrupted", return_value=True
            ):
                emitted.clear()
                helper.emit_diagnostics(100, "Localized unrecognized dpkg failure message")
                self.assertEqual(emitted[-1]["kind"], "dpkg_interrupted")

            with mock.patch.object(helper, "find_lock_holders", return_value=[]), mock.patch.object(
                helper, "is_dpkg_interrupted", return_value=False
            ):
                emitted.clear()
                helper.emit_diagnostics(100, "Err:1 http://example.invalid 404  Not Found")
                self.assertEqual(emitted[-1]["kind"], "stale_index")

    def test_build_apt_repo_generates_index_html(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            deb_dir = tmp / "dist"
            repo_dir = tmp / "apt-repo"
            deb_dir.mkdir()
            built = build_test_deb(deb_dir, package="debpilot", version="0.4.1-1")
            subprocess.run(
                ["bash", str(REPO_ROOT / "scripts" / "build-apt-repo.sh"), str(deb_dir), str(repo_dir)],
                check=True,
                capture_output=True,
            )
            self.assertTrue((repo_dir / "dists" / "stable" / "Release").is_file())
            self.assertTrue((repo_dir / "dists" / "stable" / "main" / "binary-all" / "Packages").is_file())
            idx = (repo_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("DebPilot APT Repository", idx)
            self.assertIn(built.name, idx)


@unittest.skipUnless(
    bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")),
    "GUI display not available in headless environment",
)
class TestDebPilotGUI(unittest.TestCase):
    def test_gui_dialogs_and_diagnostics(self) -> None:
        from gi.repository import Adw, Gio, GLib

        gui.set_language("C")
        errors: list[BaseException] = []
        outer_cfg_tmp = tempfile.TemporaryDirectory()
        outer_cfg = Path(outer_cfg_tmp.name) / "debpilot"
        with (
            mock.patch.object(gui, "_settings_path", return_value=outer_cfg / "settings.json"),
            mock.patch.object(gui, "_default_prompt_skip_path", return_value=outer_cfg / "skip-default-prompt"),
        ):
            app = gui.DebInstallerApp()
            app.set_flags(app.get_flags() | Gio.ApplicationFlags.NON_UNIQUE)

        def checks() -> bool:
            try:
                win = app.props.active_window
                self.assertIsNotNone(win)

                replies: list[tuple[int, int, dict]] = []
                payload = {
                    "id": 42,
                    "title": "Test Config",
                    "can_backup": True,
                    "questions": [
                        {
                            "tag": "q/bool",
                            "type": "boolean",
                            "description": "Accept license?",
                            "extended_description": "License terms",
                            "default": "true",
                            "choices": [],
                        },
                        {
                            "tag": "q/sel",
                            "type": "select",
                            "description": "Pick one",
                            "extended_description": "",
                            "default": "B",
                            "choices": ["A", "B", "C"],
                        },
                        {
                            "tag": "q/multi",
                            "type": "multiselect",
                            "description": "Pick many",
                            "extended_description": "",
                            "default": "X, Z",
                            "choices": ["X", "Y", "Z"],
                        },
                        {
                            "tag": "q/str",
                            "type": "string",
                            "description": "Port",
                            "extended_description": "",
                            "default": "8080",
                            "choices": [],
                        },
                        {
                            "tag": "q/pwd",
                            "type": "password",
                            "description": "Password",
                            "extended_description": "",
                            "default": "secret",
                            "choices": [],
                        },
                    ],
                }
                dlg = gui.DebconfDialog(payload, lambda rid, code, ans: replies.append((rid, code, ans)))
                dlg.present(win)
                dlg._on_submit(None)
                self.assertEqual(len(replies), 1)
                self.assertEqual(replies[0][2]["q/bool"], "true")
                self.assertEqual(replies[0][2]["q/sel"], "B")
                self.assertEqual(replies[0][2]["q/multi"], "X, Z")

                win._handle_diagnostic({"type": "diagnostic", "kind": "dpkg_interrupted"})
                self.assertEqual(win.banner_action_kind, "repair-dpkg")
                win._handle_diagnostic(
                    {"type": "diagnostic", "kind": "lock_held", "holders": [{"pid": "123", "comm": "apt"}]}
                )
                self.assertEqual(win.banner_action_kind, "retry-last")

                # Test hero icon rendering (SVG, PNG, fallback)
                win._set_hero_icon(gui.ExtractedIcon(data=SAMPLE_SVG, ext=".svg", source_path="test.svg"))
                self.assertIsNotNone(win.hero_icon.get_paintable())
                win._set_hero_icon(gui.ExtractedIcon(data=SAMPLE_PNG, ext=".png", source_path="test.png"))
                self.assertIsNotNone(win.hero_icon.get_paintable())
                win._set_hero_icon(None)
                self.assertIsNone(win.hero_icon.get_paintable())
                self.assertTrue(bool(win.hero_icon.get_icon_name()))

                # Test uninstall + Purge switch UI and rc cleanup mode (English defaults)
                installed_info = gui.DebInfo(
                    path="/tmp/demo.deb",
                    package="demo-app",
                    version="1.0.0",
                    arch="all",
                    maintainer="Tester",
                    homepage="",
                    installed_size="16 KB",
                    file_size="4 KB",
                    summary="Demo",
                    description="Demo desc",
                    depends="",
                    installed_version="1.0.0",
                    installed_status="ii",
                    relation="same",
                )
                win.deb_info = installed_info
                win._render_info(installed_info)
                self.assertEqual(win.status_badge.get_text(), "Same Version")
                self.assertEqual(win.row_version_subtitle.get_text(), "1.0.0")
                self.assertTrue(win.desc_group.get_visible())
                self.assertTrue(win.remove_btn.get_visible())
                self.assertEqual(win.remove_btn.get_label(), "Uninstall")

                upgrade_info = gui.DebInfo(
                    path="/tmp/zedg.deb",
                    package="zedg",
                    version="1.32.0-pre",
                    arch="amd64",
                    maintainer="Tester",
                    homepage="",
                    installed_size="120 MB",
                    file_size="40 MB",
                    summary="Zed editor with globalization support.",
                    description="",
                    depends="",
                    installed_version="1.31.0-pre",
                    installed_status="ii",
                    relation="upgrade",
                )
                win._render_info(upgrade_info)
                self.assertEqual(win.status_badge.get_text(), "Upgrade")
                self.assertIn("1.31.0-pre", win.row_version_subtitle.get_text())
                self.assertIn("1.32.0-pre", win.row_version_subtitle.get_text())

                # When extended description is empty, desc_group hides to avoid repeating summary
                single_line_info = gui.DebInfo(
                    path="/tmp/single.deb",
                    package="single-app",
                    version="1.0.0",
                    arch="all",
                    maintainer="Tester",
                    homepage="",
                    installed_size="16 KB",
                    file_size="4 KB",
                    summary="Only summary",
                    description="",
                    depends="",
                )
                win._render_info(single_line_info)
                self.assertFalse(win.desc_group.get_visible())
                win._render_info(installed_info)

                dlg_rm, purge_row = win._build_remove_dialog(installed_info)
                self.assertIsNotNone(purge_row)
                assert purge_row is not None
                self.assertFalse(purge_row.get_active())
                self.assertEqual(dlg_rm.get_response_label("confirm"), "Uninstall Only")
                purge_row.set_active(True)
                self.assertEqual(dlg_rm.get_response_label("confirm"), "Purge Completely")

                dispatched: list[tuple[str, str]] = []
                with mock.patch.object(win, "_start_privileged_action", side_effect=lambda a, t: dispatched.append((a, t))):
                    win._on_remove_confirmed("confirm", False)
                    win._on_remove_confirmed("confirm", True)
                self.assertEqual(dispatched, [("remove", "demo-app"), ("purge", "demo-app")])

                # Residual-config (rc) state
                rc_info = gui.DebInfo(
                    path="/tmp/demo.deb",
                    package="demo-app",
                    version="1.0.0",
                    arch="all",
                    maintainer="Tester",
                    homepage="",
                    installed_size="16 KB",
                    file_size="4 KB",
                    summary="Demo",
                    description="Demo desc",
                    depends="",
                    installed_version="0.9.0",
                    installed_status="rc",
                    relation="rc",
                )
                win.deb_info = rc_info
                win._render_info(rc_info)
                self.assertTrue(win.remove_btn.get_visible())
                self.assertEqual(win.remove_btn.get_label(), "Purge Config")
                dlg_rc, rc_switch = win._build_remove_dialog(rc_info)
                self.assertIsNone(rc_switch)
                self.assertTrue(dlg_rc.has_response("purge"))

                # Verify live language switch renders translated labels
                gui.set_language("zh_CN")
                win._render_info(installed_info)
                self.assertEqual(win.remove_btn.get_label(), "卸载")
                win._render_info(rc_info)
                self.assertEqual(win.remove_btn.get_label(), "清理配置")
                gui.set_language("C")

                # Ensure stale_index diagnostic does not suggest update-retry for purge
                win.banner.set_revealed(False)
                win.last_action = "purge"
                win._handle_diagnostic({"type": "diagnostic", "kind": "stale_index"})
                self.assertFalse(win.banner.get_revealed())

                # Test in-app default .deb handler prompt bar, menu actions, settings, and About dialog
                with tempfile.TemporaryDirectory() as cfg_dir:
                    skip_path = Path(cfg_dir) / "debpilot" / "skip-default-prompt"
                    settings_path = Path(cfg_dir) / "debpilot" / "settings.json"
                    with (
                        mock.patch.object(gui, "_default_prompt_skip_path", return_value=skip_path),
                        mock.patch.object(gui, "_settings_path", return_value=settings_path),
                    ):
                        with mock.patch.object(gui, "check_default_deb_handler", return_value=(True, False)):
                            win._refresh_default_handler_prompt()
                            self.assertTrue(win.default_revealer.get_reveal_child())
                            self.assertTrue(win.set_default_action.get_enabled())
                            self.assertTrue(win.menu_set_default_btn.get_visible())
                            self.assertFalse(win.menu_default_badge.get_visible())

                        with (
                            mock.patch.object(gui, "set_as_default_deb_handler", return_value=True) as mock_set_def,
                            mock.patch.object(gui, "check_default_deb_handler", return_value=(True, True)),
                        ):
                            win._on_set_default_clicked(None)
                        mock_set_def.assert_called_once()
                        self.assertFalse(win.default_revealer.get_reveal_child())
                        self.assertFalse(win.set_default_action.get_enabled())
                        self.assertFalse(win.menu_set_default_btn.get_visible())
                        self.assertTrue(win.menu_default_badge.get_visible())

                        with mock.patch.object(gui, "check_default_deb_handler", return_value=(True, False)):
                            win._refresh_default_handler_prompt()
                            self.assertTrue(win.default_revealer.get_reveal_child())
                            win._on_dismiss_default_prompt(None)
                            self.assertTrue(skip_path.exists())
                            self.assertFalse(win.default_revealer.get_reveal_child())
                            # Even after dismissing banner, menu button stays visible so user can set default later
                            self.assertTrue(win.set_default_action.get_enabled())
                            self.assertTrue(win.menu_set_default_btn.get_visible())

                            win._refresh_default_handler_prompt()
                            self.assertFalse(win.default_revealer.get_reveal_child())

                        # Theme switcher updates Adw.StyleManager, UI badges/subtitles, and settings.json
                        style_mgr = Adw.StyleManager.get_default()
                        win.theme_buttons["dark"].set_active(True)
                        self.assertEqual(win.color_scheme, "dark")
                        self.assertEqual(gui.load_settings().get("color_scheme"), "dark")
                        self.assertEqual(win.menu_theme_subtitle.get_text(), "Dark")
                        self.assertEqual(style_mgr.get_color_scheme(), Adw.ColorScheme.FORCE_DARK)

                        win.color_scheme_action.change_state(GLib.Variant.new_string("light"))
                        self.assertTrue(win.theme_buttons["light"].get_active())
                        self.assertEqual(win.menu_theme_subtitle.get_text(), "Light")
                        self.assertEqual(style_mgr.get_color_scheme(), Adw.ColorScheme.FORCE_LIGHT)

                        win.theme_buttons["system"].set_active(True)
                        self.assertEqual(style_mgr.get_color_scheme(), Adw.ColorScheme.DEFAULT)

                        # Auto-update menu switch syncs with action, persists, and upgrades install action
                        win.auto_update_action.change_state(GLib.Variant.new_boolean(False))
                        self.assertFalse(win.auto_update_switch.get_active())
                        win.auto_update_switch.set_active(True)
                        self.assertTrue(win.auto_update_before_install)
                        self.assertTrue(gui.load_settings().get("auto_update_before_install"))

                        new_info = gui.DebInfo(
                            path="/tmp/new.deb",
                            package="new-app",
                            version="1.0.0",
                            arch="all",
                            maintainer="Tester",
                            homepage="",
                            installed_size="16 KB",
                            file_size="4 KB",
                            summary="New app",
                            description="",
                            depends="",
                            relation="new",
                        )
                        win.deb_info = new_info
                        actions_ran: list[str] = []
                        with mock.patch.object(win, "_confirm_and_run_install", side_effect=lambda a: actions_ran.append(a)):
                            win._on_primary_clicked(None)
                            win.auto_update_action.change_state(GLib.Variant.new_boolean(False))
                            self.assertFalse(win.auto_update_switch.get_active())
                            win._on_primary_clicked(None)
                        self.assertEqual(actions_ran, ["update-install", "install"])

                        # Live UI language selector rebuilds UI while preserving loaded package, logs, and passes --lang
                        win.deb_info = installed_info
                        win._render_info(installed_info)
                        win.stack.set_visible_child_name("main")
                        win.language_dropdown.set_selected(gui.SUPPORTED_LANG_CODES.index("ja"))
                        self.assertEqual(win.app_language, "ja")
                        self.assertEqual(gui.load_settings().get("language"), "ja")
                        self.assertEqual(win.stack.get_visible_child_name(), "main")
                        self.assertEqual(win.remove_btn.get_label(), "アンインストール")

                        popen_cmds: list[list[str]] = []
                        fake_proc = mock.MagicMock(stdout=[], poll=lambda: 0, wait=lambda: 0)
                        with mock.patch.object(
                            gui.subprocess, "Popen", side_effect=lambda cmd, **_kw: popen_cmds.append(cmd) or fake_proc
                        ):
                            win._start_privileged_action("remove", "demo-app")
                        self.assertEqual(popen_cmds[0][:3], ["pkexec", gui.ROOT_HELPER, "--lang=ja"])
                        win.busy = False

                        win.language_dropdown.set_selected(gui.SUPPORTED_LANG_CODES.index("en"))
                        self.assertEqual(win.remove_btn.get_label(), "Uninstall")
                        win.language_dropdown.set_selected(gui.SUPPORTED_LANG_CODES.index("system"))
                        gui.set_language("C")

                        # Missing Installed-Size falls back cleanly to scanned payload size
                        missing_size_info = gui.DebInfo(
                            path="/tmp/nosize.deb",
                            package="nosize-app",
                            version="1.0.0",
                            arch="amd64",
                            maintainer="Tester",
                            homepage="",
                            installed_size="Unknown",
                            file_size="1.0 MB",
                            summary="No size package",
                            description="",
                            depends="",
                            installed_size_bytes=None,
                            installed_size_known=False,
                            installed_size_estimated=False,
                        )
                        win.deb_info = missing_size_info
                        win._load_seq += 1
                        win._render_info(missing_size_info)
                        self.assertIn("Unknown", win.row_size.get_subtitle())
                        win._on_payload_scanned(win._load_seq, "/tmp/nosize.deb", None, 2 * 1024 * 1024)
                        self.assertTrue(win.deb_info.installed_size_estimated)
                        self.assertIn("~2.0 MB", win.row_size.get_subtitle())
                        gui.set_language("zh_CN")
                        win._render_info(missing_size_info)
                        self.assertIn("约 2.0 MB", win.row_size.get_subtitle())
                        gui.set_language("C")

                        # APT stage tracking (update dlstatus vs dependency dlstatus vs pmstatus) & Option A status card
                        win.last_action = "update-install"
                        win.last_target = "/tmp/nosize.deb"
                        win._set_busy(True)
                        self.assertTrue(win.progress_box.get_visible())
                        self.assertTrue(win.progress_spinner.get_visible())
                        self.assertTrue(win.progress_bar.get_visible())
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.0, places=3)
                        self.assertFalse(win.progress_pct_label.get_visible())
                        self.assertFalse(win.progress_close_btn.get_visible())

                        win._handle_helper_msg({"type": "phase", "stage": "update", "text": "Updating sources..."})
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.0, places=3)
                        win._parse_apt_status("dlstatus:alreadydownloaded:50.0:InRelease")
                        self.assertIn("Refreshing package sources", win.progress_label.get_text())
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.125, places=3)

                        win._handle_helper_msg({"type": "phase", "stage": "install", "text": "Installing package..."})
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.25, places=3)
                        win._parse_apt_status("dlstatus:alreadydownloaded:100.0:libdemo.deb")
                        self.assertIn("Downloading dependencies", win.progress_label.get_text())
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.50, places=3)
                        win._parse_apt_status("pmstatus:nosize-app:76.0:Installed nosize-app")
                        self.assertEqual(win.progress_label.get_text(), "Installed nosize-app")
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.88, places=3)

                        with mock.patch.object(win, "_refresh_default_handler_prompt"):
                            win._on_action_finished(0)
                            self.assertEqual(win.progress_mode, "finishing")
                            self.assertTrue(win.progress_bar.get_visible())
                            max_seen_frac = win.progress_bar.get_fraction()
                            ctx = GLib.MainContext.default()
                            deadline = time.monotonic() + 2.0
                            while win.progress_mode == "finishing" and time.monotonic() < deadline:
                                ctx.iteration(True)
                                if win.progress_bar.get_visible():
                                    max_seen_frac = max(max_seen_frac, win.progress_bar.get_fraction())
                        self.assertAlmostEqual(max_seen_frac, 1.0, places=3)
                        self.assertEqual(win.progress_mode, "success")
                        self.assertTrue(win.progress_box.has_css_class("status-success"))
                        self.assertFalse(win.progress_bar.get_visible())
                        self.assertFalse(win.progress_spinner.get_visible())
                        self.assertTrue(win.progress_icon.get_visible())
                        self.assertTrue(win.progress_close_btn.get_visible())
                        self.assertEqual(win.progress_label.get_text(), "Completed")

                        win.progress_close_btn.emit("clicked")
                        self.assertEqual(win.progress_mode, "hidden")
                        self.assertFalse(win.progress_box.get_visible())

                        win._set_busy(True)
                        win._on_action_finished(100)
                        self.assertEqual(win.progress_mode, "error")
                        self.assertTrue(win.progress_box.has_css_class("status-error"))
                        self.assertFalse(win.progress_bar.get_visible())
                        self.assertIn("Failed", win.progress_label.get_text())

                        # Batch loading from DEBS folder + checkbox toggling + batch install dispatch
                        with tempfile.TemporaryDirectory() as batch_tmp:
                            debs_folder = Path(batch_tmp) / "OfficeSuite" / "DEBS"
                            d1 = build_test_deb(debs_folder, package="suite-core", version="1.0.0")
                            d2 = build_test_deb(debs_folder, package="suite-writer", version="1.0.0")
                            with (
                                mock.patch.object(
                                    gui,
                                    "simulate_apt_batch",
                                    return_value=(True, [], [], [], ""),
                                ),
                                mock.patch.object(win, "_schedule_batch_simulate"),
                            ):
                                win.load_targets([str(Path(batch_tmp) / "OfficeSuite")])
                                self.assertTrue(win._is_batch())
                                self.assertEqual(win.stack.get_visible_child_name(), "main")
                                self.assertTrue(win.batch_group.get_visible())
                                self.assertFalse(win.info_group.get_visible())
                                self.assertEqual(win.pkg_title.get_text(), "OfficeSuite/DEBS")
                                self.assertEqual(win.primary_btn.get_label(), "Install (2)")

                                p1 = str(d1.resolve())
                                p2 = str(d2.resolve())
                                win._batch_checks[p2].set_active(False)
                                self.assertEqual(win.primary_btn.get_label(), "Install (1)")
                                self.assertEqual(win.batch_select_all_btn.get_label(), "Select All")

                                win.batch_select_all_btn.emit("clicked")
                                self.assertEqual(len(win.batch_selected), 2)
                                self.assertEqual(win.batch_select_all_btn.get_label(), "Deselect All")

                                dispatched_batch: list[tuple[str, object]] = []
                                with mock.patch.object(
                                    win,
                                    "_start_privileged_action",
                                    side_effect=lambda a, t: dispatched_batch.append((a, t)),
                                ):
                                    win._on_primary_clicked(None)
                                self.assertEqual(dispatched_batch, [("install", sorted([p1, p2]))])

                                # Switching language in batch mode keeps batch view active
                                win.language_dropdown.set_selected(gui.SUPPORTED_LANG_CODES.index("zh_CN"))
                                self.assertTrue(win._is_batch())
                                self.assertTrue(win.batch_group.get_visible())
                                self.assertEqual(win.primary_btn.get_label(), "安装 (2)")
                                win.language_dropdown.set_selected(gui.SUPPORTED_LANG_CODES.index("system"))
                                gui.set_language("C")

                about_dlg = win._build_about_dialog()
                self.assertEqual(about_dlg.get_application_name(), "DebPilot")
                self.assertEqual(about_dlg.get_version(), gui.APP_VERSION)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)
            finally:
                app.quit()
            return False

        GLib.timeout_add(250, checks)
        try:
            with (
                mock.patch.object(gui, "_settings_path", return_value=outer_cfg / "settings.json"),
                mock.patch.object(gui, "_default_prompt_skip_path", return_value=outer_cfg / "skip-default-prompt"),
            ):
                rc = app.run(["debpilot"])
        finally:
            gui.set_language()
            outer_cfg_tmp.cleanup()
        self.assertEqual(rc, 0)
        if errors:
            raise errors[0]


if __name__ == "__main__":
    unittest.main()
