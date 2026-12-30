#!/usr/bin/env python3
"""Automated unit & integration tests for AppPilot."""

from __future__ import annotations

import base64
import json
import os
import selectors
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "libexec" / "apppilot-root-helper"
GUI_PATH = REPO_ROOT / "bin" / "apppilot"


def _load_script(name: str, path: Path) -> Any:
    loader = SourceFileLoader(name, str(path))
    spec = spec_from_loader(name, loader)
    assert spec is not None
    mod = module_from_spec(spec)
    sys.modules[name] = mod
    loader.exec_module(mod)
    return mod


helper: Any = _load_script("apppilot_root_helper", HELPER_PATH)
gui: Any = _load_script("apppilot_gui", GUI_PATH)
fmt: Any = gui.fmt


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


class TestAppPilotBackend(unittest.TestCase):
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
$fe->talk("SUBST", "test/eula", "PRODUCT", "AppPilot");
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
                                        self.assertEqual(req["questions"][0]["description"], "Do you accept AppPilot?")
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
                        b"[Desktop Entry]\n"
                        b"Type=Application\n"
                        b"Name=Cool Player\n"
                        b"Icon=cool-brand\n"
                    ),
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
                        b"[Desktop Entry]\n"
                        b"Type=Application\n"
                        b"Name=Vendor\n"
                        b'Icon="/opt/vendor/assets/logo.png"\n'
                    ),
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

    def test_inspect_deb_payload_early_stop_when_size_not_needed(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            deb_file = build_test_deb(
                tmpdir,
                package="fast-app",
                files={
                    "usr/share/applications/fast-app.desktop": (
                        b"[Desktop Entry]\n"
                        b"Type=Application\n"
                        b"Name=Fast App\n"
                        b"Icon=fast-app\n"
                    ),
                    "usr/share/icons/hicolor/16x16/apps/fast-app.png": SAMPLE_PNG,
                    "usr/share/icons/hicolor/scalable/apps/fast-app.svg": SAMPLE_SVG,
                    "usr/share/z-tail/payload.bin": os.urandom(256 * 1024),
                },
            )
            import tarfile as _tarfile

            real_open = _tarfile.open
            seen_members: list[str] = []

            class _SpyTar:
                def __init__(self, inner) -> None:
                    self._inner = inner

                def __enter__(self):
                    self._inner.__enter__()
                    return self

                def __exit__(self, *exc):
                    return self._inner.__exit__(*exc)

                def __iter__(self):
                    for m in self._inner:
                        seen_members.append(m.name)
                        yield m

                def extractfile(self, member):
                    return self._inner.extractfile(member)

            with mock.patch.object(_tarfile, "open", side_effect=lambda *a, **kw: _SpyTar(real_open(*a, **kw))):
                icon, unpacked = gui.inspect_deb_payload(str(deb_file), "fast-app", need_size=False)

            self.assertIsNotNone(icon)
            assert icon is not None
            self.assertEqual(icon.ext, ".svg")
            self.assertEqual(icon.data, SAMPLE_SVG)
            self.assertIsNone(unpacked)
            self.assertFalse(any("z-tail/payload.bin" in name for name in seen_members))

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

            # Test apppilot-cli simulation over folder
            res_cli = subprocess.run(
                [str(REPO_ROOT / "bin" / "apppilot-cli"), "--simulate", "--no-pause", str(root / "bundle")],
                capture_output=True,
                text=True,
                env={**os.environ, "LC_ALL": "C.UTF-8"},
                check=False,
            )
            self.assertEqual(res_cli.returncode, 0)
            self.assertIn("Packages: 2", res_cli.stdout)

    def test_root_helper_purge_dispatch_and_validation(self) -> None:
        captured_emit: list[dict] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            deb1 = build_test_deb(tmpdir, package="pkg-one")
            deb2 = build_test_deb(tmpdir, package="pkg-two")
            with mock.patch.object(helper, "emit", side_effect=captured_emit.append):
                with mock.patch.object(sys, "argv", ["apppilot-root-helper", "purge", "bad pkg!"]):
                    rc_bad = helper.main()
                self.assertEqual(rc_bad, 2)

                with (
                    mock.patch.object(helper, "run_cmd", return_value=(0, "")) as mock_run,
                    mock.patch.object(sys, "argv", ["apppilot-root-helper", "purge", "demo-pkg"]),
                ):
                    rc_ok = helper.main()
                self.assertEqual(rc_ok, 0)
                self.assertEqual(mock_run.call_args[0][0], ["apt-get", "purge", "-y", "demo-pkg"])

                # Multi-deb install and multi-pkg remove
                with (
                    mock.patch.object(helper, "run_cmd", return_value=(0, "")) as mock_run_multi,
                    mock.patch.object(
                        sys, "argv", ["apppilot-root-helper", "install", str(deb1), str(deb2)]
                    ),
                ):
                        rc_multi = helper.main()
                self.assertEqual(rc_multi, 0)
                self.assertEqual(mock_run_multi.call_args[0][0], ["apt-get", "install", "-y", str(deb1), str(deb2)])

                with (
                    mock.patch.object(helper, "run_cmd", return_value=(0, "")) as mock_run_bad_multi,
                    mock.patch.object(
                        sys, "argv", ["apppilot-root-helper", "install", str(deb1), "/nonexistent/two.deb"]
                    ),
                ):
                        rc_bad_multi = helper.main()
                self.assertEqual(rc_bad_multi, 2)
                mock_run_bad_multi.assert_not_called()

                with (
                    mock.patch.object(helper, "run_cmd", return_value=(0, "")) as mock_run_rm,
                    mock.patch.object(
                        sys, "argv", ["apppilot-root-helper", "remove", "pkg-one", "pkg-two"]
                    ),
                ):
                        rc_rm = helper.main()
                self.assertEqual(rc_rm, 0)
                self.assertEqual(mock_run_rm.call_args[0][0], ["apt-get", "remove", "-y", "pkg-one", "pkg-two"])

                try:
                    captured_emit.clear()
                    with (
                        mock.patch.object(helper, "run_cmd", return_value=(0, "")),
                        mock.patch.object(sys, "argv", ["apppilot-root-helper", "--lang=ja", "purge", "demo-pkg"]),
                    ):
                        rc_ja = helper.main()
                    self.assertEqual(rc_ja, 0)
                    phases = [m["text"] for m in captured_emit if m.get("type") == "phase"]
                    self.assertTrue(any("完全削除" in p for p in phases), phases)
                finally:
                    helper.set_language()

    def test_postinst_and_postrm_mimeapps_lifecycle(self) -> None:
        postinst_src = (REPO_ROOT / "debian" / "apppilot.postinst").read_text(encoding="utf-8")
        postrm_src = (REPO_ROOT / "debian" / "apppilot.postrm").read_text(encoding="utf-8")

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
            self.assertIn("application/x-deb=dev.apppilot.AppPilot.desktop", content)
            self.assertIn("application/vnd.debian.binary-package=dev.apppilot.AppPilot.desktop", content)
            self.assertIn("text/plain=gedit.desktop;", content)
            self.assertEqual(mime_file.stat().st_mode & 0o777, 0o644)

            # 2. Removing package preserves unrelated entries
            subprocess.run(["sh", str(p_rm), "remove"], check=True, env=env)
            after_rm = mime_file.read_text(encoding="utf-8")
            self.assertIn("text/html=firefox.desktop", after_rm)
            self.assertNotIn("dev.apppilot.AppPilot.desktop", after_rm)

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
            mo_path = REPO_ROOT / "build" / "locale" / lang / "LC_MESSAGES" / "apppilot.mo"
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
            self.assertEqual(gui._("Uninstall"), "Uninstall")
            self.assertEqual(helper._("Package Configuration"), "Package Configuration")

            for lang in linguas:
                gui.set_language(lang)
                helper.set_language(lang)
                self.assertNotEqual(gui._("Install"), "Install", f"{lang} missing 'Install'")
                self.assertNotEqual(gui._("Uninstall"), "Uninstall", f"{lang} missing 'Uninstall'")
                self.assertNotEqual(gui._("Uninstalling…"), "Uninstalling…", f"{lang} missing 'Uninstalling…'")
                self.assertNotEqual(gui._("Completed"), "Completed", f"{lang} missing 'Completed'")
                self.assertNotEqual(
                    gui._("Refreshing package sources: {msg}"),
                    "Refreshing package sources: {msg}",
                    f"{lang} missing 'Refreshing package sources'",
                )
                self.assertNotEqual(gui._("Installed"), "Installed", f"{lang} missing 'Installed'")
                self.assertNotEqual(gui._("Software Updates"), "Software Updates", f"{lang} missing 'Software Updates'")
                self.assertNotEqual(gui._("Search"), "Search", f"{lang} missing 'Search'")
                self.assertNotEqual(gui._("Reinstall"), "Reinstall", f"{lang} missing 'Reinstall'")
                self.assertNotEqual(gui._("Action cancelled"), "Action cancelled", f"{lang} missing 'Action cancelled'")
                self.assertNotEqual(gui._("Cancelling…"), "Cancelling…", f"{lang} missing 'Cancelling…'")
                self.assertNotEqual(gui._("Click to dismiss"), "Click to dismiss", f"{lang} missing 'Click to dismiss'")
                if lang == "ru":
                    self.assertEqual(gui._("Reinstall"), "Переустановить")
                self.assertNotEqual(helper._("Unknown process"), "Unknown process", f"{lang} missing helper msg")

            env_en = os.environ.copy()
            env_en["LC_ALL"] = "C.UTF-8"
            env_en.pop("LANGUAGE", None)
            res_en = subprocess.run(
                [str(REPO_ROOT / "bin" / "apppilot-cli"), "--no-pause", "/nonexistent/demo.deb"],
                capture_output=True,
                text=True,
                env=env_en,
                check=False,
            )
            self.assertNotEqual(res_en.returncode, 0)
            self.assertIn("File not found:", res_en.stdout)

            # Verify CLI picks up compiled catalog when system has a non-C UTF-8 locale installed
            avail_locales = subprocess.run(["locale", "-a"], capture_output=True, text=True, check=False).stdout.splitlines()
            utf8_locale = next(
                (loc.strip() for loc in avail_locales if "utf" in loc.lower() and not loc.lower().startswith("c.")),
                None,
            )
            if utf8_locale:
                env_zh = os.environ.copy()
                env_zh["LC_ALL"] = utf8_locale
                env_zh["LANGUAGE"] = "zh_CN"
                res_zh = subprocess.run(
                    [str(REPO_ROOT / "bin" / "apppilot-cli"), "--no-pause", "/nonexistent/demo.deb"],
                    capture_output=True,
                    text=True,
                    env=env_zh,
                    check=False,
                )
                self.assertIn("找不到文件:", res_zh.stdout)
        finally:
            gui.set_language()
            helper.set_language()

    def test_discover_installed_desktop_apps_and_simulate_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            apps_dir = Path(tmpdir) / "applications"
            apps_dir.mkdir()

            d_local = apps_dir / "local-editor.desktop"
            d_local.write_text(
                "[Desktop Entry]\nType=Application\nName=Local Editor\nName[zh_CN]=本地编辑器\nIcon=local-ed\n",
                encoding="utf-8",
            )
            d_tp = apps_dir / "code.desktop"
            d_tp.write_text(
                "[Desktop Entry]\nType=Application\nName=Visual Studio Code\nIcon=vscode\n",
                encoding="utf-8",
            )
            d_sys_main = apps_dir / "org.gnome.Files.desktop"
            d_sys_main.write_text(
                "[Desktop Entry]\nType=Application\nName=Files\nIcon=system-file-manager\n",
                encoding="utf-8",
            )
            d_sys_diag = apps_dir / "files-diagnostic.desktop"
            d_sys_diag.write_text(
                "[Desktop Entry]\nType=Application\nName=Files Diagnostic\nIcon=system-file-manager\n",
                encoding="utf-8",
            )
            d_hidden = apps_dir / "bg-helper.desktop"
            d_hidden.write_text(
                "[Desktop Entry]\nType=Application\nNoDisplay=true\nName=Background Helper\n",
                encoding="utf-8",
            )

            s_out = (
                f"local-editor-pkg: {d_local}\n"
                f"code: {d_tp}\n"
                f"nautilus: {d_sys_main}\n"
                f"nautilus: {d_sys_diag}\n"
            )
            w_out = (
                "local-editor-pkg\tii \t1.0.0\tamd64\t2048\tno\tFast local editor\n"
                "code\tii \t1.90.0\tamd64\t409600\tno\tCode editing\n"
                "nautilus\tii \t49.0\tamd64\t10240\tno\tFile manager\n"
            )
            pol_out = (
                "local-editor-pkg:\n"
                "  Installed: 1.0.0\n"
                "  Version table:\n"
                " *** 1.0.0 100\n"
                "        100 /var/lib/dpkg/status\n"
                "code:\n"
                "  Installed: 1.90.0\n"
                "  Version table:\n"
                " *** 1.90.0 500\n"
                "        500 https://packages.microsoft.com/repos/code stable/main amd64 Packages\n"
                "        100 /var/lib/dpkg/status\n"
                "nautilus:\n"
                "  Installed: 49.0\n"
                "  Version table:\n"
                " *** 49.0 500\n"
                "        500 https://mirrors.tuna.tsinghua.edu.cn/ubuntu noble/main amd64 Packages\n"
                "        100 /var/lib/dpkg/status\n"
            )

            def fake_run(cmd, *args, **kwargs):
                if cmd[:2] == ["dpkg-query", "-S"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=s_out, stderr="")
                if cmd[:2] == ["dpkg-query", "-W"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=w_out, stderr="")
                if cmd[:2] == ["apt-mark", "showmanual"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout="local-editor-pkg\ncode\n", stderr="")
                if cmd[:2] == ["apt-cache", "policy"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=pol_out, stderr="")
                if cmd[:3] == ["apt-get", "--simulate", "remove"]:
                    sim_out = (
                        "Remv ubuntu-desktop-minimal [1.5]\n"
                        "Remv gnome-shell [49.0]\n"
                        "Remv nautilus [49.0]\n"
                    )
                    return subprocess.CompletedProcess(cmd, 0, stdout=sim_out, stderr="")
                raise AssertionError(f"Unexpected cmd: {cmd}")

            with mock.patch.object(gui.subprocess, "run", side_effect=fake_run):
                apps = gui.discover_installed_desktop_apps(lang="zh_CN", desktop_dirs=[str(apps_dir)])
                self.assertEqual([a.package for a in apps], ["local-editor-pkg", "code", "nautilus"])
                self.assertEqual(apps[0].origin_kind, "local")
                self.assertEqual(apps[0].app_name, "本地编辑器")
                self.assertEqual(apps[1].origin_kind, "third_party")
                self.assertEqual(apps[1].origin_detail, "packages.microsoft.com")
                self.assertEqual(apps[2].origin_kind, "system")
                self.assertEqual(apps[2].app_name, "Files")
                self.assertEqual(len(apps[2].desktop_names), 2)

                # Fast filesystem helpers match extended_states and dpkg .list metadata accurately.
                ext_file = Path(tmpdir) / "extended_states"
                ext_file.write_text(
                    "Package: vim-common\nArchitecture: amd64\nAuto-Installed: 1\n\n"
                    "Package: curl\nArchitecture: amd64\nAuto-Installed: 0\n\n"
                    "Package: libfoo\nArchitecture: i386\nAuto-Installed: 1\n",
                    encoding="utf-8",
                )
                auto_pairs = gui._read_apt_auto_installed(str(ext_file))
                self.assertEqual(auto_pairs, {("vim-common", "amd64"), ("libfoo", "i386")})
                info_dir = Path(tmpdir) / "dpkg-info-fast"
                info_dir.mkdir()
                (info_dir / "zedg.list").write_text("/usr/share/applications/zedg.desktop\n/usr/bin/zedg\n", encoding="utf-8")
                (info_dir / "other:amd64.list").write_text("/opt/other/bin/run\n", encoding="utf-8")
                owners = gui._lookup_dpkg_file_owners(
                    {"/usr/share/applications/zedg.desktop", "/opt/other/bin/run"},
                    info_dir=str(info_dir),
                )
                self.assertEqual(
                    owners,
                    {
                        "/usr/share/applications/zedg.desktop": "zedg",
                        "/opt/other/bin/run": "other",
                    },
                )

                ok, extra_removed, err = gui.simulate_apt_remove(["nautilus"])
                self.assertTrue(ok)
                self.assertEqual(extra_removed, ["ubuntu-desktop-minimal", "gnome-shell"])
                self.assertEqual(err, "")

                # Cache round-trip, language isolation, and corrupt/missing fallback
                cache_file = Path(tmpdir) / "cache" / "installed_apps.json"
                with mock.patch.object(gui, "_installed_apps_cache_path", return_value=cache_file):
                    self.assertIsNone(gui.load_installed_apps_cache(lang="zh_CN"))
                    gui.save_installed_apps_cache(apps, lang="zh_CN")
                    self.assertEqual(gui.load_installed_apps_cache(lang="zh_CN"), apps)
                    self.assertIsNone(gui.load_installed_apps_cache(lang="en"))
                    cache_file.write_text("{broken-json", encoding="utf-8")
                    self.assertIsNone(gui.load_installed_apps_cache(lang="zh_CN"))
                    cache_file.write_text('{"schema": 999, "lang": "zh_CN:zh_CN,zh", "apps": []}', encoding="utf-8")
                    self.assertIsNone(gui.load_installed_apps_cache(lang="zh_CN"))

            # Fallback size estimation from /var/lib/dpkg/info/<pkg>.list (regular files only, ignores symlinks)
            info_dir = Path(tmpdir) / "dpkg-info"
            info_dir.mkdir()
            f_bin = Path(tmpdir) / "sample-bin"
            f_bin.write_bytes(b"a" * 3000)
            f_link = Path(tmpdir) / "sample-link"
            os.symlink(f_bin, f_link)
            (info_dir / "no-size:amd64.list").write_text(
                f"/.\n{tmpdir}\n{f_bin}\n{f_link}\n/nonexistent/file\n",
                encoding="utf-8",
            )
            self.assertEqual(gui._estimate_installed_dpkg_size("no-size", "amd64", str(info_dir)), 3000)
            self.assertIsNone(gui._estimate_installed_dpkg_size("missing-pkg", "amd64", str(info_dir)))

    def test_discover_related_split_packages_and_safety_gates(self) -> None:
        # Vendor wrapper dir (/opt/google/chrome) descends cleanly while suite root (/opt/mysuite) stays intact
        self.assertEqual(
            gui._extract_suite_opt_roots(
                ["/opt/google", "/opt/google/chrome", "/opt/google/chrome/chrome", "/opt/google/chrome/lib.so"]
            ),
            ["/opt/google/chrome"],
        )
        self.assertEqual(
            gui._extract_suite_opt_roots(
                ["/opt/mysuite", "/opt/mysuite/program", "/opt/mysuite/program/app", "/opt/mysuite/share"]
            ),
            ["/opt/mysuite"],
        )

        menu_app = gui.InstalledDesktopApp(
            package="suite-menus",
            app_name="My Suite",
            desktop_names=["My Suite"],
            icon_value="",
            version="1.0",
            arch="all",
            summary="Suite menus",
            installed_size_bytes=1024 * 1024,
            installed_size="1.0 MB",
            origin_kind="local",
            origin_detail="",
            is_manual=True,
            exec_targets=["/opt/mysuite/bin/run"],
        )
        sys_app = gui.InstalledDesktopApp(
            package="nautilus",
            app_name="Files",
            desktop_names=["Files"],
            icon_value="",
            version="49.0",
            arch="amd64",
            summary="Files",
            installed_size_bytes=1024 * 1024,
            installed_size="1.0 MB",
            origin_kind="system",
            origin_detail="archive.ubuntu.com",
            is_manual=False,
            exec_targets=["/usr/bin/nautilus"],
        )

        dpkg_all = (
            "suite-menus\tii \tmysuite\t1024\tno\t\t\n"
            "suite-main\tii \tmysuite\t10240\tno\tsuite-core, libc6 (>= 2.34)\t\n"
            "suite-core\tii \tmysuite\t20480\tno\tsuite-shared\t\n"
            "suite-data\tii \tmysuite\t5120\tno\t\t\n"
            "suite-shared\tii \tmysuite\t2048\tno\t\t\n"
            "other-desktop\tii \tmysuite\t4096\tno\t\t\n"
            "unrelated-pkg\tii \tunrelated\t512\tno\tsuite-shared\t\n"
            "libc6\tii \tglibc\t4096\tyes\t\t\n"
        )
        pol_local_only = (
            "suite-main:\n  Installed: 1.0\n  Version table:\n *** 1.0 100\n        100 /var/lib/dpkg/status\n"
            "suite-core:\n  Installed: 1.0\n  Version table:\n *** 1.0 100\n        100 /var/lib/dpkg/status\n"
            "suite-data:\n  Installed: 1.0\n  Version table:\n *** 1.0 100\n        100 /var/lib/dpkg/status\n"
            "suite-shared:\n  Installed: 1.0\n  Version table:\n *** 1.0 100\n        100 /var/lib/dpkg/status\n"
            "libc6:\n  Installed: 2.39\n  Version table:\n *** 2.39 500\n        500 http://archive.ubuntu.com/ubuntu noble/main amd64 Packages\n"
        )

        def fake_run(cmd, *args, **kwargs):
            if cmd[:2] == ["dpkg-query", "-W"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=dpkg_all, stderr="")
            if cmd[:2] == ["dpkg-query", "-S"] and "/opt/mysuite/bin/run" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="suite-main: /opt/mysuite/bin/run\n", stderr="")
            if cmd[:2] == ["dpkg-query", "-L"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="/opt/mysuite\n/opt/mysuite/bin\n/opt/mysuite/bin/run\n/opt/mysuite/share\n", stderr=""
                )
            if cmd[:2] == ["dpkg-query", "-S"] and "/opt/mysuite/*" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="suite-main, suite-core: /opt/mysuite\n", stderr=""
                )
            if cmd[:2] == ["apt-cache", "policy"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=pol_local_only, stderr="")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with (
            mock.patch.object(gui.subprocess, "run", side_effect=fake_run),
            mock.patch.object(gui.os.path, "realpath", side_effect=lambda p: p),
        ):
            self.assertEqual(gui.discover_related_split_packages([sys_app]), ([], 0))
            rel_pkgs, total_b = gui.discover_related_split_packages(
                [menu_app], all_desktop_pkgs={"suite-menus", "other-desktop"}
            )
            # suite-shared is protected by unrelated-pkg; other-desktop & libc6 are excluded
            self.assertEqual(rel_pkgs, ["suite-core", "suite-data", "suite-main"])
            self.assertEqual(total_b, (10240 + 20480 + 5120) * 1024)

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
            built = build_test_deb(deb_dir, package="apppilot", version="0.4.1-1")
            subprocess.run(
                ["bash", str(REPO_ROOT / "scripts" / "build-apt-repo.sh"), str(deb_dir), str(repo_dir)],
                check=True,
                capture_output=True,
            )
            self.assertTrue((repo_dir / "dists" / "stable" / "Release").is_file())
            self.assertTrue((repo_dir / "dists" / "stable" / "main" / "binary-all" / "Packages").is_file())
            idx = (repo_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("AppPilot APT Repository", idx)
            self.assertIn(built.name, idx)

    def test_installed_app_sort_modes(self) -> None:
        self.assertEqual(gui._normalize_installed_sort_mode("type"), "type")
        self.assertEqual(gui._normalize_installed_sort_mode("name"), "name")
        self.assertEqual(gui._normalize_installed_sort_mode("size"), "size")
        self.assertEqual(gui._normalize_installed_sort_mode("unknown"), "type")
        self.assertEqual(gui._normalize_installed_sort_mode(None), "type")

        apps = [
            gui.InstalledDesktopApp(
                package="z-deb",
                app_name="Zed",
                desktop_names=["Zed"],
                icon_value="",
                version="1.0",
                arch="amd64",
                summary="",
                installed_size_bytes=2048,
                installed_size="2.0 KB",
                origin_kind="local",
                origin_detail="",
                is_manual=True,
                pkg_kind="deb",
            ),
            gui.InstalledDesktopApp(
                package="a-snap",
                app_name="Alpha",
                desktop_names=["Alpha"],
                icon_value="",
                version="1.0",
                arch="amd64",
                summary="",
                installed_size_bytes=0,
                installed_size="0 B",
                origin_kind="snap",
                origin_detail="pub",
                is_manual=True,
                pkg_kind="snap",
            ),
            gui.InstalledDesktopApp(
                package="m-flatpak",
                app_name="Mid",
                desktop_names=["Mid"],
                icon_value="",
                version="1.0",
                arch="x86_64",
                summary="",
                installed_size_bytes=None,
                installed_size="Unknown",
                origin_kind="flatpak",
                origin_detail="flathub",
                is_manual=True,
                pkg_kind="flatpak",
                install_scope="user",
            ),
            gui.InstalledDesktopApp(
                package="b-appimage",
                app_name="Beta",
                desktop_names=["Beta"],
                icon_value="",
                version="1.0",
                arch="x86_64",
                summary="",
                installed_size_bytes=4096,
                installed_size="4.0 KB",
                origin_kind="appimage",
                origin_detail="",
                is_manual=True,
                pkg_kind="appimage",
                install_scope="user",
            ),
            gui.InstalledDesktopApp(
                package="tp-deb",
                app_name="Acme",
                desktop_names=["Acme"],
                icon_value="",
                version="1.0",
                arch="amd64",
                summary="",
                installed_size_bytes=1024,
                installed_size="1.0 KB",
                origin_kind="third_party",
                origin_detail="example-ppa",
                is_manual=True,
                pkg_kind="deb",
            ),
            gui.InstalledDesktopApp(
                package="sys-deb",
                app_name="AlphaDeb",
                desktop_names=["AlphaDeb"],
                icon_value="",
                version="1.0",
                arch="amd64",
                summary="",
                installed_size_bytes=512,
                installed_size="512 B",
                origin_kind="system",
                origin_detail="ubuntu",
                is_manual=True,
                pkg_kind="deb",
            ),
            gui.InstalledDesktopApp(
                package="other-flatpak",
                app_name="Aardvark",
                desktop_names=["Aardvark"],
                icon_value="",
                version="1.0",
                arch="x86_64",
                summary="",
                installed_size_bytes=8192,
                installed_size="8.0 KB",
                origin_kind="flatpak",
                origin_detail="custom-remote",
                is_manual=True,
                pkg_kind="flatpak",
                install_scope="user",
            ),
        ]
        self.assertEqual(
            [a.package for a in sorted(apps, key=lambda a: gui._installed_app_sort_key_for_mode(a, "type"))],
            ["z-deb", "tp-deb", "sys-deb", "b-appimage", "m-flatpak", "other-flatpak", "a-snap"],
        )
        self.assertEqual(
            [a.package for a in sorted(apps, key=lambda a: gui._installed_app_sort_key_for_mode(a, "name"))],
            ["other-flatpak", "tp-deb", "a-snap", "sys-deb", "b-appimage", "m-flatpak", "z-deb"],
        )
        self.assertEqual(
            [a.package for a in sorted(apps, key=lambda a: gui._installed_app_sort_key_for_mode(a, "size"))],
            ["other-flatpak", "b-appimage", "z-deb", "tp-deb", "sys-deb", "a-snap", "m-flatpak"],
        )


@unittest.skipUnless(
    bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")),
    "GUI display not available in headless environment",
)
class TestAppPilotGUI(unittest.TestCase):
    def test_gui_dialogs_and_diagnostics(self) -> None:
        from gi.repository import Adw, Gio, GLib, Gtk  # ty: ignore[missing-module-member]

        gui.set_language("C")
        errors: list[BaseException] = []
        outer_cfg_tmp = tempfile.TemporaryDirectory()
        outer_cfg = Path(outer_cfg_tmp.name) / "apppilot"
        with (
            mock.patch.object(gui, "_settings_path", return_value=outer_cfg / "settings.json"),
            mock.patch.object(gui, "_default_prompt_skip_path", return_value=outer_cfg / "skip-default-prompt"),
            mock.patch.object(gui, "_installed_apps_cache_path", return_value=outer_cfg / "installed_apps.json"),
        ):
            app = gui.DebInstallerApp()
            app.set_flags(app.get_flags() | Gio.ApplicationFlags.NON_UNIQUE)

        def checks() -> bool:
            try:
                win = app.props.active_window
                self.assertIsNotNone(win)

                # Standalone launch opens directly on the Search home page without eagerly loading installed apps
                self.assertEqual(win.get_default_size(), (gui.DEFAULT_WINDOW_WIDTH, gui.DEFAULT_WINDOW_HEIGHT))
                self.assertEqual(gui.resolve_window_size({}), (1080, 700))
                self.assertEqual(gui.resolve_window_size({"window_width": 910, "window_height": 820}), (910, 820))
                self.assertEqual(gui.resolve_window_size({"window_width": 100, "window_height": True}), (460, 700))
                self.assertEqual(win.stack.get_visible_child_name(), "search")
                self.assertFalse(win._standalone_installer)
                self.assertTrue(win.split_view.get_show_sidebar())
                self.assertTrue(win._startup_updates_scheduled)
                if win._startup_updates_timer_id:
                    GLib.source_remove(win._startup_updates_timer_id)
                    win._startup_updates_timer_id = 0
                with mock.patch.object(win, "_reload_updates") as upd_m:
                    win.updates_loaded = False
                    win.updates_loading = False
                    win._on_startup_updates_check()
                    upd_m.assert_called_once_with(refresh_apt=False, show_sync_indicator=False)
                    self.assertEqual(win._startup_updates_timer_id, 0)
                    win.updates_loaded = True
                    win._on_startup_updates_check()
                    self.assertEqual(upd_m.call_count, 1)
                    win.updates_loaded = False
                self.assertTrue(win.update_notify_enabled)
                self.assertTrue(win.update_notify_switch.get_active())
                self.assertFalse(win.installed_loaded)
                self.assertIs(win.sidebar_pkg_list.get_selected_row(), win.sidebar_rows["search"])
                self.assertTrue(win.sidebar_rows["search"].get_visible())
                self.assertTrue(win.sidebar_rows["installed"].get_visible())
                self.assertTrue(win.sidebar_rows["updates"].get_visible())
                self.assertFalse(win.sidebar_rows["main"].get_visible())
                self.assertNotIn("open_file", win.sidebar_rows)
                self.assertNotIn("open_dir", win.sidebar_rows)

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
                self.assertFalse(win.hero_icon.has_css_class("hero-icon-placeholder"))
                win._set_hero_icon(gui.ExtractedIcon(data=SAMPLE_PNG, ext=".png", source_path="test.png"))
                self.assertIsNotNone(win.hero_icon.get_paintable())
                win._set_hero_icon(None)
                self.assertIsNone(win.hero_icon.get_paintable())
                self.assertTrue(bool(win.hero_icon.get_icon_name()))

                # Loading placeholder must not flash the default deb icon
                win._set_hero_icon_loading()
                self.assertIsNone(win.hero_icon.get_paintable())
                self.assertIsNone(win.hero_icon.get_icon_name())
                self.assertTrue(win.hero_icon.has_css_class("hero-icon-placeholder"))

                # Instant preview lookup for an already-installed deb app preserves icon if payload scan finds none
                with tempfile.NamedTemporaryFile(suffix=".png") as tmp_ico:
                    tmp_ico.write(SAMPLE_PNG)
                    tmp_ico.flush()
                    win.installed_apps = [
                        gui.InstalledDesktopApp(
                            package="demo-upgrade-app",
                            app_name="Demo Upgrade",
                            desktop_names=["demo-upgrade-app.desktop"],
                            icon_value=tmp_ico.name,
                            version="1.0.0",
                            arch="amd64",
                            summary="Demo",
                            installed_size_bytes=1024,
                            installed_size="1 KB",
                            origin_kind="local",
                            origin_detail="",
                            is_manual=True,
                            pkg_kind="deb",
                        )
                    ]
                    upgrade_info = gui.DebInfo(
                        path="/tmp/demo-upgrade.deb",
                        package="demo-upgrade-app",
                        version="2.0.0",
                        arch="amd64",
                        maintainer="Tester",
                        homepage="",
                        installed_size="1 KB",
                        file_size="1 KB",
                        summary="Demo",
                        description="",
                        depends="",
                        installed_version="1.0.0",
                        installed_status="ii",
                        relation="upgrade",
                    )
                    preview_icon, preview_auth = win._lookup_instant_deb_icon(upgrade_info)
                    self.assertIsNotNone(preview_icon)
                    assert preview_icon is not None
                    self.assertTrue(preview_auth)
                    self.assertEqual(preview_icon.theme_name, tmp_ico.name)

                    win._load_seq += 1
                    seq = win._load_seq
                    win.deb_info = upgrade_info
                    win._hero_icon_preview = preview_icon
                    win._hero_icon_preview_authoritative = True
                    win._set_hero_icon(preview_icon)
                    self.assertFalse(win.hero_icon.has_css_class("hero-icon-placeholder"))
                    win._on_payload_scanned(seq, upgrade_info.path, None, None)
                    self.assertEqual(win.deb_info.extracted_icon, preview_icon)
                    self.assertFalse(win.hero_icon.has_css_class("hero-icon-placeholder"))

                # New package with no instant icon shows placeholder until payload scan completes
                with tempfile.TemporaryDirectory() as td_new:
                    new_deb = build_test_deb(td_new, package="unseen-noicon-pkg-xyz")
                    with (
                        mock.patch.object(win, "_has_theme_icon", return_value=False),
                        mock.patch.object(gui.threading, "Thread") as mock_thread,
                    ):
                        mock_thread.return_value.start.return_value = None
                        win.load_targets([str(new_deb)])
                        self.assertFalse(win.dep_group.get_visible())
                        self.assertIsNone(win.hero_icon.get_paintable())
                        self.assertIsNone(win.hero_icon.get_icon_name())
                        self.assertTrue(win.hero_icon.has_css_class("hero-icon-placeholder"))
                        cur_seq = win._load_seq
                        win._on_payload_scanned(cur_seq, str(new_deb.resolve()), None, None)
                        self.assertFalse(win.hero_icon.has_css_class("hero-icon-placeholder"))
                    win._set_hero_icon(None)
                    self.assertTrue(bool(win.hero_icon.get_icon_name()))
                    win.installed_apps = []

                # APT dependency analysis stays hidden unless conflicts or errors occur
                win._render_simulation_result(True, [], [], [], "", "None")
                self.assertFalse(win.dep_group.get_visible())
                win._render_simulation_result(True, ["libextra"], ["libold"], [], "", "libextra")
                self.assertFalse(win.dep_group.get_visible())
                win._render_simulation_result(True, ["libextra"], [], ["conflict-pkg"], "", "libextra")
                self.assertTrue(win.dep_group.get_visible())
                self.assertIn("conflict-pkg", win.dep_list_label.get_text())
                win._render_simulation_result(False, [], [], [], "E: Unmet dependencies", "")
                self.assertTrue(win.dep_group.get_visible())
                self.assertEqual(win.banner_action_kind, "update-retry")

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
                # Installed & up-to-date: primary stays Reinstall (accent),
                # secondary is destructive Uninstall.
                self.assertEqual(win.primary_btn.get_label(), "Reinstall")
                self.assertTrue(win.primary_btn.has_css_class("suggested-action"))
                self.assertFalse(win.primary_btn.has_css_class("destructive-action"))
                self.assertEqual(win.remove_btn.get_label(), "Uninstall")
                self.assertTrue(win.remove_btn.has_css_class("destructive-action"))
                self.assertIs(win.hero_actions.get_first_child(), win.primary_btn_overlay)
                self.assertIs(win.primary_btn_overlay.get_next_sibling(), win.remove_btn_overlay)

                # Routing: the primary slot runs reinstall, while the secondary
                # slot opens the uninstall dialog.
                remove_calls: list[list[str]] = []
                reinstall_calls: list[str] = []
                with (
                    mock.patch.object(
                        win, "_build_remove_dialog_with_impact", side_effect=lambda *a, **k: (None, None, None)
                    ),
                    mock.patch.object(
                        win,
                        "_present_remove_dialog_with_impact",
                        side_effect=lambda _d, pkgs, _row: remove_calls.append(pkgs),
                    ),
                    mock.patch.object(
                        win, "_confirm_and_run_install", side_effect=lambda a: reinstall_calls.append(a)
                    ),
                ):
                    win._on_primary_clicked(None)
                    win._on_remove_clicked(win.remove_btn)
                self.assertEqual(reinstall_calls, ["reinstall"])
                self.assertEqual(remove_calls, [[installed_info.package]])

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
                self.assertFalse(win.status_badge.get_visible())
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
                self.assertEqual(dlg_rm.get_response_label("confirm"), "Uninstall")
                purge_row.set_active(True)
                self.assertEqual(dlg_rm.get_response_label("confirm"), "Uninstall")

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
                self.assertEqual(win.primary_btn.get_label(), "重新安装")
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
                    skip_path = Path(cfg_dir) / "apppilot" / "skip-default-prompt"
                    settings_path = Path(cfg_dir) / "apppilot" / "settings.json"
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

                        # Theme switcher updates Adw.StyleManager, check dot, and settings.json
                        style_mgr = Adw.StyleManager.get_default()
                        win.theme_buttons["dark"].set_active(True)
                        self.assertEqual(win.color_scheme, "dark")
                        self.assertEqual(gui.load_settings().get("color_scheme"), "dark")
                        self.assertTrue(win.theme_check_dots["dark"].get_visible())
                        self.assertEqual(style_mgr.get_color_scheme(), Adw.ColorScheme.FORCE_DARK)

                        win.color_scheme_action.change_state(GLib.Variant.new_string("light"))
                        self.assertTrue(win.theme_buttons["light"].get_active())
                        self.assertTrue(win.theme_check_dots["light"].get_visible())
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
                        while GLib.MainContext.default().pending():
                            GLib.MainContext.default().iteration(False)
                        self.assertEqual(win.app_language, "ja")
                        self.assertEqual(gui.load_settings().get("language"), "ja")
                        self.assertEqual(win.stack.get_visible_child_name(), "main")
                        self.assertEqual(win.primary_btn.get_label(), "再インストール")
                        self.assertEqual(win.remove_btn.get_label(), "アンインストール")
                        self.assertIs(win.hero_actions.get_first_child(), win.primary_btn_overlay)
                        self.assertIs(win.primary_btn_overlay.get_next_sibling(), win.remove_btn_overlay)

                        popen_cmds: list[list[str]] = []
                        fake_proc = mock.MagicMock(stdout=[], poll=lambda: 0, wait=lambda: 0)
                        with mock.patch.object(
                            gui.subprocess, "Popen", side_effect=lambda cmd, **_kw: popen_cmds.append(cmd) or fake_proc
                        ):
                            win._start_privileged_action("remove", "demo-app")
                        self.assertEqual(popen_cmds[0][:3], ["pkexec", gui.ROOT_HELPER, "--lang=ja"])
                        win.busy = False

                        win.language_dropdown.set_selected(gui.SUPPORTED_LANG_CODES.index("en"))
                        while GLib.MainContext.default().pending():
                            GLib.MainContext.default().iteration(False)
                        self.assertEqual(win.primary_btn.get_label(), "Reinstall")
                        self.assertEqual(win.remove_btn.get_label(), "Uninstall")
                        win.language_dropdown.set_selected(gui.SUPPORTED_LANG_CODES.index("system"))
                        while GLib.MainContext.default().pending():
                            GLib.MainContext.default().iteration(False)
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
                        self.assertFalse(win.progress_box.get_visible())
                        self.assertFalse(win.log_group.get_visible())
                        self.assertFalse(win.main_log_slot.get_visible())
                        self.assertTrue(win.btn_progress_layer.get_visible())
                        self.assertTrue(win.progress_spinner.get_visible())
                        self.assertTrue(win.btn_ring.get_visible())
                        self.assertTrue(win.progress_bar.get_visible())
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.0, places=3)
                        self.assertFalse(win.progress_pct_label.get_visible())
                        self.assertFalse(win.progress_close_btn.get_visible())
                        # Interactive terminal prompt reveals and expands the log group on main.
                        win._handle_helper_msg({"type": "log", "text": "Continue? [Y/n] ", "newline": False})
                        self.assertTrue(win.log_group.get_visible())
                        self.assertTrue(win.main_log_slot.get_visible())
                        self.assertTrue(win.log_expander.get_expanded())
                        win._set_busy(True)
                        win._helper_started = False
                        self.assertFalse(win.log_group.get_visible())
                        self.assertFalse(win.main_log_slot.get_visible())
                        # Indeterminate stage keeps the ring spinning and preserves the button label until cancellable.
                        self.assertIsNone(win._ring_fraction)
                        self.assertFalse(hasattr(win, "btn_pct_label"))
                        self.assertEqual(win.btn_status_label.get_xalign(), 0.5)
                        self.assertEqual(win.btn_status_label.get_text(), win.primary_btn.get_label())

                        fake_stdin = mock.MagicMock()
                        fake_live = mock.MagicMock(stdin=fake_stdin, poll=lambda: None)
                        win.active_proc = fake_live
                        # Before the helper emits its first JSON message, cancel is ignored.
                        win._request_cancel()
                        self.assertFalse(win._cancel_requested)
                        fake_stdin.write.assert_not_called()

                        win._handle_helper_msg({"type": "phase", "stage": "update", "text": "Updating sources..."})
                        self.assertTrue(win._helper_started)
                        self.assertEqual(win.btn_status_label.get_text(), "Cancel")
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.0, places=3)
                        # At 0.0% the ring stays spinning instead of showing a blank track.
                        win._set_progress_state("running", "Preparing…", 0.0)
                        self.assertTrue(win._ring_spinning)
                        win._ring_phase = 0.72
                        win._parse_apt_status("dlstatus:alreadydownloaded:50.0:InRelease")
                        self.assertFalse(win._ring_spinning)
                        self.assertAlmostEqual(win._ring_arc_start, 0.72, places=3)
                        self.assertAlmostEqual(win._ring_shown, 0.26, places=3)
                        for _ in range(40):
                            win._advance_ring_step()
                        self.assertAlmostEqual(win._ring_arc_start, 0.0, places=3)
                        self.assertAlmostEqual(win._ring_shown, 0.125, places=3)
                        self.assertIn("Refreshing package sources", win.progress_label.get_text())
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.125, places=3)

                        # Short seam transition when spinning phase is below 0.5.
                        win._set_progress_state("running", "Preparing…", 0.0)
                        self.assertTrue(win._ring_spinning)
                        win._ring_phase = 0.12
                        win._set_progress_state("running", "Unpacking…", 0.5)
                        self.assertFalse(win._ring_spinning)
                        self.assertAlmostEqual(win._ring_arc_start, 0.12, places=3)
                        for _ in range(40):
                            win._advance_ring_step()
                        self.assertAlmostEqual(win._ring_arc_start, 0.0, places=3)
                        self.assertAlmostEqual(win._ring_shown, 0.5, places=3)
                        win._set_progress_state("running", "Refreshing package sources: InRelease", 0.125)

                        win._handle_helper_msg({"type": "phase", "stage": "install", "text": "Installing package..."})
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.25, places=3)
                        win._parse_apt_status("dlstatus:alreadydownloaded:100.0:libdemo.deb")
                        self.assertIn("Downloading dependencies", win.progress_label.get_text())
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.50, places=3)
                        win._parse_apt_status("pmstatus:nosize-app:76.0:Installed nosize-app")
                        self.assertEqual(win.progress_label.get_text(), "Installed nosize-app")
                        self.assertAlmostEqual(win.progress_bar.get_fraction(), 0.88, places=3)
                        self.assertAlmostEqual(win._ring_fraction or 0.0, 0.88, places=3)
                        self.assertEqual(win.btn_status_label.get_text(), "Cancel")
                        self.assertIn("88%", win.btn_progress_layer.get_tooltip_text() or "")
                        self.assertIn("Installed nosize-app", win.btn_progress_layer.get_tooltip_text() or "")

                        win.active_proc = None
                        win._helper_started = False
                        with (
                            mock.patch.object(win, "_refresh_default_handler_prompt"),
                            mock.patch.object(gui, "inspect_deb", return_value=installed_info),
                            mock.patch.object(gui, "simulate_apt", return_value=installed_info),
                            mock.patch.object(win, "_on_simulate_done", return_value=False),
                        ):
                            win._on_action_finished(0)
                            self.assertTrue(win._installed_in_session)
                            # Main page closes the ring to 100% (no "Completed" flash), then reveals Uninstall.
                            self.assertTrue(win.primary_btn.has_css_class("destructive-action"))
                            self.assertFalse(win.remove_btn.get_visible())
                            self.assertEqual(win.progress_mode, "finishing")
                            self.assertTrue(win.btn_progress_layer.get_visible())
                            self.assertNotIn(win.btn_status_label.get_text(), ("Completed", "Cancel"))
                            self.assertFalse(win.btn_progress_layer.has_css_class("btn-destructive"))
                            ctx = GLib.MainContext.default()
                            deadline = time.monotonic() + 2.0
                            while win.progress_mode == "finishing" and time.monotonic() < deadline:
                                ctx.iteration(True)
                            self.assertEqual(win.progress_mode, "hidden")
                            self.assertFalse(win.btn_progress_layer.get_visible())
                            self.assertFalse(win.progress_box.get_visible())
                            self.assertFalse(win.log_group.get_visible())
                            self.assertFalse(win.log_expander.get_expanded())

                        # Installed package (same): reinstall progress runs on the primary Reinstall pill,
                        # uninstall progress runs on the secondary Uninstall pill.
                        win._installed_in_session = False
                        win.deb_info = installed_info
                        win._render_info(installed_info)
                        self.assertTrue(win.remove_btn.get_visible())
                        self.assertTrue(win.remove_btn_overlay.get_visible())
                        win.last_action = "reinstall"
                        win._set_busy(True)
                        self.assertIs(win.btn_progress_layer.get_parent(), win.primary_btn_overlay)
                        self.assertFalse(win.btn_progress_layer.has_css_class("btn-destructive"))
                        self.assertTrue(win.primary_btn.has_css_class("btn-progressing"))
                        self.assertFalse(win.remove_btn.has_css_class("btn-progressing"))
                        win._set_busy(False)
                        win._finalize_completion_success()

                        win.last_action = "remove"
                        win._set_busy(True)
                        self.assertIs(win.btn_progress_layer.get_parent(), win.remove_btn_overlay)
                        self.assertTrue(win.btn_progress_layer.has_css_class("btn-destructive"))
                        self.assertTrue(win.remove_btn.has_css_class("btn-progressing"))
                        self.assertFalse(win.primary_btn.has_css_class("btn-progressing"))
                        win._set_busy(False)
                        win._finalize_completion_success()

                        # Right after installing in this session: single destructive Uninstall on primary_btn_overlay.
                        win._installed_in_session = True
                        win._render_info(installed_info)
                        self.assertEqual(win.primary_btn.get_label(), "Uninstall")
                        self.assertTrue(win.primary_btn.has_css_class("destructive-action"))
                        self.assertFalse(win.remove_btn.get_visible())
                        self.assertFalse(win.remove_btn_overlay.get_visible())
                        win.last_action = "remove"
                        win._set_busy(True)
                        self.assertIs(win.btn_progress_layer.get_parent(), win.primary_btn_overlay)
                        self.assertTrue(win.btn_progress_layer.has_css_class("btn-destructive"))
                        win._set_busy(False)
                        win._finalize_completion_success()
                        win._installed_in_session = False

                        # Upgrade package: upgrade runs on primary_btn_overlay, uninstall runs on remove_btn_overlay.
                        win.deb_info = upgrade_info
                        win._render_info(upgrade_info)
                        self.assertTrue(win.primary_btn.has_css_class("update-action"))
                        self.assertFalse(win.primary_btn.has_css_class("suggested-action"))
                        self.assertTrue(win.row_version.has_css_class("version-upgrade-row"))
                        win.last_action = "install"
                        win._set_busy(True)
                        self.assertIs(win.btn_progress_layer.get_parent(), win.primary_btn_overlay)
                        self.assertFalse(win.btn_progress_layer.has_css_class("btn-destructive"))
                        win._set_busy(False)
                        win._finalize_completion_success()

                        win.last_action = "remove"
                        win._set_busy(True)
                        self.assertIs(win.btn_progress_layer.get_parent(), win.remove_btn_overlay)
                        self.assertTrue(win.btn_progress_layer.has_css_class("btn-destructive"))
                        win._set_busy(False)
                        win._finalize_completion_success()

                        # Main page waits to show the ring overlay until polkit auth succeeds, then opens directly at 8% with Cancel.
                        win.deb_info = new_info
                        win._render_info(new_info)
                        win.last_action = "install"
                        win._awaiting_priv_auth = True
                        win._helper_started = False
                        win._helper_from_auth = False
                        win._set_busy(True)
                        win.active_proc = fake_live
                        self.assertTrue(win._is_waiting_for_auth())
                        self.assertFalse(win.btn_progress_layer.get_visible())
                        self.assertEqual(win._ring_timer_id, 0)
                        self.assertFalse(win.primary_btn.has_css_class("btn-progressing"))
                        win._handle_helper_msg({"type": "phase", "stage": "install", "text": "Installing…"})
                        self.assertTrue(win.btn_progress_layer.get_visible())
                        self.assertEqual(win.btn_status_label.get_text(), "Cancel")
                        self.assertFalse(win._ring_spinning)
                        self.assertAlmostEqual(win._ring_arc_start, 0.0, places=3)
                        self.assertAlmostEqual(win._ring_shown, 0.08, places=3)
                        win.active_proc = None
                        win._helper_started = False
                        win._helper_from_auth = False
                        win._set_busy(False)
                        win._finalize_completion_success()

                        win.deb_info = missing_size_info
                        win._render_info(missing_size_info)
                        self.assertFalse(win.remove_btn_overlay.get_visible())

                        # Destructive action keeps btn-destructive even if primary_btn has suggested-action.
                        win.last_action = "remove"
                        win.primary_btn.add_css_class("suggested-action")
                        win.primary_btn.remove_css_class("destructive-action")
                        win._set_busy(True)
                        self.assertTrue(win.btn_progress_layer.has_css_class("btn-destructive"))
                        with (
                            mock.patch.object(win, "_refresh_default_handler_prompt"),
                            mock.patch.object(gui, "inspect_deb", return_value=new_info),
                            mock.patch.object(gui, "simulate_apt", return_value=new_info),
                            mock.patch.object(win, "_on_simulate_done", return_value=False),
                        ):
                            win._on_action_finished(0)
                            self.assertFalse(win._installed_in_session)
                            self.assertEqual(win.progress_mode, "finishing")
                            self.assertTrue(win.btn_progress_layer.get_visible())
                            self.assertTrue(win.btn_progress_layer.has_css_class("btn-destructive"))
                            self.assertNotIn(win.btn_status_label.get_text(), ("Completed", "Cancel"))
                            max_seen_ring = win._ring_shown
                            ctx = GLib.MainContext.default()
                            deadline = time.monotonic() + 2.0
                            while win.progress_mode == "finishing" and time.monotonic() < deadline:
                                ctx.iteration(True)
                                if win.btn_progress_layer.get_visible():
                                    max_seen_ring = max(max_seen_ring, win._ring_shown)
                            self.assertAlmostEqual(max_seen_ring, 1.0, places=3)
                            self.assertEqual(win.progress_mode, "hidden")
                            self.assertFalse(win.btn_progress_layer.get_visible())
                        win._render_info(installed_info)
                        self.assertTrue(win.remove_btn.get_visible())
                        self.assertEqual(win.primary_btn.get_label(), "Reinstall")
                        self.assertEqual(win.remove_btn.get_label(), "Uninstall")

                        # Non-main pages (e.g. settings) keep the completion sweep to 100%.
                        win._switch_to_page("settings")
                        win.last_action = "setup-flatpak"
                        win._set_busy(True)
                        win._set_progress_state("running", "Installing…", 0.8)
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
                        self.assertEqual(win.progress_mode, "hidden")
                        self.assertFalse(win.progress_box.get_visible())
                        win._switch_to_page("main")

                        # Cancel while helper is active writes cancel once, shows Cancelling…, and refreshes state.
                        win.last_action = "install"
                        win._set_busy(True)
                        win.active_proc = fake_live
                        win._handle_helper_msg({"type": "phase", "stage": "install", "text": "Installing..."})
                        win._request_cancel()
                        win._request_cancel()
                        self.assertTrue(win._cancel_requested)
                        self.assertEqual(win.btn_status_label.get_text(), "Cancelling…")
                        self.assertEqual(fake_stdin.write.call_count, 1)
                        self.assertEqual(json.loads(fake_stdin.write.call_args.args[0]), {"type": "cancel"})
                        win.active_proc = None
                        win._helper_started = False
                        with (
                            mock.patch.object(gui, "inspect_deb", return_value=new_info) as insp_mock,
                            mock.patch.object(gui, "simulate_apt", return_value=new_info),
                            mock.patch.object(win, "_on_simulate_done", return_value=False),
                        ):
                            win._on_action_finished(130)
                        insp_mock.assert_called_once()
                        self.assertEqual(win.progress_mode, "hidden")
                        self.assertFalse(win._installed_in_session)
                        self.assertFalse(win.banner.get_revealed())
                        self.assertTrue(win.log_group.get_visible())
                        self.assertIn("Action cancelled", win.log_expander.get_subtitle() or "")

                        # Unprivileged subprocess cancel terminates proc cleanly.
                        fake_unpriv = mock.MagicMock(poll=lambda: None)
                        win._set_busy(True)
                        win._unpriv_proc = fake_unpriv
                        self.assertTrue(win._can_cancel_active_action())
                        win._request_cancel()
                        fake_unpriv.terminate.assert_called_once()
                        self.assertTrue(win._cancel_requested)
                        win._unpriv_proc = None
                        win._cancel_requested = False
                        win._set_busy(False)
                        win._finalize_completion_success()

                        # Ring timer stops on close, restarts cleanly on map and rebuild while running.
                        win._set_busy(True)
                        self.assertNotEqual(win._ring_timer_id, 0)
                        win._stop_ring_timer()
                        win._on_btn_ring_mapped(win.btn_ring)
                        self.assertNotEqual(win._ring_timer_id, 0)
                        old_ring_tid = win._ring_timer_id
                        win._set_busy(False)
                        win._rebuild_ui_preserving_state()
                        self.assertNotEqual(win._ring_timer_id, 0)
                        self.assertNotEqual(win._ring_timer_id, old_ring_tid)
                        with mock.patch.object(win, "_save_window_size"):
                            self.assertFalse(win._on_close_request(win))
                        self.assertEqual(win._ring_timer_id, 0)
                        win._on_btn_ring_mapped(win.btn_ring)
                        self.assertNotEqual(win._ring_timer_id, 0)
                        win._finalize_completion_success()
                        self.assertEqual(win._ring_timer_id, 0)

                        win._set_busy(True)
                        win._on_action_finished(100)
                        self.assertEqual(win.progress_mode, "error")
                        self.assertTrue(win.progress_box.has_css_class("status-error"))
                        self.assertFalse(win.progress_bar.get_visible())
                        self.assertTrue(win.progress_close_btn.get_visible())
                        self.assertTrue(win.log_group.get_visible())
                        self.assertTrue(win.log_expander.get_expanded())
                        self.assertIn("Failed", win.progress_label.get_text())
                        self.assertTrue(win.btn_progress_layer.get_visible())
                        self.assertTrue(win.btn_progress_layer.has_css_class("btn-error"))
                        self.assertEqual(win.btn_status_label.get_text(), "Failed")
                        self.assertIn("Failed (exit code: 100)", win.btn_progress_layer.get_tooltip_text() or "")
                        self.assertIn("Click to dismiss", win.btn_progress_layer.get_tooltip_text() or "")
                        self.assertIsNone(win._ring_fraction)
                        win._on_btn_progress_pressed(win.btn_progress_gesture)
                        self.assertEqual(win.progress_mode, "hidden")
                        self.assertFalse(win.progress_box.get_visible())
                        self.assertFalse(win.btn_progress_layer.get_visible())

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
                                while GLib.MainContext.default().pending():
                                    GLib.MainContext.default().iteration(False)
                                self.assertTrue(win._is_batch())
                                self.assertTrue(win.batch_group.get_visible())
                                self.assertEqual(win.primary_btn.get_label(), "安装 (2)")
                                win.language_dropdown.set_selected(gui.SUPPORTED_LANG_CODES.index("system"))
                                while GLib.MainContext.default().pending():
                                    GLib.MainContext.default().iteration(False)
                                gui.set_language("C")

                        # Installed Desktop Apps manager view, search, filtering, selection, and reparented exec slots
                        fake_apps = [
                            gui.InstalledDesktopApp(
                                package="local-demo",
                                app_name="Local Demo",
                                desktop_names=["Local Demo"],
                                icon_value="",
                                version="1.2.0",
                                arch="amd64",
                                summary="Local app",
                                installed_size_bytes=5 * 1024 * 1024,
                                installed_size="5.0 MB",
                                origin_kind="local",
                                origin_detail="",
                                is_manual=True,
                            ),
                            gui.InstalledDesktopApp(
                                package="code",
                                app_name="VS Code",
                                desktop_names=["VS Code"],
                                icon_value="vscode",
                                version="1.90.0",
                                arch="amd64",
                                summary="Editor",
                                installed_size_bytes=200 * 1024 * 1024,
                                installed_size="200.0 MB",
                                origin_kind="third_party",
                                origin_detail="packages.microsoft.com",
                                is_manual=True,
                            ),
                            gui.InstalledDesktopApp(
                                package="gnome-clocks",
                                app_name="Clocks",
                                desktop_names=["Clocks"],
                                icon_value="",
                                version="49.0",
                                arch="amd64",
                                summary="World clocks",
                                installed_size_bytes=2 * 1024 * 1024,
                                installed_size="2.0 MB",
                                origin_kind="system",
                                origin_detail="",
                                is_manual=False,
                            ),
                        ]
                        with mock.patch.object(win, "_reload_installed_apps"):
                            win._on_open_installed_clicked(None)
                        self.assertEqual(win.stack.get_visible_child_name(), "installed")
                        self.assertTrue(win.sidebar_rows["main"].get_visible())
                        self.assertIs(win.sidebar_list.get_selected_row(), win.sidebar_rows["installed"])
                        self.assertIs(win.progress_box.get_parent(), win.installed_progress_slot)
                        self.assertIs(win.log_group.get_parent(), win.installed_log_slot)
                        self.assertFalse(win.log_group.get_visible())

                        win._installed_load_seq += 1
                        win._on_installed_apps_loaded(win._installed_load_seq, fake_apps)
                        self.assertEqual(
                            win._get_installed_filter_labels(),
                            ("User Installed (2)", "System Apps (1)"),
                        )

                        def visible_installed_pkgs() -> list[str]:
                            return [
                                pkg
                                for pkg, row in win._installed_rows.items()
                                if row.get_child_visible()
                            ]

                        self.assertEqual(visible_installed_pkgs(), ["local-demo", "code"])
                        self.assertTrue((outer_cfg / "installed_apps.json").is_file())

                        # Instant cache restore + non-blocking background sync + no-op re-render skip
                        win.installed_loaded = False
                        win._installed_loaded_lang = ""
                        win.installed_apps = []
                        with mock.patch.object(gui.threading, "Thread", side_effect=lambda *a, **kw: mock.Mock()):
                            win._reload_installed_apps()
                        self.assertTrue(win.installed_loaded)
                        self.assertTrue(win.installed_loading)
                        self.assertEqual(win.installed_apps, fake_apps)
                        self.assertFalse(win.installed_loading_box.get_visible())
                        # Startup cache-hit scan stays silent until explicit sync indicator is requested
                        self.assertFalse(win.installed_sync_box.get_visible())
                        self.assertTrue(win.installed_list.get_visible())
                        self.assertEqual(visible_installed_pkgs(), ["local-demo", "code"])

                        first_row = win._installed_rows["local-demo"]
                        # No selection checkboxes on installed rows
                        self.assertFalse(hasattr(win, "installed_actions_revealer"))

                        # Explicit refresh reveals sync indicator without hiding the list
                        win._on_installed_refresh_clicked(None)
                        self.assertTrue(win.installed_sync_box.get_visible())

                        # Identical background scan finishes -> sync badge hides without rebuilding list rows
                        win._on_installed_apps_loaded(win._installed_load_seq, [gui.InstalledDesktopApp(**vars(a)) for a in fake_apps])
                        self.assertFalse(win.installed_loading)
                        self.assertFalse(win.installed_sync_box.get_visible())
                        self.assertIs(win._installed_rows["local-demo"], first_row)
                        self.assertTrue(win._focus_installed_search())
                        focus_w = win.get_focus()
                        self.assertIsNotNone(focus_w)
                        self.assertTrue(
                            focus_w is win.installed_search_entry or focus_w.is_ancestor(win.installed_search_entry)
                        )

                        # Changed background scan updates list and filter counts
                        updated_apps = [
                            fake_apps[0],
                            gui.InstalledDesktopApp(
                                package="code",
                                app_name="VS Code",
                                desktop_names=["VS Code"],
                                icon_value="vscode",
                                version="1.91.0",
                                arch="amd64",
                                summary="Editor",
                                installed_size_bytes=200 * 1024 * 1024,
                                installed_size="200.0 MB",
                                origin_kind="third_party",
                                origin_detail="packages.microsoft.com",
                                is_manual=True,
                            ),
                        ]
                        win._installed_load_seq += 1
                        win._on_installed_apps_loaded(win._installed_load_seq, updated_apps)
                        self.assertEqual(win._get_installed_filter_labels(), ("User Installed (2)", "System Apps (0)"))

                        win._installed_load_seq += 1
                        win._on_installed_apps_loaded(win._installed_load_seq, fake_apps)

                        def row_tags(pkg: str) -> list[str]:
                            row = win._installed_rows[pkg]
                            found: list[str] = []
                            stack = [row]
                            while stack:
                                cur = stack.pop()
                                if cur is None:
                                    continue
                                if isinstance(cur, Gtk.Label) and "status-tag" in cur.get_css_classes() and cur.get_visible():
                                    found.append(cur.get_text())
                                child = cur.get_first_child()
                                while child is not None:
                                    stack.append(child)
                                    child = child.get_next_sibling()
                            return found

                        # User Installed view defers hidden system rows until idle or switching to System Apps
                        self.assertEqual(list(win._installed_rows), ["local-demo", "code"])
                        self.assertEqual(len(win._deferred_installed_apps), 1)
                        self.assertEqual(row_tags("local-demo"), ["deb"])
                        self.assertEqual(row_tags("code"), ["deb"])
                        code_row = win._installed_rows["code"]
                        self.assertTrue(code_row.get_subtitle().endswith("3rd-Party"))
                        self.assertNotIn("packages.microsoft.com", code_row.get_subtitle())
                        self.assertIn("packages.microsoft.com", code_row.get_tooltip_text() or "")
                        self.assertFalse(hasattr(win, "installed_toggle_all_btn"))

                        win._set_installed_filter_mode("system")
                        self.assertEqual(win._deferred_installed_apps, [])
                        self.assertEqual(visible_installed_pkgs(), ["gnome-clocks"])
                        self.assertEqual(row_tags("gnome-clocks"), [])

                        win._set_installed_filter_mode("user")
                        win.installed_search_entry.set_text("code")
                        win._on_installed_search_changed(win.installed_search_entry)
                        self.assertEqual(visible_installed_pkgs(), ["code"])
                        win.installed_search_entry.set_text("")
                        win._on_installed_search_changed(win.installed_search_entry)

                        # Log group remains hidden until an operation begins
                        self.assertFalse(win.log_group.get_visible())
                        win._set_busy(True)
                        self.assertTrue(win.log_group.get_visible())
                        win._set_busy(False)
                        win.log_group.set_visible(False)

                        dlg_inst, purge_inst, impact_inst = win._build_remove_dialog_with_impact(
                            batch_items=[
                                gui.DebInfo(
                                    path="",
                                    package="local-demo",
                                    version="1.2.0",
                                    arch="amd64",
                                    maintainer="",
                                    homepage="",
                                    installed_size="5.0 MB",
                                    file_size="0 B",
                                    summary="Local Demo",
                                    description="",
                                    depends="",
                                    installed_version="1.2.0",
                                    installed_status="ii",
                                    relation="same",
                                )
                            ],
                            display_names=["Local Demo"],
                        )
                        self.assertIsNotNone(purge_inst)
                        self.assertIsNotNone(impact_inst)
                        self.assertEqual(dlg_inst.get_body(), "")
                        with (
                            mock.patch.object(
                                gui,
                                "discover_related_split_packages",
                                return_value=(["local-demo-core", "local-demo-data"], 50 * 1024 * 1024),
                            ),
                            mock.patch.object(gui, "simulate_apt_remove", return_value=(True, [], "")) as sim_mock,
                            mock.patch.object(
                                gui.threading,
                                "Thread",
                                side_effect=lambda target, daemon=True: mock.Mock(start=target),
                            ),
                        ):
                            win._present_remove_dialog_with_impact(
                                dlg_inst, ["local-demo"], impact_inst, companion_apps=[fake_apps[0]]
                            )
                            while GLib.MainContext.default().pending():
                                GLib.MainContext.default().iteration(False)

                            comp_ui = dlg_inst._apppilot_remove_state
                            comp_row = comp_ui["companion_row"]
                            comp_exp = comp_ui["companion_expander"]
                            self.assertTrue(comp_row.get_visible())
                            self.assertTrue(comp_row.get_active())
                            self.assertEqual(comp_row.get_title(), "Include related packages")
                            self.assertEqual(comp_row.get_subtitle(), "2 packages · ~50.0 MB")
                            self.assertEqual(comp_exp.get_label(), "View related packages (2)")
                            self.assertTrue(comp_exp.get_visible())
                            self.assertEqual(
                                win._pending_remove_pkgs,
                                ["local-demo", "local-demo-core", "local-demo-data"],
                            )
                            self.assertEqual(
                                sim_mock.call_args_list[-1].args[0],
                                ["local-demo", "local-demo-core", "local-demo-data"],
                            )

                            # Toggling companion switch off reverts to base package only and re-simulates
                            comp_row.set_active(False)
                            while GLib.MainContext.default().pending():
                                GLib.MainContext.default().iteration(False)
                            self.assertEqual(win._pending_remove_pkgs, ["local-demo"])
                            self.assertEqual(sim_mock.call_args_list[-1].args[0], ["local-demo"])

                            # Re-enable companions and confirm dispatch carries all 3 packages
                            comp_row.set_active(True)
                            while GLib.MainContext.default().pending():
                                GLib.MainContext.default().iteration(False)
                            dispatched_comp: list[tuple[str, object]] = []
                            with mock.patch.object(
                                win,
                                "_start_privileged_action",
                                side_effect=lambda a, t: dispatched_comp.append((a, t)),
                            ):
                                dlg_inst.emit("response", "confirm")
                            self.assertEqual(
                                dispatched_comp,
                                [("remove", ["local-demo", "local-demo-core", "local-demo-data"])],
                            )
                            dlg_inst.force_close()

                        _dlg_inst2, _p2, _i2 = win._build_remove_dialog_with_impact(
                            batch_items=[
                                gui.DebInfo(
                                    path="",
                                    package="local-demo",
                                    version="1.2.0",
                                    arch="amd64",
                                    maintainer="",
                                    homepage="",
                                    installed_size="5.0 MB",
                                    file_size="0 B",
                                    summary="Local Demo",
                                    description="",
                                    depends="",
                                    installed_version="1.2.0",
                                    installed_status="ii",
                                    relation="same",
                                )
                            ],
                            display_names=["Local Demo"],
                        )
                        dispatched_inst: list[tuple[str, object]] = []
                        with mock.patch.object(
                            win,
                            "_start_privileged_action",
                            side_effect=lambda a, t: dispatched_inst.append((a, t)),
                        ):
                            win._on_remove_confirmed("confirm", True)
                        self.assertEqual(dispatched_inst, [("purge", "local-demo")])

                        win._on_installed_back_clicked(None)
                        self.assertNotEqual(win.stack.get_visible_child_name(), "installed")
                        self.assertIs(win.progress_box.get_parent(), win.main_progress_slot)
                        self.assertIs(win.log_group.get_parent(), win.main_log_slot)

                        # Window size persistence (ignores maximized windows)
                        with (
                            mock.patch.object(win, "is_maximized", return_value=False),
                            mock.patch.object(win, "is_fullscreen", return_value=False),
                            mock.patch.object(win, "get_width", return_value=880),
                            mock.patch.object(win, "get_height", return_value=790),
                        ):
                            win._save_window_size()
                        self.assertEqual(gui.load_settings().get("window_width"), 880)
                        self.assertEqual(gui.load_settings().get("window_height"), 790)

                        with (
                            mock.patch.object(win, "is_maximized", return_value=True),
                            mock.patch.object(win, "get_width", return_value=1920),
                            mock.patch.object(win, "get_height", return_value=1080),
                        ):
                            win._save_window_size()
                        self.assertEqual(gui.load_settings().get("window_width"), 880)
                        self.assertEqual(gui.load_settings().get("window_height"), 790)

                about_dlg = win._build_about_dialog()
                self.assertEqual(about_dlg.get_application_name(), "AppPilot")
                self.assertEqual(about_dlg.get_version(), gui.APP_VERSION)
                self.assertEqual(about_dlg.get_license_type(), Gtk.License.CUSTOM)
                self.assertIn("MITNC-1.0", about_dlg.get_license())
            except BaseException as exc:  # pragma: no cover  # noqa: BLE001
                errors.append(exc)
            finally:
                app.quit()
            return False

        GLib.timeout_add(250, checks)
        try:
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(outer_cfg / "cache")}),
                mock.patch.object(gui, "_settings_path", return_value=outer_cfg / "settings.json"),
                mock.patch.object(gui, "_default_prompt_skip_path", return_value=outer_cfg / "skip-default-prompt"),
                mock.patch.object(gui, "_installed_apps_cache_path", return_value=outer_cfg / "installed_apps.json"),
                mock.patch.object(gui.upd, "is_update_timer_enabled", return_value=False),
                mock.patch.object(gui.upd, "set_update_timer_enabled", return_value=(True, "")) as timer_set_m,
                mock.patch.object(gui.upd, "discover_available_updates", return_value=([], {})),
            ):
                rc = app.run(["apppilot"])
                # Give startup timer worker thread a moment to run
                import time as _t
                for _ in range(20):
                    if timer_set_m.called:
                        break
                    _t.sleep(0.01)
                self.assertTrue(timer_set_m.called)
                self.assertTrue(timer_set_m.call_args.args[0])
        finally:
            gui.set_language()
            outer_cfg_tmp.cleanup()
        self.assertEqual(rc, 0)
        if errors:
            raise errors[0]


