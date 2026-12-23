"""Discovery and unprivileged refresh helpers for AppPilot software updates."""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, fields
from pathlib import Path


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
    is_app: bool = False


_FLATPAK_RUNTIME_PREFIXES = (
    "org.freedesktop.platform",
    "org.freedesktop.sdk",
    "org.freedesktop.linuxaudio.",
    "org.gnome.platform",
    "org.gnome.sdk",
    "org.kde.platform",
    "org.kde.sdk",
    "org.kde.kstyle.",
    "org.kde.waylanddecoration.",
    "org.kde.platformtheme.",
    "org.gtk.gtk3theme.",
    "org.fcitx.fcitx5.addon.",
)
_FLATPAK_RUNTIME_SUFFIXES = (".locale", ".debug", ".docs", ".sources", ".codecs", ".baseapp", ".runtime")
_SNAP_RUNTIME_NAMES = frozenset(
    {
        "bare",
        "core",
        "snapd",
        "snapd-desktop-integration",
        "gtk-common-themes",
        "gtk2-common-themes",
        "icon-themes",
        "sound-themes",
        "cups",
        "pc",
        "pc-kernel",
    }
)
_SNAP_RUNTIME_RE = re.compile(r"^(core\d+|gnome-\d+-\d+|kf\d+-\d+|kde-frameworks-\d+.*|mesa-\d+|ffmpeg-\d+|qt-\d+.*)$")


def _is_flatpak_runtime_id(app_id: str) -> bool:
    low = (app_id or "").strip().lower()
    if not low:
        return True
    if any(low == p or low.startswith(p if p.endswith(".") else f"{p}.") for p in _FLATPAK_RUNTIME_PREFIXES):
        return True
    return any(low.endswith(s) for s in _FLATPAK_RUNTIME_SUFFIXES)


def _is_snap_runtime_name(name: str) -> bool:
    low = (name or "").strip().lower()
    if not low:
        return True
    return low in _SNAP_RUNTIME_NAMES or bool(_SNAP_RUNTIME_RE.match(low))


def is_runtime_or_system_update(item: UpdateItem) -> bool:
    """Return True when an update is a runtime/base/library component rather than a desktop app."""
    if item.pkg_kind == "flatpak":
        return _is_flatpak_runtime_id(item.package)
    if item.pkg_kind == "snap":
        return _is_snap_runtime_name(item.package)
    return True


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
            encoding="utf-8",
            errors="replace",
            env=_clean_c_env(),
            timeout=5,
            check=False,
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
                is_app=not _is_flatpak_runtime_id(app_id),
            )
        )
    return items


