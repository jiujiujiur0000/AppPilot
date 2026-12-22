"""Discovery and unprivileged refresh helpers for DebPilot software updates."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import os
import re
import shutil
import subprocess
from typing import Callable


def _default_translate(text: str) -> str:
    return text


_ = _default_translate


def set_translator(fn: Callable[[str], str]) -> None:
    global _
    _ = fn


PK_DEST = "org.freedesktop.PackageKit"
PK_PATH = "/org/freedesktop/PackageKit"
PK_IFACE = "org.freedesktop.PackageKit"
PK_TX_IFACE = "org.freedesktop.PackageKit.Transaction"
PK_REFRESH_ACTION = "org.freedesktop.packagekit.system-sources-refresh"
PK_AUTH_YES = 1
PK_EXIT_SUCCESS = 1

APT_UPGRADABLE_RE = re.compile(
    r"^(?P<pkg>[^\s/]+)/(?P<suite>\S+)\s+(?P<new_ver>\S+)\s+(?P<arch>\S+)\s+\[upgradable from:\s+(?P<cur_ver>[^\]]+)\]"
)
SNAP_PCT_RE = re.compile(r"(\d{1,3})%")


@dataclass
class UpdateItem:
    pkg_kind: str  # "deb" | "flatpak" | "snap"
    package: str
    name: str
    current_version: str
    new_version: str
    arch: str = ""
    origin: str = ""
    size_text: str = ""
    is_security: bool = False
    install_scope: str = "system"  # "user" | "system"
    branch: str = ""
    icon_value: str = ""
    summary: str = ""


def update_item_uid(item: UpdateItem) -> str:
    if item.pkg_kind == "flatpak":
        return f"flatpak:{item.install_scope}:{item.package}:{item.branch}"
    return f"{item.pkg_kind}:{item.package}"


def _clean_c_env() -> dict[str, str]:
    env = os.environ.copy()
    env["LANG"] = "C.UTF-8"
    env["LC_ALL"] = "C.UTF-8"
    env["LANGUAGE"] = "C"
    return env


def _native_dpkg_arch() -> str:
    try:
        res = subprocess.run(
            ["dpkg", "--print-architecture"],
            capture_output=True,
            text=True,
            env=_clean_c_env(),
            timeout=5,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def parse_apt_upgradable(stdout: str, *, native_arch: str = "") -> list[UpdateItem]:
    items: list[UpdateItem] = []
    seen: set[str] = set()
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("Listing"):
            continue
        m = APT_UPGRADABLE_RE.match(line)
        if not m:
            continue
        pkg = m.group("pkg").strip()
        suite = m.group("suite").strip()
        new_ver = m.group("new_ver").strip()
        arch = m.group("arch").strip()
        cur_ver = m.group("cur_ver").strip()
        if native_arch and arch and arch not in ("all", native_arch) and ":" not in pkg:
            pkg_id = f"{pkg}:{arch}"
        else:
            pkg_id = pkg
        if pkg_id in seen:
            continue
        seen.add(pkg_id)
        suites = [s.strip() for s in suite.split(",") if s.strip()]
        is_sec = any("security" in s.lower() for s in suites)
        origin = suites[0] if suites else ""
        items.append(
            UpdateItem(
                pkg_kind="deb",
                package=pkg_id,
                name=pkg,
                current_version=cur_ver,
                new_version=new_ver,
                arch=arch,
                origin=origin,
                is_security=is_sec,
                install_scope="system",
            )
        )
    return items


def parse_flatpak_installed_versions(stdout: str) -> dict[tuple[str, str], str]:
    versions: dict[tuple[str, str], str] = {}
    for raw in (stdout or "").splitlines():
        parts = raw.split("\t")
        if len(parts) < 3:
            continue
        app_id = parts[0].strip()
        branch = parts[1].strip()
        ver = parts[2].strip()
        if app_id:
            versions[(app_id, branch)] = ver
    return versions


def parse_flatpak_updates(
    stdout: str,
    scope: str,
    installed_versions: dict[tuple[str, str], str] | None = None,
) -> list[UpdateItem]:
    items: list[UpdateItem] = []
    seen: set[tuple[str, str]] = set()
    inst = installed_versions or {}
    for raw in (stdout or "").splitlines():
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 1:
            continue
        app_id = parts[0].strip()
        if not app_id or app_id.lower() in ("application", "application id"):
            continue
        name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else app_id
        new_ver = parts[2].strip() if len(parts) > 2 else ""
        branch = parts[3].strip() if len(parts) > 3 else ""
        origin = parts[4].strip() if len(parts) > 4 else ""
        key = (app_id, branch)
        if key in seen:
            continue
        seen.add(key)
        cur_ver = inst.get(key, "")
        items.append(
            UpdateItem(
                pkg_kind="flatpak",
                package=app_id,
                name=name,
                current_version=cur_ver,
                new_version=new_ver or branch,
                origin=origin,
                install_scope=scope,
                branch=branch,
            )
        )
    return items


def parse_snap_installed_versions(stdout: str) -> dict[str, str]:
    versions: dict[str, str] = {}
    for idx, raw in enumerate((stdout or "").splitlines()):
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        if idx == 0 and parts[0].lower() == "name":
            continue
        if len(parts) >= 2:
            versions[parts[0]] = parts[1]
    return versions


def parse_snap_updates(
    stdout: str,
    installed_versions: dict[str, str] | None = None,
) -> list[UpdateItem]:
    items: list[UpdateItem] = []
    seen: set[str] = set()
    inst = installed_versions or {}
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("all snaps up to date") or low.startswith("no snaps"):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        if parts[0].lower() == "name" and parts[1].lower() == "version":
            continue
        snap_name = parts[0]
        if snap_name in seen:
            continue
        seen.add(snap_name)
        new_ver = parts[1]
        size_text = parts[3] if len(parts) > 3 else ""
        publisher = parts[4] if len(parts) > 4 else ""
        items.append(
            UpdateItem(
                pkg_kind="snap",
                package=snap_name,
                name=snap_name,
                current_version=inst.get(snap_name, ""),
                new_version=new_ver,
                origin=publisher,
                size_text=size_text,
                install_scope="system",
            )
        )
    return items


def parse_snap_progress(line: str) -> tuple[float | None, str]:
    clean = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", (line or "")).strip()
    if not clean:
        return None, ""
    m = SNAP_PCT_RE.search(clean)
    if m:
        pct = max(0, min(100, int(m.group(1))))
        return pct / 100.0, clean
    return None, clean


def check_packagekit_refresh_allowed() -> tuple[bool, str]:
    """Return (allowed_without_auth, reason) for PackageKit cache refresh."""
    try:
        from gi.repository import Gio, GLib
    except Exception:
        return False, "unavailable"

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        res = bus.call_sync(
            PK_DEST,
            PK_PATH,
            PK_IFACE,
            "CanAuthorize",
            GLib.Variant("(s)", (PK_REFRESH_ACTION,)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        auth_val = int(res.unpack()[0])
    except Exception:
        return False, "unavailable"

    if auth_val == PK_AUTH_YES:
        return True, ""
    return False, "auth_required"


def refresh_apt_cache_packagekit(*, force: bool = False, timeout_sec: float = 45.0) -> tuple[bool, str]:
    """Refresh APT metadata via PackageKit D-Bus without prompting for sudo."""
    allowed, reason = check_packagekit_refresh_allowed()
    if not allowed:
        return False, reason

    try:
        from gi.repository import Gio, GLib
    except Exception:
        return False, "unavailable"

    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        tx_res = bus.call_sync(
            PK_DEST,
            PK_PATH,
            PK_IFACE,
            "CreateTransaction",
            None,
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
        tx_path = str(tx_res.unpack()[0])
    except Exception as exc:
        return False, str(exc)

    ctx = GLib.MainContext.new()
    loop = GLib.MainLoop(ctx)
    state: dict[str, object] = {"done": False, "ok": False, "err": ""}
    subs: list[int] = []

    def _finish(ok: bool, err: str = "") -> None:
        if state["done"]:
            return
        state["done"] = True
        state["ok"] = ok
        if err and not state["err"]:
            state["err"] = err
        loop.quit()

    def _on_signal(_conn, _sender, _obj_path, _iface, signal_name, params) -> None:
        if signal_name == "ErrorCode":
            try:
                _code, details = params.unpack()
                state["err"] = str(details or "")
            except Exception:
                pass
        elif signal_name == "Finished":
            try:
                exit_code, _runtime = params.unpack()
                _finish(int(exit_code) == PK_EXIT_SUCCESS, str(state["err"] or ""))
            except Exception:
                _finish(False, str(state["err"] or ""))

    def _on_timeout() -> bool:
        try:
            bus.call(
                PK_DEST,
                tx_path,
                PK_TX_IFACE,
                "Cancel",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
                None,
            )
        except Exception:
            pass
        _finish(False, _("Cache refresh timed out"))
        return False

    ctx.push_thread_default()
    timeout_id = 0
    try:
        for sig in ("Finished", "ErrorCode"):
            subs.append(
                bus.signal_subscribe(
                    PK_DEST,
                    PK_TX_IFACE,
                    sig,
                    tx_path,
                    None,
                    Gio.DBusSignalFlags.NONE,
                    _on_signal,
                )
            )
        timeout_id = GLib.timeout_add_seconds(max(5, int(timeout_sec)), _on_timeout)
        bus.call_sync(
            PK_DEST,
            tx_path,
            PK_TX_IFACE,
            "RefreshCache",
            GLib.Variant("(b)", (bool(force),)),
            None,
            Gio.DBusCallFlags.NONE,
            10000,
            None,
        )
        loop.run()
    except Exception as exc:
        _finish(False, str(exc))
    finally:
        if timeout_id:
            source = ctx.find_source_by_id(timeout_id)
            if source is not None:
                source.destroy()
        for sid in subs:
            try:
                bus.signal_unsubscribe(sid)
            except Exception:
                pass
        ctx.pop_thread_default()

    return bool(state["ok"]), str(state["err"] or "")


def _list_apt_updates() -> tuple[list[UpdateItem], str]:
    if not shutil.which("apt"):
        return [], ""
    try:
        res = subprocess.run(
            ["apt", "list", "--upgradable"],
            capture_output=True,
            text=True,
            env=_clean_c_env(),
            timeout=25,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], str(exc)
    if res.returncode != 0:
        return [], (res.stderr.strip() or res.stdout.strip())
    return parse_apt_upgradable(res.stdout, native_arch=_native_dpkg_arch()), ""


def _list_flatpak_updates() -> tuple[list[UpdateItem], str]:
    if not shutil.which("flatpak"):
        return [], ""
    env = _clean_c_env()
    all_items: list[UpdateItem] = []
    errors: list[str] = []
    for scope in ("user", "system"):
        try:
            r_inst = subprocess.run(
                ["flatpak", "list", f"--{scope}", "--columns=application,branch,version"],
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            inst_map = parse_flatpak_installed_versions(r_inst.stdout) if r_inst.returncode == 0 else {}
            res = subprocess.run(
                ["flatpak", "remote-ls", "--updates", f"--{scope}", "--columns=application,name,version,branch,origin"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
            )
            if res.returncode == 0:
                all_items.extend(parse_flatpak_updates(res.stdout, scope, inst_map))
            else:
                err = res.stderr.strip()
                if err and "no remotes" not in err.lower() and "not installed" not in err.lower():
                    errors.append(err)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(str(exc))
    return all_items, "; ".join(errors)


def _list_snap_updates() -> tuple[list[UpdateItem], str]:
    if not shutil.which("snap"):
        return [], ""
    env = _clean_c_env()
    try:
        r_inst = subprocess.run(
            ["snap", "list"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        inst_map = parse_snap_installed_versions(r_inst.stdout) if r_inst.returncode == 0 else {}
        res = subprocess.run(
            ["snap", "refresh", "--list"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], str(exc)
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip()
        if "no updates" in err.lower() or "all snaps up to date" in err.lower():
            return [], ""
        return [], err
    return parse_snap_updates(res.stdout, inst_map), ""


def sort_update_items(items: list[UpdateItem]) -> list[UpdateItem]:
    kind_order = {"deb": 0, "flatpak": 1, "snap": 2}
    return sorted(
        items,
        key=lambda item: (
            0 if item.is_security else 1,
            kind_order.get(item.pkg_kind, 9),
            item.name.lower(),
            item.package.lower(),
        ),
    )


def discover_available_updates(
    *,
    refresh_apt: bool = False,
    force_refresh: bool = False,
) -> tuple[list[UpdateItem], dict[str, str]]:
    """Query available APT, Flatpak, and Snap updates without requiring sudo."""
    notes: dict[str, str] = {}

    def _apt_task() -> tuple[list[UpdateItem], str]:
        if refresh_apt:
            ok, err = refresh_apt_cache_packagekit(force=force_refresh)
            if not ok and err:
                notes["apt_refresh"] = err
        return _list_apt_updates()

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_apt = pool.submit(_apt_task)
        f_fp = pool.submit(_list_flatpak_updates)
        f_snap = pool.submit(_list_snap_updates)
        apt_items, apt_err = f_apt.result()
        fp_items, fp_err = f_fp.result()
        snap_items, snap_err = f_snap.result()

    if apt_err:
        notes["apt"] = apt_err
    if fp_err:
        notes["flatpak"] = fp_err
    if snap_err:
        notes["snap"] = snap_err

    return sort_update_items(apt_items + fp_items + snap_items), notes