def build_test_appimage(
    tmpdir: str | Path,
    filename: str = "DemoApp-1.0.0-x86_64.AppImage",
    files: dict[str, bytes] | None = None,
    symlinks: dict[str, str] | None = None,
    include_fuse2: bool = True,
) -> Path:
    import struct

    root = Path(tmpdir) / f"sqfs_{filename}"
    root.mkdir(parents=True, exist_ok=True)
    for rel, data in (files or {}).items():
        dst = root / rel.lstrip("/")
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
    for rel, target in (symlinks or {}).items():
        dst = root / rel.lstrip("/")
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, dst)

    sqfs_path = Path(tmpdir) / f"{filename}.sqfs"
    subprocess.run(
        ["mksquashfs", str(root), str(sqfs_path), "-noappend", "-quiet"],
        check=True,
        capture_output=True,
    )
    # Build minimal valid ELF64 header (e_machine=62 amd64, AI\x02 magic at offset 8, elf_end=192)
    header = bytearray(192)
    header[0:4] = b"\x7fELF"
    header[4] = 2  # ELFCLASS64
    header[5] = 1  # ELFDATA2LSB
    header[6] = 1  # EV_CURRENT
    header[8:11] = b"AI\x02"
    struct.pack_into("<H", header, 16, 2)  # ET_EXEC
    struct.pack_into("<H", header, 18, 62)  # EM_X86_64
    struct.pack_into("<Q", header, 40, 128)  # e_shoff
    struct.pack_into("<H", header, 52, 64)  # e_ehsize
    struct.pack_into("<H", header, 58, 64)  # e_shentsize
    struct.pack_into("<H", header, 60, 1)  # e_shnum
    if include_fuse2:
        marker = b"libfuse.so.2\x00"
        header[64 : 64 + len(marker)] = marker
    else:
        marker = b"libfuse3.so.3\x00"
        header[64 : 64 + len(marker)] = marker

    out = Path(tmpdir) / filename
    out.write_bytes(bytes(header) + sqfs_path.read_bytes())
    return out