def parse_snap_installed_versions(stdout: str) -> dict[str, str]:
    versions: dict[str, str] = {}
    saw_header = False
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split()
        if not saw_header and parts[0].lower() == "name" and (len(parts) < 2 or parts[1].lower() == "version"):
            saw_header = True
            continue
        if len(parts) >= 2:
            saw_header = True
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
        if low.startswith(("all snaps up to date", "no snaps")):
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
                is_app=not _is_snap_runtime_name(snap_name),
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
        from gi.repository import Gio, GLib  # ty: ignore[missing-module-member]
    except (ImportError, ValueError):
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
    except (GLib.Error, TypeError, ValueError, IndexError):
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
        from gi.repository import Gio, GLib  # ty: ignore[missing-module-member]
    except (ImportError, ValueError):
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
    except (GLib.Error, TypeError, ValueError, IndexError) as exc:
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
            except (TypeError, ValueError):
                pass
        elif signal_name == "Finished":
            try:
                exit_code, _runtime = params.unpack()
                _finish(int(exit_code) == PK_EXIT_SUCCESS, str(state["err"] or ""))
            except (TypeError, ValueError):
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
        except (GLib.Error, TypeError):
            pass
        _finish(False, _("Cache refresh timed out"))
        return False

    ctx.push_thread_default()
    timeout_source = None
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
        timeout_source = GLib.timeout_source_new_seconds(max(5, int(timeout_sec)))
        timeout_source.set_callback(_on_timeout)
        timeout_source.attach(ctx)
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
    except (GLib.Error, TypeError, ValueError, RuntimeError) as exc:
        _finish(False, str(exc))
    finally:
        if timeout_source is not None:
            timeout_source.destroy()
        for sid in subs:
            try:
                bus.signal_unsubscribe(sid)
            except (GLib.Error, TypeError):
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
            encoding="utf-8",
            errors="replace",
            env=_clean_c_env(),
            timeout=25,
            check=False,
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
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=15,
                check=False,
            )
            inst_map = parse_flatpak_installed_versions(r_inst.stdout) if r_inst.returncode == 0 else {}
            res = subprocess.run(
                ["flatpak", "remote-ls", "--updates", f"--{scope}", "--columns=application,name,version,branch,origin"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=30,
                check=False,
            )
            if res.returncode == 0:
                all_items.extend(parse_flatpak_updates(res.stdout, scope, inst_map))
            else:
                err = res.stderr.strip() or res.stdout.strip()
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
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=15,
            check=False,
        )
        inst_map = parse_snap_installed_versions(r_inst.stdout) if r_inst.returncode == 0 else {}
        res = subprocess.run(
            ["snap", "refresh", "--list"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=30,
            check=False,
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


SYSTEMD_UNIT_NAME = "apppilot-update-check"
NOTIFY_STATE_SCHEMA = 1


def update_notify_state_path() -> Path:
    cache_home = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(cache_home) if cache_home else Path.home() / ".cache"
    return base / "apppilot" / "update_notify_state.json"


def compute_updates_fingerprint(items: list[UpdateItem]) -> str:
    if not items:
        return ""
    tokens = sorted(f"{update_item_uid(it)}={it.new_version}" for it in items)
    return "\n".join(tokens)


def load_notified_fingerprint() -> str:
    path = update_notify_state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict) or data.get("schema") != NOTIFY_STATE_SCHEMA:
        return ""
    fp = data.get("fingerprint")
    return fp if isinstance(fp, str) else ""


def load_cached_update_count() -> int:
    path = update_notify_state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(data, dict) or data.get("schema") != NOTIFY_STATE_SCHEMA:
        return 0
    raw = data.get("count")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return 0


_UPDATE_ITEM_FIELDS = {f.name for f in fields(UpdateItem)}


def load_cached_update_items() -> list[UpdateItem]:
    path = update_notify_state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, dict) or data.get("schema") != NOTIFY_STATE_SCHEMA:
        return []
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        return []
    result: list[UpdateItem] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        filtered = {k: v for k, v in entry.items() if k in _UPDATE_ITEM_FIELDS}
        if not filtered.get("pkg_kind") or not filtered.get("package"):
            continue
        try:
            result.append(UpdateItem(**filtered))
        except TypeError:
            continue
    return result


def save_notified_fingerprint(
    fingerprint: str,
    *,
    count: int | None = None,
    items: list[UpdateItem] | None = None,
) -> None:
    path = update_notify_state_path()
    if items is not None:
        count_val = len(items)
        items_payload = [asdict(it) for it in items]
    else:
        count_val = max(0, int(count)) if count is not None else len([ln for ln in fingerprint.splitlines() if ln])
        items_payload = [] if (count_val == 0 or not fingerprint) else None
    payload: dict = {
        "schema": NOTIFY_STATE_SCHEMA,
        "fingerprint": fingerprint,
        "count": count_val,
        "updated_at": round(time.time(), 3),
    }
    if items_payload is not None:
        payload["items"] = items_payload
    tmp_path = path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_path, path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def format_update_notification(items: list[UpdateItem]) -> tuple[str, str]:
    count = len(items)
    if count == 1:
        title = _("1 software update available")
    else:
        title = _("{count} software updates available").format(count=count)
    deb_cnt = sum(1 for it in items if it.pkg_kind == "deb")
    fp_cnt = sum(1 for it in items if it.pkg_kind == "flatpak")
    snap_cnt = sum(1 for it in items if it.pkg_kind == "snap")
    sec_cnt = sum(1 for it in items if it.is_security)
    parts: list[str] = []
    if deb_cnt:
        parts.append(f"{deb_cnt} deb")
    if fp_cnt:
        parts.append(f"{fp_cnt} Flatpak")
    if snap_cnt:
        parts.append(f"{snap_cnt} Snap")
    lines = [" · ".join(parts)] if parts else []
    if sec_cnt:
        lines.append(_("Includes {count} security updates").format(count=sec_cnt))
    else:
        sample = ", ".join(it.name for it in items[:3])
        if sample:
            lines.append(sample + ("…" if count > 3 else ""))
    return title, "\n".join(lines)