class TestAppImageAndFlatpak(unittest.TestCase):
    def test_appimage_inspect_install_upgrade_discover_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            apps_root = tmp / "Applications"
            desktop_dir = tmp / "applications"
            icons_dir = tmp / "icons" / "apppilot-appimage"

            desktop_bytes = (
                b"[Desktop Entry]\n"
                b"Type=Application\n"
                b"Name=Demo Portable\n"
                b"Comment=Portable test app\n"
                b"Exec=demo-app %U\n"
                b"Icon=demo-app\n"
                b"Categories=Utility;\n"
                b"X-AppImage-Version=1.0.0\n"
            )
            ai_v1 = build_test_appimage(
                tmp,
                filename="DemoApp-1.0.0-x86_64.AppImage",
                files={"demo-app.desktop": desktop_bytes, "demo-app.png": SAMPLE_PNG},
                symlinks={".DirIcon": "demo-app.png"},
                include_fuse2=True,
            )
            ai_v2 = build_test_appimage(
                tmp,
                filename="DemoApp-2.0.0-x86_64.AppImage",
                files={
                    "demo-app.desktop": desktop_bytes.replace(b"1.0.0", b"2.0.0"),
                    "demo-app.png": SAMPLE_PNG,
                },
                include_fuse2=False,
            )
            ai_nodesk = build_test_appimage(
                tmp,
                filename="NoDeskTool-0.5.0-x86_64.AppImage",
                files={"payload.bin": b"hello"},
                include_fuse2=False,
            )

            self.assertEqual(fmt.detect_target_kind(str(ai_v1)), "appimage")
            ai_type, off, arch, needs_f2 = fmt.find_appimage_squashfs_offset(str(ai_v1))
            self.assertEqual((ai_type, off, arch, needs_f2), (2, 192, "amd64", True))
            self.assertFalse(fmt.find_appimage_squashfs_offset(str(ai_v2))[3])

            with (
                mock.patch.object(fmt, "appimage_apps_dir", return_value=apps_root),
                mock.patch.object(fmt, "user_applications_dir", return_value=desktop_dir),
                mock.patch.object(fmt, "user_appimage_icons_dir", return_value=icons_dir),
            ):
                info = fmt.inspect_appimage(str(ai_v1), icon_cls=gui.ExtractedIcon)
                self.assertEqual(info.app_id, "demo-app")
                self.assertEqual(info.app_name, "Demo Portable")
                self.assertEqual(info.version, "1.0.0")
                self.assertTrue(info.has_embedded_desktop)
                self.assertIsNotNone(info.extracted_icon)
                self.assertEqual(info.relation, "new")

                res = fmt.install_appimage(info, extract_and_run=True, no_sandbox=True)
                # Copy mode preserves original file
                self.assertTrue(ai_v1.is_file())
                self.assertTrue(Path(res.dest_path).is_file())
                self.assertEqual(os.stat(res.dest_path).st_mode & 0o111, 0o111)
                self.assertTrue(Path(res.icon_path).is_file())
                dtxt = Path(res.desktop_path).read_text(encoding="utf-8")
                self.assertIn("APPIMAGE_EXTRACT_AND_RUN=1", dtxt)
                self.assertIn("--no-sandbox", dtxt)
                self.assertIn("X-AppPilot-Managed=appimage", dtxt)
                if gui.shutil.which("desktop-file-validate") if hasattr(gui, "shutil") else __import__("shutil").which("desktop-file-validate"):
                    chk = subprocess.run(["desktop-file-validate", res.desktop_path], capture_output=True, text=True, check=False)
                    self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)

                # Upgrade detection + cross-directory custom install_dir cleanup
                self.assertFalse(fmt.validate_appimage_install_dir("")[0])
                self.assertFalse(fmt.validate_appimage_install_dir("relative/path")[0])
                self.assertFalse(fmt.validate_appimage_install_dir(ai_v1)[0])
                with mock.patch.object(fmt.os, "access", return_value=False):
                    self.assertFalse(fmt.validate_appimage_install_dir(tmp / "custom_apps")[0])

                info_v2 = fmt.inspect_appimage(str(ai_v2), icon_cls=gui.ExtractedIcon)
                self.assertEqual(info_v2.relation, "upgrade")
                self.assertEqual(info_v2.installed_version, "1.0.0")
                custom_dir = tmp / "custom_apps"
                self.assertTrue(fmt.validate_appimage_install_dir(custom_dir)[0])
                res_v2 = fmt.install_appimage(
                    info_v2, extract_and_run=False, no_sandbox=False, install_dir=custom_dir
                )
                self.assertTrue(Path(res_v2.dest_path).is_file())
                self.assertEqual(Path(res_v2.dest_path).parent, custom_dir)
                self.assertTrue(ai_v2.is_file())
                self.assertFalse(Path(res.dest_path).exists())
                res = res_v2

                # Fallback desktop entry when AppImage lacks .desktop
                info_nd = fmt.inspect_appimage(str(ai_nodesk), icon_cls=gui.ExtractedIcon)
                self.assertFalse(info_nd.has_embedded_desktop)
                self.assertEqual(info_nd.app_name, "NoDeskTool")
                self.assertEqual(info_nd.version, "0.5.0")
                res_nd = fmt.install_appimage(info_nd, extract_and_run=False, no_sandbox=False)
                self.assertTrue(Path(res_nd.desktop_path).is_file())

                # Discover skips dangling entries
                (desktop_dir / "dangling.desktop").write_text(
                    "[Desktop Entry]\nType=Application\nName=Ghost\nExec=/nonexistent/Ghost.AppImage\n"
                    "X-AppPilot-Managed=appimage\nX-AppPilot-AppImage-Id=ghost\n"
                    "X-AppPilot-AppImage-Path=/nonexistent/Ghost.AppImage\n",
                    encoding="utf-8",
                )
                found = fmt.discover_installed_appimages()
                self.assertEqual(sorted(x["package"] for x in found), ["demo-app", "nodesktool"])

                # Uninstall removes binary, desktop, managed icon, but refuses outside icon path
                outside_icon = tmp / "keep-me.png"
                outside_icon.write_bytes(SAMPLE_PNG)
                ok, err = fmt.uninstall_appimage(res.dest_path, res.desktop_path, str(outside_icon))
                self.assertTrue(ok, err)
                self.assertFalse(Path(res.dest_path).exists())
                self.assertFalse(Path(res.desktop_path).exists())
                self.assertTrue(outside_icon.exists())
                ok2, err2 = fmt.uninstall_appimage("", "", res.icon_path)
                self.assertTrue(ok2, err2)
                self.assertFalse(Path(res.icon_path).exists())

    def test_flatpak_inspect_discover_and_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            ref = tmp / "demo.flatpakref"
            ref.write_text(
                "[Flatpak Ref]\n"
                "Name=org.example.Demo\n"
                "Title=Example Demo\n"
                "Branch=stable\n"
                "Comment=Sample Flatpak app\n"
                "Description=Detailed Flatpak description\n"
                "SuggestRemoteName=flathub\n"
                "RuntimeRepo=https://dl.flathub.org/repo/flathub.flatpakrepo\n",
                encoding="utf-8",
            )
            self.assertEqual(fmt.detect_target_kind(str(ref)), "flatpakref")
            with mock.patch.object(fmt, "is_flatpak_installed", return_value=False):
                fp = fmt.inspect_flatpak_file(str(ref))
                self.assertEqual(fp.app_id, "org.example.Demo")
                self.assertEqual(fp.app_name, "Example Demo")
                self.assertEqual(fp.branch, "stable")
                self.assertEqual(fp.remote_name, "flathub")
                self.assertFalse(fp.flatpak_available)
                self.assertEqual(fp.relation, "new")
                self.assertEqual(fmt.discover_installed_flatpaks(), [])

            bad_ref = tmp / "bad.flatpakref"
            bad_ref.write_text("[Wrong]\nName=invalid\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                fmt.inspect_flatpak_file(str(bad_ref))

            bundle = tmp / "my.bundle.flatpak"
            bundle.write_bytes(
                b"FLATPAK\x00\x00[Application]\nname=org.example.Bundle\nruntime=org.gnome.Platform/x86_64/47\n\x00"
            )
            with mock.patch.object(fmt, "is_flatpak_installed", return_value=False):
                bp = fmt.inspect_flatpak_file(str(bundle))
                self.assertEqual(bp.app_id, "org.example.Bundle")
                self.assertEqual(bp.arch, "x86_64")
                self.assertEqual(bp.file_kind, "flatpak")

            list_out = (
                "org.example.Demo\tExample Demo\t2.3.1\tx86_64\tstable\tflathub\tuser\t128.5 MB\tCool app\n"
            )
            short_out = "org.example.Demo\t2.3.1\tstable\tuser\n"

            def fake_fp_run(cmd, *args, **kwargs):
                if "--columns=application,version,branch,installation" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout=short_out, stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout=list_out, stderr="")

            with (
                mock.patch.object(fmt, "is_flatpak_installed", return_value=True),
                mock.patch.object(fmt.subprocess, "run", side_effect=fake_fp_run),
            ):
                fp_inst = fmt.inspect_flatpak_file(str(ref))
                self.assertEqual(fp_inst.installed_scope, "user")
                self.assertEqual(fp_inst.relation, "same")
                discovered = fmt.discover_installed_flatpaks()
                self.assertEqual(len(discovered), 1)
                self.assertEqual(discovered[0]["package"], "org.example.Demo")
                self.assertEqual(discovered[0]["install_scope"], "user")
                self.assertEqual(discovered[0]["installed_size_bytes"], 128500000)

            frac, txt = fmt.parse_flatpak_progress("\x1b[32mInstalling 4/6… ██████   75%  2.1 MB/s\x1b[0m")
            self.assertAlmostEqual(frac or 0.0, 0.75)
            self.assertIn("75%", txt)
            self.assertIn("2.1 MB/s", txt)
            self.assertNotIn("█", txt)
            self.assertNotIn("\x1b", txt)

    def test_root_helper_appimage_and_flatpak_actions(self) -> None:
        events: list[dict] = []
        cmds: list[tuple[list[str], bool]] = []

        def fake_run_cmd(cmd_args, env, use_status_fd=True):
            cmds.append((list(cmd_args), use_status_fd))
            return 0, ""

        def fake_run_pipe_cmd(cmd_args, env):
            cmds.append((list(cmd_args), False))
            return 0, ""

        with (
            mock.patch.object(helper, "emit", side_effect=events.append),
            mock.patch.object(helper, "run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(helper, "run_pipe_cmd", side_effect=fake_run_pipe_cmd),
            mock.patch.object(helper.shutil, "which", return_value="/usr/bin/flatpak"),
        ):
            with mock.patch.object(sys, "argv", ["apppilot-root-helper", "flatpak-remove", "bad id!"]):
                self.assertEqual(helper.main(), 2)
            cmds.clear()
            with mock.patch.object(sys, "argv", ["apppilot-root-helper", "flatpak-purge", "org.example.Demo"]):
                self.assertEqual(helper.main(), 0)
            self.assertEqual(
                cmds,
                [(["flatpak", "uninstall", "--system", "-y", "--delete-data", "org.example.Demo"], False)],
            )
            cmds.clear()
            with (
                mock.patch.object(
                    helper.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(["apt-cache"], 0, stdout="Package: libfuse2t64\n", stderr=""),
                ),
                mock.patch.object(sys, "argv", ["apppilot-root-helper", "install-fuse2", "-"]),
            ):
                self.assertEqual(helper.main(), 0)
            self.assertEqual(cmds, [(["apt-get", "install", "-y", "libfuse2t64"], True)])
            cmds.clear()
            with mock.patch.object(sys, "argv", ["apppilot-root-helper", "setup-flatpak", "-"]):
                self.assertEqual(helper.main(), 0)
            self.assertEqual(
                cmds,
                [
                    (["apt-get", "install", "-y", "flatpak"], True),
                    (
                        [
                            "flatpak",
                            "remote-add",
                            "--if-not-exists",
                            "--system",
                            "flathub",
                            helper.FLATHUB_REPO_URL,
                        ],
                        False,
                    ),
                ],
            )

    def test_snap_discover_and_root_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            desktop_dir = Path(tmp) / "desktop"
            snaps_dir = Path(tmp) / "snaps"
            desktop_dir.mkdir()
            snaps_dir.mkdir()

            (desktop_dir / "firefox_firefox.desktop").write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Firefox\n"
                "Name[zh_CN]=Firefox 浏览器\n"
                "Comment=Fast browser\n"
                "Icon=/snap/firefox/current/default256.png\n"
                "X-SnapInstanceName=firefox\n"
                "X-SnapAppName=firefox\n"
                "\n"
                "[Desktop Action new-profile]\n"
                "Name=Open Profile Manager\n"
                "Exec=/snap/bin/firefox --ProfileManager\n",
                encoding="utf-8",
            )
            (desktop_dir / "mission-center_mission-center.desktop").write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Mission Center\n"
                "Icon=/snap/mission-center/current/icon.svg\n"
                "X-SnapInstanceName=mission-center\n",
                encoding="utf-8",
            )
            (desktop_dir / "snap-store_snap-store.desktop").write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=App Center\n"
                "Icon=/snap/snap-store/current/app-center.png\n"
                "X-SnapInstanceName=snap-store\n",
                encoding="utf-8",
            )
            (desktop_dir / "snap-store_show-updates.desktop").write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=App Center Updates\n"
                "NoDisplay=true\n"
                "X-SnapInstanceName=snap-store\n",
                encoding="utf-8",
            )
            (desktop_dir / "orphan_orphan.desktop").write_text(
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Orphan\n"
                "X-SnapInstanceName=orphan\n",
                encoding="utf-8",
            )

            (snaps_dir / "firefox_9269.snap").write_bytes(b"x" * 3000)
            (snaps_dir / "mission-center_18.snap").write_bytes(b"x" * 2000)
            (snaps_dir / "snap-store_1522.snap").write_bytes(b"x" * 1000)

            # When snap is unavailable, return [] without spawning subprocess
            with (
                mock.patch.object(fmt, "is_snap_installed", return_value=False),
                mock.patch.object(fmt.subprocess, "run") as run_mock,
            ):
                self.assertEqual(
                    fmt.discover_installed_snaps(desktop_dir=desktop_dir, snaps_dir=snaps_dir),
                    [],
                )
                run_mock.assert_not_called()

            snap_list_out = (
                "名称             版本      修订版本  追踪             发布者        注记\n"
                "bare             1.0       5         latest/stable    canonical**   base\n"
                "firefox          161.0-1   9269      latest/stable    mozilla**     -\n"
                "mission-center   1.2.0     18        latest/stable    kicsyromy     -\n"
                "snap-store       0+git.1   1522      2/stable         canonical**   -\n"
            )
            with (
                mock.patch.object(fmt, "is_snap_installed", return_value=True),
                mock.patch.object(
                    fmt.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(["snap"], 0, stdout=snap_list_out, stderr=""),
                ),
            ):
                items = fmt.discover_installed_snaps(desktop_dir=desktop_dir, snaps_dir=snaps_dir)
                self.assertEqual([i["package"] for i in items], ["firefox", "mission-center", "snap-store"])
                by_pkg = {i["package"]: i for i in items}
                self.assertEqual(by_pkg["firefox"]["app_name"], "Firefox")
                self.assertEqual(by_pkg["firefox"]["origin_detail"], "mozilla")
                self.assertEqual(by_pkg["firefox"]["installed_size_bytes"], 3000)
                self.assertTrue(by_pkg["firefox"]["is_manual"])
                self.assertEqual(by_pkg["mission-center"]["origin_detail"], "kicsyromy")
                self.assertEqual(by_pkg["mission-center"]["installed_size_bytes"], 2000)
                self.assertTrue(by_pkg["mission-center"]["is_manual"])
                self.assertFalse(by_pkg["snap-store"]["is_manual"])
                self.assertEqual(by_pkg["snap-store"]["installed_size_bytes"], 1000)

                loc_items = fmt.discover_installed_snaps(
                    lang="zh_CN",
                    parse_desktop_fn=lambda txt: gui._parse_desktop_entry_localized(txt, lang="zh_CN"),
                    desktop_dir=desktop_dir,
                    snaps_dir=snaps_dir,
                )
                loc_by_pkg = {i["package"]: i for i in loc_items}
                self.assertEqual(loc_by_pkg["firefox"]["app_name"], "Firefox 浏览器")

        # Verify apppilot-root-helper snap-remove / snap-purge validation and dispatch
        events: list[dict] = []
        cmds: list[tuple[list[str], bool]] = []

        def fake_run_cmd(cmd_args, env, use_status_fd=True):
            cmds.append((list(cmd_args), use_status_fd))
            return 0, ""

        def fake_run_pipe_cmd(cmd_args, env):
            cmds.append((list(cmd_args), False))
            return 0, ""

        with (
            mock.patch.object(helper, "emit", side_effect=events.append),
            mock.patch.object(helper, "run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(helper, "run_pipe_cmd", side_effect=fake_run_pipe_cmd),
        ):
            with (
                mock.patch.object(helper.shutil, "which", return_value="/usr/bin/snap"),
                mock.patch.object(sys, "argv", ["apppilot-root-helper", "snap-remove", "Bad_Name!"]),
            ):
                self.assertEqual(helper.main(), 2)
            cmds.clear()
            with (
                mock.patch.object(helper.shutil, "which", return_value=None),
                mock.patch.object(sys, "argv", ["apppilot-root-helper", "snap-remove", "firefox"]),
            ):
                self.assertEqual(helper.main(), 1)
            cmds.clear()
            with (
                mock.patch.object(helper.shutil, "which", return_value="/usr/bin/snap"),
                mock.patch.object(sys, "argv", ["apppilot-root-helper", "snap-remove", "firefox"]),
            ):
                self.assertEqual(helper.main(), 0)
            self.assertEqual(cmds, [(["snap", "remove", "firefox"], False)])
            cmds.clear()
            with (
                mock.patch.object(helper.shutil, "which", return_value="/usr/bin/snap"),
                mock.patch.object(sys, "argv", ["apppilot-root-helper", "snap-purge", "firefox", "mission-center"]),
            ):
                self.assertEqual(helper.main(), 0)
            self.assertEqual(cmds, [(["snap", "remove", "--purge", "firefox", "mission-center"], False)])

    def test_appimage_data_dirs_and_safe_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir) / "home"
            cfg = home / ".config"
            data = home / ".local" / "share"
            cache = home / ".cache"
            apps_dir = home / "Applications"
            for d in (cfg / "giligili", data / "GiliGili", cache / "giligili", cfg / "other", cfg / "app", apps_dir):
                d.mkdir(parents=True)
            ai_bin = apps_dir / "giligili.AppImage"
            ai_bin.write_bytes(b"bin")
            portable = apps_dir / "giligili.AppImage.config"
            portable.mkdir()
            sym_target = home / "real_target"
            sym_target.mkdir()
            os.symlink(sym_target, cfg / "giligili-link")
            os.symlink(sym_target, data / "giligili")

            found = fmt.discover_appimage_data_dirs(
                "giligili",
                "GiliGili",
                str(ai_bin),
                home_dir=home,
                config_home=cfg,
                data_home=data,
                cache_home=cache,
            )
            self.assertEqual(
                found,
                [str(portable), str(cfg / "giligili"), str(data / "GiliGili"), str(cache / "giligili")],
            )

            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "XDG_CONFIG_HOME": str(cfg),
                        "XDG_DATA_HOME": str(data),
                        "XDG_CACHE_HOME": str(cache),
                    },
                ),
                mock.patch.object(fmt.Path, "home", return_value=home),
                mock.patch.object(fmt, "user_applications_dir", return_value=data / "applications"),
                mock.patch.object(fmt, "user_appimage_icons_dir", return_value=data / "icons" / "apppilot-appimage"),
                mock.patch.object(fmt, "appimage_apps_dir", return_value=apps_dir),
            ):
                ok, err = fmt.uninstall_appimage(
                    str(ai_bin),
                    "",
                    "",
                    data_dirs=[*found, str(home), str(cfg)],
                )
                self.assertTrue(ok, err)
            self.assertFalse(portable.exists())
            self.assertFalse((cfg / "giligili").exists())
            self.assertFalse((data / "GiliGili").exists())
            self.assertFalse((cache / "giligili").exists())
            self.assertTrue(home.is_dir())
            self.assertTrue(cfg.is_dir())
            self.assertTrue((cfg / "other").is_dir())
            self.assertTrue(sym_target.is_dir())

    def test_remove_preview_cache_and_fast_simulate(self) -> None:
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout="Remv pkg-a [1.0]\nRemv dep-x [2.0]\n", stderr="")

        with mock.patch.object(gui.subprocess, "run", side_effect=fake_run):
            ok, extra, err = gui.simulate_apt_remove(["pkg-a"])
        self.assertTrue(ok)
        self.assertEqual(extra, ["dep-x"])
        self.assertEqual(err, "")
        self.assertIn("Dir::State::Lists=/nonexistent", seen_cmds[0])

        cases = [
            ("0.12.3+~0+20250330+~0.30.0+~0.37.2+~0.3.5-6", "0.12.3"),
            ("8:7.1.2.18+dfsg1-1", "7.1.2.18"),
            ("6.4.13-5ubuntu0.1", "6.4.13"),
            ("10.7.0-1~resolute", "10.7.0"),
            ("1.151.0-1797318014", "1.151.0"),
            ("0.9.5+2026112607", "0.9.5"),
            ("0.228build1", "0.228"),
            ("2.6.0-rc", "2.6.0-rc"),
            ("1.5.34~rc2-1ubuntu0.1", "1.5.34~rc2"),
            ("0+git.bbc2ed78", "0+git.bbc2ed78"),
        ]
        for raw, expected in cases:
            self.assertEqual(gui._format_display_version(raw), expected, raw)

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = Path(tmpdir) / "remove_preview.json"
            app_v1 = gui.InstalledDesktopApp(
                package="pkg-a", app_name="Pkg A", desktop_names=["Pkg A"], icon_value="",
                version="1.0", arch="amd64", summary="", installed_size_bytes=1024,
                installed_size="1.0 KB", origin_kind="local", origin_detail="", is_manual=True,
            )
            app_v2 = gui.InstalledDesktopApp(**{**vars(app_v1), "version": "2.0"})
            with mock.patch.object(gui, "_remove_preview_cache_path", return_value=cache_file):
                self.assertIsNone(gui._get_cached_companions([app_v1]))
                gui._store_cached_companions([app_v1], ["pkg-a-data"], 4096)
                self.assertEqual(gui._get_cached_companions([app_v1]), (["pkg-a-data"], 4096))
                self.assertIsNone(gui._get_cached_companions([app_v2]))

                gui._store_cached_remove_impact(["pkg-a"], True, ["dep-x"], "", dpkg_sig="11:22")
                self.assertEqual(
                    gui._get_cached_remove_impact(["pkg-a"], dpkg_sig="11:22"),
                    (True, True, ["dep-x"], ""),
                )
                self.assertEqual(
                    gui._get_cached_remove_impact(["pkg-a"], dpkg_sig="33:44"),
                    (False, True, ["dep-x"], ""),
                )

    def test_build_appimage_script(self) -> None:
        import struct

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            out_dir = tmp / "out"
            for arch, e_machine, expected_deb_arch in (("x86_64", 62, "amd64"), ("aarch64", 183, "arm64")):
                stub = tmp / f"runtime-{arch}"
                header = bytearray(192)
                header[0:4] = b"\x7fELF"
                header[4] = 2  # ELFCLASS64
                header[5] = 1  # ELFDATA2LSB
                header[6] = 1  # EV_CURRENT
                header[8:11] = b"AI\x02"
                struct.pack_into("<H", header, 16, 2)
                struct.pack_into("<H", header, 18, e_machine)
                struct.pack_into("<Q", header, 40, 128)
                struct.pack_into("<H", header, 52, 64)
                struct.pack_into("<H", header, 58, 64)
                struct.pack_into("<H", header, 60, 1)
                marker = b"libfuse3.so.3\x00"
                header[64 : 64 + len(marker)] = marker
                stub.write_bytes(bytes(header))

                subprocess.run(
                    [
                        "bash",
                        str(REPO_ROOT / "scripts" / "build-appimage.sh"),
                        str(out_dir),
                        "--version",
                        "0.7.14",
                        "--arch",
                        arch,
                        "--runtime",
                        str(stub),
                    ],
                    check=True,
                    capture_output=True,
                )
                out_file = out_dir / f"AppPilot-0.7.14-{arch}.AppImage"
                self.assertTrue(out_file.is_file())
                self.assertTrue(os.access(out_file, os.X_OK))

                info = fmt.inspect_appimage(str(out_file))
                self.assertEqual(info.app_name, "AppPilot")
                self.assertEqual(info.version, "0.7.14")
                self.assertEqual(info.arch, expected_deb_arch)
                self.assertFalse(info.needs_fuse2)
                self.assertIsNotNone(info.extracted_icon)
                ext = info.extracted_icon["ext"] if isinstance(info.extracted_icon, dict) else info.extracted_icon.ext
                self.assertEqual(ext, ".svg")

            out_file = out_dir / "AppPilot-0.7.14-x86_64.AppImage"
            info = fmt.inspect_appimage(str(out_file))
            listing = subprocess.run(
                ["unsquashfs", "-q", "-o", str(info.squashfs_offset), "-l", str(out_file)],
                check=True,
                capture_output=True,
                text=True,
            ).stdout
            for expected in (
                "AppRun",
                "usr/bin/apppilot",
                "usr/libexec/apppilot/apppilot-root-helper",
                "usr/share/apppilot/apppilot_formats.py",
                "usr/share/locale/zh_CN/LC_MESSAGES/apppilot.mo",
            ):
                self.assertIn(expected, listing)

    @unittest.skipUnless(
        bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")),
        "GUI display not available in headless environment",
    )
    def test_gui_appimage_flatpak_and_mixed_installed_apps(self) -> None:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, GLib, Gtk  # ty: ignore[missing-module-member]

        tmp_obj = tempfile.TemporaryDirectory()
        tmp = Path(tmp_obj.name)
        ai_file = build_test_appimage(
            tmp,
            filename="GuiDemo-1.0.0-x86_64.AppImage",
            files={
                "gui-demo.desktop": (
                    b"[Desktop Entry]\nType=Application\nName=Gui Demo\n"
                    b"Exec=gui-demo\nIcon=gui-demo\nX-AppImage-Version=1.0.0\n"
                ),
                "gui-demo.png": SAMPLE_PNG,
            },
            include_fuse2=True,
        )
        fp_ref = tmp / "org.example.Gui.flatpakref"
        fp_ref.write_text(
            "[Flatpak Ref]\nName=org.example.Gui\nTitle=Gui Flatpak\nBranch=stable\nSuggestRemoteName=flathub\n",
            encoding="utf-8",
        )

        app = Adw.Application(application_id="dev.apppilot.FormatsTest")
        errors: list[BaseException] = []

        def on_activate(_app: Adw.Application) -> None:
            try:
                gui.set_language("en")
                win = gui.DebInstallerWindow(app)

                # 1. Load AppImage needing libfuse2 on a host lacking libfuse2
                with (
                    mock.patch.object(fmt, "check_fuse2_available", return_value=False),
                    mock.patch.object(fmt, "user_applications_dir", return_value=tmp / "apps"),
                ):
                    win.load_targets([str(ai_file)])
                self.assertIsNotNone(win.appimage_info)
                self.assertTrue(win.appimage_opts_group.get_visible())
                self.assertFalse(win.dep_group.get_visible())
                self.assertTrue(win.appimage_fuse_switch.get_active())
                self.assertEqual(win.banner_action_kind, "install-fuse2")
                win.appimage_nosandbox_switch.set_active(True)
                custom_dir = tmp / "custom_install_dir"
                custom_dir.mkdir(exist_ok=True)
                self.assertFalse(win.appimage_dest_reset_btn.get_visible())
                self.assertTrue(win._set_appimage_install_dir(custom_dir))
                self.assertEqual(
                    win.appimage_dest_row.get_subtitle(),
                    str(custom_dir / "gui-demo.AppImage"),
                )
                self.assertTrue(win.appimage_dest_reset_btn.get_visible())
                self.assertEqual(gui.load_settings().get("appimage_install_dir"), str(custom_dir))
                win._rebuild_ui_preserving_state()
                self.assertIsNotNone(win.appimage_info)
                self.assertTrue(win.appimage_nosandbox_switch.get_active())
                self.assertEqual(
                    win.appimage_dest_row.get_subtitle(),
                    str(custom_dir / "gui-demo.AppImage"),
                )
                self.assertTrue(win.appimage_dest_reset_btn.get_visible())
                win._on_appimage_dest_reset_clicked(None)
                self.assertFalse(win.appimage_dest_reset_btn.get_visible())
                self.assertNotIn("appimage_install_dir", gui.load_settings())
                self.assertEqual(
                    win.appimage_dest_row.get_subtitle(),
                    str(fmt.appimage_apps_dir() / "gui-demo.AppImage"),
                )

                # 2. Load Flatpak ref with flatpak missing
                with mock.patch.object(fmt, "is_flatpak_installed", return_value=False):
                    win.load_targets([str(fp_ref)])
                self.assertIsNotNone(win.flatpak_info)
                self.assertFalse(win.appimage_opts_group.get_visible())
                self.assertFalse(win.dep_group.get_visible())
                self.assertEqual(win.banner_action_kind, "setup-flatpak")
                self.assertEqual(win.primary_btn.get_label(), "Install Flatpak Runtime & Flathub")
                win._rebuild_ui_preserving_state()
                self.assertIsNotNone(win.flatpak_info)

                # 3. Mixed Installed Desktop Apps (deb + AppImage + Flatpak + Snap + system deb + system Snap)
                user_snap = gui.InstalledDesktopApp(
                    package="mission-center",
                    app_name="Mission Center",
                    desktop_names=["Mission Center"],
                    icon_value="",
                    version="1.2.0",
                    arch="",
                    summary="System monitor",
                    installed_size_bytes=3072,
                    installed_size="3.0 KB",
                    origin_kind="snap",
                    origin_detail="kicsyromy",
                    is_manual=True,
                    pkg_kind="snap",
                    install_scope="system",
                )
                sys_snap = gui.InstalledDesktopApp(
                    package="snap-store",
                    app_name="App Center",
                    desktop_names=["App Center"],
                    icon_value="",
                    version="0+git.1",
                    arch="",
                    summary="Snap store app",
                    installed_size_bytes=1024,
                    installed_size="1.0 KB",
                    origin_kind="snap",
                    origin_detail="canonical",
                    is_manual=False,
                    pkg_kind="snap",
                    install_scope="system",
                )
                mixed = [
                    gui.InstalledDesktopApp(
                        package="local-demo",
                        app_name="Local Demo",
                        desktop_names=["Local Demo"],
                        icon_value="",
                        version="1.0",
                        arch="amd64",
                        summary="Local deb",
                        installed_size_bytes=1024,
                        installed_size="1.0 KB",
                        origin_kind="local",
                        origin_detail="",
                        is_manual=True,
                    ),
                    gui.InstalledDesktopApp(
                        package="gui-demo",
                        app_name="Gui Demo",
                        desktop_names=["Gui Demo"],
                        icon_value="",
                        version="1.0.0",
                        arch="",
                        summary="Portable",
                        installed_size_bytes=2048,
                        installed_size="2.0 KB",
                        origin_kind="appimage",
                        origin_detail=str(tmp),
                        is_manual=True,
                        pkg_kind="appimage",
                        install_scope="user",
                        appimage_path=str(ai_file),
                        desktop_path=str(tmp / "gui-demo.desktop"),
                    ),
                    gui.InstalledDesktopApp(
                        package="org.example.Gui",
                        app_name="Gui Flatpak",
                        desktop_names=["Gui Flatpak"],
                        icon_value="",
                        version="1.2",
                        arch="x86_64",
                        summary="Sandboxed",
                        installed_size_bytes=4096,
                        installed_size="4.0 KB",
                        origin_kind="flatpak",
                        origin_detail="flathub",
                        is_manual=True,
                        pkg_kind="flatpak",
                        install_scope="user",
                    ),
                    gui.InstalledDesktopApp(
                        package="gnome-clocks",
                        app_name="Clocks",
                        desktop_names=["Clocks"],
                        icon_value="",
                        version="49.0",
                        arch="amd64",
                        summary="Clock",
                        installed_size_bytes=512,
                        installed_size="512 B",
                        origin_kind="system",
                        origin_detail="ubuntu",
                        is_manual=False,
                    ),
                    gui.InstalledDesktopApp(
                        package="celluloid",
                        app_name="Celluloid",
                        desktop_names=["Celluloid"],
                        icon_value="",
                        version="0.27",
                        arch="amd64",
                        summary="Media player",
                        installed_size_bytes=2048,
                        installed_size="2.0 KB",
                        origin_kind="system",
                        origin_detail="ubuntu",
                        is_manual=True,
                    ),
                    user_snap,
                    sys_snap,
                ]
                win._apply_installed_apps(mixed, lang_key=gui._installed_cache_lang_key("en"))
                self.assertEqual(win._get_installed_filter_labels(), ("User Installed (5)", "System Apps (2)"))

                def visible_uids() -> list[str]:
                    out: list[str] = []
                    row = win.installed_list.get_first_child()
                    while row is not None:
                        app = getattr(row, "_apppilot_app", None)
                        if app is not None and row.get_child_visible():
                            out.append(gui._app_uid(app))
                        row = row.get_next_sibling()
                    return out

                self.assertEqual(
                    visible_uids(),
                    [
                        "local-demo",
                        "celluloid",
                        "appimage:gui-demo",
                        "flatpak:user:org.example.Gui",
                        "snap:mission-center",
                    ],
                )
                def tags_for(uid: str) -> list[str]:
                    row = win._installed_rows[uid]
                    found: list[str] = []
                    stack = [row]
                    while stack:
                        cur = stack.pop()
                        if cur is None:
                            continue
                        if isinstance(cur, Gtk.Label) and "status-tag" in cur.get_css_classes() and cur.get_visible():
                            found.append(cur.get_text())
                        child = cur.get_first_child()
                        while child is not None:
                            stack.append(child)
                            child = child.get_next_sibling()
                    return found

                # User Installed badges use a single dimension (package format)
                self.assertEqual(tags_for("local-demo"), ["deb"])
                self.assertEqual(tags_for("celluloid"), ["deb"])
                self.assertEqual(tags_for("appimage:gui-demo"), ["AppImage"])
                self.assertEqual(tags_for("flatpak:user:org.example.Gui"), ["Flatpak"])
                self.assertEqual(tags_for("snap:mission-center"), ["Snap"])
                self.assertEqual(
                    win._installed_rows["local-demo"].get_subtitle(),
                    "1.0 KB  ·  1.0  ·  Local",
                )
                expected_sys_src = gui._host_distro_name() or "Official Repo"
                self.assertEqual(
                    win._installed_rows["celluloid"].get_subtitle(),
                    f"2.0 KB  ·  0.27  ·  {expected_sys_src}",
                )
                sys_app = win._installed_rows["celluloid"]._apppilot_app  # type: ignore[attr-defined]
                with mock.patch.object(gui, "_host_distro_name", return_value="Ubuntu"):
                    self.assertEqual(win._installed_app_source_label(sys_app), "Ubuntu")
                with mock.patch.object(gui, "_host_distro_name", return_value=""):
                    self.assertEqual(win._installed_app_source_label(sys_app), "Official Repo")
                with (
                    mock.patch.object(gui, "_HOST_DISTRO_NAME_CACHE", None),
                    mock.patch.object(
                        gui.Path,
                        "read_text",
                        return_value='NAME="Debian GNU/Linux"\nID=debian\n',
                    ),
                ):
                    self.assertEqual(gui._host_distro_name(), "Debian")
                self.assertEqual(
                    win._installed_rows["appimage:gui-demo"].get_subtitle(),
                    "2.0 KB  ·  1.0.0  ·  Local",
                )
                self.assertEqual(
                    win._installed_rows["flatpak:user:org.example.Gui"].get_subtitle(),
                    "4.0 KB  ·  1.2  ·  flathub",
                )
                snap_row = win._installed_rows["snap:mission-center"]
                self.assertEqual(snap_row.get_subtitle(), "3.0 KB  ·  1.2.0  ·  Snap Store")
                self.assertIn("kicsyromy", snap_row.get_tooltip_text() or "")
                win._set_installed_filter_mode("system")
                self.assertEqual(
                    win._installed_rows["gnome-clocks"].get_subtitle(),
                    "512 B  ·  49.0",
                )
                self.assertEqual(tags_for("snap:snap-store"), [])
                win._set_installed_filter_mode("user")
                # Size column stays aligned via shared SizeGroup; source sits in suffixes before badge
                def meta_col_widths(uid: str) -> list[int]:
                    hdr = win._installed_rows[uid].get_child()
                    assert hdr is not None
                    tbox = hdr.get_first_child().get_next_sibling()
                    assert tbox is not None
                    meta = tbox.get_last_child()
                    assert meta is not None
                    widths: list[int] = []
                    col = meta.get_first_child()
                    while col is not None:
                        widths.append(col.measure(Gtk.Orientation.HORIZONTAL, -1).natural)
                        col = col.get_next_sibling()
                    return widths

                w_local = meta_col_widths("local-demo")
                w_cell = meta_col_widths("celluloid")
                w_snap = meta_col_widths("snap:mission-center")
                self.assertEqual(len(w_local), 2)
                self.assertEqual(w_local[0], w_cell[0])
                self.assertEqual(w_local[0], w_snap[0])
                snap_hdr = win._installed_rows["snap:mission-center"].get_child()
                assert snap_hdr is not None
                snap_suf = snap_hdr.get_last_child()
                assert snap_suf is not None
                self.assertEqual(snap_suf.get_first_child().get_text(), "Snap Store")
                self.assertEqual(
                    [gui._app_uid(a) for a in sorted(mixed, key=gui._installed_app_sort_key)],
                    [
                        "local-demo",
                        "celluloid",
                        "appimage:gui-demo",
                        "flatpak:user:org.example.Gui",
                        "snap:mission-center",
                        "gnome-clocks",
                        "snap:snap-store",
                    ],
                )
                win.installed_search_entry.set_text("appimage")
                win._on_installed_search_changed(win.installed_search_entry)
                self.assertEqual(visible_uids(), ["appimage:gui-demo"])
                win.installed_search_entry.set_text("flatpak")
                win._on_installed_search_changed(win.installed_search_entry)
                self.assertEqual(visible_uids(), ["flatpak:user:org.example.Gui"])
                win.installed_search_entry.set_text("snap")
                win._on_installed_search_changed(win.installed_search_entry)
                self.assertEqual(visible_uids(), ["snap:mission-center"])
                win.installed_search_entry.set_text("")
                win._on_installed_search_changed(win.installed_search_entry)

                # Verify custom sort selector switches order live and persists to settings
                win.installed_sort_action.change_state(GLib.Variant.new_string("name"))
                self.assertEqual(
                    visible_uids(),
                    [
                        "celluloid",
                        "appimage:gui-demo",
                        "flatpak:user:org.example.Gui",
                        "local-demo",
                        "snap:mission-center",
                    ],
                )
                self.assertEqual(gui.load_settings().get("installed_sort_mode"), "name")
                self.assertIn("By Name (A–Z)", win.installed_sort_btn.get_tooltip_text() or "")
                self.assertIsInstance(win.installed_sort_btn.get_child(), Gtk.DrawingArea)

                win.installed_sort_action.change_state(GLib.Variant.new_string("size"))
                self.assertEqual(
                    visible_uids(),
                    [
                        "flatpak:user:org.example.Gui",
                        "snap:mission-center",
                        "celluloid",
                        "appimage:gui-demo",
                        "local-demo",
                    ],
                )
                self.assertEqual(gui.load_settings().get("installed_sort_mode"), "size")
                self.assertIn("By Size (Largest First)", win.installed_sort_btn.get_tooltip_text() or "")

                win.installed_sort_action.change_state(GLib.Variant.new_string("type"))
                self.assertEqual(
                    visible_uids(),
                    [
                        "local-demo",
                        "celluloid",
                        "appimage:gui-demo",
                        "flatpak:user:org.example.Gui",
                        "snap:mission-center",
                    ],
                )
                self.assertEqual(gui.load_settings().get("installed_sort_mode"), "type")

                # Verify mixed uninstall queue ordering
                sys_fp = gui.InstalledDesktopApp(**{**vars(mixed[2]), "install_scope": "system"})
                with mock.patch.object(win, "_dispatch_next_queued_action"):
                    win._start_mixed_uninstall([mixed[0], mixed[1], mixed[2], sys_fp, user_snap], purge=True)
                self.assertEqual(
                    [act for act, _payload in win._action_queue],
                    ["appimage-remove", "flatpak-user-purge", "flatpak-purge", "snap-purge", "purge"],
                )
                win._action_queue.clear()

                # Verify single Snap uninstall dialog dispatches snap-remove / snap-purge
                def find_switch_row(widget: Gtk.Widget) -> Adw.SwitchRow | None:
                    stack = [widget]
                    while stack:
                        cur = stack.pop()
                        if cur is None:
                            continue
                        if isinstance(cur, Adw.SwitchRow):
                            return cur
                        child = cur.get_first_child()
                        while child is not None:
                            stack.append(child)
                            child = child.get_next_sibling()
                    return None

                captured_snap_dialogs: list[Adw.AlertDialog] = []
                with mock.patch.object(
                    Adw.AlertDialog,
                    "present",
                    lambda dlg, _parent=None: captured_snap_dialogs.append(dlg),
                ):
                    win._open_installed_remove_dialog([user_snap])
                self.assertEqual(len(captured_snap_dialogs), 1)
                snap_dlg = captured_snap_dialogs[0]
                snap_purge_switch = find_switch_row(snap_dlg.get_extra_child())
                self.assertIsNotNone(snap_purge_switch)
                assert snap_purge_switch is not None
                dispatched_snap: list[tuple[str, object]] = []
                with mock.patch.object(
                    win,
                    "_start_privileged_action",
                    side_effect=lambda a, t: dispatched_snap.append((a, t)),
                ):
                    snap_dlg.emit("response", "confirm")
                    snap_purge_switch.set_active(True)
                    snap_dlg.emit("response", "confirm")
                self.assertEqual(
                    dispatched_snap,
                    [("snap-remove", ["mission-center"]), ("snap-purge", ["mission-center"])],
                )

                # Verify AppImage dialog without data dirs uses "Uninstall" and has no switch
                ai_app = mixed[1]
                captured_ai_dialogs: list[Adw.AlertDialog] = []
                with (
                    mock.patch.object(fmt, "discover_appimage_data_dirs", return_value=[]),
                    mock.patch.object(
                        Adw.AlertDialog,
                        "present",
                        lambda dlg, _parent=None: captured_ai_dialogs.append(dlg),
                    ),
                ):
                    win._open_installed_remove_dialog([ai_app])
                ai_dlg_clean = captured_ai_dialogs[-1]
                self.assertIsNone(ai_dlg_clean.get_extra_child())
                self.assertEqual(ai_dlg_clean.get_response_label("confirm"), "Uninstall")

                # Verify AppImage dialog WITH detected data dirs offers opt-in purge & passes data_dirs
                fake_data_dir = str(tmp / "giligili-cfg")
                with (
                    mock.patch.object(fmt, "discover_appimage_data_dirs", return_value=[fake_data_dir]),
                    mock.patch.object(
                        Adw.AlertDialog,
                        "present",
                        lambda dlg, _parent=None: captured_ai_dialogs.append(dlg),
                    ),
                ):
                    win._open_installed_remove_dialog([ai_app])
                ai_dlg_data = captured_ai_dialogs[-1]
                ai_switch = find_switch_row(ai_dlg_data.get_extra_child())
                self.assertIsNotNone(ai_switch)
                assert ai_switch is not None
                # No static "Safe to remove" ActionRow (only SwitchRow is inside extra_child)
                found_action_rows = []
                w_stack = [ai_dlg_data.get_extra_child()]
                while w_stack:
                    cur = w_stack.pop()
                    if cur is None:
                        continue
                    if type(cur) is Adw.ActionRow:
                        found_action_rows.append(cur)
                    ch = cur.get_first_child()
                    while ch is not None:
                        w_stack.append(ch)
                        ch = ch.get_next_sibling()
                self.assertEqual(found_action_rows, [])
                self.assertFalse(ai_switch.get_active())
                self.assertEqual(ai_dlg_data.get_response_label("confirm"), "Uninstall")
                ai_switch.set_active(True)
                self.assertEqual(ai_dlg_data.get_response_label("confirm"), "Uninstall")
                with mock.patch.object(win, "_dispatch_next_queued_action"):
                    ai_dlg_data.emit("response", "confirm")
                self.assertEqual(win._action_queue[0][0], "appimage-remove")
                self.assertEqual(win._action_queue[0][1][0][3], [fake_data_dir])
                win._action_queue.clear()

                # Verify two-tier .deb remove preview cache (companions by pkg=ver, impact by dpkg_sig)
                deb_cached_app = mixed[0]
                cache_file = tmp / "remove_preview.json"
                with (
                    mock.patch.object(gui, "_remove_preview_cache_path", return_value=cache_file),
                    mock.patch.object(gui, "_dpkg_status_fingerprint", return_value="100:500"),
                    mock.patch.object(gui, "discover_related_split_packages", return_value=([], 0)) as comp_m,
                    mock.patch.object(gui, "simulate_apt_remove", return_value=(True, [], "")) as sim_m,
                    mock.patch.object(
                        gui.threading,
                        "Thread",
                        side_effect=lambda target, daemon=True: mock.Mock(start=target),
                    ),
                ):
                    dlg_c1, _pc1, imp_c1 = win._build_remove_dialog_with_impact(
                        batch_items=[
                            gui.DebInfo(
                                path="", package="local-demo", version="1.0", arch="amd64",
                                maintainer="", homepage="", installed_size="1.0 KB", file_size="0 B",
                                summary="Local Demo", description="", depends="",
                                installed_version="1.0", installed_status="ii", relation="same",
                            )
                        ],
                        display_names=["Local Demo"],
                    )
                    win._present_remove_dialog_with_impact(dlg_c1, ["local-demo"], imp_c1, companion_apps=[deb_cached_app])
                    while GLib.MainContext.default().pending():
                        GLib.MainContext.default().iteration(False)
                    self.assertEqual(comp_m.call_count, 1)
                    self.assertEqual(sim_m.call_count, 1)
                    dlg_c1.force_close()

                    # Exact dpkg_sig hit -> 0 companion scans, 0 simulations
                    comp_m.reset_mock()
                    sim_m.reset_mock()
                    dlg_c2, _pc2, imp_c2 = win._build_remove_dialog_with_impact(
                        batch_items=[
                            gui.DebInfo(
                                path="", package="local-demo", version="1.0", arch="amd64",
                                maintainer="", homepage="", installed_size="1.0 KB", file_size="0 B",
                                summary="Local Demo", description="", depends="",
                                installed_version="1.0", installed_status="ii", relation="same",
                            )
                        ],
                        display_names=["Local Demo"],
                    )
                    win._present_remove_dialog_with_impact(dlg_c2, ["local-demo"], imp_c2, companion_apps=[deb_cached_app])
                    self.assertEqual(comp_m.call_count, 0)
                    self.assertEqual(sim_m.call_count, 0)
                    self.assertFalse(imp_c2.get_visible())
                    dlg_c2.force_close()

                # Stale dpkg_sig with same app version -> 0 companion scans, 1 fast simulation
                with (
                    mock.patch.object(gui, "_remove_preview_cache_path", return_value=cache_file),
                    mock.patch.object(gui, "_dpkg_status_fingerprint", return_value="200:600"),
                    mock.patch.object(gui, "discover_related_split_packages", return_value=([], 0)) as comp_m,
                    mock.patch.object(gui, "simulate_apt_remove", return_value=(True, ["dep-b"], "")) as sim_m,
                    mock.patch.object(
                        gui.threading,
                        "Thread",
                        side_effect=lambda target, daemon=True: mock.Mock(start=target),
                    ),
                ):
                    dlg_c3, _pc3, imp_c3 = win._build_remove_dialog_with_impact(
                        batch_items=[
                            gui.DebInfo(
                                path="", package="local-demo", version="1.0", arch="amd64",
                                maintainer="", homepage="", installed_size="1.0 KB", file_size="0 B",
                                summary="Local Demo", description="", depends="",
                                installed_version="1.0", installed_status="ii", relation="same",
                            )
                        ],
                        display_names=["Local Demo"],
                    )
                    win._present_remove_dialog_with_impact(dlg_c3, ["local-demo"], imp_c3, companion_apps=[deb_cached_app])
                    while GLib.MainContext.default().pending():
                        GLib.MainContext.default().iteration(False)
                    self.assertEqual(comp_m.call_count, 0)
                    self.assertEqual(sim_m.call_count, 1)
                    self.assertTrue(imp_c3.get_visible())
                    self.assertIn("dep-b", imp_c3.get_subtitle())
                    dlg_c3.force_close()

                # Deferred fast-click while precheck is in flight: safe proceeds, risk re-prompts
                queued_workers: list = []
                confirmed_calls: list[tuple[str, bool, list[str]]] = []
                reopened_titles: list[str] = []
                with (
                    mock.patch.object(gui, "_remove_preview_cache_path", return_value=tmp / "defer_cache.json"),
                    mock.patch.object(gui, "_dpkg_status_fingerprint", return_value="999:999"),
                    mock.patch.object(gui, "discover_related_split_packages", return_value=([], 0)),
                    mock.patch.object(gui, "simulate_apt_remove", return_value=(True, [], "")),
                    mock.patch.object(
                        gui.threading,
                        "Thread",
                        side_effect=lambda target, daemon=True: mock.Mock(start=lambda: queued_workers.append(target)),
                    ),
                    mock.patch.object(
                        win,
                        "_on_remove_confirmed",
                        side_effect=lambda r, p, pkgs: confirmed_calls.append((r, p, list(pkgs))),
                    ),
                ):
                    dlg_d1, _pd1, imp_d1 = win._build_remove_dialog_with_impact(
                        batch_items=[
                            gui.DebInfo(
                                path="", package="local-demo", version="1.0", arch="amd64",
                                maintainer="", homepage="", installed_size="1.0 KB", file_size="0 B",
                                summary="Local Demo", description="", depends="",
                                installed_version="1.0", installed_status="ii", relation="same",
                            )
                        ],
                        display_names=["Local Demo"],
                    )
                    self.assertFalse(imp_d1.get_visible())
                    win._present_remove_dialog_with_impact(dlg_d1, ["local-demo"], imp_d1, companion_apps=[deb_cached_app])
                    self.assertTrue(dlg_d1.get_response_enabled("confirm"))
                    self.assertFalse(imp_d1.get_visible())
                    dlg_d1.emit("response", "confirm")
                    self.assertEqual(confirmed_calls, [])
                    queued_workers.pop(0)()
                    while GLib.MainContext.default().pending():
                        GLib.MainContext.default().iteration(False)
                    self.assertEqual(confirmed_calls, [("confirm", False, ["local-demo"])])

                with (
                    mock.patch.object(gui, "_remove_preview_cache_path", return_value=tmp / "defer_risk_cache.json"),
                    mock.patch.object(gui, "_dpkg_status_fingerprint", return_value="999:1000"),
                    mock.patch.object(gui, "discover_related_split_packages", return_value=([], 0)),
                    mock.patch.object(gui, "simulate_apt_remove", return_value=(True, ["dep-risk"], "")),
                    mock.patch.object(
                        gui.threading,
                        "Thread",
                        side_effect=lambda target, daemon=True: mock.Mock(start=lambda: queued_workers.append(target)),
                    ),
                    mock.patch.object(
                        win,
                        "_on_remove_confirmed",
                        side_effect=lambda r, p, pkgs: confirmed_calls.append((r, p, list(pkgs))),
                    ),
                ):
                    dlg_d2, _pd2, imp_d2 = win._build_remove_dialog_with_impact(
                        batch_items=[
                            gui.DebInfo(
                                path="", package="local-demo", version="1.0", arch="amd64",
                                maintainer="", homepage="", installed_size="1.0 KB", file_size="0 B",
                                summary="Local Demo", description="", depends="",
                                installed_version="1.0", installed_status="ii", relation="same",
                            )
                        ],
                        display_names=["Local Demo"],
                    )
                    confirmed_calls.clear()
                    orig_present = win._present_remove_dialog_with_impact
                    def spy_present(d, p, imp, companion_apps=None):
                        reopened_titles.append(imp.get_subtitle() if imp is not None else "")
                        d.force_close()
                    win._present_remove_dialog_with_impact(dlg_d2, ["local-demo"], imp_d2, companion_apps=[deb_cached_app])
                    dlg_d2.emit("response", "confirm")
                    with mock.patch.object(win, "_present_remove_dialog_with_impact", side_effect=spy_present):
                        queued_workers.pop(0)()
                        while GLib.MainContext.default().pending():
                            GLib.MainContext.default().iteration(False)
                    self.assertEqual(confirmed_calls, [])
                    self.assertEqual(len(reopened_titles), 1)
                    del orig_present

                # Verify sidebar layout: top search + package, bottom installed + updates + settings
                self.assertIs(win.sidebar_rows["search"].get_next_sibling(), win.sidebar_rows["main"])
                self.assertIs(win.sidebar_rows["installed"].get_next_sibling(), win.sidebar_rows["updates"])
                self.assertIs(win.sidebar_rows["updates"].get_next_sibling(), win.sidebar_rows["settings"])

                # Activating settings row switches to standalone settings page and routes shared exec slots
                win._on_sidebar_row_activated(win.sidebar_list, win.sidebar_rows["settings"])
                self.assertEqual(win.stack.get_visible_child_name(), "settings")
                self.assertIs(win.sidebar_list.get_selected_row(), win.sidebar_rows["settings"])
                self.assertIs(win.progress_box.get_parent(), win.settings_progress_slot)
                self.assertIs(win.log_group.get_parent(), win.settings_log_slot)

                # Completing an operation on settings hides the redundant completion banner and log drawer
                win._set_busy(True)
                win._append_log("flathub done", True)
                win._set_busy(False)
                win._finalize_completion_success()
                self.assertEqual(win.progress_mode, "hidden")
                self.assertFalse(win.progress_box.get_visible())
                self.assertFalse(win.log_group.get_visible())

                # Update notification switch stays sensitive and coalesces rapid toggles
                notify_calls: list[bool] = []
                with mock.patch.object(win, "_start_update_notify_timer", side_effect=lambda d: notify_calls.append(d)):
                    win.update_notify_enabled = True
                    win._update_notify_guard = True
                    win.update_notify_switch.set_active(True)
                    win._update_notify_guard = False
                    win.update_notify_switch.set_active(False)
                    self.assertTrue(win.update_notify_switch.get_sensitive())
                    win.update_notify_switch.set_active(True)
                    win.update_notify_switch.set_active(False)
                    self.assertEqual(notify_calls, [False])
                    win._on_update_notify_timer_done(False, True, "")
                    self.assertFalse(win._update_notify_busy)
                    self.assertFalse(win.update_notify_enabled)
                    win.update_notify_switch.set_active(True)
                    win.update_notify_switch.set_active(False)
                    win.update_notify_switch.set_active(True)
                    self.assertEqual(notify_calls, [False, True])
                    win._on_update_notify_timer_done(True, True, "")
                    self.assertFalse(win._update_notify_busy)
                    self.assertTrue(win.update_notify_enabled)

                # Verify Flathub switch dispatch (enable/disable never uninstalls Flatpak runtime)
                priv_calls: list[tuple[str, list[str]]] = []
                user_calls: list[tuple[str, list[str]]] = []

                def _pump_flathub(expected_total: int) -> None:
                    deadline = time.monotonic() + 3.0
                    ctx = GLib.MainContext.default()
                    while len(priv_calls) + len(user_calls) < expected_total and time.monotonic() < deadline:
                        while ctx.pending():
                            ctx.iteration(False)
                        time.sleep(0.005)

                with (
                    mock.patch.object(win, "_start_privileged_action", side_effect=lambda a, t: priv_calls.append((a, list(t)))),
                    mock.patch.object(win, "_run_user_flatpak_remote_cmd", side_effect=lambda a, c, _p: user_calls.append((a, list(c)))),
                ):
                    with mock.patch.object(fmt, "is_flatpak_installed", return_value=False):
                        win._flathub_guard = True
                        win.flathub_switch.set_active(False)
                        win._flathub_guard = False
                        win.flathub_switch.set_active(True)
                        _pump_flathub(1)
                    self.assertIsNone(win._progress_dialog)
                    self.assertEqual(
                        win._pending_progress_dialog_title,
                        gui._("Installing {name}…").format(name="Flatpak"),
                    )
                    self.assertFalse(win._flathub_inline_busy)
                    win._finalize_completion_success()
                    self.assertIsNone(win._progress_dialog)
                    self.assertEqual(win._pending_progress_dialog_title, "")

                    with (
                        mock.patch.object(fmt, "is_flatpak_installed", return_value=True),
                        mock.patch.object(fmt, "has_flathub_remote", side_effect=lambda scope, include_disabled=False: scope == "system" and include_disabled),
                    ):
                        win._flathub_guard = True
                        win.flathub_switch.set_active(False)
                        win._flathub_guard = False
                        win.flathub_switch.set_active(True)
                        _pump_flathub(2)
                    self.assertIsNone(win._progress_dialog)
                    self.assertTrue(win._flathub_inline_busy)
                    self.assertTrue(win.flathub_spinner.get_visible())
                    win._set_busy(True)
                    self.assertFalse(win.progress_box.get_visible())
                    self.assertFalse(win.log_group.get_visible())
                    win.last_action = "flatpak-enable-flathub"
                    win._on_action_finished(0)
                    self.assertFalse(win._flathub_inline_busy)
                    self.assertFalse(win.flathub_spinner.get_visible())
                    self.assertFalse(win.progress_box.get_visible())
                    self.assertFalse(win.log_group.get_visible())

                    win._set_flathub_inline_busy(True)
                    win._set_busy(True)
                    win._append_log("enable failed", True)
                    win.last_action = "flatpak-enable-flathub"
                    win._on_action_finished(1)
                    self.assertFalse(win._flathub_inline_busy)
                    self.assertFalse(win.flathub_spinner.get_visible())
                    self.assertTrue(win.progress_box.get_visible())
                    self.assertTrue(win.log_group.get_visible())
                    win._finalize_completion_success()

                    with (
                        mock.patch.object(fmt, "is_flatpak_installed", return_value=True),
                        mock.patch.object(fmt, "has_flathub_remote", side_effect=lambda scope, include_disabled=False: scope == "user" and include_disabled),
                    ):
                        win._flathub_guard = True
                        win.flathub_switch.set_active(False)
                        win._flathub_guard = False
                        win.flathub_switch.set_active(True)
                        _pump_flathub(3)
                    with (
                        mock.patch.object(fmt, "is_flatpak_installed", return_value=True),
                        mock.patch.object(fmt, "has_flathub_remote", side_effect=lambda scope, include_disabled=False: scope == "system"),
                    ):
                        win._flathub_guard = True
                        win.flathub_switch.set_active(True)
                        win._flathub_guard = False
                        win.flathub_switch.set_active(False)
                        _pump_flathub(4)
                    with (
                        mock.patch.object(fmt, "is_flatpak_installed", return_value=True),
                        mock.patch.object(fmt, "has_flathub_remote", side_effect=lambda scope, include_disabled=False: scope == "user"),
                    ):
                        win._flathub_guard = True
                        win.flathub_switch.set_active(True)
                        win._flathub_guard = False
                        win.flathub_switch.set_active(False)
                        _pump_flathub(5)
                    win._finalize_completion_success()

                self.assertEqual(
                    priv_calls,
                    [
                        ("setup-flatpak", ["flatpak"]),
                        ("flatpak-enable-flathub", ["flathub"]),
                        ("flatpak-disable-flathub", ["flathub"]),
                    ],
                )
                self.assertEqual(
                    user_calls,
                    [
                        ("flatpak-enable-flathub", ["flatpak", "remote-modify", "--user", "--enable", "flathub"]),
                        ("flatpak-disable-flathub", ["flatpak", "remote-modify", "--user", "--disable", "flathub"]),
                    ],
                )

                # Verify success hides both progress card and log across page switches; errors stay scoped to owner page
                all_p_slots = (
                    win.main_progress_slot,
                    win.installed_progress_slot,
                    win.updates_progress_slot,
                    win.search_progress_slot,
                    win.settings_progress_slot,
                )
                all_l_slots = (
                    win.main_log_slot,
                    win.installed_log_slot,
                    win.updates_log_slot,
                    win.search_log_slot,
                    win.settings_log_slot,
                )
                win._switch_to_page("main")
                win._set_busy(True)
                win._append_log("done", True)
                win._set_busy(False)
                win._finalize_completion_success()
                self.assertFalse(win.progress_box.get_visible())
                self.assertFalse(win.btn_progress_layer.get_visible())
                self.assertFalse(win.log_group.get_visible())
                for slot in (*all_p_slots, *all_l_slots):
                    self.assertFalse(slot.get_visible())

                win._on_open_installed_clicked(None)
                win._on_installed_back_clicked(None)
                self.assertFalse(win.progress_box.get_visible())
                self.assertFalse(win.log_group.get_visible())
                for slot in (*all_p_slots, *all_l_slots):
                    self.assertFalse(slot.get_visible())

                win._set_busy(True)
                win._append_log("err", True)
                win._on_action_finished(100)
                self.assertFalse(win.progress_box.get_visible())
                self.assertTrue(win.btn_progress_layer.get_visible())
                self.assertTrue(win.log_group.get_visible())
                self.assertFalse(win.main_progress_slot.get_visible())
                self.assertTrue(win.main_log_slot.get_visible())
                for slot in (win.installed_progress_slot, win.updates_progress_slot, win.search_progress_slot, win.settings_progress_slot):
                    self.assertFalse(slot.get_visible())

                win._on_open_installed_clicked(None)
                self.assertFalse(win.progress_box.get_visible())
                self.assertFalse(win.log_group.get_visible())
                self.assertFalse(win.btn_progress_layer.get_visible())
                for slot in (*all_p_slots, *all_l_slots):
                    self.assertFalse(slot.get_visible())

                win._on_installed_back_clicked(None)
                self.assertFalse(win.progress_box.get_visible())
                self.assertTrue(win.btn_progress_layer.get_visible())
                self.assertTrue(win.log_group.get_visible())
                self.assertFalse(win.main_progress_slot.get_visible())
                self.assertTrue(win.main_log_slot.get_visible())
                win._finalize_completion_success()
                self.assertFalse(win.btn_progress_layer.get_visible())
                for slot in (*all_p_slots, *all_l_slots):
                    self.assertFalse(slot.get_visible())

                # Long-list progress slots stay pinned outside ScrolledWindow, and indeterminate progress pulses
                for slot in (win.installed_progress_slot, win.updates_progress_slot, win.search_progress_slot):
                    parent = slot.get_parent()
                    while parent is not None:
                        self.assertNotIsInstance(parent, Gtk.ScrolledWindow)
                        parent = parent.get_parent()
                win._set_progress_state("running", "Working…", None)
                self.assertNotEqual(win._pulse_timer_id, 0)
                win._set_progress_state("running", "Working…", 0.5)
                self.assertEqual(win._pulse_timer_id, 0)
                win._set_progress_state("running", "Working…", None)
                self.assertNotEqual(win._pulse_timer_id, 0)
                win._set_progress_state("hidden")
                self.assertEqual(win._pulse_timer_id, 0)

                # Uninstall from Installed page uses a modal progress dialog, falling back to page card/log on error
                win._switch_to_page("installed")
                # Deferred modal progress stays hidden during polkit auth and appears immediately once the helper starts.
                win._open_progress_dialog("Uninstalling Demo…", defer=True)
                self.assertIsNone(win._progress_dialog)
                self.assertEqual(win._pending_progress_dialog_title, "Uninstalling Demo…")
                win.last_action = "remove"
                win._awaiting_priv_auth = True
                win._helper_started = False
                win._helper_from_auth = False
                win._set_busy(True, wait_message="Waiting for administrator authorization…")
                self.assertTrue(win._is_waiting_for_auth())
                self.assertFalse(win.progress_box.get_visible())
                self.assertFalse(win.log_group.get_visible())
                # Cancelling polkit auth clears pending modal title without ever showing the progress dialog.
                win._on_action_finished(126)
                self.assertIsNone(win._progress_dialog)
                self.assertEqual(win._pending_progress_dialog_title, "")

                win._open_progress_dialog("Uninstalling Demo…", defer=True)
                self.assertIsNone(win._progress_dialog)
                win.last_action = "remove"
                win._awaiting_priv_auth = True
                win._helper_started = False
                win._helper_from_auth = False
                win._set_busy(True, wait_message="Waiting for administrator authorization…")
                # The instant the helper emits its first message, the modal appears straight in active 8% orange bar mode.
                win._handle_helper_msg({"type": "phase", "stage": "remove", "text": "Removing demo…"})
                self.assertIsNotNone(win._progress_dialog)
                self.assertEqual(win._pending_progress_dialog_title, "")
                self.assertFalse(win._is_waiting_for_auth())
                self.assertTrue(win._helper_from_auth)
                assert win._progress_dialog_bar is not None
                self.assertFalse(win._progress_dialog_bar.has_css_class("auth-waiting"))
                self.assertEqual(win._pulse_timer_id, 0)
                self.assertAlmostEqual(win._progress_dialog_bar.get_fraction(), 0.08, places=3)
                self.assertEqual(win._progress_dialog_bar.get_tooltip_text(), "Removing demo…")
                assert win._progress_dialog_status is not None
                assert win._progress_dialog_pct_label is not None
                self.assertEqual(win._progress_dialog_status.get_text(), "Removing demo…")
                self.assertTrue(win._progress_dialog_status.get_visible())
                self.assertFalse(win._progress_dialog_pct_label.get_visible())
                self.assertFalse(win.progress_box.get_visible())
                self.assertFalse(win.log_group.get_visible())
                # Real progress below 8% stays anchored at 8% visually (no backward jump) while tooltip/pct stay honest.
                win._set_progress_state("running", "Removing…", 0.04)
                self.assertAlmostEqual(win._progress_dialog_bar.get_fraction(), 0.08, places=3)
                self.assertEqual(win._progress_dialog_bar.get_tooltip_text(), "4% · Removing…")
                self.assertEqual(win._progress_dialog_pct_label.get_text(), "4%")
                self.assertTrue(win._progress_dialog_pct_label.get_visible())
                win._set_progress_state("running", "Removing…", 0.4)
                self.assertFalse(win.progress_box.get_visible())
                self.assertFalse(hasattr(win, "_progress_dialog_spinner"))
                self.assertAlmostEqual(win._progress_dialog_bar.get_fraction(), 0.4, places=3)
                self.assertEqual(win._progress_dialog_bar.get_tooltip_text(), "40% · Removing…")
                self.assertEqual(win._progress_dialog_status.get_text(), "Removing…")
                self.assertEqual(win._progress_dialog_pct_label.get_text(), "40%")
                win._finalize_completion_success()

                # Snap actions (no percentage output) switch from gray pulsing to orange pulsing (not stuck at 8%),
                # and transition cleanly to a real bar when a helper progress event arrives.
                win._open_progress_dialog("Uninstalling Demo Snap…")
                win.last_action = "snap-remove"
                win._awaiting_priv_auth = True
                win._helper_started = False
                win._helper_from_auth = False
                win._set_busy(True, wait_message="Waiting for administrator authorization…")
                assert win._progress_dialog_bar is not None
                assert win._progress_dialog_status is not None
                assert win._progress_dialog_pct_label is not None
                self.assertTrue(win._progress_dialog_bar.has_css_class("auth-waiting"))
                self.assertEqual(win._progress_dialog_status.get_text(), "Waiting for administrator authorization…")
                win._handle_helper_msg({"type": "phase", "stage": "remove", "text": "Removing snap…"})
                self.assertFalse(win._progress_dialog_bar.has_css_class("auth-waiting"))
                self.assertNotEqual(win._pulse_timer_id, 0)
                win._handle_helper_msg({"type": "progress", "text": "Downloading vlc… (5.0 MB / 10.0 MB)", "fraction": 0.5})
                self.assertEqual(win._pulse_timer_id, 0)
                self.assertAlmostEqual(win._progress_dialog_bar.get_fraction(), 0.5, places=3)
                self.assertEqual(win._progress_dialog_status.get_text(), "Downloading vlc… (5.0 MB / 10.0 MB)")
                self.assertEqual(win._progress_dialog_pct_label.get_text(), "50%")
                win._finalize_completion_success()
                self.assertIsNone(win._progress_dialog)
                self.assertFalse(win.progress_box.get_visible())
                self.assertFalse(win.log_group.get_visible())

                # Snap stdout percentage fallback updates the progress dialog when installing/updating.
                win._open_progress_dialog("Installing vlc…")
                win.last_action = "snap-install"
                win._set_busy(True, wait_message="Waiting for administrator authorization…")
                win._handle_helper_msg({"type": "log", "text": "Download snap vlc 42%", "newline": True})
                assert win._progress_dialog_pct_label is not None
                assert win._progress_dialog_status is not None
                self.assertEqual(win._progress_dialog_pct_label.get_text(), "42%")
                self.assertEqual(win._progress_dialog_status.get_text(), "Download snap vlc 42%")
                win._finalize_completion_success()

                win._open_progress_dialog("Uninstalling Demo…")
                win._set_busy(True, wait_message="Removing…")
                win._on_action_finished(1)
                self.assertIsNone(win._progress_dialog)
                self.assertTrue(win.progress_box.get_visible())
                self.assertTrue(win.log_group.get_visible())
                self.assertTrue(win.log_expander.get_expanded())

                # Launching directly with a package path enters sidebar-free compact installer mode
                self.assertEqual(gui.INSTALLER_WINDOW_MAX_HEIGHT, 620)
                gui.save_settings({"window_width": 1080, "window_height": 700})
                with mock.patch.object(gui.DebInstallerWindow, "load_targets"):
                    win_inst = gui.DebInstallerWindow(app, initial_paths=[str(ai_file)])
                self.assertTrue(win_inst._standalone_installer)
                self.assertEqual(
                    win_inst.get_default_size(),
                    (gui.INSTALLER_WINDOW_WIDTH, -1),
                )
                main_view = win_inst.stack.get_child_by_name("main")
                self.assertTrue(main_view.get_propagate_natural_height())
                self.assertEqual(main_view.get_max_content_height(), gui.INSTALLER_WINDOW_MAX_HEIGHT)
                self.assertFalse(win_inst.split_view.get_show_sidebar())
                self.assertFalse(win_inst.sidebar_toggle_btn.get_visible())
                self.assertEqual(win_inst._startup_updates_timer_id, 0)
                self.assertFalse(win_inst._startup_updates_scheduled)
                with (
                    mock.patch.object(win_inst, "get_width", return_value=gui.INSTALLER_WINDOW_WIDTH),
                    mock.patch.object(win_inst, "get_height", return_value=gui.INSTALLER_WINDOW_MAX_HEIGHT),
                ):
                    win_inst._save_window_size()
                self.assertEqual(gui.load_settings().get("window_width"), 1080)
                self.assertEqual(gui.load_settings().get("window_height"), 700)
                win_inst._set_standalone_installer(False)
                self.assertFalse(win_inst._standalone_installer)
                self.assertTrue(win_inst.split_view.get_show_sidebar())
                self.assertEqual(win_inst.get_default_size(), (1080, 700))
                win_inst.close()
            except BaseException as exc:  # pragma: no cover  # noqa: BLE001
                errors.append(exc)
            finally:
                app.quit()

        app.connect("activate", on_activate)
        try:
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp / "cache")}),
                mock.patch.object(gui, "_settings_path", return_value=tmp / "settings.json"),
                mock.patch.object(gui, "_default_prompt_skip_path", return_value=tmp / "skip"),
                mock.patch.object(gui, "_installed_apps_cache_path", return_value=tmp / "cache.json"),
            ):
                rc = app.run(["apppilot"])
        finally:
            gui.set_language()
            tmp_obj.cleanup()
        self.assertEqual(rc, 0)
        if errors:
            raise errors[0]