def send_desktop_notification(
    title: str,
    body: str,
    *,
    desktop_id: str = "dev.apppilot.AppPilot",
) -> bool:
    if not shutil.which("notify-send"):
        return False
    cmd = [
        "notify-send",
        "-a",
        "AppPilot",
        "-i",
        "apppilot",
        "-h",
        f"string:desktop-entry:{desktop_id}",
        title,
        body,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False)
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def run_update_check_and_notify(
    *,
    refresh_apt: bool = True,
    force_refresh: bool = False,
    desktop_id: str = "dev.apppilot.AppPilot",
) -> int:
    items, notes = discover_available_updates(refresh_apt=refresh_apt, force_refresh=force_refresh)
    if not items:
        if not any(k in notes for k in ("apt", "flatpak", "snap")):
            save_notified_fingerprint("", count=0, items=[])
        return 0
    fp = compute_updates_fingerprint(items)
    if fp and fp == load_notified_fingerprint():
        return 0
    title, body = format_update_notification(items)
    if send_desktop_notification(title, body, desktop_id=desktop_id):
        save_notified_fingerprint(fp, count=len(items), items=items)
    return 0


def systemd_user_unit_dir() -> Path:
    cfg_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(cfg_home) if cfg_home else Path.home() / ".config"
    return base / "systemd" / "user"


def _systemd_quote(arg: str) -> str:
    if "\r" in arg or "\n" in arg:
        raise ValueError("ExecStart argument must not contain newlines")
    if not arg or any(ch.isspace() or ch in '"\\\'%$' for ch in arg):
        escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
        return f'"{escaped}"'
    return arg


def resolve_notify_exec_command(bin_path: str) -> str:
    appimage = os.environ.get("APPIMAGE", "").strip()
    target = appimage if (appimage and os.path.isfile(appimage)) else bin_path
    return f"{_systemd_quote(target)} --check-updates-notify"