class TestSoftwareUpdater(unittest.TestCase):
    def test_parsers_and_sorting(self) -> None:
        import apppilot_updates as upd

        apt_out = (
            "Listing...\n"
            "curl/resolute-updates,resolute-security 8.18.0-1ubuntu2.10 amd64 [upgradable from: 8.18.0-1ubuntu2.9]\n"
            "libssl3t64/resolute-updates 3.0.13-0ubuntu3.4 i386 [upgradable from: 3.0.13-0ubuntu3.3]\n"
            "hello/resolute-updates 2.10-5 all [upgradable from: 2.10-4]\n"
        )
        apt_items = upd.parse_apt_upgradable(apt_out, native_arch="amd64")
        self.assertEqual(len(apt_items), 3)
        self.assertEqual(apt_items[0].package, "curl")
        self.assertTrue(apt_items[0].is_security)
        self.assertEqual(apt_items[0].current_version, "8.18.0-1ubuntu2.9")
        self.assertEqual(apt_items[0].new_version, "8.18.0-1ubuntu2.10")
        self.assertEqual(apt_items[1].package, "libssl3t64:i386")
        self.assertFalse(apt_items[1].is_security)
        self.assertEqual(apt_items[2].package, "hello")

        fp_inst = upd.parse_flatpak_installed_versions("org.mozilla.firefox\tstable\t134.0\n")
        fp_items = upd.parse_flatpak_updates(
            "org.mozilla.firefox\tFirefox\t135.0\tstable\tflathub\n"
            "org.gnome.Platform\tGNOME Platform\t\t47\tflathub\n",
            "user",
            fp_inst,
        )
        self.assertEqual(len(fp_items), 2)
        self.assertEqual(fp_items[0].current_version, "134.0")
        self.assertEqual(fp_items[0].new_version, "135.0")
        self.assertEqual(fp_items[0].install_scope, "user")
        self.assertTrue(fp_items[0].is_app)
        self.assertEqual(fp_items[1].new_version, "47")
        self.assertFalse(fp_items[1].is_app)
        self.assertFalse(upd.is_runtime_or_system_update(fp_items[0]))
        self.assertTrue(upd.is_runtime_or_system_update(fp_items[1]))
        self.assertTrue(upd.is_runtime_or_system_update(apt_items[0]))

        snap_inst = upd.parse_snap_installed_versions(
            "Name    Version   Rev  Tracking\n"
            "firefox 161.0-1   9300 latest/stable\n"
        )
        snap_items = upd.parse_snap_updates(
            "Name            Version    Rev   Size   Publisher     Notes\n"
            "firefox         162.0.1-1  9372  301MB  mozilla**     -\n"
            "core24          20261201   2400  70MB   canonical**   base\n"
            "mesa-2404       25.2.9     1900  210MB  canonical**   -\n"
            "gnome-46-2404   0+git.1    199   450MB  canonical**   -\n"
            "snapd           2.79       28400 50MB   canonical**   snapd\n",
            snap_inst,
        )
        self.assertEqual(len(snap_items), 5)
        self.assertTrue(snap_items[0].is_app)
        self.assertTrue(all(not it.is_app for it in snap_items[1:]))
        self.assertFalse(upd.is_runtime_or_system_update(snap_items[0]))
        self.assertTrue(all(upd.is_runtime_or_system_update(it) for it in snap_items[1:]))
        self.assertEqual(snap_items[0].current_version, "161.0-1")
        self.assertEqual(snap_items[0].new_version, "162.0.1-1")
        self.assertEqual(snap_items[0].size_text, "301MB")
        self.assertEqual(snap_items[0].origin, "mozilla**")
        self.assertEqual(upd.parse_snap_updates("All snaps up to date.\n"), [])

        frac, msg = upd.parse_snap_progress("Download snap firefox 42%")
        self.assertAlmostEqual(frac or 0.0, 0.42)
        self.assertIn("42%", msg)

        ordered = upd.sort_update_items([snap_items[0], fp_items[0], apt_items[2], apt_items[0]])
        self.assertEqual([i.package for i in ordered], ["curl", "hello", "org.mozilla.firefox", "firefox"])

    def test_root_helper_update_actions(self) -> None:
        import importlib.machinery
        import importlib.util

        helper_path = REPO_ROOT / "libexec" / "apppilot-root-helper"
        loader = importlib.machinery.SourceFileLoader("apppilot_root_helper_upd_test", str(helper_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        helper_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(helper_mod)

        def run_helper(argv: list[str], which_map: dict[str, str | None] | None = None):
            calls: list[list[str]] = []
            events: list[dict] = []

            def fake_run_cmd(cmd, env, use_status_fd=True):
                calls.append(list(cmd))
                return 0, ""

            def fake_run_pipe_cmd(cmd, env, **_kwargs):
                calls.append(list(cmd))
                return 0, ""

            def fake_which(name: str):
                if which_map is not None:
                    return which_map.get(name)
                return f"/usr/bin/{name}"

            with (
                mock.patch.object(sys, "argv", ["apppilot-root-helper", *argv]),
                mock.patch.object(helper_mod, "run_cmd", side_effect=fake_run_cmd),
                mock.patch.object(helper_mod, "run_pipe_cmd", side_effect=fake_run_pipe_cmd),
                mock.patch.object(helper_mod, "emit", side_effect=events.append),
                mock.patch.object(helper_mod.shutil, "which", side_effect=fake_which),
            ):
                rc = helper_mod.main()
            return rc, calls, events

        rc, calls, _ = run_helper(["apt-refresh", "cache"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["apt-get", "update"]])

        rc, calls, _ = run_helper(["apt-upgrade", "bad pkg;rm"])
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        rc, calls, _ = run_helper(["apt-upgrade", "curl", "libssl3t64:i386"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["apt-get", "install", "--only-upgrade", "-y", "curl", "libssl3t64:i386"]])

        rc, calls, _ = run_helper(["flatpak-update", "not-valid-id"])
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        rc, calls, _ = run_helper(["flatpak-update", "org.gnome.Platform"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["flatpak", "update", "--system", "-y", "--noninteractive", "org.gnome.Platform"]])

        rc, calls, _ = run_helper(["snap-update", "BAD_NAME!"])
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        rc, calls, _ = run_helper(["snap-update", "firefox", "core24"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["snap", "refresh", "firefox", "core24"]])

    @unittest.skipUnless(
        bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")),
        "GUI display not available in headless environment",
    )
    def test_gui_updates_page_and_queue(self) -> None:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        import apppilot_updates as upd
        from gi.repository import Adw, GLib, Gtk  # ty: ignore[missing-module-member]

        tmp_obj = tempfile.TemporaryDirectory()
        tmp = Path(tmp_obj.name)
        app = Adw.Application(application_id=f"dev.apppilot.UpdTest{os.getpid()}")
        errors: list[BaseException] = []

        def on_activate(_app) -> None:
            try:
                win = gui.DebInstallerWindow(app)
                win._reload_updates = lambda **kw: None  # type: ignore[method-assign]
                win._on_open_updates_clicked(None)
                self.assertEqual(win.stack.get_visible_child_name(), "updates")
                self.assertIs(win.sidebar_list.get_selected_row(), win.sidebar_rows["updates"])

                items = [
                    upd.UpdateItem(
                        pkg_kind="deb",
                        package="curl",
                        name="curl",
                        current_version="8.18.0-1",
                        new_version="8.18.0-2",
                        origin="resolute-security",
                        is_security=True,
                    ),
                    upd.UpdateItem(
                        pkg_kind="flatpak",
                        package="org.mozilla.firefox",
                        name="Firefox",
                        current_version="134.0",
                        new_version="135.0",
                        origin="flathub",
                        install_scope="user",
                        branch="stable",
                    ),
                    upd.UpdateItem(
                        pkg_kind="snap",
                        package="core24",
                        name="core24",
                        current_version="1",
                        new_version="2",
                        size_text="70MB",
                        origin="canonical**",
                    ),
                ]
                win._updates_load_seq += 1
                win._on_updates_loaded(win._updates_load_seq, items, {"apt_refresh": "auth_required"})
                self.assertTrue(win.updates_badge_label.get_visible())
                self.assertEqual(win.updates_badge_label.get_text(), "3")
                self.assertTrue(win.updates_auth_refresh_btn.get_visible())
                self.assertEqual(len(win._updates_checks), 3)
                self.assertIn("3", win.updates_apply_content.get_label() or "")
                self.assertTrue(win.updates_apply_btn.get_sensitive())
                self.assertTrue(win.updates_apply_btn.has_css_class("suggested-action"))
                # Revision-only APT updates must preserve full raw versions instead of collapsing to "8.18.0 → 8.18.0"
                # and Updates view splits desktop apps from system/dependency updates
                def _row_count(lb: Gtk.ListBox) -> int:
                    cnt = 0
                    ch = lb.get_first_child()
                    while ch is not None:
                        cnt += 1
                        ch = ch.get_next_sibling()
                    return cnt

                self.assertTrue(win.updates_sections_box.get_visible())
                self.assertTrue(win.updates_apps_box.get_visible())
                self.assertTrue(win.updates_deps_box.get_visible())
                self.assertEqual(_row_count(win.updates_apps_list), 1)
                self.assertEqual(_row_count(win.updates_deps_list), 2)

                first_row_texts: list[str] = []
                stack_walk = [win.updates_deps_list.get_first_child()]
                while stack_walk:
                    w = stack_walk.pop()
                    if w is None:
                        continue
                    if isinstance(w, Gtk.Label):
                        first_row_texts.append(w.get_text())
                    ch = w.get_first_child()
                    while ch is not None:
                        stack_walk.append(ch)
                        ch = ch.get_next_sibling()
                self.assertTrue(
                    any("8.18.0-1 → 8.18.0-2" in t for t in first_row_texts),
                    f"expected raw revision diff in {first_row_texts!r}",
                )
                self.assertFalse(
                    any("resolute-security" in t for t in first_row_texts),
                    f"origin should live in tooltip only, got {first_row_texts!r}",
                )

                # Matching a desktop .deb in installed_apps promotes it from Dependencies to Applications
                win._apply_installed_apps(
                    [
                        gui.InstalledDesktopApp(
                            package="curl",
                            app_name="cURL Desktop",
                            desktop_names=["cURL Desktop"],
                            icon_value="",
                            version="8.18.0-1",
                            arch="amd64",
                            summary="Transfer tool",
                            installed_size_bytes=1024,
                            installed_size="1 KB",
                            origin_kind="system",
                            origin_detail="ubuntu",
                            is_manual=True,
                            pkg_kind="deb",
                        )
                    ],
                    lang_key=gui._installed_cache_lang_key("en"),
                )
                self.assertEqual(_row_count(win.updates_apps_list), 2)
                self.assertEqual(_row_count(win.updates_deps_list), 1)
                win._apply_installed_apps([], lang_key=gui._installed_cache_lang_key("en"))
                self.assertEqual(_row_count(win.updates_apps_list), 1)
                self.assertEqual(_row_count(win.updates_deps_list), 2)

                # Deselecting snap keeps deselection on refresh
                win._updates_checks["snap:core24"].set_active(False)
                self.assertNotIn("snap:core24", win.updates_selected)
                win._updates_load_seq += 1
                win._on_updates_loaded(win._updates_load_seq, items, {})
                self.assertNotIn("snap:core24", win.updates_selected)
                self.assertFalse(win.updates_auth_refresh_btn.get_visible())

                # Language switch keeps updates page and selection
                win._rebuild_ui_preserving_state()
                while GLib.MainContext.default().pending():
                    GLib.MainContext.default().iteration(False)
                self.assertEqual(win.stack.get_visible_child_name(), "updates")
                self.assertNotIn("snap:core24", win.updates_selected)
                self.assertIn("deb:curl", win.updates_selected)

                # Apply queues unprivileged flatpak user update before privileged apt-upgrade and opens modal dialog
                win._updates_checks["snap:core24"].set_active(True)
                dispatched: list[tuple[str, object]] = []
                with mock.patch.object(
                    win,
                    "_dispatch_next_queued_action",
                    side_effect=lambda **_kw: dispatched.extend(win._action_queue),
                ):
                    win._on_updates_apply_clicked(None)
                self.assertEqual(
                    dispatched,
                    [
                        ("flatpak-user-update", ["org.mozilla.firefox"]),
                        ("snap-update", ["core24"]),
                        ("apt-upgrade", ["curl"]),
                    ],
                )
                assert win._progress_dialog is not None
                self.assertEqual(
                    win._progress_dialog.get_title(),
                    gui._("Updating {name}…").format(name=gui._("{count} apps").format(count=3)),
                )
                win._finalize_completion_success()
                self.assertIsNone(win._progress_dialog)

                with mock.patch.object(win, "_start_privileged_action"):
                    win._on_updates_auth_refresh_clicked(win.updates_auth_refresh_btn)
                self.assertIsNone(win._progress_dialog)
                self.assertEqual(win._pending_progress_dialog_title, gui._("Refreshing package sources…"))
                win._finalize_completion_success()
                self.assertIsNone(win._progress_dialog)
                self.assertEqual(win._pending_progress_dialog_title, "")

                # Empty list hides badge and reveals up-to-date card
                win._updates_load_seq += 1
                win._on_updates_loaded(win._updates_load_seq, [], {})
                self.assertFalse(win.updates_badge_label.get_visible())
                self.assertTrue(win.updates_empty_card.get_visible())
                self.assertFalse(win.updates_sections_box.get_visible())
                self.assertFalse(win.updates_apps_box.get_visible())
                self.assertFalse(win.updates_deps_box.get_visible())
                self.assertFalse(win.updates_apply_btn.get_sensitive())
                self.assertFalse(win.updates_apply_btn.has_css_class("suggested-action"))
                self.assertEqual(win.updates_apply_content.get_label(), gui._("Update All"))

                # Re-checking from empty state replaces the empty card with the bottom loading card
                win.updates_loading = True
                win._updates_show_sync = True
                win._sync_updates_loading_ui()
                self.assertTrue(win.updates_loading_box.get_visible())
                self.assertFalse(win.updates_empty_card.get_visible())
                self.assertFalse(win.updates_refresh_spinner.get_visible())
                self.assertTrue(win.updates_refresh_icon.get_visible())
                win.updates_loading = False
                win._updates_show_sync = False
                win._sync_updates_loading_ui()
                win._render_updates_list()
                self.assertFalse(win.updates_loading_box.get_visible())
                self.assertTrue(win.updates_empty_card.get_visible())

                # Re-checking with existing updates keeps the list visible and uses the toolbar spinner
                win.updates_items = [
                    upd.UpdateItem(
                        pkg_kind="deb",
                        package="curl",
                        name="curl",
                        current_version="8.0",
                        new_version="8.1",
                    )
                ]
                win.updates_loading = True
                win._updates_show_sync = True
                win._sync_updates_loading_ui()
                self.assertFalse(win.updates_loading_box.get_visible())
                self.assertTrue(win.updates_refresh_spinner.get_visible())
                self.assertFalse(win.updates_refresh_icon.get_visible())
                self.assertEqual(win.updates_refresh_btn.get_tooltip_text(), gui._("Checking…"))
                win.updates_loading = False
                win._updates_show_sync = False
                win._sync_updates_loading_ui()
                self.assertFalse(win.updates_refresh_spinner.get_visible())
                self.assertTrue(win.updates_refresh_icon.get_visible())
                self.assertIsNone(win.updates_refresh_btn.get_tooltip_text())
                win.updates_items = []
                win._render_updates_list()

                # Terminal input bar stays hidden by default and on snap prompts; closes modal & appears on APT TTY prompts
                win.last_action = "snap-update"
                win._set_busy(True)
                self.assertFalse(win.pty_bar.get_visible())
                win._handle_helper_msg({"type": "log", "text": "Continue? [y/N]", "newline": False})
                self.assertFalse(win.pty_bar.get_visible())
                win._open_progress_dialog(win._update_dialog_title("curl"))
                assert win._progress_dialog is not None
                win.last_action = "apt-upgrade"
                win._handle_helper_msg({"type": "log", "text": "Continue? [y/N]", "newline": False})
                self.assertIsNone(win._progress_dialog)
                self.assertTrue(win.log_group.get_visible())
                self.assertTrue(win.pty_bar.get_visible())
                win._send_tty_input("y\n")
                self.assertFalse(win.pty_bar.get_visible())
                win._set_busy(False)
            except BaseException as exc:  # pragma: no cover  # noqa: BLE001
                errors.append(exc)
            finally:
                app.quit()

        app.connect("activate", on_activate)
        try:
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp / "cache")}),
                mock.patch.object(gui, "_settings_path", return_value=tmp / "settings.json"),
                mock.patch.object(gui, "_default_prompt_skip_path", return_value=tmp / "skip"),
                mock.patch.object(gui, "_installed_apps_cache_path", return_value=tmp / "cache.json"),
            ):
                rc = app.run(["apppilot"])
        finally:
            gui.set_language()
            tmp_obj.cleanup()
        self.assertEqual(rc, 0)
        if errors:
            raise errors[0]


    def test_update_notify_dedup_and_systemd_units(self) -> None:
        import apppilot_updates as upd

        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            cache_dir = root / "cache"
            unit_dir = root / "systemd" / "user"
            items = [
                upd.UpdateItem(
                    pkg_kind="deb",
                    package="curl",
                    name="curl",
                    current_version="8.18.0-1",
                    new_version="8.18.0-2",
                    is_security=True,
                    is_app=False,
                ),
                upd.UpdateItem(
                    pkg_kind="snap",
                    package="firefox",
                    name="firefox",
                    current_version="161",
                    new_version="162",
                    is_app=True,
                ),
            ]
            title, body = upd.format_update_notification(items)
            self.assertEqual(title, upd._("{count} updates available").format(count=2))
            self.assertEqual(body, f"{upd._('1 app')} · {upd._('1 dependency')}")

            gh_title, gh_body = upd.format_update_notification(
                [
                    upd.UpdateItem(
                        pkg_kind="github",
                        package="acme/demo",
                        name="Demo",
                        current_version="1.0",
                        new_version="1.1",
                        is_app=True,
                    )
                ]
            )
            self.assertEqual(gh_title, upd._("1 update available"))
            self.assertEqual(gh_body, upd._("1 app"))

            dep_title, dep_body = upd.format_update_notification(
                [
                    upd.UpdateItem(
                        pkg_kind="deb",
                        package="libssl3",
                        name="libssl3",
                        current_version="1.0",
                        new_version="1.1",
                        is_app=False,
                    ),
                    upd.UpdateItem(
                        pkg_kind="deb",
                        package="libsqlite3-0",
                        name="libsqlite3-0",
                        current_version="1.0",
                        new_version="1.1",
                        is_app=False,
                    ),
                ]
            )
            self.assertEqual(dep_title, upd._("{count} updates available").format(count=2))
            self.assertEqual(dep_body, upd._("{count} dependencies").format(count=2))

            captured_notify_cmds: list[list[str]] = []
            with (
                mock.patch.object(upd.shutil, "which", return_value="/usr/bin/notify-send"),
                mock.patch.object(
                    upd.subprocess,
                    "run",
                    side_effect=lambda cmd, **kw: (captured_notify_cmds.append(list(cmd)), subprocess.CompletedProcess(cmd, 0))[1],
                ),
            ):
                self.assertTrue(upd.send_desktop_notification("t", "b"))
            self.assertEqual(captured_notify_cmds, [["notify-send", "-a", "AppPilot", "-i", "apppilot", "t", "b"]])

            sent: list[tuple[str, str]] = []
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}),
                mock.patch.object(upd, "discover_available_updates", return_value=(items, {})),
                mock.patch.object(upd, "send_desktop_notification", side_effect=lambda t, b, **kw: sent.append((t, b)) or True),
            ):
                self.assertEqual(upd.run_update_check_and_notify(), 0)
                self.assertEqual(len(sent), 1)
                self.assertEqual(upd.run_update_check_and_notify(), 0)
                self.assertEqual(len(sent), 1)
                first_notified_at = upd.load_last_notified_at()
                self.assertGreater(first_notified_at, 0.0)
                # UI cache writes preserve last_notified_at so same-day throttling stays intact.
                upd.save_notified_fingerprint("deb:curl=2", count=1, items=items[:1])
                self.assertEqual(upd.load_last_notified_at(), first_notified_at)

            # Different updates arriving on the same local day still refresh cache without a 2nd popup.
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}),
                mock.patch.object(upd, "discover_available_updates", return_value=(items[:1], {})),
                mock.patch.object(upd, "send_desktop_notification", side_effect=lambda t, b, **kw: sent.append((t, b)) or True),
            ):
                self.assertEqual(upd.run_update_check_and_notify(), 0)
                self.assertEqual(len(sent), 1)
                self.assertEqual(upd.load_cached_update_count(), 1)

            # On the next local calendar day (even <24h later), pending updates trigger a reminder again.
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}),
                mock.patch.object(upd, "discover_available_updates", return_value=(items, {})),
                mock.patch.object(upd, "send_desktop_notification", side_effect=lambda t, b, **kw: sent.append((t, b)) or True),
                mock.patch.object(time, "localtime", side_effect=lambda ts=None: time.struct_time((2026, 12, 30, 9, 0, 0, 2, 364, 0)) if (ts or 0) > 100000 else time.struct_time((2026, 12, 29, 17, 33, 52, 1, 363, 0))),
            ):
                upd.save_notified_fingerprint(
                    upd.compute_updates_fingerprint(items),
                    count=len(items),
                    items=items,
                    last_notified_at=50000.0,
                )
                self.assertEqual(upd.run_update_check_and_notify(), 0)
                self.assertEqual(len(sent), 2)

            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}),
                mock.patch.object(upd, "discover_available_updates", return_value=([], {})),
                mock.patch.object(upd, "send_desktop_notification", side_effect=lambda t, b, **kw: sent.append((t, b)) or True),
            ):
                self.assertEqual(upd.run_update_check_and_notify(), 0)
                self.assertEqual(upd.load_notified_fingerprint(), "")
                self.assertEqual(upd.load_cached_update_count(), 0)

            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}):
                upd.save_notified_fingerprint("deb:curl=2\nsnap:core24=3", count=2, items=items)
                self.assertEqual(upd.load_cached_update_count(), 2)
                cached_loaded = upd.load_cached_update_items()
                self.assertEqual([it.package for it in cached_loaded], [it.package for it in items])

            # AppImage self-update version comparison and atomic ELF replacement
            self.assertEqual(upd.parse_release_version("v0.7.2"), "0.7.2")
            self.assertTrue(upd.is_version_newer("0.7.2", "0.7.1"))
            self.assertFalse(upd.is_version_newer("0.7.1", "0.7.1"))
            self.assertFalse(upd.is_version_newer("0.7.0", "0.7.1"))

            import io
            import json as _json
            fake_release = _json.dumps(
                {
                    "tag_name": "v0.8.0",
                    "html_url": "https://github.com/jiujiujiur0000/AppPilot/releases/tag/v0.8.0",
                    "assets": [
                        {
                            "name": "AppPilot-0.8.0-x86_64.AppImage",
                            "browser_download_url": "https://example.com/AppPilot-0.8.0-x86_64.AppImage",
                        },
                        {
                            "name": "AppPilot-0.8.0-aarch64.AppImage",
                            "browser_download_url": "https://example.com/AppPilot-0.8.0-aarch64.AppImage",
                        },
                    ],
                }
            ).encode("utf-8")

            class _FakeResp:
                def __init__(self, data: bytes, status: int = 200) -> None:
                    self._bio = io.BytesIO(data)
                    self.status = status
                    self.headers = {"Content-Length": str(len(data))}

                def read(self, n: int = -1) -> bytes:
                    return self._bio.read(n)

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            with (
                mock.patch.object(upd, "fetch_github_latest_tag_redirect", return_value=("v0.8.0", "ok")),
                mock.patch.object(upd, "_open_https_strict", return_value=_FakeResp(fake_release)) as m_api,
            ):
                info = upd.check_appimage_latest_release("0.7.1", arch="aarch64")
                self.assertEqual(
                    info,
                    (
                        "0.8.0",
                        "https://example.com/AppPilot-0.8.0-aarch64.AppImage",
                        "https://github.com/jiujiujiur0000/AppPilot/releases/tag/v0.8.0",
                    ),
                )
                self.assertEqual(m_api.call_count, 1)
                self.assertIsNone(upd.check_appimage_latest_release("0.8.0", arch="aarch64"))
                self.assertEqual(m_api.call_count, 1)

            self.assertTrue(upd.is_version_newer("1.2.0", "1.2.0-rc1"))
            self.assertFalse(upd.is_version_newer("1.2.0-rc1", "1.2.0"))

            import struct as _struct
            valid_x86_ai = bytearray(32)
            valid_x86_ai[0:4] = b"\x7fELF"
            valid_x86_ai[4] = 2
            valid_x86_ai[5] = 1
            valid_x86_ai[8:11] = b"AI\x02"
            _struct.pack_into("<H", valid_x86_ai, 18, 0x3E)
            valid_x86_bytes = bytes(valid_x86_ai)

            target_ai = root / "AppPilot.AppImage"
            target_ai.write_bytes(b"\x7fELF-old")
            ok_http, _err_http = upd.download_and_replace_appimage("http://example.com/bad.AppImage", str(target_ai))
            self.assertFalse(ok_http)
            self.assertEqual(target_ai.read_bytes(), b"\x7fELF-old")
            with mock.patch.object(upd, "_open_https_strict", return_value=_FakeResp(b"not-elf-data")):
                ok_bad, _err_bad = upd.download_and_replace_appimage("https://example.com/bad.AppImage", str(target_ai))
                self.assertFalse(ok_bad)
                self.assertEqual(target_ai.read_bytes(), b"\x7fELF-old")
            with mock.patch.object(upd, "_open_https_strict", return_value=_FakeResp(b"\x7fELF-no-ai-magic-123456")):
                ok_noai, _err_noai = upd.download_and_replace_appimage(
                    "https://example.com/noai.AppImage", str(target_ai), expected_arch="x86_64"
                )
                self.assertFalse(ok_noai)
            with mock.patch.object(upd, "_open_https_strict", return_value=_FakeResp(valid_x86_bytes)):
                ok_wrong_arch, _err_arch = upd.download_and_replace_appimage(
                    "https://example.com/x86.AppImage", str(target_ai), expected_arch="aarch64"
                )
                self.assertFalse(ok_wrong_arch)
            trunc_resp = _FakeResp(valid_x86_bytes[:20])
            trunc_resp.headers = {"Content-Length": str(len(valid_x86_bytes))}
            with mock.patch.object(upd, "_open_https_strict", return_value=trunc_resp):
                ok_trunc, _err_trunc = upd.download_and_replace_appimage(
                    "https://example.com/trunc.AppImage", str(target_ai), expected_arch="x86_64"
                )
                self.assertFalse(ok_trunc)
            with mock.patch.object(upd, "_open_https_strict", return_value=_FakeResp(valid_x86_bytes)):
                ok_good, err_good = upd.download_and_replace_appimage(
                    "https://example.com/new.AppImage", str(target_ai), expected_arch="x86_64"
                )
                self.assertTrue(ok_good, err_good)
                self.assertEqual(target_ai.read_bytes(), valid_x86_bytes)
                self.assertTrue(os.access(target_ai, os.X_OK))

            # Backend error (including GitHub) with empty update list must NOT wipe cached state
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}),
                mock.patch.object(upd, "discover_available_updates", return_value=([], {"apt": "offline"})),
            ):
                self.assertEqual(upd.run_update_check_and_notify(), 0)
                self.assertEqual(upd.load_cached_update_count(), 2)
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(cache_dir)}),
                mock.patch.object(upd, "discover_available_updates", return_value=([], {"github": "rate limited"})),
            ):
                self.assertEqual(upd.run_update_check_and_notify(), 0)
                self.assertEqual(upd.load_cached_update_count(), 2)

            # Security/safety checks for formats, search, and root helper
            import apppilot_search as srch
            self.assertEqual(srch.download_snap_icon("http://example.com/icon.png"), "")
            self.assertEqual(srch.download_snap_icon("https://127.0.0.1/icon.png"), "")
            fp_parsed = srch.parse_flatpak_search("org.example.App\tDemo\tSummary\t1.0\tstable\n")
            self.assertEqual(len(fp_parsed), 1)
            self.assertEqual(fp_parsed[0].origin, "")

            fake_home = root / "fakehome"
            docs = fake_home / "Documents"
            docs.mkdir(parents=True)
            cfg_app = fake_home / ".config" / "demoapp"
            cfg_app.mkdir(parents=True)
            ai_bin = fake_home / "Applications" / "demo.AppImage"
            ai_bin.parent.mkdir(parents=True)
            ai_bin.write_bytes(b"ai")
            os.symlink(str(docs), f"{ai_bin}.home")
            self.assertFalse(fmt._is_safe_appimage_data_dir(str(docs), str(ai_bin), home_dir=fake_home))
            self.assertTrue(fmt._is_safe_appimage_data_dir(str(cfg_app), str(ai_bin), home_dir=fake_home))

            non_ai = fake_home / "keep.txt"
            non_ai.write_text("keep", encoding="utf-8")
            fmt.uninstall_appimage(str(non_ai), str(non_ai))
            self.assertTrue(non_ai.is_file())

            h_mod: Any = _load_script("root_helper_chk", REPO_ROOT / "libexec" / "apppilot-root-helper")
            self.assertIsNone(h_mod.VALID_PKG_RE.fullmatch("vim\n"))
            self.assertIsNone(h_mod.VALID_FLATPAK_ID_RE.fullmatch("org.example.App\n"))
            self.assertIsNone(h_mod.VALID_SNAP_NAME_RE.fullmatch("firefox\n"))

            fake_appimage = root / "My Apps" / "AppPilot.AppImage"
            fake_appimage.parent.mkdir(parents=True, exist_ok=True)
            fake_appimage.write_bytes(b"app")
            with mock.patch.dict(os.environ, {"APPIMAGE": str(fake_appimage)}):
                ok, err = upd.set_update_timer_enabled(True, "/usr/bin/apppilot", unit_dir=unit_dir)
                self.assertTrue(ok, err)
            service_txt = (unit_dir / f"{upd.SYSTEMD_UNIT_NAME}.service").read_text(encoding="utf-8")
            timer_txt = (unit_dir / f"{upd.SYSTEMD_UNIT_NAME}.timer").read_text(encoding="utf-8")
            self.assertIn(f'ExecStart="{fake_appimage}" --check-updates-notify', service_txt)
            self.assertIn("OnUnitActiveSec=2h", timer_txt)

            # PackageKit refresh timeout attaches to the private MainContext (never global default) and is destroyed
            try:
                from gi.repository import Gio, GLib  # ty: ignore[missing-module-member]
            except (ImportError, ValueError):
                Gio = GLib = None
            if Gio is not None and GLib is not None:
                captured_src: list[Any] = []
                real_new_sec = GLib.timeout_source_new_seconds

                def _spy_timeout_source(sec: int):
                    src = real_new_sec(sec)
                    captured_src.append(src)
                    return src

                class _FakeBus:
                    def call_sync(self, _dest, _path, _iface, method, *_args):
                        if method == "CreateTransaction":
                            return GLib.Variant("(o)", ("/tx/1",))
                        if method == "RefreshCache":
                            raise RuntimeError("boom")
                        raise AssertionError(method)

                    def signal_subscribe(self, *_args):
                        return 42

                    def signal_unsubscribe(self, _sid):
                        return None

                with (
                    mock.patch.object(upd, "check_packagekit_refresh_allowed", return_value=(True, "")),
                    mock.patch.object(Gio, "bus_get_sync", return_value=_FakeBus()),
                    mock.patch.object(GLib, "timeout_source_new_seconds", side_effect=_spy_timeout_source),
                    mock.patch.object(GLib, "timeout_add_seconds", side_effect=AssertionError("must not attach to global context")),
                ):
                    ok_pk, err_pk = upd.refresh_apt_cache_packagekit(timeout_sec=10.0)
                self.assertFalse(ok_pk)
                self.assertIn("boom", err_pk)
                self.assertEqual(len(captured_src), 1)
                self.assertTrue(captured_src[0].is_destroyed())
            self.assertTrue(upd.is_update_timer_enabled(unit_dir=unit_dir))

            ok, err = upd.set_update_timer_enabled(False, "/usr/bin/apppilot", unit_dir=unit_dir)
            self.assertTrue(ok, err)
            self.assertFalse((unit_dir / f"{upd.SYSTEMD_UNIT_NAME}.service").exists())
            self.assertFalse((unit_dir / f"{upd.SYSTEMD_UNIT_NAME}.timer").exists())


class TestRepoSearch(unittest.TestCase):
    def test_search_parsers_and_priority(self) -> None:
        import apppilot_search as srch

        as_out = (
            "Identifier: org.videolan.vlc [desktop-application]\n"
            "Name: VLC\n"
            "Summary: VLC media player\n"
            "Package: vlc\n"
            "Icon: vlc_vlc.png\n"
            "---\n"
            "Identifier: vlc-plugin [codec]\n"
            "Name: VLC Codec\n"
            "Summary: Extra codec\n"
            "Package: vlc-codec-extra\n"
            "---\n"
        )
        as_items = srch.parse_appstream_search(as_out)
        self.assertEqual(len(as_items), 2)
        self.assertTrue(as_items[0].is_desktop_app)
        self.assertEqual(as_items[0].icon_hint, "vlc")
        self.assertFalse(as_items[1].is_desktop_app)

        apt_out = (
            "libvlc-dev - development files for libvlc\n"
            "vlc-doc - documentation for VLC\n"
            "vlc-bin - binaries from VLC\n"
        )
        cli_items = srch.parse_apt_cache_search(apt_out, "vlc", exclude_pkgs={"vlc"})
        self.assertEqual([it.package for it in cli_items], ["vlc-bin"])

        snap_out = (
            "Name    Version   Publisher   Notes    Summary\n"
            "code    1.99      vscode**    classic  Code editing\n"
            "vlc     3.0.24    videolan**  -        Media player\n"
        )
        snap_items = srch.parse_snap_find(snap_out)
        self.assertEqual(len(snap_items), 2)
        self.assertTrue(snap_items[0].snap_classic)
        self.assertFalse(snap_items[1].snap_classic)
        self.assertEqual(srch.parse_snap_find("No matching snaps for zzz.\n"), [])

        fp_out = "org.videolan.VLC\tVLC\tMedia player\t3.0.21\tstable\tflathub,beta\n"
        fp_items = srch.parse_flatpak_search(fp_out)
        self.assertEqual(len(fp_items), 1)
        self.assertEqual(fp_items[0].origin, "flathub")
        self.assertEqual(srch.parse_flatpak_search("No matches found\n"), [])

        ordered = srch.sort_search_results([cli_items[0], as_items[1], snap_items[1], fp_items[0], as_items[0]], "vlc")
        self.assertEqual(ordered[0].package, "vlc")
        self.assertTrue(ordered[0].is_desktop_app)
        self.assertEqual(ordered[-1].package, "vlc-bin")

        # Reverse-DNS domain prefixes (e.g. codes.merritt.*) must not beat true name/leaf-ID matches
        code_pool = [
            srch.SearchResult(pkg_kind="flatpak", package="codes.merritt.Nyrna", name="Nyrna", summary="Suspend games and applications", is_desktop_app=True),
            srch.SearchResult(pkg_kind="flatpak", package="codes.merritt.adventurelist", name="Adventure List", summary="Todo list that syncs", is_desktop_app=True),
            srch.SearchResult(pkg_kind="flatpak", package="com.sublimehq.SublimeText", name="Sublime Text", summary="Sophisticated text editor for code", is_desktop_app=True),
            srch.SearchResult(pkg_kind="flatpak", package="org.freedesktop.Platform.ffmpeg-full", name="Codecs Extra Extension", summary="Codec extension", is_desktop_app=True),
            srch.SearchResult(pkg_kind="flatpak", package="com.oyajun.ColorCode", name="Color Code", summary="Color picker", is_desktop_app=True),
            srch.SearchResult(pkg_kind="snap", package="code-insiders", name="code-insiders", summary="Code editing. Redefined.", is_desktop_app=True),
            srch.SearchResult(pkg_kind="flatpak", package="com.visualstudio.code-oss", name="Code - OSS", summary="Visual Studio Code", is_desktop_app=True),
            srch.SearchResult(pkg_kind="deb", package="codeblocks", name="Code::Blocks IDE", summary="Configurable IDE", is_desktop_app=True),
            srch.SearchResult(pkg_kind="snap", package="code", name="code", summary="Code editing. Redefined.", is_desktop_app=True),
            srch.SearchResult(pkg_kind="flatpak", package="com.visualstudio.code", name="Visual Studio Code", summary="Code editing. Redefined.", is_desktop_app=True),
        ]
        code_ranked = srch.sort_search_results(code_pool, "code")
        self.assertEqual(
            [it.package for it in code_ranked],
            [
                "com.visualstudio.code",
                "code",
                "codeblocks",
                "com.visualstudio.code-oss",
                "code-insiders",
                "com.oyajun.ColorCode",
                "org.freedesktop.Platform.ffmpeg-full",
                "com.sublimehq.SublimeText",
                "codes.merritt.adventurelist",
                "codes.merritt.Nyrna",
            ],
        )
        dotted_ranked = srch.sort_search_results(code_pool, "com.visualstudio.code")
        self.assertEqual(dotted_ranked[0].package, "com.visualstudio.code")

    def test_search_dep11_and_snapd_icons(self) -> None:
        import io
        import tarfile

        import apppilot_search as srch

        with tempfile.TemporaryDirectory() as tmpdir:
            tar_path = Path(tmpdir) / "demo_dep11_icons-64x64.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tf:
                ti = tarfile.TarInfo(name="demo_demo.png")
                ti.size = len(SAMPLE_PNG)
                tf.addfile(ti, io.BytesIO(SAMPLE_PNG))

            items = [
                srch.SearchResult(
                    pkg_kind="deb",
                    package="demo",
                    name="Demo",
                    icon_file="demo_demo.png",
                    is_desktop_app=True,
                )
            ]
            srch.populate_dep11_icons(items, tarballs=[str(tar_path)])
            self.assertEqual(items[0].icon_bytes, SAMPLE_PNG)

            snap_res = srch.parse_snapd_find_json(
                {
                    "result": [
                        {
                            "name": "vlc",
                            "version": "3.0.24",
                            "confinement": "strict",
                            "icon": "https://dashboard.snapcraft.io/site_media/appmedia/vlc.png",
                            "summary": "Player",
                            "publisher": {"display-name": "VideoLAN"},
                        }
                    ]
                }
            )
            self.assertEqual(len(snap_res), 1)
            self.assertEqual(snap_res[0].origin, "VideoLAN")
            self.assertTrue(snap_res[0].icon_url.endswith("vlc.png"))
            self.assertFalse(snap_res[0].snap_classic)

    def test_root_helper_install_actions(self) -> None:
        import importlib.machinery
        import importlib.util

        helper_path = REPO_ROOT / "libexec" / "apppilot-root-helper"
        loader = importlib.machinery.SourceFileLoader("apppilot_root_helper_srch_test", str(helper_path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        helper_mod = importlib.util.module_from_spec(spec)
        loader.exec_module(helper_mod)

        def run_helper(argv: list[str]):
            calls: list[list[str]] = []
            with (
                mock.patch.object(sys, "argv", ["apppilot-root-helper", *argv]),
                mock.patch.object(helper_mod, "run_cmd", side_effect=lambda c, *a, **kw: (calls.append(list(c)) or (0, ""))),
                mock.patch.object(helper_mod, "run_pipe_cmd", side_effect=lambda c, *a, **kw: (calls.append(list(c)) or (0, ""))),
                mock.patch.object(helper_mod, "emit", side_effect=lambda *a, **kw: None),
                mock.patch.object(helper_mod.shutil, "which", return_value="/usr/bin/snap"),
            ):
                rc = helper_mod.main()
            return rc, calls

        rc, calls = run_helper(["apt-install", "bad pkg!"])
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        rc, calls = run_helper(["apt-install", "vlc"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["apt-get", "install", "-y", "vlc"]])

        rc, calls = run_helper(["snap-install", "BAD!"])
        self.assertEqual(rc, 2)
        self.assertEqual(calls, [])

        rc, calls = run_helper(["snap-install", "vlc"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["snap", "install", "vlc"]])

        rc, calls = run_helper(["snap-install-classic", "code"])
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [["snap", "install", "code", "--classic"]])

        # Snapd change progress selection picks download byte progress and ignores unrelated/old changes.
        snap_changes = [
            {
                "id": "1",
                "kind": "install-snap",
                "summary": 'Install "old" snap',
                "tasks": [
                    {
                        "kind": "download-snap",
                        "summary": 'Download snap "old"',
                        "status": "Doing",
                        "progress": {"label": "old", "done": 1, "total": 10},
                    }
                ],
            },
            {
                "id": "2",
                "kind": "install-snap",
                "summary": 'Install "vlc" snap',
                "tasks": [
                    {
                        "kind": "download-snap",
                        "summary": 'Download snap "vlc"',
                        "status": "Doing",
                        "progress": {"label": "vlc", "done": 5 * 1024 * 1024, "total": 10 * 1024 * 1024},
                    },
                    {
                        "kind": "mount-snap",
                        "summary": 'Mount snap "vlc"',
                        "status": "Do",
                        "progress": {"label": "", "done": 0, "total": 1},
                    },
                ],
            },
        ]
        picked = helper_mod._select_snapd_progress(snap_changes, {"install-snap"}, ["vlc"], {"1"})
        assert picked is not None
        self.assertAlmostEqual(picked[0] or 0.0, 0.5, places=3)
        self.assertIn("5.0 MB / 10.0 MB", picked[1])
        self.assertIn("vlc", picked[1])
        self.assertIsNone(helper_mod._select_snapd_progress([snap_changes[0]], {"install-snap"}, ["vlc"], {"1"}))

        mount_only = [
            {
                "id": "3",
                "kind": "install-snap",
                "summary": 'Install "vlc" snap',
                "tasks": [
                    {
                        "kind": "mount-snap",
                        "summary": 'Mount snap "vlc"',
                        "status": "Doing",
                        "progress": {"label": "", "done": 0, "total": 1},
                    }
                ],
            }
        ]
        picked_mount = helper_mod._select_snapd_progress(mount_only, {"install-snap"}, ["vlc"], set())
        self.assertEqual(picked_mount, (None, 'Mount snap "vlc"'))

    def test_parse_and_fetch_app_details(self) -> None:
        import apppilot_search as srch

        self.assertEqual(gui._format_maintainer_display("F021 <flmqs@outlook.com>"), "F021  ·  flmqs@outlook.com")
        self.assertEqual(gui._format_maintainer_display('"Dev, Team" <dev@example.org>'), "Dev, Team  ·  dev@example.org")
        self.assertEqual(gui._format_maintainer_display("<only@example.org>"), "only@example.org")
        self.assertEqual(gui._format_maintainer_display("Visual Studio Code (vscode**)"), "Visual Studio Code (vscode**)")

        apt_out = (
            "Package: demo-app\n"
            "Version: 1.2.3-1\n"
            "Architecture: amd64\n"
            "Section: utils\n"
            "Maintainer: Demo Team <demo@example.org>\n"
            "Installed-Size: 2048\n"
            "Size: 524288\n"
            "Homepage: https://example.org/demo\n"
            "Description-en: Handy utility\n"
            " First line of paragraph\n"
            " continues here.\n"
            " .\n"
            " Second paragraph.\n"
            "\n"
            "Package: demo-app\n"
            "Version: 0.9.0-1\n"
        )
        d_apt = srch.parse_apt_show_details(apt_out, package="fallback")
        self.assertEqual(d_apt.package, "demo-app")
        self.assertEqual(d_apt.version, "1.2.3-1")
        self.assertEqual(d_apt.arch, "amd64")
        self.assertEqual(d_apt.origin, "")
        self.assertEqual(d_apt.maintainer, "Demo Team <demo@example.org>")
        self.assertEqual(d_apt.download_size, "512.0 KB")
        self.assertEqual(d_apt.installed_size, "2.0 MB")
        self.assertEqual(d_apt.homepage, "https://example.org/demo")
        self.assertEqual(d_apt.summary, "Handy utility")
        self.assertEqual(d_apt.description, "First line of paragraph continues here.\n\nSecond paragraph.")

        apt_bad_url = "Package: demo\nHomepage: javascript:alert(1)\n"
        self.assertEqual(srch.parse_apt_show_details(apt_bad_url).homepage, "")

        fp_out = (
            "Calculator - Perform arithmetic calculations\n"
            "\n"
            "        ID: org.gnome.Calculator\n"
            "       Ref: app/org.gnome.Calculator/x86_64/stable\n"
            "      Arch: x86_64\n"
            "    Branch: stable\n"
            "   Version: 49.1\n"
            "   License: GPL-3.0+\n"
            "    Origin: flathub\n"
            "  Download: 2.0\xa0MB\n"
            " Installed: 5.1\xa0MB\n"
        )
        d_fp = srch.parse_flatpak_remote_info(fp_out, package="org.gnome.Calculator", remote="flathub")
        self.assertEqual(d_fp.summary, "Perform arithmetic calculations")
        self.assertEqual(d_fp.version, "49.1")
        self.assertEqual(d_fp.arch, "x86_64")
        self.assertEqual(d_fp.license, "GPL-3.0+")
        self.assertEqual(d_fp.download_size, "2.0 MB")
        self.assertEqual(d_fp.installed_size, "5.1 MB")

        snap_out = (
            "name:      code\n"
            "summary:   Code editing. Redefined.\n"
            "publisher: Visual Studio Code (vscode**)\n"
            "store-url: https://snapcraft.io/code\n"
            "contact:   https://code.visualstudio.com\n"
            "license:   unset\n"
            "description: |\n"
            "  A lightweight editor\n"
            "  for modern work.\n"
            "\n"
            "  - Fast startup\n"
            "  - Extensions\n"
            "channels:\n"
            "  latest/stable:    1.99.3 2025-05-01 (191) 636MB classic\n"
            "  latest/edge:      –\n"
        )
        d_snap = srch.parse_snap_info(snap_out, package="code")
        self.assertEqual(d_snap.package, "code")
        self.assertEqual(d_snap.version, "1.99.3")
        self.assertEqual(d_snap.download_size, "636MB")
        self.assertEqual(d_snap.confinement, "classic")
        self.assertEqual(d_snap.license, "")
        self.assertEqual(d_snap.homepage, "https://code.visualstudio.com")
        self.assertEqual(d_snap.origin, "Visual Studio Code (vscode**)")
        self.assertIn("A lightweight editor for modern work.", d_snap.description)
        self.assertIn("- Fast startup\n\n- Extensions", d_snap.description)

        # Validation rejects option-like package names
        bad = srch.fetch_app_details(srch.SearchResult(pkg_kind="deb", package="--help", name="bad"))
        self.assertTrue(bad.error)

        # Flatpak falls back from --user to --system when local AppStream misses and user lookup fails
        calls: list[list[str]] = []

        def fake_run(cmd, **_kwargs):
            calls.append(list(cmd))
            if "--user" in cmd:
                return mock.Mock(returncode=1, stdout="", stderr="not found in user")
            return mock.Mock(returncode=0, stdout=fp_out, stderr="")

        with (
            mock.patch.object(srch, "lookup_flatpak_appstream_details", return_value=None),
            mock.patch.object(srch.shutil, "which", return_value="/usr/bin/flatpak"),
            mock.patch.object(srch.subprocess, "run", side_effect=fake_run),
        ):
            fetched = srch.fetch_app_details(
                srch.SearchResult(pkg_kind="flatpak", package="org.gnome.Calculator", name="Calc", origin="flathub")
            )
        self.assertEqual(fetched.error, "")
        self.assertEqual(fetched.version, "49.1")
        self.assertEqual(len(calls), 2)
        self.assertIn("--user", calls[0])
        self.assertIn("--system", calls[1])

        # Snap search JSON preserves rich cached_details so opening detail takes 0 subprocess calls
        snap_payload = {
            "result": [
                {
                    "name": "code",
                    "summary": "Code editing.",
                    "version": "1.99",
                    "confinement": "classic",
                    "license": "Proprietary",
                    "download-size": 10 * 1024 * 1024,
                    "website": "https://code.visualstudio.com/",
                    "contact": "https://twitter.com/code",
                    "description": "Line one\nline two.\n\n- Fast",
                    "publisher": {"display-name": "Visual Studio Code", "username": "vscode"},
                }
            ]
        }
        snap_items = srch.parse_snapd_find_json(snap_payload)
        self.assertEqual(len(snap_items), 1)
        self.assertIsNotNone(snap_items[0].cached_details)
        with mock.patch.object(srch.subprocess, "run") as m_run:
            snap_det = srch.fetch_app_details(snap_items[0])
            m_run.assert_not_called()
        self.assertEqual(snap_det.download_size, "10.0 MB")
        self.assertEqual(snap_det.license, "Proprietary")
        self.assertEqual(snap_det.homepage, "https://code.visualstudio.com/")
        self.assertEqual(snap_det.confinement, "classic")
        self.assertIn("Line one line two.", snap_det.description)
        self.assertIn("- Fast", snap_det.description)

        # Flatpak AppStream XML component parsing & local-first lookup (no CLI call)
        as_xml = (
            b'<component type="desktop-application">'
            b"<id>org.example.Demo</id>"
            b"<summary>English summary</summary>"
            b'<summary xml:lang="zh-CN">Chinese summary</summary>'
            b"<description>"
            b"<p>Default para.</p>"
            b'<p xml:lang="zh-CN">Localized para.</p>'
            b'<ul xml:lang="zh-CN"><li>Item one</li></ul>'
            b"</description>"
            b"<project_license>MIT</project_license>"
            b'<developer id="org.example"><name>Example Org</name></developer>'
            b'<url type="homepage">https://example.org/demo</url>'
            b'<releases><release type="development" version="2.0-rc1"/><release type="stable" version="1.9"/></releases>'
            b'<bundle type="flatpak">app/org.example.Demo/x86_64/stable</bundle>'
            b"</component>"
        )
        as_det = srch.parse_flatpak_appstream_component(as_xml, package="org.example.Demo", remote="flathub", lang="zh_CN")
        self.assertIsNotNone(as_det)
        assert as_det is not None
        self.assertEqual(as_det.summary, "Chinese summary")
        self.assertEqual(as_det.description, "Localized para.\n\n- Item one")
        self.assertEqual(as_det.license, "MIT")
        self.assertEqual(as_det.maintainer, "Example Org")
        self.assertEqual(as_det.homepage, "https://example.org/demo")
        self.assertEqual(as_det.version, "1.9")
        self.assertEqual(as_det.arch, "x86_64")
        with (
            mock.patch.object(srch, "lookup_flatpak_appstream_details", return_value=as_det),
            mock.patch.object(srch.subprocess, "run") as m_run,
        ):
            fp_fast = srch.fetch_app_details(
                srch.SearchResult(pkg_kind="flatpak", package="org.example.Demo", name="Demo", origin="flathub"),
                lang="zh_CN",
            )
            m_run.assert_not_called()
        self.assertEqual(fp_fast.version, "1.9")

        # APT batch prewarm parses multiple stanzas and keeps first stanza per package
        batch_out = (
            "Package: pkg-a\nVersion: 2.0\n\n"
            "Package: pkg-a\nVersion: 1.0\n\n"
            "Package: pkg-b\nVersion: 3.1\n"
        )
        with (
            mock.patch.object(srch.shutil, "which", return_value="/usr/bin/apt-cache"),
            mock.patch.object(srch.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=batch_out, stderr="")),
        ):
            batch = srch.fetch_apt_details_batch(["pkg-a", "pkg-b", "--bad"])
        self.assertEqual(sorted(batch), ["pkg-a", "pkg-b"])
        self.assertEqual(batch["pkg-a"].version, "2.0")
        self.assertEqual(batch["pkg-b"].version, "3.1")

        # Flatpak local AppStream search index parses entities, strips .desktop, and matches multi-token queries
        idx_xml = (
            b'<components>'
            b'<component type="desktop-application">'
            b'<id>org.example.CodePad.desktop</id>'
            b'<name>Code &amp; Pad</name>'
            b'<name xml:lang="de">Code DE</name>'
            b'<summary>Fast editor</summary>'
            b'<releases><release type="stable" version="2.4" timestamp="1797897600"/></releases>'
            b'<screenshots>'
            b'<screenshot type="default">'
            b'<image type="source" width="1600" height="1000">https://dl.flathub.org/a/orig.png</image>'
            b'<image type="thumbnail" width="752" height="470">https://dl.flathub.org/a/752.png</image>'
            b'<image type="thumbnail" width="224" height="140">https://dl.flathub.org/a/224.png</image>'
            b'</screenshot>'
            b'<screenshot>'
            b'<image type="source">http://insecure.example.com/bad.png</image>'
            b'</screenshot>'
            b'</screenshots>'
            b'</component>'
            b'<component type="addon"><id>org.example.Addon</id><name>Code Addon</name></component>'
            b'</components>'
        )
        rows = srch.parse_flatpak_appstream_index_bytes(idx_xml, "flathub")
        self.assertEqual(len(rows), 1)
        hits = srch.search_flatpak_index(rows, "code editor")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].package, "org.example.CodePad")
        self.assertEqual(hits[0].name, "Code & Pad")
        self.assertEqual(hits[0].version, "2.4")
        self.assertEqual(hits[0].origin, "flathub")
        comp_start = idx_xml.index(b'<component type="desktop-application">')
        comp_end = idx_xml.index(b'</component>', comp_start) + len(b'</component>')
        comp_det = srch.parse_flatpak_appstream_component(
            idx_xml[comp_start:comp_end],
            package="org.example.CodePad",
            remote="flathub",
        )
        assert comp_det is not None
        self.assertEqual(comp_det.release_date, "2026-12-22")
        self.assertEqual(
            comp_det.screenshots,
            [("https://dl.flathub.org/a/752.png", "https://dl.flathub.org/a/orig.png")],
        )
        # Screenshot payload guard allows raster images and rejects SVG/HTML
        self.assertTrue(srch._is_safe_screenshot_payload(b"\x89PNG\r\n\x1a\n123"))
        self.assertTrue(srch._is_safe_screenshot_payload(b"\xff\xd8\xff\xe0abc"))
        self.assertFalse(srch._is_safe_screenshot_payload(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", "image/svg+xml"))
        self.assertFalse(srch._is_safe_screenshot_payload(b"<html>hi</html>", "text/html"))

        snap_det = srch.parse_snap_info(
            "name: demo-snap\n"
            "tracking: 2/stable/ubuntu-26.04\n"
            "channels:\n"
            "  2/stable: 1.5.0 2026-12-02 (12) 10.0MB -\n"
            "  latest/stable: 1.4.0 2026-10-21 (10) 9.5MB -\n",
            package="demo-snap",
        )
        self.assertEqual(snap_det.version, "1.5.0")
        self.assertEqual(snap_det.release_date, "2026-12-02")
        with (
            mock.patch.object(srch, "_ensure_flatpak_search_index", return_value=rows),
            mock.patch.object(srch.subprocess, "run") as m_run,
        ):
            fp_hits, fp_err = srch._search_flatpak("code")
            m_run.assert_not_called()
        self.assertEqual(fp_err, "")
        self.assertEqual([h.package for h in fp_hits], ["org.example.CodePad"])

    @unittest.skipUnless(
        bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")),
        "GUI display not available in headless environment",
    )
    def test_gui_search_page_and_install_dispatch(self) -> None:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        import apppilot_search as srch
        from gi.repository import Adw, GLib, Gtk  # ty: ignore[missing-module-member]

        tmp_obj = tempfile.TemporaryDirectory()
        tmp = Path(tmp_obj.name)
        app = Adw.Application(application_id=f"dev.apppilot.SrchTest{os.getpid()}")
        errors: list[BaseException] = []

        def on_activate(_app) -> None:
            try:
                win = gui.DebInstallerWindow(app)
                win._on_open_search_clicked(None)
                self.assertEqual(win.stack.get_visible_child_name(), "search")
                self.assertFalse(win._standalone_installer)
                self.assertTrue(win.split_view.get_show_sidebar())
                self.assertIs(win.sidebar_pkg_list.get_selected_row(), win.sidebar_rows["search"])
                self.assertEqual(win.search_clamp.get_valign(), Gtk.Align.CENTER)
                self.assertFalse(win.search_empty_card.get_visible())

                win.installed_apps = [
                    gui.InstalledDesktopApp(
                        package="vlc",
                        app_name="VLC",
                        desktop_names=["VLC"],
                        icon_value="vlc",
                        version="3.0",
                        arch="amd64",
                        summary="Player",
                        installed_size_bytes=1024,
                        installed_size="1 KB",
                        origin_kind="system",
                        origin_detail="",
                        is_manual=True,
                        pkg_kind="deb",
                    )
                ]
                results = [
                    srch.SearchResult(pkg_kind="deb", package="vlc", name="VLC", summary="Media player", is_desktop_app=True),
                    srch.SearchResult(pkg_kind="snap", package="code", name="code", summary="Editor", snap_classic=True, is_desktop_app=True),
                ]
                win._search_seq += 1
                win._on_search_results_loaded(
                    win._search_seq,
                    "git@github.com:acme/empty.git",
                    [],
                    {"github": "No compatible package found for this architecture (.deb / .AppImage)"},
                )
                self.assertFalse(win.search_notice_card.get_visible())
                self.assertTrue(win.search_empty_card.get_visible())
                self.assertEqual(
                    win.search_empty_label.get_text(),
                    "GitHub: No compatible package found for this architecture (.deb / .AppImage)",
                )

                # Errors that already mention GitHub should not repeat the "GitHub: " prefix.
                win._search_seq += 1
                win._on_search_results_loaded(
                    win._search_seq,
                    "acme/missing",
                    [],
                    {"github": "GitHub repository or release not found"},
                )
                self.assertFalse(win.search_notice_card.get_visible())
                self.assertTrue(win.search_empty_card.get_visible())
                self.assertEqual(
                    win.search_empty_label.get_text(),
                    "GitHub repository or release not found",
                )

                win._search_seq += 1
                win._on_search_results_loaded(win._search_seq, "vlc", results, {"flatpak": "timeout"})
                self.assertTrue(win.search_notice_card.get_visible())
                self.assertEqual(win.search_notice_label.get_text(), "Flatpak: timeout")
                self.assertFalse(win.search_empty_card.get_visible())
                self.assertTrue(win.search_results_list.get_visible())

                win._search_seq += 1
                win._on_search_results_loaded(win._search_seq, "vlc", results, {})
                self.assertEqual(win.search_clamp.get_valign(), Gtk.Align.FILL)
                self.assertTrue(win.search_results_list.get_visible())
                self.assertFalse(win.search_empty_card.get_visible())
                first_row = win.search_results_list.get_first_child()
                self.assertIsNotNone(first_row)
                self.assertTrue(first_row.get_activatable())

                called: list[tuple[str, list[str]]] = []
                with mock.patch.object(win, "_start_privileged_action", side_effect=lambda a, t: called.append((a, list(t)))):
                    win._on_search_install_clicked(results[1])
                self.assertEqual(called, [("snap-install-classic", ["code"])])
                self.assertIsNone(win._progress_dialog)
                self.assertEqual(win._pending_progress_dialog_title, gui._("Installing {name}…").format(name="code"))
                win._finalize_completion_success()
                self.assertIsNone(win._progress_dialog)
                self.assertEqual(win._pending_progress_dialog_title, "")

                # Lightweight detail page for classic Snap (with sequence guard & selective rows)
                snap_details = srch.AppDetails(
                    pkg_kind="snap",
                    package="code",
                    summary="Code editing. Redefined.",
                    description="Lightweight code editor.",
                    version="1.99.3",
                    origin="Visual Studio Code (vscode**)",
                    maintainer="Visual Studio Code (vscode**)",
                    homepage="https://code.visualstudio.com",
                    download_size="636MB",
                    confinement="classic",
                )
                with mock.patch.object(gui.threading, "Thread") as m_thread:
                    win._open_search_detail(results[1])
                    cur_seq = win._search_detail_seq
                    # Metadata fetch + background Snap screenshot fetch
                    self.assertEqual(m_thread.call_count, 2)
                    self.assertEqual(win.stack.get_visible_child_name(), "search_detail")
                    self.assertIs(win.sidebar_pkg_list.get_selected_row(), win.sidebar_rows["search"])
                    self.assertTrue(win.search_detail_loading_box.get_visible())
                    # Stale sequence must be ignored
                    win._on_search_detail_loaded(cur_seq - 1, srch.AppDetails(pkg_kind="snap", package="stale", summary="STALE"))
                    self.assertTrue(win.search_detail_loading_box.get_visible())
                    win._on_search_detail_loaded(cur_seq, snap_details)
                self.assertFalse(win.search_detail_loading_box.get_visible())
                self.assertTrue(win.search_detail_warning_card.get_visible())
                self.assertTrue(win.search_detail_row_source.get_visible())
                self.assertEqual(win.search_detail_row_source.get_subtitle(), gui._("Snap Store"))
                self.assertTrue(win.search_detail_row_maintainer.get_visible())
                self.assertEqual(win.search_detail_row_maintainer.get_subtitle(), snap_details.origin)
                self.assertFalse(win.search_detail_row_arch.get_visible())
                self.assertFalse(win.search_detail_row_license.get_visible())
                self.assertTrue(win.search_detail_row_homepage.get_visible())
                self.assertTrue(win.search_detail_desc_group.get_visible())

                called.clear()
                with mock.patch.object(win, "_start_privileged_action", side_effect=lambda a, t: called.append((a, list(t)))):
                    win._on_search_detail_action_clicked(win.search_detail_action_btn)
                self.assertEqual(called, [("snap-install-classic", ["code"])])
                self.assertEqual(win._pending_progress_dialog_title, gui._("Installing {name}…").format(name="code"))
                win._finalize_completion_success()

                # Safe URL launcher only accepts http/https
                with mock.patch.object(gui.Gio.AppInfo, "launch_default_for_uri") as m_launch:
                    win._open_safe_url("javascript:alert(1)")
                    win._open_safe_url("file:///etc/passwd")
                    m_launch.assert_not_called()
                    win._open_safe_url("https://code.visualstudio.com")
                    m_launch.assert_called_once_with("https://code.visualstudio.com", None)

                # Language switch keeps search_detail page and loaded metadata
                win._rebuild_ui_preserving_state()
                while GLib.MainContext.default().pending():
                    GLib.MainContext.default().iteration(False)
                self.assertEqual(win.stack.get_visible_child_name(), "search_detail")
                self.assertTrue(win.search_detail_warning_card.get_visible())
                self.assertTrue(win.search_detail_desc_group.get_visible())

                # Installed app detail page shows Uninstall and dispatches remove dialog
                win._app_details_cache.pop(("deb", "vlc", "", ""), None)
                with mock.patch.object(gui.threading, "Thread") as m_thread:
                    win._open_search_detail(results[0])
                    m_thread.assert_called_once()
                    win._on_search_detail_loaded(win._search_detail_seq, srch.AppDetails(pkg_kind="deb", package="vlc", error="offline"))
                self.assertEqual(win.search_detail_action_btn.get_label(), gui._("Uninstall"))
                self.assertTrue(win.search_detail_error_card.get_visible())
                with mock.patch.object(win, "_open_installed_remove_dialog") as m_rm:
                    win._on_search_detail_action_clicked(win.search_detail_action_btn)
                    m_rm.assert_called_once()
                    self.assertEqual(m_rm.call_args.args[0][0].package, "vlc")

                # Cached SearchResult.cached_details opens instantaneously with zero background thread
                instant_snap = srch.SearchResult(
                    pkg_kind="snap",
                    package="instant-app",
                    name="Instant",
                    summary="Instant app",
                    cached_details=srch.AppDetails(
                        pkg_kind="snap",
                        package="instant-app",
                        summary="Instant app",
                        description="Ready immediately.",
                        version="1.0",
                    ),
                )
                with mock.patch.object(gui.threading, "Thread") as m_thread:
                    win._open_search_detail(instant_snap)
                    # Cached details render immediately without a metadata fetch thread
                    meta_calls = [c for c in m_thread.call_args_list if "snap_ss_worker" not in repr(c)]
                    self.assertEqual(meta_calls, [])
                self.assertEqual(win.stack.get_visible_child_name(), "search_detail")
                self.assertFalse(win.search_detail_loading_box.get_visible())
                self.assertTrue(win.search_detail_desc_group.get_visible())
                win._on_search_detail_back_clicked(None)

                # Back returns cleanly to search results
                win._on_search_detail_back_clicked(None)
                self.assertEqual(win.stack.get_visible_child_name(), "search")
                self.assertFalse(win._standalone_installer)
                self.assertTrue(win.split_view.get_show_sidebar())
                self.assertTrue(win.search_results_list.get_visible())

                # Installed list rows reuse the detail page (AppImage local-only + Flatpak origin fallback + auto-return after uninstall)
                ai_app = gui.InstalledDesktopApp(
                    package="obsidian.appimage",
                    app_name="Obsidian",
                    desktop_names=["Obsidian", "Obsidian Safe"],
                    icon_value="obsidian",
                    version="1.8.0",
                    arch="x86_64",
                    summary="Knowledge base",
                    installed_size_bytes=120 * 1024 * 1024,
                    installed_size="120.0 MB",
                    origin_kind="local",
                    origin_detail="/home/demo/Applications",
                    is_manual=True,
                    pkg_kind="appimage",
                    appimage_path="/home/demo/Applications/Obsidian.AppImage",
                )
                fp_user_app = gui.InstalledDesktopApp(
                    package="org.gnome.Calculator",
                    app_name="Calculator",
                    desktop_names=["Calculator"],
                    icon_value="org.gnome.Calculator",
                    version="49.1",
                    arch="x86_64",
                    summary="Calc",
                    installed_size_bytes=5 * 1024 * 1024,
                    installed_size="5.0 MB",
                    origin_kind="flatpak",
                    origin_detail="user",
                    is_manual=True,
                    pkg_kind="flatpak",
                )
                win._apply_installed_apps([ai_app, fp_user_app], gui._installed_cache_lang_key(win._installed_scan_lang()))
                win._on_open_installed_clicked(None)
                clear_icon = win.installed_search_entry.get_last_child()
                if isinstance(clear_icon, Gtk.Image):
                    self.assertEqual(clear_icon.get_icon_name(), "window-close-symbolic")
                inst_row = win._installed_rows[gui._app_uid(ai_app)]
                self.assertTrue(inst_row.get_activatable())

                with mock.patch.object(gui.threading, "Thread") as m_thread:
                    win._open_installed_detail(ai_app)
                    m_thread.assert_not_called()
                self.assertEqual(win.stack.get_visible_child_name(), "search_detail")
                self.assertIs(win.sidebar_list.get_selected_row(), win.sidebar_rows["installed"])
                self.assertFalse(win.search_detail_loading_box.get_visible())
                self.assertEqual(win.search_detail_action_btn.get_label(), gui._("Uninstall"))
                self.assertTrue(win.search_detail_row_path.get_visible())
                self.assertTrue(win.search_detail_row_shortcuts.get_visible())
                self.assertEqual(win.search_detail_row_source.get_subtitle(), gui._("Local"))

                with mock.patch.object(win, "_open_installed_remove_dialog") as m_rm:
                    win._on_search_detail_action_clicked(win.search_detail_action_btn)
                    m_rm.assert_called_once_with([ai_app])

                # Language switch keeps detail page opened from installed and keeps installed list populated on back
                win._rebuild_ui_preserving_state()
                while GLib.MainContext.default().pending():
                    GLib.MainContext.default().iteration(False)
                self.assertEqual(win.stack.get_visible_child_name(), "search_detail")
                self.assertIs(win.sidebar_list.get_selected_row(), win.sidebar_rows["installed"])
                self.assertTrue(win.search_detail_row_path.get_visible())
                self.assertIn(gui._app_uid(ai_app), win._installed_rows)

                # Uninstalling while viewing installed detail navigates back to installed list
                win._apply_installed_apps([fp_user_app], gui._installed_cache_lang_key(win._installed_scan_lang()))
                self.assertEqual(win.stack.get_visible_child_name(), "installed")
                self.assertIsNone(win._search_detail_item)

                # Installed Flatpak with origin_detail="user" must not pass "user" as remote name
                with mock.patch.object(gui.threading, "Thread") as m_thread:
                    win._open_installed_detail(fp_user_app)
                    m_thread.assert_called_once()
                    self.assertEqual(win._search_detail_item.origin, "")
                # Offline fallback still keeps installed size/version visible
                win._on_search_detail_loaded(
                    win._search_detail_seq,
                    srch.AppDetails(pkg_kind="flatpak", package="org.gnome.Calculator", error="offline"),
                )
                self.assertTrue(win.search_detail_error_card.get_visible())
                self.assertTrue(win.search_detail_row_version.get_visible())
                self.assertTrue(win.search_detail_row_size.get_visible())
                win._on_search_detail_back_clicked(None)
                self.assertEqual(win.stack.get_visible_child_name(), "installed")

                # Event-driven background scan waits for visible rows & icons (no hardcoded timeout)
                kicked: list[bool] = []
                win._installed_load_seq += 1
                win._pending_installed_scan_seq = win._installed_load_seq
                win._pending_installed_scan_cb = lambda: kicked.append(True)
                win._deferred_visible_count = 1
                win._pending_installed_icon_count = 0
                win._maybe_start_pending_installed_scan()
                self.assertIsNotNone(win._pending_installed_scan_cb)
                self.assertEqual(kicked, [])
                win._deferred_visible_count = 0
                win._pending_installed_icon_count = 2
                win._maybe_start_pending_installed_scan()
                self.assertIsNotNone(win._pending_installed_scan_cb)
                self.assertEqual(kicked, [])
                win._pending_installed_icon_count = 0
                with mock.patch.object(gui.GLib, "timeout_add") as m_timeout:
                    win._maybe_start_pending_installed_scan()
                    m_timeout.assert_not_called()
                self.assertIsNone(win._pending_installed_scan_cb)
                while GLib.MainContext.default().pending():
                    GLib.MainContext.default().iteration(False)
                self.assertEqual(kicked, [True])

                # Fast local installed detail paths: dpkg-query -s batch & local snap.yaml
                dpkg_stanzas = (
                    "Package: demo-deb\n"
                    "Status: install ok installed\n"
                    "Version: 1.2.3-1\n"
                    "Architecture: amd64\n"
                    "Installed-Size: 2048\n"
                    "Maintainer: Demo <demo@example.com>\n"
                    "Homepage: https://example.com/demo\n"
                    "Description: Demo summary\n"
                    " Line one.\n"
                    " .\n"
                    " Line two.\n\n"
                    "Package: removed-deb\n"
                    "Status: deinstall ok config-files\n"
                    "Version: 0.9.0\n"
                )
                with (
                    mock.patch.object(srch.shutil, "which", return_value="/usr/bin/dpkg-query"),
                    mock.patch.object(
                        srch.subprocess,
                        "run",
                        return_value=subprocess.CompletedProcess(["dpkg-query"], 0, stdout=dpkg_stanzas, stderr=""),
                    ) as m_dpkg,
                ):
                    deb_batch = srch.fetch_installed_deb_details_batch(["demo-deb", "removed-deb"])
                    self.assertEqual(list(deb_batch), ["demo-deb"])
                    self.assertEqual(deb_batch["demo-deb"].maintainer, "Demo <demo@example.com>")
                    self.assertEqual(deb_batch["demo-deb"].installed_size, "2.0 MB")
                    self.assertEqual(deb_batch["demo-deb"].homepage, "https://example.com/demo")
                    pref = srch.fetch_app_details(
                        srch.SearchResult(pkg_kind="deb", package="demo-deb", name="Demo"),
                        prefer_local=True,
                    )
                    self.assertEqual(pref.version, "1.2.3-1")
                    self.assertEqual(m_dpkg.call_args[0][0][:2], ["dpkg-query", "-s"])

                snap_root = tmp / "snap"
                snap_meta = snap_root / "demo-snap" / "current" / "meta"
                snap_meta.mkdir(parents=True)
                (snap_meta / "snap.yaml").write_text(
                    "name: demo-snap\n"
                    "version: '2.4.0'\n"
                    "summary: Local Snap Summary\n"
                    "description: |\n"
                    "  Line A.\n\n"
                    "  Line B.\n"
                    "license: MIT\n"
                    "confinement: classic\n"
                    "architectures:\n"
                    "- amd64\n",
                    encoding="utf-8",
                )
                local_snap = srch.lookup_local_snap_details("demo-snap", snap_root=str(snap_root))
                assert local_snap is not None
                self.assertEqual(local_snap.version, "2.4.0")
                self.assertEqual(local_snap.arch, "amd64")
                self.assertEqual(local_snap.license, "MIT")
                self.assertEqual(local_snap.confinement, "classic")
                self.assertIn("Line A.\n\nLine B.", local_snap.description)

                snap_app = gui.InstalledDesktopApp(
                    package="demo-snap",
                    app_name="Demo Snap",
                    desktop_names=["Demo Snap"],
                    icon_value="demo-snap",
                    version="2.4.0",
                    arch="amd64",
                    summary="Local Snap Summary",
                    installed_size_bytes=None,
                    installed_size=gui._("Unknown"),
                    origin_kind="snap",
                    origin_detail="demo-pub",
                    is_manual=True,
                    pkg_kind="snap",
                )
                with (
                    mock.patch.object(srch, "lookup_local_snap_details", return_value=local_snap),
                    mock.patch.object(gui.threading, "Thread") as m_snap_thread,
                ):
                    win._open_installed_detail(snap_app)
                    self.assertGreaterEqual(m_snap_thread.call_count, 1)
                self.assertFalse(win.search_detail_loading_box.get_visible())
                self.assertTrue(win.search_detail_warning_card.get_visible())
                self.assertTrue(win.search_detail_desc_group.get_visible())
                self.assertEqual(win.search_detail_row_license.get_subtitle(), "MIT")

                # Screenshot carousel renders single centered image; buttons & dots appear with 2+ slides
                sample_png = tmp / "shot.png"
                pb = gui._get_gdk_pixbuf().Pixbuf.new(gui._get_gdk_pixbuf().Colorspace.RGB, False, 8, 64, 36)
                pb.fill(0x3584E4FF)
                pb.savev(str(sample_png), "png", [], [])
                win.search_detail_screenshots_box.set_visible(False)
                self.assertFalse(win._append_screenshot_thumb(win._search_detail_seq, str(sample_png), ""))
                self.assertTrue(win.search_detail_screenshots_box.get_visible())
                self.assertEqual(len(win._search_detail_ss_slides), 1)
                self.assertFalse(win.search_detail_ss_prev_btn.get_visible())
                self.assertFalse(win.search_detail_ss_next_btn.get_visible())
                self.assertFalse(win.search_detail_ss_dots.get_visible())
                self.assertFalse(win._append_screenshot_thumb(win._search_detail_seq, str(sample_png), ""))
                self.assertEqual(len(win._search_detail_ss_slides), 2)
                self.assertTrue(win.search_detail_ss_prev_btn.get_visible())
                self.assertTrue(win.search_detail_ss_next_btn.get_visible())
                self.assertTrue(win.search_detail_ss_dots.get_visible())
                self.assertFalse(win.search_detail_ss_prev_btn.get_sensitive())
                self.assertTrue(win.search_detail_ss_next_btn.get_sensitive())
                self.assertTrue(win._search_detail_ss_dot_btns[0].has_css_class("active"))
                self.assertFalse(win._search_detail_ss_dot_btns[1].has_css_class("active"))
                win._scroll_screenshots_by(1)
                self.assertTrue(win.search_detail_ss_prev_btn.get_sensitive())
                self.assertFalse(win.search_detail_ss_next_btn.get_sensitive())
                self.assertFalse(win._search_detail_ss_dot_btns[0].has_css_class("active"))
                self.assertTrue(win._search_detail_ss_dot_btns[1].has_css_class("active"))
                win._scroll_screenshots_by(-1)
                self.assertFalse(win.search_detail_ss_prev_btn.get_sensitive())
                self.assertTrue(win.search_detail_ss_next_btn.get_sensitive())
                win._on_search_detail_back_clicked(None)
                self.assertFalse(win.search_detail_screenshots_box.get_visible())
                self.assertEqual(len(win._search_detail_ss_slides), 0)
                self.assertFalse(win.search_detail_ss_prev_btn.get_visible())
                self.assertFalse(win.search_detail_ss_next_btn.get_visible())
                self.assertFalse(win.search_detail_ss_dots.get_visible())
                self.assertEqual(win._search_detail_screenshots_loaded, [])

                # Placeholder shows while uncached screenshots download; collapses if 0 succeed
                win._search_detail_seq += 1
                fp_uncached = srch.SearchResult(
                    pkg_kind="flatpak",
                    package="org.example.Shots",
                    name="Shots",
                    origin="flathub",
                    cached_details=srch.AppDetails(
                        pkg_kind="flatpak",
                        package="org.example.Shots",
                        screenshots=[("https://dl.flathub.org/x/missing.png", "https://dl.flathub.org/x/orig.png")],
                    ),
                )
                with (
                    mock.patch.object(srch, "screenshot_cache_path", return_value=tmp / "nope.png"),
                    mock.patch.object(gui.threading, "Thread") as m_dl,
                ):
                    win._open_search_detail(fp_uncached)
                    m_dl.assert_called_once()
                self.assertTrue(win.search_detail_screenshots_box.get_visible())
                self.assertTrue(win.search_detail_ss_placeholder.get_visible())
                self.assertFalse(win.search_detail_ss_row.get_visible())
                win._finish_screenshots_load(win._search_detail_seq)
                self.assertFalse(win.search_detail_screenshots_box.get_visible())
                self.assertFalse(win.search_detail_ss_placeholder.get_visible())

                # Disk-cached screenshot renders immediately on frame 1 with zero placeholder flash
                win._search_detail_seq += 1
                with (
                    mock.patch.object(srch, "screenshot_cache_path", return_value=sample_png),
                    mock.patch.object(gui.threading, "Thread") as m_dl2,
                ):
                    win._open_search_detail(fp_uncached)
                    m_dl2.assert_not_called()
                self.assertTrue(win.search_detail_screenshots_box.get_visible())
                self.assertFalse(win.search_detail_ss_placeholder.get_visible())
                self.assertTrue(win.search_detail_ss_row.get_visible())
                self.assertEqual(len(win._search_detail_ss_slides), 1)
                win._on_search_detail_back_clicked(None)

                # Prewarm caps at first 8 Flatpak/Snap items and runs in one worker thread
                many_items = [
                    srch.SearchResult(pkg_kind="flatpak", package=f"org.demo.App{i}", name=f"App {i}", origin="flathub")
                    for i in range(12)
                ]
                with mock.patch.object(gui.threading, "Thread") as m_pw:
                    win._prewarm_search_screenshots(win._search_seq, many_items)
                    m_pw.assert_called_once()
            except BaseException as exc:  # pragma: no cover  # noqa: BLE001
                errors.append(exc)
            finally:
                app.quit()

        app.connect("activate", on_activate)
        try:
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp / "cache")}),
                mock.patch.object(gui, "_settings_path", return_value=tmp / "settings.json"),
                mock.patch.object(gui, "_default_prompt_skip_path", return_value=tmp / "skip"),
                mock.patch.object(gui, "_installed_apps_cache_path", return_value=tmp / "cache.json"),
            ):
                rc = app.run(["apppilot"])
        finally:
            gui.set_language()
            tmp_obj.cleanup()
        self.assertEqual(rc, 0)
        if errors:
            raise errors[0]

    def test_root_helper_cancel_paths(self) -> None:
        helper_mod = _load_script("apppilot_root_helper_cancel_test", HELPER_PATH)
        # 1. Multi-step update-install aborts before step 2 when cancel arrived during step 1.
        with tempfile.TemporaryDirectory() as td:
            deb = Path(td) / "demo.deb"
            deb.write_bytes(b"fake")
            cmds: list[list[str]] = []

            def fake_run_cmd(cmd_args, env, use_status_fd=True):
                cmds.append(list(cmd_args))
                helper_mod._request_stop()
                return 0, ""

            helper_mod._STOP_REQUESTED = False
            with (
                mock.patch.object(helper_mod, "run_cmd", side_effect=fake_run_cmd),
                mock.patch.object(helper_mod, "emit"),
                mock.patch.object(helper_mod, "emit_diagnostics"),
                mock.patch.object(sys, "argv", ["apppilot-root-helper", "update-install", str(deb)]),
            ):
                rc = helper_mod.main()
            self.assertEqual(rc, 130)
            self.assertEqual(cmds, [["apt-get", "update"]])
            helper_mod._STOP_REQUESTED = False

        # 2. run_pipe_cmd observes {"type": "cancel"} on stdin and terminates a running child.
        r_fd, w_fd = os.pipe()
        try:
            os.write(w_fd, (json.dumps({"type": "cancel"}) + "\n").encode("utf-8"))
            os.close(w_fd)
            w_fd = -1
            helper_mod._STOP_REQUESTED = False
            t0 = time.monotonic()
            with (
                os.fdopen(r_fd, "r", encoding="utf-8") as fake_stdin,
                mock.patch.object(sys, "stdin", fake_stdin),
                mock.patch.object(helper_mod, "emit"),
            ):
                r_fd = -1
                rc, _tail = helper_mod.run_pipe_cmd(
                    [sys.executable, "-c", "import time; time.sleep(10)"],
                    os.environ.copy(),
                )
            elapsed = time.monotonic() - t0
            self.assertNotEqual(rc, 0)
            self.assertLess(elapsed, 3.0)
            self.assertTrue(helper_mod._STOP_REQUESTED)
            helper_mod._STOP_REQUESTED = False
        finally:
            if r_fd >= 0:
                os.close(r_fd)
            if w_fd >= 0:
                os.close(w_fd)