def render_systemd_units(exec_cmd: str) -> tuple[str, str]:
    service = (
        "[Unit]\n"
        "Description=AppPilot background update check\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={exec_cmd}\n"
    )
    timer = (
        "[Unit]\n"
        "Description=Check for software updates twice daily (AppPilot)\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=10min\n"
        "OnUnitActiveSec=12h\n"
        "RandomizedDelaySec=15m\n"
        "Persistent=true\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )
    return service, timer


def is_update_timer_enabled(unit_dir: Path | None = None) -> bool:
    target_dir = unit_dir or systemd_user_unit_dir()
    timer_path = target_dir / f"{SYSTEMD_UNIT_NAME}.timer"
    if not timer_path.is_file():
        return False
    if unit_dir is None and shutil.which("systemctl"):
        try:
            res = subprocess.run(
                ["systemctl", "--user", "is-enabled", f"{SYSTEMD_UNIT_NAME}.timer"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
            return res.returncode == 0 and res.stdout.strip() == "enabled"
        except (OSError, subprocess.SubprocessError):
            return False
    return True


def set_update_timer_enabled(
    enabled: bool,
    bin_path: str,
    *,
    unit_dir: Path | None = None,
) -> tuple[bool, str]:
    target_dir = unit_dir or systemd_user_unit_dir()
    service_path = target_dir / f"{SYSTEMD_UNIT_NAME}.service"
    timer_path = target_dir / f"{SYSTEMD_UNIT_NAME}.timer"
    use_systemctl = unit_dir is None

    if use_systemctl and not shutil.which("systemctl"):
        return False, _("systemctl is not available on this system")

    if enabled:
        exec_cmd = resolve_notify_exec_command(bin_path)
        service_txt, timer_txt = render_systemd_units(exec_cmd)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            service_path.write_text(service_txt, encoding="utf-8")
            timer_path.write_text(timer_txt, encoding="utf-8")
        except OSError as exc:
            return False, str(exc)
        if use_systemctl:
            for cmd in (
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", f"{SYSTEMD_UNIT_NAME}.timer"],
            ):
                try:
                    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, check=False)
                except (OSError, subprocess.SubprocessError) as exc:
                    return False, str(exc)
                if res.returncode != 0:
                    return False, (res.stderr.strip() or res.stdout.strip() or f"exit {res.returncode}")
        return True, ""

    if use_systemctl:
        try:
            subprocess.run(
                ["systemctl", "--user", "disable", "--now", f"{SYSTEMD_UNIT_NAME}.timer"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    for path in (service_path, timer_path):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            return False, str(exc)
    if use_systemctl:
        try:
            subprocess.run(
                ["systemctl", "--user", "daemon-reload"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    return True, ""


APP_RELEASES_API = "https://api.github.com/repos/jiujiujiur0000/AppPilot/releases/latest"
APP_RELEASES_PAGE = "https://github.com/jiujiujiur0000/AppPilot/releases/latest"
_MAX_RELEASE_JSON_BYTES = 2 * 1024 * 1024
_MAX_APPIMAGE_DOWNLOAD_BYTES = 512 * 1024 * 1024
_ELF_MACHINE_BY_ARCH = {"x86_64": 0x3E, "aarch64": 0xB7}


def parse_release_version(tag: str) -> str:
    return tag.strip().lstrip("vV")


def _parse_version_parts(ver: str) -> tuple[tuple[int, ...], str] | None:
    raw = parse_release_version(ver).split("+", 1)[0]
    core, sep, pre = raw.partition("-")
    parts = core.split(".")
    if not parts:
        return None
    nums: list[int] = []
    for p in parts:
        if not p.isdigit():
            return None
        nums.append(int(p))
    return tuple(nums), (pre if sep else "")


def _version_tuple(ver: str) -> tuple[int, ...] | None:
    parsed = _parse_version_parts(ver)
    return parsed[0] if parsed is not None else None


def is_version_newer(latest: str, current: str) -> bool:
    lp = _parse_version_parts(latest)
    cp = _parse_version_parts(current)
    if lp is None or cp is None:
        return False
    lt, lpre = lp
    ct, cpre = cp
    width = max(len(lt), len(ct))
    lt_pad = lt + (0,) * (width - len(lt))
    ct_pad = ct + (0,) * (width - len(ct))
    if lt_pad != ct_pad:
        return lt_pad > ct_pad
    if not lpre and cpre:
        return True
    if lpre and not cpre:
        return False
    return lpre > cpre


def _normalize_appimage_arch(machine: str | None = None) -> str:
    raw = (machine if machine is not None else os.uname().machine).strip().lower()
    if raw in ("x86_64", "amd64"):
        return "x86_64"
    if raw in ("aarch64", "arm64"):
        return "aarch64"
    return raw


def _open_https_strict(req, *, timeout: float):
    import urllib.error
    import urllib.parse
    import urllib.request

    class _StrictHttpsRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if urllib.parse.urlsplit(newurl).scheme.lower() != "https":
                raise urllib.error.URLError("Refusing redirect to non-HTTPS URL")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(_StrictHttpsRedirect())
    return opener.open(req, timeout=timeout)


def _is_valid_appimage_elf(path: Path, expected_arch: str | None = None) -> bool:
    try:
        with open(path, "rb") as fh:
            hdr = fh.read(20)
    except OSError:
        return False
    if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
        return False
    if hdr[8:11] not in (b"AI\x01", b"AI\x02"):
        return False
    if expected_arch:
        norm = _normalize_appimage_arch(expected_arch)
        want_machine = _ELF_MACHINE_BY_ARCH.get(norm)
        if want_machine is not None:
            endian = "<" if hdr[5] == 1 else (">" if hdr[5] == 2 else "")
            if not endian:
                return False
            e_machine = struct.unpack_from(f"{endian}H", hdr, 18)[0]
            if e_machine != want_machine:
                return False
    return True


def check_appimage_latest_release(
    current_version: str,
    *,
    timeout: float = 8.0,
    arch: str | None = None,
) -> tuple[str, str, str] | None:
    """Return (version, download_url, html_url) if a newer GitHub release exists, else None."""
    import http.client
    import urllib.error
    import urllib.request

    req = urllib.request.Request(
        APP_RELEASES_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "AppPilot",
        },
    )
    try:
        with _open_https_strict(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            raw = resp.read(_MAX_RELEASE_JSON_BYTES + 1)
            if len(raw) > _MAX_RELEASE_JSON_BYTES:
                return None
            data = json.loads(raw.decode("utf-8"))
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None
    latest = parse_release_version(str(data.get("tag_name") or ""))
    if not latest or not is_version_newer(latest, current_version):
        return None

    raw_html_url = str(data.get("html_url") or "")
    html_url = raw_html_url if raw_html_url.startswith("https://") else APP_RELEASES_PAGE
    target_arch = _normalize_appimage_arch(arch)
    download_url = ""
    assets = data.get("assets")
    if isinstance(assets, list):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "")
            url = str(asset.get("browser_download_url") or "")
            if (
                name.endswith(".AppImage")
                and target_arch in name
                and url.startswith("https://")
            ):
                download_url = url
                break
    return latest, download_url, html_url


def download_and_replace_appimage(
    download_url: str,
    target_path: str,
    *,
    progress_cb: Callable[[float | None, str], None] | None = None,
    timeout: float = 60.0,
    expected_arch: str | None = None,
) -> tuple[bool, str]:
    """Download an AppImage asset over HTTPS and atomically replace target_path."""
    import http.client
    import urllib.error
    import urllib.request

    if not download_url.startswith("https://"):
        return False, _("Refusing non-HTTPS update URL")
    target = Path(target_path)
    if not target.is_file():
        return False, _("Target AppImage not found: {path}").format(path=target_path)
    tmp_path: Path | None = None
    fd = -1
    req = urllib.request.Request(download_url, headers={"User-Agent": "AppPilot"})
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".update.tmp", dir=target.parent)
        tmp_path = Path(tmp_name)
        with _open_https_strict(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise OSError(f"HTTP {resp.status}")
            raw_len = resp.headers.get("Content-Length", "")
            total = int(raw_len) if raw_len.isdigit() and int(raw_len) > 0 else 0
            if total > _MAX_APPIMAGE_DOWNLOAD_BYTES:
                raise OSError(_("Downloaded update exceeds maximum allowed size"))
            written = 0
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > _MAX_APPIMAGE_DOWNLOAD_BYTES:
                        raise OSError(_("Downloaded update exceeds maximum allowed size"))
                    fh.write(chunk)
                    if progress_cb and total > 0:
                        progress_cb(min(0.99, written / total), _("Downloading AppPilot update…"))
        if written < 20:
            raise OSError(_("Downloaded file is empty"))
        if total > 0 and written != total:
            raise OSError(_("Downloaded update is incomplete"))
        arch_to_check = expected_arch if expected_arch is not None else os.uname().machine
        if not _is_valid_appimage_elf(tmp_path, arch_to_check):
            raise OSError(_("Downloaded file is not a valid AppImage"))
        os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, target)
        if progress_cb:
            progress_cb(1.0, _("Completed"))
        return True, ""
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError) as exc:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return False, str(exc)