class TestGitHubReleases(unittest.TestCase):
    def test_parse_github_repo_input(self) -> None:
        import apppilot_updates as upd

        self.assertEqual(upd.parse_github_repo_input("komi-store/komi-store"), "komi-store/komi-store")
        self.assertEqual(upd.parse_github_repo_input("owner/repo.git"), "owner/repo")
        self.assertEqual(upd.parse_github_repo_input("https://github.com/owner/repo"), "owner/repo")
        self.assertEqual(upd.parse_github_repo_input("https://github.com/owner/repo/releases/latest"), "owner/repo")
        self.assertEqual(upd.parse_github_repo_input("https://github.com/owner/repo/releases/tag/v1.2.3"), "owner/repo")
        self.assertEqual(upd.parse_github_repo_input("github.com/Foo/Bar/releases"), "Foo/Bar")
        self.assertEqual(upd.parse_github_repo_input("git@github.com:komi-store/komi-store.git"), "komi-store/komi-store")
        self.assertEqual(upd.parse_github_repo_input("git@github.com:owner/repo"), "owner/repo")
        self.assertEqual(upd.parse_github_repo_input("ssh://git@github.com/owner/repo.git"), "owner/repo")
        self.assertEqual(upd.parse_github_repo_input("ssh://git@github.com:22/owner/repo"), "owner/repo")
        self.assertEqual(upd.parse_github_repo_input("git@gitlab.com:owner/repo.git"), "")
        self.assertEqual(upd.parse_github_repo_input("ssh://git@github.com/owner/repo/extra"), "")
        self.assertEqual(upd.parse_github_repo_input("clash"), "")
        self.assertEqual(upd.parse_github_repo_input("code editor"), "")
        self.assertEqual(upd.parse_github_repo_input("https://gitlab.com/owner/repo"), "")
        self.assertEqual(upd.parse_github_repo_input("https://github.com/owner/repo/issues"), "")
        self.assertEqual(upd.parse_github_repo_input("owner/.."), "")

    def test_select_github_release_assets(self) -> None:
        import apppilot_updates as upd

        raw = [
            {"name": "app-1.0-arm64.deb", "browser_download_url": "https://example.com/arm64.deb", "size": 100},
            {"name": "app-1.0-amd64.deb", "browser_download_url": "https://example.com/amd64.deb", "size": 200},
            {"name": "app-1.0-x86_64.AppImage", "browser_download_url": "https://example.com/x64.AppImage", "size": 300},
            {"name": "app-1.0-x86_64.AppImage.zsync", "browser_download_url": "https://example.com/x64.zsync", "size": 10},
            {"name": "app-1.0.exe", "browser_download_url": "https://example.com/app.exe", "size": 400},
            {"name": "app-1.0-amd64.deb", "browser_download_url": "http://example.com/insecure.deb", "size": 50},
        ]
        x64 = upd.select_github_release_assets(raw, arch="x86_64")
        self.assertEqual([a.name for a in x64], ["app-1.0-amd64.deb", "app-1.0-x86_64.AppImage"])
        self.assertEqual(x64[0].kind, "deb")
        self.assertEqual(x64[1].kind, "appimage")
        arm = upd.select_github_release_assets(raw, arch="aarch64")
        self.assertEqual([a.name for a in arm], ["app-1.0-arm64.deb"])

        # Distro-pinned variants collapse cleanly to best match per format (with fallback if only pinned exists)
        komi_raw = [
            {"name": "komi-store_1.9.4-1.9.4_amd64.deb", "browser_download_url": "https://example.com/a.deb", "size": 100},
            {"name": "komi-store_1.9.4-1.9.4_amd64-debian12.deb", "browser_download_url": "https://example.com/b.deb", "size": 101},
            {"name": "Komi-Store-x86_64.AppImage", "browser_download_url": "https://example.com/c.AppImage", "size": 200},
        ]
        on_ubuntu = upd.select_github_release_assets(komi_raw, arch="x86_64", distro=("ubuntu", "24.04"))
        self.assertEqual([a.name for a in on_ubuntu], ["komi-store_1.9.4-1.9.4_amd64.deb", "Komi-Store-x86_64.AppImage"])
        on_deb12 = upd.select_github_release_assets(komi_raw, arch="x86_64", distro=("debian", "12"))
        self.assertEqual([a.name for a in on_deb12], ["komi-store_1.9.4-1.9.4_amd64-debian12.deb", "Komi-Store-x86_64.AppImage"])
        only_deb12 = upd.select_github_release_assets(komi_raw[1:2], arch="x86_64", distro=("ubuntu", "24.04"))
        self.assertEqual([a.name for a in only_deb12], ["komi-store_1.9.4-1.9.4_amd64-debian12.deb"])

    def test_fetch_download_bindings_and_updates(self) -> None:
        import email.message
        import io
        import urllib.error

        import apppilot_updates as upd

        # 200 response parses release & ETag
        payload = json.dumps(
            {
                "tag_name": "v2.0.0",
                "name": "Demo 2.0",
                "body": "Release notes.",
                "html_url": "https://github.com/acme/demo/releases/tag/v2.0.0",
                "assets": [
                    {
                        "name": "demo-amd64.deb",
                        "browser_download_url": "https://github.com/acme/demo/releases/download/v2.0.0/demo-amd64.deb",
                        "size": 1024,
                    }
                ],
            }
        ).encode("utf-8")

        class _FakeResp:
            def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
                self._buf = io.BytesIO(body)
                self.status = status
                self.headers = headers or {}

            def read(self, n: int = -1) -> bytes:
                return self._buf.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        with mock.patch.object(
            upd, "_open_https_strict", return_value=_FakeResp(payload, 200, {"ETag": '"etag-1"'})
        ):
            rel, err = upd.fetch_github_latest_release("acme/demo", arch="x86_64")
        self.assertEqual(err, "")
        self.assertIsNotNone(rel)
        assert rel is not None
        self.assertEqual(rel.version, "2.0.0")
        self.assertEqual(rel.etag, '"etag-1"')
        self.assertEqual(len(rel.assets), 1)

        # 304 returns cached release without failing
        cached_dict = upd._release_to_cache_dict(rel)
        err_304 = urllib.error.HTTPError("https://api.github.com", 304, "Not Modified", email.message.Message(), None)
        with mock.patch.object(upd, "_open_https_strict", side_effect=err_304):
            rel304, err = upd.fetch_github_latest_release(
                "acme/demo", etag='"etag-1"', cached_release=cached_dict, arch="x86_64"
            )
        self.assertEqual(err, "")
        self.assertIsNotNone(rel304)
        assert rel304 is not None
        self.assertEqual(rel304.version, "2.0.0")

        # 403 rate limit reports friendly error
        hdrs = email.message.Message()
        hdrs["X-RateLimit-Remaining"] = "0"
        err_403 = urllib.error.HTTPError("https://api.github.com", 403, "Forbidden", hdrs, None)
        with mock.patch.object(upd, "_open_https_strict", side_effect=err_403):
            rel403, err = upd.fetch_github_latest_release("acme/demo")
        self.assertIsNone(rel403)
        self.assertEqual(err, upd._("GitHub API rate limit reached; please try again later"))

        # download_github_asset validates HTTPS and .deb magic bytes
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            ok, msg = upd.download_github_asset("http://example.com/a.deb", dest, "a.deb", kind="deb")
            self.assertFalse(ok)
            self.assertEqual(msg, upd._("Refusing non-HTTPS download URL"))
            with mock.patch.object(
                upd, "_open_https_strict", return_value=_FakeResp(b"not-a-deb-payload-at-all", 200)
            ):
                ok, msg = upd.download_github_asset("https://example.com/a.deb", dest, "a.deb", kind="deb")
            self.assertFalse(ok)
            self.assertEqual(msg, upd._("Downloaded file is not a valid .deb package"))
            class _LenResp(_FakeResp):
                def __init__(self, body: bytes, status: int = 200) -> None:
                    super().__init__(body, status)
                    self.headers = {"Content-Length": str(len(body))}

            valid_deb = b"!<arch>\n" + b"0" * 32
            dl_events: list[tuple[float | None, str]] = []
            with mock.patch.object(upd, "_open_https_strict", return_value=_LenResp(valid_deb, 200)):
                ok, out_path = upd.download_github_asset(
                    "https://example.com/a.deb",
                    dest,
                    "a.deb",
                    kind="deb",
                    progress_cb=lambda f, t: dl_events.append((f, t)),
                )
            self.assertTrue(ok)
            self.assertTrue(Path(out_path).is_file())
            self.assertTrue(dl_events)
            self.assertAlmostEqual(dl_events[-1][0] or 0.0, 0.99, places=2)
            self.assertIn("40 B / 40 B", dl_events[-1][1])

            class _NoLenResp(_FakeResp):
                def __init__(self, body: bytes, status: int = 200) -> None:
                    super().__init__(body, status)
                    self.headers = {}

            dl_nolen: list[tuple[float | None, str]] = []
            with mock.patch.object(upd, "_open_https_strict", return_value=_NoLenResp(valid_deb, 200)):
                ok, out_path = upd.download_github_asset(
                    "https://example.com/a.deb",
                    dest,
                    "a.deb",
                    kind="deb",
                    progress_cb=lambda f, t: dl_nolen.append((f, t)),
                )
            self.assertTrue(ok)
            self.assertTrue(dl_nolen)
            self.assertIsNone(dl_nolen[0][0])
            self.assertIn("40 B", dl_nolen[0][1])

            # Bindings store + discover_github_updates + is_runtime_or_system_update
            cfg_file = dest / "github_sources.json"
            with mock.patch.object(upd, "github_sources_path", return_value=cfg_file):
                upd.upsert_github_binding(
                    upd.GitHubBinding(
                        repo="acme/demo",
                        asset_kind="deb",
                        package="demo",
                        app_name="Demo",
                        version="1.0.0",
                    )
                )
                found = upd.get_github_binding_for_app("deb", "demo")
                self.assertIsNotNone(found)
                assert found is not None
                self.assertEqual(found.repo, "acme/demo")
                with mock.patch.object(upd, "fetch_github_latest_release", return_value=(rel, "")):
                    items, gh_err = upd.discover_github_updates(arch="x86_64")
                self.assertEqual(gh_err, "")
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0].pkg_kind, "github")
                self.assertTrue(items[0].is_app)
                self.assertFalse(upd.is_runtime_or_system_update(items[0]))
                self.assertEqual(items[0].current_version, "1.0.0")
                self.assertEqual(items[0].new_version, "2.0.0")

                # 404 backoff skips repeat network calls until force_refresh or backoff expiry, then resets on recovery.
                nf_msg = upd._github_not_found_msg()
                with (
                    mock.patch.object(upd, "fetch_github_latest_tag_redirect", return_value=("", "error")),
                    mock.patch.object(upd, "fetch_github_latest_release", return_value=(None, nf_msg)) as m_fetch,
                ):
                    items, gh_err = upd.discover_github_updates(arch="x86_64")
                    self.assertEqual(items, [])
                    self.assertIn("acme/demo", gh_err)
                    self.assertIn(nf_msg, gh_err)
                    self.assertEqual(m_fetch.call_count, 1)
                saved = upd.get_github_binding_for_app("deb", "demo")
                assert saved is not None
                self.assertEqual(saved.not_found_count, 1)
                self.assertGreater(saved.next_check_after, 0.0)

                with mock.patch.object(upd, "fetch_github_latest_release", return_value=(None, nf_msg)) as m_fetch:
                    items, gh_err = upd.discover_github_updates(arch="x86_64")
                    self.assertEqual(items, [])
                    self.assertIn("acme/demo", gh_err)
                    self.assertEqual(m_fetch.call_count, 0)

                with mock.patch.object(upd, "fetch_github_latest_release", return_value=(rel, "")) as m_fetch:
                    items, gh_err = upd.discover_github_updates(arch="x86_64", force_refresh=True)
                    self.assertEqual(gh_err, "")
                    self.assertEqual(len(items), 1)
                    self.assertEqual(m_fetch.call_count, 1)
                recovered = upd.get_github_binding_for_app("deb", "demo")
                assert recovered is not None
                self.assertEqual(recovered.not_found_count, 0)
                self.assertEqual(recovered.next_check_after, 0.0)

                # Zero-quota HEAD redirect pre-check skips API call when cached tag matches remote.
                with (
                    mock.patch.object(upd, "fetch_github_latest_tag_redirect", return_value=(rel.tag_name, "ok")) as m_redir,
                    mock.patch.object(upd, "fetch_github_latest_release") as m_fetch,
                ):
                    upd.upsert_github_binding(
                        upd.GitHubBinding(
                            repo="acme/demo",
                            asset_kind="deb",
                            package="demo",
                            app_name="Demo",
                            version="1.0.0",
                            asset_name="demo_1.0.0_amd64.deb",
                            etag='"etag-1"',
                            cached_release=upd._release_to_cache_dict(rel),
                        )
                    )
                    items, gh_err = upd.discover_github_updates(arch="x86_64")
                    self.assertEqual(gh_err, "")
                    self.assertEqual(len(items), 1)
                    self.assertEqual(m_redir.call_count, 1)
                    self.assertEqual(m_fetch.call_count, 0)

                # Redirect 404 feeds 404 backoff without touching api.github.com.
                with (
                    mock.patch.object(upd, "fetch_github_latest_tag_redirect", return_value=("", "not_found")) as m_redir,
                    mock.patch.object(upd, "fetch_github_latest_release") as m_fetch,
                ):
                    items, gh_err = upd.discover_github_updates(arch="x86_64")
                    self.assertEqual(items, [])
                    self.assertIn(nf_msg, gh_err)
                    self.assertEqual(m_redir.call_count, 1)
                    self.assertEqual(m_fetch.call_count, 0)

                # Stale cache with shields.io download badges and empty asset_downloads bypasses ETag once.
                stale_cache = upd._release_to_cache_dict(rel)
                stale_cache["body"] = "![dl](https://img.shields.io/github/downloads/acme/demo/v2/a.deb)"
                stale_cache["asset_downloads"] = {}
                recovered.etag = '"stale-etag"'
                recovered.cached_release = stale_cache
                upd.upsert_github_binding(recovered)
                with mock.patch.object(upd, "fetch_github_latest_release", return_value=(rel, "")) as m_fetch:
                    upd.discover_github_updates(arch="x86_64")
                    self.assertEqual(m_fetch.call_count, 1)
                    self.assertEqual(m_fetch.call_args.kwargs.get("etag"), "")

                # Startup update check timestamp helper & redirect parser
                import email.message
                import urllib.error
                import urllib.request

                hdrs302 = email.message.Message()
                hdrs302["Location"] = "https://github.com/acme/demo/releases/tag/v2.0.0"
                err302 = urllib.error.HTTPError("https://github.com/acme/demo/releases/latest", 302, "Found", hdrs302, None)
                fake_opener = mock.Mock()
                fake_opener.open.side_effect = err302
                with mock.patch.object(urllib.request, "build_opener", return_value=fake_opener):
                    self.assertEqual(upd.fetch_github_latest_tag_redirect("acme/demo"), ("v2.0.0", "ok"))
                err404_redir = urllib.error.HTTPError("https://github.com/acme/demo/releases/latest", 404, "Not Found", email.message.Message(), None)
                fake_opener.open.side_effect = err404_redir
                with mock.patch.object(urllib.request, "build_opener", return_value=fake_opener):
                    self.assertEqual(upd.fetch_github_latest_tag_redirect("acme/demo"), ("", "not_found"))
                with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(dest)}):
                    self.assertEqual(upd.load_cached_updates_updated_at(), 0.0)
                    upd.save_notified_fingerprint("", count=0, items=[])
                    self.assertGreater(upd.load_cached_updates_updated_at(), 0.0)

                upd.remove_github_binding("acme/demo")
                self.assertIsNone(upd.get_github_binding_for_app("deb", "demo"))

    def test_github_local_installed_candidates_and_matching(self) -> None:
        import apppilot_updates as upd
        import gi

        self.assertIn("clash-of-rust", upd.github_asset_candidate_names("clash-of-rust_0.7.5_amd64.deb", "f021/clash-of-rust"))
        self.assertIn("apppilot", upd.github_asset_candidate_names("AppPilot-0.7.6-x86_64.AppImage", "jiujiujiur0000/AppPilot"))
        self.assertIn("my-tool", upd.github_asset_candidate_names("my-tool-linux-amd64.deb", "org/my-tool"))
        # Subpackage assets (<repo>-<suffix>) must not fall back to the repo name when siblings exist,
        # while a sole asset of its kind (e.g. opencode-desktop-linux-amd64.deb) may fall back to the repo name.
        self.assertNotIn("kiri", upd.github_asset_candidate_names("kiri-lite_0.3.4_amd64.deb", "org/kiri"))
        self.assertNotIn("kiri", upd.github_asset_candidate_names("kiri-ui_0.3.4_amd64.deb", "org/kiri"))
        self.assertIn("kiri-ui", upd.github_asset_candidate_names("kiri-ui_0.3.4_amd64.deb", "org/kiri"))
        self.assertIn("kiri", upd.github_asset_candidate_names("kiri_0.3.4_amd64.deb", "org/kiri"))
        self.assertIn(
            "opencode",
            upd.github_asset_candidate_names(
                "opencode-desktop-linux-amd64.deb", "anomalyco/opencode", allow_repo_fallback=True
            ),
        )
        # Binding asset selection prefers exact asset_name/package stem; companion deb picks installed older siblings only.
        a_kiri = upd.GitHubAsset("kiri_0.3.4_amd64.deb", "https://example.com/kiri.deb", "deb")
        a_ui = upd.GitHubAsset("kiri-ui_0.3.4_amd64.deb", "https://example.com/kiri-ui.deb", "deb")
        a_lite = upd.GitHubAsset("kiri-lite_0.3.4_amd64.deb", "https://example.com/kiri-lite.deb", "deb")
        rel_kiri = upd.GitHubRelease(
            repo="org/kiri",
            tag_name="v0.3.4",
            version="0.3.4",
            name="Kiri",
            body="",
            html_url="https://github.com/org/kiri/releases/tag/v0.3.4",
            assets=[a_kiri, a_ui, a_lite],
        )
        b_ui = upd.GitHubBinding(repo="org/kiri", asset_kind="deb", package="kiri-ui", app_name="Kiri", version="0.3.3", asset_name="kiri-ui_0.3.3_amd64.deb")
        self.assertIs(upd.match_github_asset_for_binding(rel_kiri, b_ui), a_ui)
        comps = upd.select_github_companion_debs(
            rel_kiri,
            a_ui,
            installed_versions={"kiri": ("0.3.3", "amd64")},
        )
        self.assertEqual([a.name for a in comps], ["kiri_0.3.4_amd64.deb"])
        # Debian packaging revisions (-1.9.4, -1, epoch) are not prereleases
        self.assertFalse(upd.is_version_newer("1.9.4", "1.9.4-1.9.4"))
        self.assertFalse(upd.is_version_newer("1.9.4", "1.9.4-1"))
        self.assertFalse(upd.is_version_newer("1.9.4", "1:1.9.4-1"))
        self.assertTrue(upd.is_version_newer("1.9.5", "1.9.4-1.9.4"))
        self.assertTrue(upd.is_version_newer("1.9.4", "1.9.4-rc1"))
        with (
            mock.patch.object(upd.shutil, "which", return_value="/usr/bin/dpkg-query"),
            mock.patch.object(
                upd.subprocess,
                "run",
                return_value=mock.Mock(
                    returncode=0,
                    stdout="komi-store\tii \t1.9.4-1.9.4\tamd64\nother\trc \t1.0\tamd64\n",
                ),
            ),
        ):
            live = upd.query_installed_deb_versions(["komi-store", "other", "BAD!"])
        self.assertEqual(live, {"komi-store": ("1.9.4-1.9.4", "amd64")})

        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return
        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        import apppilot_search as srch
        from gi.repository import Adw  # ty: ignore[missing-module-member]

        tmp_obj = tempfile.TemporaryDirectory()
        tmp = Path(tmp_obj.name)
        app = Adw.Application(application_id=f"dev.apppilot.GhMatch{os.getpid()}")
        errors: list[BaseException] = []

        def on_activate(_app) -> None:
            try:
                win = gui.DebInstallerWindow(app)
                local_deb = gui.InstalledDesktopApp(
                    package="clash-of-rust",
                    app_name="Clash of Rust",
                    desktop_names=["Clash of Rust"],
                    icon_value="clash-of-rust",
                    version="0.7.5",
                    arch="amd64",
                    summary="Proxy client",
                    installed_size_bytes=1024,
                    installed_size="1 KB",
                    origin_kind="local",
                    origin_detail="",
                    is_manual=True,
                    pkg_kind="deb",
                )
                by_key = {("deb", "clash-of-rust"): local_deb}
                rel_same = upd.GitHubRelease(
                    repo="f021/clash-of-rust",
                    tag_name="v0.7.5",
                    version="0.7.5",
                    name="Clash of Rust",
                    body="",
                    html_url="https://github.com/f021/clash-of-rust/releases/tag/v0.7.5",
                    assets=[],
                )
                asset_same = upd.GitHubAsset(
                    name="clash-of-rust_0.7.5_amd64.deb",
                    url="https://github.com/f021/clash-of-rust/releases/download/v0.7.5/clash-of-rust_0.7.5_amd64.deb",
                    kind="deb",
                )
                item = srch.SearchResult(pkg_kind="github", package="f021/clash-of-rust::clash-of-rust_0.7.5_amd64.deb", name=asset_same.name)
                win._github_search_assets[item.package] = (rel_same, asset_same)
                matched, state = win._match_github_item_installed(item, by_key)
                self.assertIs(matched, local_deb)
                self.assertEqual(state, "installed")

                rel_new = upd.GitHubRelease(
                    repo="f021/clash-of-rust",
                    tag_name="v0.8.0",
                    version="0.8.0",
                    name="Clash of Rust",
                    body="",
                    html_url="https://github.com/f021/clash-of-rust/releases/tag/v0.8.0",
                    assets=[],
                )
                win._github_search_assets[item.package] = (rel_new, asset_same)
                matched2, state2 = win._match_github_item_installed(item, by_key)
                self.assertIs(matched2, local_deb)
                self.assertEqual(state2, "update")

                # Detail page offers one-click Link Updates -> Unlink toggle for unbound local matches
                win.installed_apps = [local_deb]
                win._github_search_assets[item.package] = (rel_same, asset_same)
                cfg_file = tmp / "github_sources.json"
                notify_file = tmp / "update_notify_state.json"
                with (
                    mock.patch.object(upd, "github_sources_path", return_value=cfg_file),
                    mock.patch.object(upd, "update_notify_state_path", return_value=notify_file),
                ):
                    win._open_search_detail(item)
                    self.assertTrue(win.search_detail_github_link_btn.get_visible())
                    self.assertFalse(win.search_detail_github_unlink_btn.get_visible())
                    win._on_search_detail_github_link_clicked(win.search_detail_github_link_btn)
                    self.assertFalse(win.search_detail_github_link_btn.get_visible())
                    self.assertTrue(win.search_detail_github_unlink_btn.get_visible())
                    self.assertIsNotNone(upd.get_github_binding_for_app("deb", "clash-of-rust"))

                    # Updates page enrichment resolves GitHub repo binding back to local app icon/name
                    local_deb.icon_value = "clash-of-rust-icon"
                    gh_upd = upd.UpdateItem(
                        pkg_kind="github",
                        package="f021/clash-of-rust",
                        name="f021/clash-of-rust",
                        current_version="0.7.5",
                        new_version="0.8.0",
                        origin="GitHub",
                    )
                    enriched = win._enrich_update_items([gh_upd])
                    self.assertEqual(enriched[0].icon_value, "clash-of-rust-icon")
                    self.assertEqual(enriched[0].name, local_deb.app_name)
                    self.assertTrue(enriched[0].is_app)

                    # Installed page filter matches GitHub SSH/HTTPS/owner/repo URLs & "github" keyword
                    komi_local = gui.InstalledDesktopApp(
                        package="komi-store",
                        app_name="Komi Store",
                        desktop_names=["Komi Store"],
                        icon_value="",
                        version="1.9.4-1.9.4",
                        arch="amd64",
                        summary="",
                        installed_size_bytes=1024,
                        installed_size="1 KB",
                        origin_kind="local",
                        origin_detail="",
                        is_manual=True,
                        pkg_kind="deb",
                    )
                    win.installed_apps = [local_deb, komi_local]
                    win.installed_loaded = True
                    win.installed_filter_mode = "user"
                    win._render_installed_apps()

                    for q in (
                        "git@github.com:f021/clash-of-rust.git",
                        "https://github.com/f021/clash-of-rust/releases",
                        "f021/clash-of-rust",
                        "github",
                    ):
                        win.installed_search_text = q
                        win._refresh_installed_filter_view()
                        self.assertEqual([a.package for a in win._filtered_installed_apps()], ["clash-of-rust"], q)
                        self.assertTrue(win._app_matches_current_filter(local_deb), q)
                        self.assertFalse(win._app_matches_current_filter(komi_local), q)
                        self.assertTrue(win.installed_list.get_visible(), q)
                        self.assertFalse(win.installed_empty_card.get_visible(), q)
                        rows = []
                        child = win.installed_list.get_first_child()
                        while child is not None:
                            rows.append(child)
                            child = child.get_next_sibling()
                        self.assertEqual(
                            [r._apppilot_app.package for r in rows if win._installed_row_matches(r)],  # type: ignore[attr-defined]
                            ["clash-of-rust"],
                            q,
                        )

                    # Bound app is not falsely matched by a different owner's URL with same repo name
                    win.installed_search_text = "git@github.com:other/clash-of-rust.git"
                    win._refresh_installed_filter_view()
                    self.assertEqual(win._filtered_installed_apps(), [])
                    self.assertFalse(win.installed_list.get_visible())
                    self.assertTrue(win.installed_empty_card.get_visible())

                    # Unlinked app is NOT speculatively matched by repo name from a pasted GitHub URL
                    win.installed_search_text = "git@github.com:komi-store/komi-store.git"
                    win._refresh_installed_filter_view()
                    self.assertEqual(win._filtered_installed_apps(), [])
                    self.assertFalse(win.installed_list.get_visible())
                    self.assertTrue(win.installed_empty_card.get_visible())

                    win.installed_search_text = ""
                    win._on_search_detail_github_unlink_clicked(win.search_detail_github_unlink_btn)
                    self.assertTrue(win.search_detail_github_link_btn.get_visible())
                    self.assertFalse(win.search_detail_github_unlink_btn.get_visible())
                    self.assertIsNone(upd.get_github_binding_for_app("deb", "clash-of-rust"))

                    # Binding for a live dpkg package must not be pruned even if absent from apps list
                    upd.upsert_github_binding(
                        upd.GitHubBinding(
                            repo="komi-store/komi-store",
                            asset_kind="deb",
                            package="komi-store",
                            app_name="Komi Store",
                            version="1.9.4-1.9.4",
                            asset_name="komi-store_1.9.4-1.9.4_amd64.deb",
                        )
                    )
                    with (
                        mock.patch.object(gui.GLib, "find_program_in_path", return_value="/usr/bin/dpkg-query"),
                        mock.patch.object(
                            upd,
                            "query_installed_deb_versions",
                            return_value={"komi-store": ("1.9.4-1.9.4", "amd64")},
                        ),
                    ):
                        win._on_installed_apps_loaded(win._installed_load_seq, [local_deb])
                    self.assertIsNotNone(upd.get_github_binding_for_app("deb", "komi-store"))

                    # Local .deb with a GitHub Homepage shows one-click Link button; system APT .deb does NOT.
                    win._search_detail_return_page = "installed"
                    win._search_detail_installed_app = local_deb
                    win._search_detail_item = srch.SearchResult(pkg_kind="deb", package="clash-of-rust", name="Clash of Rust")
                    win._search_detail_data = srch.AppDetails(
                        pkg_kind="deb",
                        package="clash-of-rust",
                        homepage="https://github.com/f021/clash-of-rust",
                    )
                    win._render_search_detail()
                    self.assertTrue(win.search_detail_github_link_btn.get_visible())
                    self.assertEqual(win._search_detail_homepage_gh_repo, "f021/clash-of-rust")

                    sys_deb = gui.InstalledDesktopApp(
                        package="cups",
                        app_name="CUPS",
                        desktop_names=["CUPS"],
                        icon_value="printer",
                        version="2.4",
                        arch="amd64",
                        summary="Printing",
                        installed_size_bytes=1024,
                        installed_size="1 KB",
                        origin_kind="system",
                        origin_detail="Ubuntu",
                        is_manual=False,
                        pkg_kind="deb",
                    )
                    win._search_detail_installed_app = sys_deb
                    win._search_detail_item = srch.SearchResult(pkg_kind="deb", package="cups", name="CUPS")
                    win._search_detail_data = srch.AppDetails(
                        pkg_kind="deb",
                        package="cups",
                        homepage="https://github.com/OpenPrinting/cups/",
                    )
                    win._render_search_detail()
                    self.assertFalse(win.search_detail_github_link_btn.get_visible())
                    self.assertEqual(win._search_detail_homepage_gh_repo, "")

                    # Clicking Link on local .deb binds the fetched GitHub release when a .deb asset exists.
                    win._search_detail_installed_app = local_deb
                    win._search_detail_item = srch.SearchResult(pkg_kind="deb", package="clash-of-rust", name="Clash of Rust")
                    win._search_detail_data = srch.AppDetails(
                        pkg_kind="deb",
                        package="clash-of-rust",
                        homepage="https://github.com/f021/clash-of-rust",
                    )
                    win._render_search_detail()
                    rel_bind = upd.GitHubRelease(
                        repo="f021/clash-of-rust",
                        tag_name="v0.7.5",
                        version="0.7.5",
                        name="Clash of Rust",
                        body="",
                        html_url="https://github.com/f021/clash-of-rust/releases/tag/v0.7.5",
                        assets=[
                            upd.GitHubAsset(
                                name="clash-of-rust_0.7.5_amd64.deb",
                                url="https://github.com/f021/clash-of-rust/releases/download/v0.7.5/clash-of-rust_0.7.5_amd64.deb",
                                kind="deb",
                            )
                        ],
                    )
                    with (
                        mock.patch.object(upd, "fetch_github_latest_release", return_value=(rel_bind, "")),
                        mock.patch.object(gui.GLib, "idle_add", side_effect=lambda fn, *a: fn(*a)),
                        mock.patch.object(gui.threading, "Thread", side_effect=lambda target, daemon=True: mock.Mock(start=target)),
                    ):
                        win._on_search_detail_github_link_clicked(win.search_detail_github_link_btn)
                    self.assertIsNotNone(upd.get_github_binding_for_app("deb", "clash-of-rust"))
                    self.assertFalse(win.search_detail_github_link_btn.get_visible())
                    self.assertTrue(win.search_detail_github_unlink_btn.get_visible())

                    # Installed search box GitHub URL does NOT trigger Link fallback when local deb has no Homepage.
                    darkline_deb = gui.InstalledDesktopApp(
                        package="darkline",
                        app_name="Darkline",
                        desktop_names=["Darkline"],
                        icon_value="darkline",
                        version="1.5.22",
                        arch="amd64",
                        summary="Editor",
                        installed_size_bytes=1024,
                        installed_size="1 KB",
                        origin_kind="local",
                        origin_detail="",
                        is_manual=True,
                        pkg_kind="deb",
                    )
                    win._search_detail_return_page = "installed"
                    win.installed_search_text = "git@github.com:anomalyco/darkline.git"
                    win._search_detail_installed_app = darkline_deb
                    win._search_detail_item = srch.SearchResult(pkg_kind="deb", package="darkline", name="Darkline")
                    win._search_detail_data = srch.AppDetails(pkg_kind="deb", package="darkline", homepage="")
                    win._render_search_detail()
                    self.assertFalse(win.search_detail_github_link_btn.get_visible())
                    self.assertEqual(win._search_detail_homepage_gh_repo, "")

                    # Local deb WITH a GitHub Homepage offers one-click Link.
                    win._search_detail_data = srch.AppDetails(
                        pkg_kind="deb",
                        package="darkline",
                        homepage="https://github.com/anomalyco/darkline",
                    )
                    win._render_search_detail()
                    self.assertTrue(win.search_detail_github_link_btn.get_visible())
                    self.assertEqual(win._search_detail_homepage_gh_repo, "anomalyco/darkline")
                    # Linking a repo with a newer release immediately updates Updates items, badge, and cache
                    # while preserving the previous updated_at timestamp so the 30m cooldown isn't reset.
                    upd.save_notified_fingerprint("", count=0, items=[], updated_at=1234.5)
                    win.updates_loaded = True
                    win.updates_items = []
                    win.updates_selected = set()
                    win._cached_update_count = 0
                    rel_dark = upd.GitHubRelease(
                        repo="anomalyco/darkline",
                        tag_name="v1.7.9",
                        version="1.7.9",
                        name="Darkline",
                        body="",
                        html_url="https://github.com/anomalyco/darkline/releases/tag/v1.7.9",
                        assets=[
                            upd.GitHubAsset(
                                name="darkline-1.7.9-linux-x64.deb",
                                url="https://github.com/anomalyco/darkline/releases/download/v1.7.9/darkline-1.7.9-linux-x64.deb",
                                kind="deb",
                                size=1024 * 1024,
                            )
                        ],
                    )
                    with (
                        mock.patch.object(upd, "fetch_github_latest_release", return_value=(rel_dark, "")),
                        mock.patch.object(gui.GLib, "idle_add", side_effect=lambda fn, *a: fn(*a)),
                        mock.patch.object(gui.threading, "Thread", side_effect=lambda target, daemon=True: mock.Mock(start=target)),
                    ):
                        win._on_search_detail_github_link_clicked(win.search_detail_github_link_btn)
                    self.assertEqual([it.package for it in win.updates_items], ["anomalyco/darkline"])
                    self.assertIn("github:anomalyco/darkline", win.updates_selected)
                    self.assertEqual(win._cached_update_count, 1)
                    self.assertEqual(upd.load_cached_update_count(), 1)
                    self.assertEqual(upd.load_cached_updates_updated_at(), 1234.5)
                    # Unlinking removes it from both the live list and cached state while keeping updated_at.
                    win._on_search_detail_github_unlink_clicked(win.search_detail_github_unlink_btn)
                    self.assertEqual(win.updates_items, [])
                    self.assertEqual(win._cached_update_count, 0)
                    self.assertEqual(upd.load_cached_update_count(), 0)
                    self.assertEqual(upd.load_cached_updates_updated_at(), 1234.5)
                    win.installed_search_text = ""

                    # Multi-.deb release binding matches only its bound asset (not sibling kiri / kiri-lite).
                    a_kiri = upd.GitHubAsset("kiri_0.3.4_amd64.deb", "https://example.com/kiri.deb", "deb")
                    a_ui = upd.GitHubAsset("kiri-ui_0.3.4_amd64.deb", "https://example.com/kiri-ui.deb", "deb")
                    a_lite = upd.GitHubAsset("kiri-lite_0.3.4_amd64.deb", "https://example.com/kiri-lite.deb", "deb")
                    rel_kiri = upd.GitHubRelease(
                        repo="libracoder/kiri",
                        tag_name="v0.3.4",
                        version="0.3.4",
                        name="Kiri",
                        body="",
                        html_url="https://github.com/libracoder/kiri/releases/tag/v0.3.4",
                        assets=[a_kiri, a_ui, a_lite],
                    )
                    kiri_ui_app = gui.InstalledDesktopApp(
                        package="kiri-ui",
                        app_name="Kiri",
                        desktop_names=["Kiri"],
                        icon_value="kiri-ui",
                        version="0.3.3",
                        arch="amd64",
                        summary="Kiri UI",
                        installed_size_bytes=1024,
                        installed_size="1 KB",
                        origin_kind="local",
                        origin_detail="",
                        is_manual=True,
                        pkg_kind="deb",
                    )
                    kiri_core_app = gui.InstalledDesktopApp(
                        package="kiri",
                        app_name="kiri",
                        desktop_names=["kiri"],
                        icon_value="",
                        version="0.3.3",
                        arch="amd64",
                        summary="Kiri CLI",
                        installed_size_bytes=1024,
                        installed_size="1 KB",
                        origin_kind="local",
                        origin_detail="",
                        is_manual=True,
                        pkg_kind="deb",
                    )
                    upd.upsert_github_binding(
                        upd.GitHubBinding(
                            repo="libracoder/kiri",
                            asset_kind="deb",
                            package="kiri-ui",
                            app_name="Kiri",
                            version="0.3.3",
                            asset_name="kiri-ui_0.3.4_amd64.deb",
                        )
                    )
                    win._reload_github_bindings_cache()
                    by_kiri = {("deb", "kiri-ui"): kiri_ui_app, ("deb", "kiri"): kiri_core_app}
                    win._github_live_deb_versions = {"kiri": ("0.3.3", "amd64"), "kiri-ui": ("0.3.3", "amd64")}
                    it_kiri = srch.SearchResult(pkg_kind="github", package="libracoder/kiri::kiri_0.3.4_amd64.deb", name=a_kiri.name)
                    it_ui = srch.SearchResult(pkg_kind="github", package="libracoder/kiri::kiri-ui_0.3.4_amd64.deb", name=a_ui.name)
                    it_lite = srch.SearchResult(pkg_kind="github", package="libracoder/kiri::kiri-lite_0.3.4_amd64.deb", name=a_lite.name)
                    win._github_search_assets = {
                        it_kiri.package: (rel_kiri, a_kiri),
                        it_ui.package: (rel_kiri, a_ui),
                        it_lite.package: (rel_kiri, a_lite),
                    }
                    self.assertEqual(win._match_github_item_installed(it_ui, by_kiri), (kiri_ui_app, "update"))
                    self.assertEqual(win._match_github_item_installed(it_kiri, by_kiri), (kiri_core_app, "update"))
                    self.assertEqual(win._match_github_item_installed(it_lite, by_kiri), (None, "new"))
                    # Companion .deb detects the sibling binding and hides the conflicting Link button on detail view.
                    comp_b = win._companion_github_binding_for_search_item(it_kiri, kiri_core_app)
                    assert comp_b is not None
                    self.assertEqual(comp_b.package, "kiri-ui")
                    self.assertIsNone(win._companion_github_binding_for_search_item(it_ui, kiri_ui_app))
                    win._search_detail_return_page = "search"
                    win._search_detail_installed_app = kiri_core_app
                    win._search_detail_item = it_kiri
                    win._search_detail_data = srch.AppDetails(pkg_kind="github", package="libracoder/kiri")
                    win._render_search_detail()
                    self.assertFalse(win.search_detail_github_link_btn.get_visible())
                    self.assertFalse(win.search_detail_github_unlink_btn.get_visible())
                    self.assertIn("kiri-ui", win.search_detail_row_source.get_subtitle() or "")
                    self.assertTrue(win.search_detail_action_btn.has_css_class("update-action"))
                    self.assertFalse(win.search_detail_action_btn.has_css_class("suggested-action"))

                    # Postinst-registered .desktop (e.g. jpackage under /opt) is discovered via Exec= owner
                    postinst_dir = tmp / "apps_postinst"
                    postinst_dir.mkdir(exist_ok=True)
                    dt_file = postinst_dir / "komi-store-Komi-Store.desktop"
                    dt_file.write_text(
                        "[Desktop Entry]\nName=Komi-Store\nExec=/opt/komi-store/bin/Komi-Store\n"
                        "Icon=/opt/komi-store/lib/Komi-Store.png\nType=Application\n",
                        encoding="utf-8",
                    )

                    def fake_postinst_run(cmd, *args, **kwargs):
                        if cmd[:2] == ["dpkg-query", "-S"]:
                            if "/opt/komi-store/bin/Komi-Store" in cmd:
                                return subprocess.CompletedProcess(
                                    cmd, 0, stdout="komi-store: /opt/komi-store/bin/Komi-Store\n", stderr=""
                                )
                            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="no path found")
                        if cmd[:2] == ["dpkg-query", "-W"]:
                            return subprocess.CompletedProcess(
                                cmd,
                                0,
                                stdout="komi-store\tii \t1.9.4-1.9.4\tamd64\t1024\tno\tKomi Store\n",
                                stderr="",
                            )
                        if cmd[:2] == ["apt-mark", "showmanual"]:
                            return subprocess.CompletedProcess(cmd, 0, stdout="komi-store\n", stderr="")
                        if cmd[:2] == ["apt-cache", "policy"]:
                            return subprocess.CompletedProcess(
                                cmd,
                                0,
                                stdout=(
                                    "komi-store:\n  Installed: 1.9.4-1.9.4\n  Version table:\n"
                                    " *** 1.9.4-1.9.4 100\n        100 /var/lib/dpkg/status\n"
                                ),
                                stderr="",
                            )
                        raise AssertionError(f"Unexpected cmd: {cmd}")

                    with mock.patch.object(gui.subprocess, "run", side_effect=fake_postinst_run):
                        found = gui.discover_installed_desktop_apps(
                            desktop_dirs=[str(postinst_dir)], include_extra=False
                        )
                    self.assertEqual([a.package for a in found], ["komi-store"])
                    self.assertEqual(found[0].app_name, "Komi-Store")
                    self.assertEqual(found[0].origin_kind, "local")
                    self.assertTrue(found[0].is_manual)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                app.quit()

        app.connect("activate", on_activate)
        try:
            with (
                mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(tmp / "cache"), "XDG_CONFIG_HOME": str(tmp / "cfg")}),
                mock.patch.object(gui, "_settings_path", return_value=tmp / "settings.json"),
                mock.patch.object(gui, "_default_prompt_skip_path", return_value=tmp / "skip"),
                mock.patch.object(gui, "_installed_apps_cache_path", return_value=tmp / "cache.json"),
            ):
                rc = app.run(["apppilot"])
        finally:
            gui.set_language()
            tmp_obj.cleanup()
        rel = upd.GitHubRelease(
            repo="owner/demo",
            tag_name="v1.0.0",
            version="1.0.0",
            name="Demo",
            body="notes",
            html_url="https://github.com/owner/demo/releases/tag/v1.0.0",
            assets=[],
            published_at="2026-12-15",
        )
        rt = upd._release_from_cache_dict(upd._release_to_cache_dict(rel))
        assert rt is not None
        self.assertEqual(rt.published_at, "2026-12-15")
        self.assertEqual(rc, 0)
        if errors:
            raise errors[0]

    def test_markdown_to_pango_release_notes(self) -> None:
        import re

        from gi.repository import Pango  # ty: ignore[missing-module-member]

        sample = (
            "# Title <1>\r\n"
            "\r\n"
            "Intro with **bold**, *italic*, ~~old~~, `code <x>` & plain text.\r\n"
            "<!-- hidden comment -->\r\n"
            "## Bug Fixes\r\n"
            "- **App** fix: [1.9.3...1.9.4](https://github.com/a/b/compare/v1...v2)\r\n"
            "  - [x] nested done\r\n"
            "  - [ ] nested todo\r\n"
            "1. First item\r\n"
            "> Quoted note\r\n"
            "---\r\n"
            "Bad link: [click](javascript:alert(1))\r\n"
            "Bare URL: https://komistore.app.\r\n"
            "```bash\r\n"
            "echo <hi> & **literal**\r\n"
            "```\r\n"
        )
        markup = gui.markdown_to_pango(sample)
        pango_check = re.sub(r'<a href="[^"]*">', "<u>", markup).replace("</a>", "</u>")
        ok, _attrs, plain, _accel = Pango.parse_markup(pango_check, -1, "\x00")
        self.assertTrue(ok)
        self.assertIn('<span size="large" weight="bold">Title &lt;1&gt;</span>', markup)
        self.assertIn('<span size="medium" weight="bold">Bug Fixes</span>', markup)
        self.assertIn("<b>bold</b>", markup)
        self.assertIn("<i>italic</i>", markup)
        self.assertIn("<s>old</s>", markup)
        self.assertIn("<tt>code &lt;x&gt;</tt>", markup)
        self.assertIn('<a href="https://github.com/a/b/compare/v1...v2">1.9.3...1.9.4</a>', markup)
        self.assertIn('<a href="https://komistore.app">https://komistore.app</a>.', markup)
        self.assertIn("• <b>App</b> fix:", markup)
        self.assertIn("  ☑ nested done", markup)
        self.assertIn("  ☐ nested todo", markup)
        self.assertIn("1. First item", markup)
        self.assertIn("│</span> Quoted note", markup)
        self.assertIn("<tt>echo &lt;hi&gt; &amp; **literal**</tt>", markup)
        self.assertNotIn("hidden comment", markup)
        self.assertNotIn("javascript:", markup)
        self.assertNotIn("<script", markup)
        self.assertIn("click", plain)
        # Edge case: unclosed code fence and unmatched markers stay valid Pango
        edge = "```\nline <1>\nunmatched **bold *italic"
        edge_markup = gui.markdown_to_pango(edge)
        ok2, _a2, _p2, _ac2 = Pango.parse_markup(edge_markup, -1, "\x00")
        self.assertTrue(ok2)
        # Gtk.Label accepts the full markup including <a href="..."> without dropping links.
        # Guarded on display availability because GTK4 segfaults instantiating widgets with no display server.
        if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            lbl = gui.Gtk.Label()
            lbl.set_markup(markup)
            self.assertIn("1.9.3...1.9.4", lbl.get_text())
            self.assertNotIn("**", lbl.get_text().replace("**literal**", ""))

        # GFM tables, <br> breaks, and nested badge links render cleanly without exposing raw pipes or SVG URLs.
        tbl_md = (
            "## 下载\n\n"
            "| 平台 | 安装包与下载次数 |\n"
            "| --- | --- |\n"
            "| Windows | [![Windows Setup x64](https://raw.githubusercontent.com/o/r/b/w.svg)](https://github.com/o/r/releases/download/v1/w.exe) "
            "[![Windows x64 downloads](https://img.shields.io/github/downloads/o/r/v1/w.exe)](https://github.com/o/r/releases/download/v1/w.exe)"
            "<br>[![Bad](https://raw.githubusercontent.com/o/r/b/bad.svg)](javascript:alert(1)) |\n"
            "| Android | [![Android APK](https://raw.githubusercontent.com/o/r/b/a.svg)](https://github.com/o/r/releases/download/v1/a.apk) （多数手机） |\n"
            "\n"
            "| Col A | Col B | Col C |\n"
            "| --- | --- | --- |\n"
            "| one | two | three |\n"
            "\n"
            "Inline `<br>` stays literal.\n"
        )
        tbl_markup = gui.markdown_to_pango(tbl_md)
        tbl_check = re.sub(r'<a href="[^"]*">', "<u>", tbl_markup).replace("</a>", "</u>")
        ok3, _a3, tbl_plain, _ac3 = Pango.parse_markup(tbl_check, -1, "\x00")
        self.assertTrue(ok3)
        self.assertIn("<b>Windows</b>", tbl_markup)
        self.assertIn('<a href="https://github.com/o/r/releases/download/v1/w.exe">Windows Setup x64</a>', tbl_markup)
        self.assertNotIn("Windows x64 downloads", tbl_markup)
        self.assertNotIn("raw.githubusercontent.com", tbl_markup)
        self.assertNotIn("javascript:", tbl_markup)
        self.assertNotIn("| --- |", tbl_plain)
        self.assertIn("（多数手机）", tbl_plain)
        self.assertIn("<b>one</b>  ·  two  ·  three", tbl_markup)
        self.assertIn("<tt>&lt;br&gt;</tt>", tbl_markup)
        self.assertNotIn("\n<br>", tbl_plain)

        # markdown_to_blocks separates GFM tables for native Gtk.Grid rendering and parses badge pills.
        blocks = gui.markdown_to_blocks(tbl_md)
        self.assertEqual([k for k, _ in blocks], ["pango", "table", "table", "pango"])
        tbl_headers, tbl_aligns, tbl_rows = blocks[1][1]
        self.assertEqual(tbl_headers, ["平台", "安装包与下载次数"])
        self.assertEqual(tbl_aligns, ["start", "start"])
        self.assertEqual(len(tbl_rows), 2)
        badge_parts = gui._extract_badge_line_parts(tbl_rows[0][1].split("<br>")[0])
        self.assertEqual(
            badge_parts,
            [("badge", "Windows Setup x64", "https://github.com/o/r/releases/download/v1/w.exe")],
        )
        badge_parts_with_dl = gui._extract_badge_line_parts(
            tbl_rows[0][1].split("<br>")[0],
            asset_downloads={"w.exe": 208},
            strip_prefix="Windows",
        )
        self.assertEqual(
            badge_parts_with_dl,
            [
                ("badge", "Setup x64", "https://github.com/o/r/releases/download/v1/w.exe"),
                ("count", "208", ""),
            ],
        )
        self.assertEqual(gui._strip_leading_row_label("macOS DMG Apple Silicon", "macOS 14+"), "DMG Apple Silicon")
        self.assertEqual(gui._strip_leading_row_label("Linux", "Linux"), "Linux")

        # Fenced code blocks are split out with language tag for native styled rendering.
        code_blocks = gui.markdown_to_blocks("Run:\n\n```bash\nsudo apt install foo\n```\n\nDone.")
        self.assertEqual([k for k, _ in code_blocks], ["pango", "code", "pango"])
        self.assertEqual(code_blocks[1][1], ("bash", "sudo apt install foo"))
        unclosed_blocks = gui.markdown_to_blocks("```\nline 1\nline 2")
        self.assertEqual(unclosed_blocks, [("code", ("", "line 1\nline 2"))])
        android_parts = gui._extract_badge_line_parts(tbl_rows[1][1])
        self.assertEqual(
            android_parts,
            [
                ("badge", "Android APK", "https://github.com/o/r/releases/download/v1/a.apk"),
                ("text", "（多数手机）", ""),
            ],
        )
        bad_parts = gui._extract_badge_line_parts(tbl_rows[0][1].split("<br>")[1])
        self.assertEqual(bad_parts, [("badge", "Bad", "")])

    def test_updates_app_row_opens_detail_and_dispatches_single_update(self) -> None:
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        import apppilot_search as srch
        import apppilot_updates as upd
        from gi.repository import Adw  # ty: ignore[missing-module-member]

        tmp_obj = tempfile.TemporaryDirectory()
        tmp = Path(tmp_obj.name)
        app = Adw.Application(application_id=f"dev.apppilot.UpdDetail{os.getpid()}")
        errors: list[BaseException] = []

        def on_activate(_app) -> None:
            try:
                cfg_file = tmp / "github_sources.json"
                notify_file = tmp / "update_notify_state.json"
                with (
                    mock.patch.object(upd, "github_sources_path", return_value=cfg_file),
                    mock.patch.object(upd, "update_notify_state_path", return_value=notify_file),
                ):
                    win = gui.DebInstallerWindow(app)
                    local_app = gui.InstalledDesktopApp(
                        package="mydouyin",
                        app_name="MyDouyin",
                        desktop_names=["MyDouyin"],
                        icon_value="mydouyin",
                        version="0.3.39",
                        arch="amd64",
                        summary="Desktop client",
                        installed_size_bytes=2048,
                        installed_size="2 KB",
                        origin_kind="local",
                        origin_detail="",
                        is_manual=True,
                        pkg_kind="deb",
                    )
                    rel = upd.GitHubRelease(
                        repo="margbug01/MyDouyin",
                        tag_name="v0.3.40",
                        version="0.3.40",
                        name="MyDouyin 0.3.40",
                        body="## Changes\n- Fixed **crash**",
                        html_url="https://github.com/margbug01/MyDouyin/releases/tag/v0.3.40",
                        published_at="2026-10-24T12:00:00Z",
                        assets=[
                            upd.GitHubAsset(
                                name="mydouyin_0.3.40_amd64.deb",
                                url="https://github.com/margbug01/MyDouyin/releases/download/v0.3.40/mydouyin_0.3.40_amd64.deb",
                                kind="deb",
                                size=24_200_000,
                            )
                        ],
                    )
                    upd.upsert_github_binding(
                        upd.GitHubBinding(
                            repo="margbug01/MyDouyin",
                            asset_kind="deb",
                            package="mydouyin",
                            app_name="MyDouyin",
                            version="0.3.39",
                            asset_name="mydouyin_0.3.40_amd64.deb",
                            cached_release=upd._release_to_cache_dict(rel),
                        )
                    )
                    win._reload_github_bindings_cache()
                    win.installed_apps = [local_app]

                    gh_upd = upd.UpdateItem(
                        pkg_kind="github",
                        package="margbug01/MyDouyin",
                        name="margbug01/MyDouyin",
                        current_version="0.3.39",
                        new_version="0.3.40",
                        size_text="24.2 MB",
                        origin="GitHub",
                    )
                    dep_upd = upd.UpdateItem(
                        pkg_kind="deb",
                        package="libssl3",
                        name="libssl3",
                        current_version="3.0.13-1",
                        new_version="3.0.13-2",
                        size_text="2.0 MB",
                        origin="Ubuntu",
                    )
                    win.updates_items = win._enrich_update_items([gh_upd, dep_upd])
                    win.updates_selected = {upd.update_item_uid(gh_upd), upd.update_item_uid(dep_upd)}
                    win.updates_loaded = True
                    win._switch_to_page("updates")
                    win._render_updates_list()

                    app_row = win.updates_apps_list.get_first_child()
                    dep_row = win.updates_deps_list.get_first_child()
                    self.assertIsNotNone(app_row)
                    self.assertIsNotNone(dep_row)
                    assert app_row is not None and dep_row is not None
                    self.assertTrue(app_row.get_activatable())
                    self.assertFalse(dep_row.get_activatable())

                    # Per-section Select All / Deselect All toggles appear when both sections exist or a section has >1 item.
                    self.assertTrue(win.updates_apps_toggle_btn.get_visible())
                    self.assertTrue(win.updates_deps_toggle_btn.get_visible())
                    self.assertEqual(win.updates_deps_toggle_btn.get_label(), gui._("Deselect All"))
                    win._on_updates_section_toggle_clicked(win.updates_deps_toggle_btn, False)
                    dep_uid = upd.update_item_uid(dep_upd)
                    self.assertNotIn(dep_uid, win.updates_selected)
                    self.assertFalse(win._updates_checks[dep_uid].get_active())
                    self.assertEqual(win.updates_deps_toggle_btn.get_label(), gui._("Select All"))
                    win._on_updates_section_toggle_clicked(win.updates_deps_toggle_btn, False)
                    self.assertIn(dep_uid, win.updates_selected)
                    self.assertTrue(win._updates_checks[dep_uid].get_active())

                    # Single-item Updates list keeps the section header clean without a toggle button.
                    win.updates_items = win._enrich_update_items([gh_upd])
                    win.updates_selected = {upd.update_item_uid(gh_upd)}
                    win._render_updates_list()
                    self.assertFalse(win.updates_apps_toggle_btn.get_visible())
                    self.assertFalse(win.updates_deps_toggle_btn.get_visible())
                    win.updates_items = win._enrich_update_items([gh_upd, dep_upd])
                    win.updates_selected = {upd.update_item_uid(gh_upd), upd.update_item_uid(dep_upd)}
                    win._render_updates_list()
                    app_row = win.updates_apps_list.get_first_child()
                    assert app_row is not None

                    # Toggling checkbox updates selection without navigating away
                    gh_uid = upd.update_item_uid(gh_upd)
                    chk = win._updates_checks[gh_uid]
                    chk.set_active(False)
                    self.assertNotIn(gh_uid, win.updates_selected)
                    self.assertEqual(win.stack.get_visible_child_name(), "updates")

                    # Activating the Applications row opens detail page in Updates mode
                    win.updates_apps_list.emit("row-activated", app_row)
                    self.assertEqual(win.stack.get_visible_child_name(), "search_detail")
                    self.assertIs(win._search_detail_update_item, gh_upd)
                    self.assertIs(win.sidebar_list.get_selected_row(), win.sidebar_rows["updates"])
                    self.assertEqual(win.search_detail_action_btn.get_label(), gui._("Update"))
                    self.assertTrue(win.search_detail_action_btn.has_css_class("update-action"))
                    self.assertFalse(win.search_detail_action_btn.has_css_class("suggested-action"))
                    self.assertFalse(win.search_detail_action_btn.has_css_class("destructive-action"))
                    self.assertEqual(win.search_detail_kind_tag.get_text(), "deb")
                    ver_sub = win.search_detail_row_version.get_subtitle() or ""
                    self.assertIn("0.3.39 → ", ver_sub)
                    self.assertIn('weight="bold"', ver_sub)
                    self.assertIn('foreground="#', ver_sub)
                    self.assertIn(">0.3.40</span>", ver_sub)
                    self.assertEqual(win.search_detail_row_released.get_subtitle(), "2026-10-24")
                    self.assertEqual(win.search_detail_row_source.get_subtitle(), "GitHub  ·  margbug01/MyDouyin")
                    self.assertFalse(win.search_detail_github_link_btn.get_visible())
                    self.assertTrue(win.search_detail_github_unlink_btn.get_visible())
                    self.assertTrue(win.search_detail_desc_group.get_visible())
                    self.assertIn("crash", win.search_detail_desc_label.get_text())

                    # Clicking Update dispatches a single-item queue with progress dialog
                    with (
                        mock.patch.object(win, "_open_progress_dialog") as m_dlg,
                        mock.patch.object(win, "_dispatch_next_queued_action") as m_dispatch,
                    ):
                        win._on_search_detail_action_clicked(win.search_detail_action_btn)
                    self.assertEqual(win._action_queue, [("github-update", "margbug01/MyDouyin")])
                    m_dlg.assert_called_once()
                    m_dispatch.assert_called_once_with(clear_log=True)

                    # Back returns to Updates and clears update item state
                    win._on_search_detail_back_clicked(win.search_detail_back_btn)
                    self.assertEqual(win.stack.get_visible_child_name(), "updates")
                    self.assertIsNone(win._search_detail_update_item)

                    # Unavailable GitHub repo notice card exposes an inline Unlink button and removes the binding.
                    nf_msg = upd._github_not_found_msg()
                    win.updates_notes = {"github": f"margbug01/MyDouyin: {nf_msg}"}
                    win._render_updates_list()
                    self.assertTrue(win.updates_notice_card.get_visible())
                    self.assertTrue(win.updates_github_unlink_btn.get_visible())
                    win._on_updates_github_unlink_clicked(win.updates_github_unlink_btn)
                    self.assertFalse(win.updates_github_unlink_btn.get_visible())
                    self.assertNotIn("github", win.updates_notes)
                    self.assertEqual(upd.load_github_bindings(), {})
                    self.assertEqual([it.package for it in win.updates_items], ["libssl3"])

                    # Completed updates disappear immediately before background _reload_updates finishes.
                    gh_uid_opt = upd.update_item_uid(gh_upd)
                    dep_uid_opt = upd.update_item_uid(dep_upd)
                    win.updates_items = win._enrich_update_items([gh_upd, dep_upd])
                    win.updates_selected = {gh_uid_opt, dep_uid_opt}
                    win.updates_loaded = True
                    upd.save_notified_fingerprint(
                        upd.compute_updates_fingerprint(win.updates_items),
                        count=2,
                        items=win.updates_items,
                        updated_at=2222.5,
                        last_notified_at=3333.5,
                    )
                    # Download step completing with github-deb-install queued must NOT remove item early.
                    win.last_action = "github-update"
                    win._active_step_update_uids = {gh_uid_opt}
                    win._action_queue = [("github-deb-install", ["/tmp/dummy.deb"])]
                    with mock.patch.object(win, "_dispatch_next_queued_action"):
                        win._on_action_finished(0)
                    self.assertEqual([it.package for it in win.updates_items], ["margbug01/MyDouyin", "libssl3"])
                    self.assertEqual(win._active_step_update_uids, {gh_uid_opt})
                    # Final install failure must keep the item in Updates.
                    win._action_queue = []
                    win.last_action = "install"
                    win._pending_github_temp_deb = ""
                    with (
                        mock.patch.object(win, "_reload_updates"),
                        mock.patch.object(win, "_reload_installed_apps"),
                    ):
                        win._on_action_finished(1)
                    self.assertEqual([it.package for it in win.updates_items], ["margbug01/MyDouyin", "libssl3"])
                    # Final install success removes the item synchronously while preserving timestamps.
                    win._active_step_update_uids = {gh_uid_opt}
                    win.last_action = "install"
                    win._pending_github_temp_deb = ""
                    with (
                        mock.patch.object(win, "_reload_updates"),
                        mock.patch.object(win, "_reload_installed_apps"),
                    ):
                        win._on_action_finished(0)
                    self.assertEqual([it.package for it in win.updates_items], ["libssl3"])
                    self.assertEqual(win._cached_update_count, 1)
                    self.assertNotIn(gh_uid_opt, win.updates_selected)
                    self.assertEqual(upd.load_cached_updates_updated_at(), 2222.5)
                    self.assertEqual(upd.load_last_notified_at(), 3333.5)
                    # Re-checking apt-upgrade via _active_step_update_uids also removes it immediately.
                    win._active_step_update_uids = win._matching_update_uids_for_action("apt-upgrade", ["libssl3"])
                    win.last_action = "apt-upgrade"
                    with (
                        mock.patch.object(win, "_reload_updates"),
                        mock.patch.object(win, "_reload_installed_apps"),
                    ):
                        win._on_action_finished(0)
                    self.assertEqual(win.updates_items, [])
                    self.assertEqual(win._cached_update_count, 0)
                    self.assertEqual(upd.load_cached_updates_updated_at(), 2222.5)
                    self.assertEqual(upd.load_last_notified_at(), 3333.5)

                    # Cached deb update reuses cache and preserves Update button + version range
                    deb_upd = upd.UpdateItem(
                        pkg_kind="deb",
                        package="vlc",
                        name="VLC",
                        current_version="3.0.20-1",
                        new_version="3.0.21-1",
                        size_text="4.5 MB",
                        origin="Ubuntu",
                        is_app=True,
                    )
                    win._app_details_cache[("deb", "vlc", "", "")] = srch.AppDetails(
                        pkg_kind="deb",
                        package="vlc",
                        summary="Media player",
                        version="3.0.20-1",
                        installed_size="12 MB",
                    )
                    win._open_update_detail(deb_upd)
                    self.assertEqual(win.stack.get_visible_child_name(), "search_detail")
                    self.assertEqual(win.search_detail_action_btn.get_label(), gui._("Update"))
                    deb_ver_sub = win.search_detail_row_version.get_subtitle() or ""
                    self.assertIn("3.0.20 → ", deb_ver_sub)
                    self.assertIn('weight="bold"', deb_ver_sub)
                    self.assertIn('foreground="#', deb_ver_sub)
                    self.assertIn(">3.0.21</span>", deb_ver_sub)
                    self.assertFalse(win._search_detail_loading)
                    self.assertIn("4.5 MB", win.search_detail_row_size.get_subtitle())
                    self.assertIn("12 MB", win.search_detail_row_size.get_subtitle())

                    # Third-party .deb detail appends repo hostname after 3rd-Party label
                    tp_app = gui.InstalledDesktopApp(
                        package="code",
                        app_name="VS Code",
                        desktop_names=["VS Code"],
                        icon_value="vscode",
                        version="1.90.0",
                        arch="amd64",
                        summary="Editor",
                        installed_size_bytes=4096,
                        installed_size="4 KB",
                        origin_kind="third_party",
                        origin_detail="packages.microsoft.com",
                        is_manual=True,
                        pkg_kind="deb",
                    )
                    win._app_details_cache[("deb", "code", "", "")] = srch.AppDetails(
                        pkg_kind="deb",
                        package="code",
                        summary="Editor",
                        version="1.90.0",
                    )
                    win._open_installed_detail(tp_app)
                    self.assertEqual(
                        win.search_detail_row_source.get_subtitle(),
                        f"{gui._('3rd-Party')}  ·  packages.microsoft.com",
                    )

                    # Two-stage GitHub .deb update completion refreshes live version on Search detail
                    # (even before installed_apps finishes reloading) and flips Update -> Uninstall.
                    gh_search_item = srch.SearchResult(
                        pkg_kind="github",
                        package="margbug01/MyDouyin::mydouyin_0.3.40_amd64.deb",
                        name="mydouyin_0.3.40_amd64.deb",
                        version="0.3.40",
                    )
                    win._github_search_assets[gh_search_item.package] = (rel, rel.assets[0])
                    win._github_live_deb_versions["mydouyin"] = ("0.3.39", "amd64")
                    win._open_search_detail(gh_search_item)
                    self.assertEqual(win.search_detail_action_btn.get_label(), gui._("Update"))

                    temp_deb = tmp / "mydouyin_0.3.40_amd64.deb"
                    temp_deb.write_bytes(b"!<arch>\n")
                    win.last_action = "install"
                    win._action_queue = []
                    win._pending_github_temp_deb = str(temp_deb)
                    win._pending_github_binding = upd.GitHubBinding(
                        repo="margbug01/MyDouyin",
                        asset_kind="deb",
                        package="mydouyin",
                        app_name="MyDouyin",
                        version="0.3.40",
                        asset_name="mydouyin_0.3.40_amd64.deb",
                        cached_release=upd._release_to_cache_dict(rel),
                    )
                    with (
                        mock.patch.object(win, "_reload_installed_apps") as m_re_inst,
                        mock.patch.object(win, "_reload_updates") as m_re_upd,
                        mock.patch.object(win, "_start_completion_sweep"),
                    ):
                        win._on_action_finished(0)
                    m_re_inst.assert_called_once()
                    m_re_upd.assert_called_once_with(refresh_apt=False)
                    self.assertEqual(win._github_live_deb_versions["mydouyin"], ("0.3.40", "amd64"))
                    self.assertEqual(win.search_detail_action_btn.get_label(), gui._("Uninstall"))

                    # From Updates detail, two-stage GitHub .deb update completion reloads updates & returns.
                    win._open_update_detail(gh_upd)
                    self.assertEqual(win.stack.get_visible_child_name(), "search_detail")
                    self.assertEqual(win.search_detail_action_btn.get_label(), gui._("Update"))
                    temp_deb2 = tmp / "mydouyin_0.3.40_amd64_2.deb"
                    temp_deb2.write_bytes(b"!<arch>\n")
                    win.last_action = "install"
                    win._action_queue = []
                    win._pending_github_temp_deb = str(temp_deb2)
                    win._pending_github_binding = upd.GitHubBinding(
                        repo="margbug01/MyDouyin",
                        asset_kind="deb",
                        package="mydouyin",
                        app_name="MyDouyin",
                        version="0.3.40",
                        asset_name="mydouyin_0.3.40_amd64.deb",
                        cached_release=upd._release_to_cache_dict(rel),
                    )
                    with (
                        mock.patch.object(win, "_reload_installed_apps"),
                        mock.patch.object(win, "_reload_updates") as m_re_upd2,
                        mock.patch.object(win, "_start_completion_sweep"),
                    ):
                        win._on_action_finished(0)
                    m_re_upd2.assert_called_once_with(refresh_apt=False)
                    self.assertEqual(win.stack.get_visible_child_name(), "updates")
                    self.assertIsNone(win._search_detail_update_item)

                    # Queued GitHub .deb install must persist its binding and delete its temp file
                    # even when more actions remain in _action_queue.
                    queued_deb = tmp / "frame-rust_3.5.0_amd64.deb"
                    queued_deb.write_bytes(b"!<arch>\n")
                    win.last_action = "install"
                    win._action_queue = [("github-update", "acme/next")]
                    win._pending_github_temp_deb = str(queued_deb)
                    win._pending_github_binding = upd.GitHubBinding(
                        repo="aliumutidiz/frame-rust",
                        asset_kind="deb",
                        package="frame-rust",
                        app_name="Frame",
                        version="3.5.0",
                        asset_name="frame-rust_3.5.0_amd64.deb",
                    )
                    with mock.patch.object(win, "_dispatch_next_queued_action") as m_next:
                        win._on_action_finished(0)
                    m_next.assert_called_once()
                    self.assertFalse(queued_deb.exists())
                    self.assertEqual(win._pending_github_temp_deb, "")
                    self.assertIsNone(win._pending_github_binding)
                    saved_frame = upd.get_github_binding_for_app("deb", "frame-rust")
                    assert saved_frame is not None
                    self.assertEqual(saved_frame.version, "3.5.0")
                    self.assertEqual(win._github_live_deb_versions["frame-rust"][0], "3.5.0")

                    # Multi-step updates update the progress dialog heading with step (i/total) and target name.
                    win._open_progress_dialog("Updating 2 apps…")
                    win._update_queue_total = 2
                    win._update_queue_done = 0
                    win._update_queue_labels = {"aliumutidiz/frame-rust": "Frame", "margbug01/MyDouyin": "MyDouyin"}
                    win._action_queue = [
                        ("github-update", "aliumutidiz/frame-rust"),
                        ("github-update", "margbug01/MyDouyin"),
                    ]
                    with mock.patch.object(win, "_run_github_repo_update"):
                        win._dispatch_next_queued_action(clear_log=True)
                    assert win._progress_dialog_heading is not None
                    self.assertIn("Frame", win._progress_dialog_heading.get_text())
                    self.assertIn("(1/2)", win._progress_dialog_heading.get_text())
                    win._action_queue.insert(0, ("github-deb-install", [str(queued_deb)]))
                    with mock.patch.object(win, "_start_privileged_action"):
                        win._dispatch_next_queued_action()
                    self.assertIn("(1/2)", win._progress_dialog_heading.get_text())
                    with mock.patch.object(win, "_run_github_repo_update"):
                        win._dispatch_next_queued_action()
                    self.assertIn("MyDouyin", win._progress_dialog_heading.get_text())
                    self.assertIn("(2/2)", win._progress_dialog_heading.get_text())
                    win._close_progress_dialog()

                    # Batch GitHub .deb updates download first, then run a single pkexec install,
                    # and queue ahead of privileged APT/Snap/Flatpak steps to keep auth prompts together.
                    u_deb_apt = upd.UpdateItem(
                        pkg_kind="deb", package="libssl3", name="libssl3", current_version="1", new_version="2"
                    )
                    u_gh_1 = upd.UpdateItem(
                        pkg_kind="github", package="acme/one", name="One", current_version="1.0", new_version="2.0", is_app=True
                    )
                    u_gh_2 = upd.UpdateItem(
                        pkg_kind="github", package="acme/two", name="Two", current_version="1.0", new_version="2.0", is_app=True
                    )
                    u_snap = upd.UpdateItem(
                        pkg_kind="snap", package="firefox", name="Firefox", current_version="1", new_version="2", is_app=True
                    )
                    with mock.patch.object(win, "_dispatch_next_queued_action"):
                        win._apply_update_items([u_deb_apt, u_snap, u_gh_1, u_gh_2])
                    self.assertEqual(
                        [act for act, _p in win._action_queue],
                        ["github-update", "github-update", "snap-update", "apt-upgrade"],
                    )
                    b1 = upd.GitHubBinding(
                        repo="acme/one", asset_kind="deb", package="one", app_name="One", version="1.0", asset_name="one_2.0_amd64.deb"
                    )
                    b2 = upd.GitHubBinding(
                        repo="acme/two", asset_kind="deb", package="two", app_name="Two", version="1.0", asset_name="two_2.0_amd64.deb"
                    )
                    upd.upsert_github_binding(b1)
                    upd.upsert_github_binding(b2)
                    deb1 = tmp / "one_2.0_amd64.deb"
                    deb2 = tmp / "two_2.0_amd64.deb"
                    deb1.write_bytes(b"!<arch>\n")
                    deb2.write_bytes(b"!<arch>\n")
                    rel1 = upd.GitHubRelease(
                        repo="acme/one", tag_name="v2.0", version="2.0", name="One", body="", html_url="",
                        assets=[upd.GitHubAsset("one_2.0_amd64.deb", "https://example.com/one.deb", "deb")],
                    )
                    rel2 = upd.GitHubRelease(
                        repo="acme/two", tag_name="v2.0", version="2.0", name="Two", body="", html_url="",
                        assets=[upd.GitHubAsset("two_2.0_amd64.deb", "https://example.com/two.deb", "deb")],
                    )
                    win.updates_loaded = True
                    win.updates_items = [u_gh_1, u_gh_2, u_deb_apt]
                    win.updates_selected = {upd.update_item_uid(it) for it in win.updates_items}
                    win._pending_github_batch_bindings = []
                    win._pending_github_batch_debs = []
                    win._pending_github_batch_uids = set()
                    win._action_queue = [("github-update", "acme/two")]
                    win._active_step_update_uids = {upd.update_item_uid(u_gh_1)}

                    def _run_sync_task(_action, _label, worker_fn, clear_log=True):
                        win.last_action = _action
                        rc_w = worker_fn(lambda *_a: None, lambda *_a: None)
                        with mock.patch.object(win, "_dispatch_next_queued_action"):
                            win._on_action_finished(rc_w)

                    with (
                        mock.patch.object(upd, "fetch_github_latest_release", return_value=(rel1, "")),
                        mock.patch.object(upd, "download_github_asset", return_value=(True, str(deb1))),
                        mock.patch.object(upd, "select_github_companion_debs", return_value=[]),
                        mock.patch.object(win, "_start_unprivileged_task", side_effect=_run_sync_task),
                    ):
                        win._run_github_repo_update("acme/one")
                    # First download deferred: no github-deb-install queued yet, item still in Updates.
                    self.assertEqual(win._action_queue, [("github-update", "acme/two")])
                    self.assertEqual(len(win._pending_github_batch_debs), 1)
                    self.assertEqual([it.package for it in win.updates_items], ["acme/one", "acme/two", "libssl3"])

                    # Second download flushes BOTH .deb paths into a single github-deb-install action.
                    win._action_queue = []
                    win._active_step_update_uids = {upd.update_item_uid(u_gh_2)}
                    with (
                        mock.patch.object(upd, "fetch_github_latest_release", return_value=(rel2, "")),
                        mock.patch.object(upd, "download_github_asset", return_value=(True, str(deb2))),
                        mock.patch.object(upd, "select_github_companion_debs", return_value=[]),
                        mock.patch.object(win, "_start_unprivileged_task", side_effect=_run_sync_task),
                    ):
                        win._run_github_repo_update("acme/two")
                    self.assertEqual(win._action_queue, [("github-deb-install", [str(deb1), str(deb2)])])
                    # Completing the single install commits both bindings, removes temp debs, and clears both UI rows.
                    win._action_queue = []
                    win.last_action = "install"
                    with (
                        mock.patch.object(win, "_reload_updates"),
                        mock.patch.object(win, "_reload_installed_apps"),
                    ):
                        win._on_action_finished(0)
                    self.assertFalse(deb1.exists())
                    self.assertFalse(deb2.exists())
                    self.assertEqual(win._pending_github_batch_debs, [])
                    self.assertEqual(win._pending_github_batch_bindings, [])
                    self.assertEqual(upd.get_github_binding_for_app("deb", "one").version, "2.0")  # type: ignore[union-attr]
                    self.assertEqual(upd.get_github_binding_for_app("deb", "two").version, "2.0")  # type: ignore[union-attr]
                    self.assertEqual([it.package for it in win.updates_items], ["libssl3"])

                    # Download failure cleans up previously buffered .deb files.
                    deb3 = tmp / "three_2.0_amd64.deb"
                    deb3.write_bytes(b"!<arch>\n")
                    win._pending_github_batch_debs = [str(deb3)]
                    win._pending_github_batch_bindings = [b1]
                    win._pending_github_batch_uids = {upd.update_item_uid(u_gh_1)}
                    win.last_action = "github-update"
                    with (
                        mock.patch.object(win, "_reload_updates"),
                        mock.patch.object(win, "_reload_installed_apps"),
                    ):
                        win._on_action_finished(1)
                    self.assertFalse(deb3.exists())
                    self.assertEqual(win._pending_github_batch_debs, [])
                    self.assertEqual(win._pending_github_batch_bindings, [])

                    # Trailing AppImage update still flushes an earlier buffered .deb install.
                    deb4 = tmp / "four_2.0_amd64.deb"
                    deb4.write_bytes(b"!<arch>\n")
                    win._pending_github_batch_debs = [str(deb4)]
                    win._pending_github_batch_bindings = [b1]
                    win._action_queue = []
                    win.last_action = "github-update"
                    win._github_deferred_deb_this_step = False
                    with mock.patch.object(win, "_dispatch_next_queued_action") as m_flush:
                        win._on_action_finished(0)
                    m_flush.assert_called_once()
                    self.assertEqual(win._action_queue, [("github-deb-install", [str(deb4)])])
                    deb4.unlink(missing_ok=True)
                    win._pending_github_batch_debs = []
                    win._pending_github_batch_bindings = []
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                app.quit()

        app.connect("activate", on_activate)
        try:
            app.run([])
        finally:
            tmp_obj.cleanup()
        if errors:
            raise errors[0]


if __name__ == "__main__":
    unittest.main()
