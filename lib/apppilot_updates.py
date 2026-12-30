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
from dataclasses import asdict, dataclass, field, fields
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
    if item.pkg_kind == "github":
        return False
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
    kind_order = {"deb": 0, "flatpak": 1, "snap": 2, "github": 3}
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

    if force_refresh:
        f_gh_kwargs = {"force_refresh": True}
    else:
        f_gh_kwargs = {}

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_apt = pool.submit(_apt_task)
        f_fp = pool.submit(_list_flatpak_updates)
        f_snap = pool.submit(_list_snap_updates)
        f_gh = pool.submit(discover_github_updates, **f_gh_kwargs)
        apt_items, apt_err = f_apt.result()
        fp_items, fp_err = f_fp.result()
        snap_items, snap_err = f_snap.result()
        gh_items, gh_err = f_gh.result()

    if apt_err:
        notes["apt"] = apt_err
    if fp_err:
        notes["flatpak"] = fp_err
    if snap_err:
        notes["snap"] = snap_err
    if gh_err:
        notes["github"] = gh_err

    return sort_update_items(apt_items + fp_items + snap_items + gh_items), notes


SYSTEMD_UNIT_NAME = "apppilot-update-check"
NOTIFY_STATE_SCHEMA = 1
STARTUP_UPDATE_CHECK_COOLDOWN_SEC = 5 * 60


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


def load_cached_updates_updated_at() -> float:
    path = update_notify_state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0.0
    if not isinstance(data, dict) or data.get("schema") != NOTIFY_STATE_SCHEMA:
        return 0.0
    raw = data.get("updated_at")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return 0.0


def load_last_notified_at() -> float:
    path = update_notify_state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0.0
    if not isinstance(data, dict) or data.get("schema") != NOTIFY_STATE_SCHEMA:
        return 0.0
    raw = data.get("last_notified_at")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
        return float(raw)
    return 0.0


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
    updated_at: float | None = None,
    last_notified_at: float | None = None,
) -> None:
    path = update_notify_state_path()
    if items is not None:
        count_val = len(items)
        items_payload = [asdict(it) for it in items]
    else:
        count_val = max(0, int(count)) if count is not None else len([ln for ln in fingerprint.splitlines() if ln])
        items_payload = [] if (count_val == 0 or not fingerprint) else None
    ts_val = round(time.time(), 3) if updated_at is None else round(float(updated_at), 3)
    notified_val = load_last_notified_at() if last_notified_at is None else float(last_notified_at)
    payload: dict = {
        "schema": NOTIFY_STATE_SCHEMA,
        "fingerprint": fingerprint,
        "count": count_val,
        "updated_at": ts_val,
    }
    if notified_val > 0:
        payload["last_notified_at"] = round(notified_val, 3)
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
    gh_cnt = sum(1 for it in items if it.pkg_kind == "github")
    sec_cnt = sum(1 for it in items if it.is_security)
    parts: list[str] = []
    if deb_cnt:
        parts.append(f"{deb_cnt} deb")
    if fp_cnt:
        parts.append(f"{fp_cnt} Flatpak")
    if snap_cnt:
        parts.append(f"{snap_cnt} Snap")
    if gh_cnt:
        parts.append(f"{gh_cnt} GitHub")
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
    del desktop_id  # Intentionally omit desktop-entry hint: GNOME Shell 50 destroys notify-send sources on exit when this.app is resolved.
    if not shutil.which("notify-send"):
        return False
    cmd = [
        "notify-send",
        "-a",
        "AppPilot",
        "-i",
        "apppilot",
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
        if not any(k in notes for k in ("apt", "flatpak", "snap", "github")):
            save_notified_fingerprint("", count=0, items=[])
        return 0
    fp = compute_updates_fingerprint(items)
    now = time.time()
    last_notified = load_last_notified_at()
    if last_notified > 0.0 and time.localtime(last_notified)[:3] == time.localtime(now)[:3]:
        save_notified_fingerprint(fp, count=len(items), items=items)
        return 0
    title, body = format_update_notification(items)
    if send_desktop_notification(title, body, desktop_id=desktop_id):
        save_notified_fingerprint(fp, count=len(items), items=items, last_notified_at=now)
    else:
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
        "Description=Check for software updates every 2 hours (AppPilot)\n"
        "\n"
        "[Timer]\n"
        "OnBootSec=10min\n"
        "OnUnitActiveSec=2h\n"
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


_PRERELEASE_RE = re.compile(
    r"^(?:alpha|beta|rc|pre|dev|nightly|canary|snapshot|preview)(?:[.\-_]?\d.*)?$",
    re.IGNORECASE,
)


def _parse_version_parts(ver: str) -> tuple[tuple[int, ...], str] | None:
    raw = re.sub(r"^\d+:", "", parse_release_version(ver)).split("+", 1)[0]
    core, sep, suffix = raw.partition("-")
    parts = core.split(".")
    if not parts:
        return None
    nums: list[int] = []
    for p in parts:
        if not p.isdigit():
            return None
        nums.append(int(p))
    # Only treat explicit prerelease tags as older than final; Debian revisions like -1 or -1.9.4 are final.
    pre = suffix if (sep and _PRERELEASE_RE.match(suffix)) else ""
    return tuple(nums), pre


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


def fetch_github_latest_tag_redirect(repo: str, *, timeout: float = 8.0) -> tuple[str, str]:
    """Resolve the latest release tag via github.com 302 redirect (0 GitHub API quota).

    Returns (tag, status) where status is 'ok', 'not_found', or 'error'.
    """
    import http.client
    import urllib.error
    import urllib.parse
    import urllib.request

    norm_repo = parse_github_repo_input(repo)
    if not norm_repo:
        return "", "error"

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    url = f"https://github.com/{norm_repo}/releases/latest"
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "AppPilot"})
    opener = urllib.request.build_opener(_NoRedirect())
    try:
        with opener.open(req, timeout=timeout):
            return "", "error"
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return "", "not_found"
        if exc.code in (301, 302, 303, 307, 308):
            loc = str(exc.headers.get("Location") or "").strip() if exc.headers else ""
            if loc.startswith("https://github.com/") and "/releases/tag/" in loc:
                raw_tag = loc.split("/releases/tag/", 1)[1].split("?", 1)[0].split("#", 1)[0].strip("/")
                tag = urllib.parse.unquote(raw_tag)
                if tag:
                    return tag, "ok"
        return "", "error"
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError):
        return "", "error"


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

    # Pre-check via github.com 302 redirect so up-to-date launches consume 0 API quota.
    tag, tag_status = fetch_github_latest_tag_redirect("jiujiujiur0000/AppPilot", timeout=timeout)
    if tag_status == "not_found":
        return None
    if tag_status == "ok":
        pre_latest = parse_release_version(tag)
        if not pre_latest or not is_version_newer(pre_latest, current_version):
            return None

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


# ---------------------------------------------------------------------------
# Lightweight GitHub Releases install & update tracking (owner/repo or URL)
# ---------------------------------------------------------------------------

GITHUB_SOURCES_SCHEMA = 1
_GH_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_GH_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_GH_BAD_EXTS = (".rpm", ".exe", ".dmg", ".msi", ".apk", ".zip", ".tar.gz", ".zsync", ".blockmap", ".sha256", ".sig", ".asc")
_GH_X64_EXCLUDE_RE = re.compile(r"(?:^|[^a-z0-9])(arm64|aarch64|armv7l?|armhf|armel|i386|i686|x86_32|32bit|riscv64|ppc64le|s390x|loong64)(?:$|[^a-z0-9])")
_GH_ARM64_EXCLUDE_RE = re.compile(r"(?:^|[^a-z0-9])(amd64|x86_64|x86-64|x64|i386|i686|x86_32|32bit|riscv64|ppc64le|s390x|loong64)(?:$|[^a-z0-9])")
_GH_X64_MATCH_RE = re.compile(r"(?:^|[^a-z0-9])(amd64|x86_64|x86-64|x64)(?:$|[^a-z0-9])")
_GH_ARM64_MATCH_RE = re.compile(r"(?:^|[^a-z0-9])(arm64|aarch64)(?:$|[^a-z0-9])")


def _fmt_gh_bytes(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


@dataclass
class GitHubAsset:
    name: str
    url: str
    kind: str  # "deb" | "appimage"
    size: int = 0

    @property
    def size_text(self) -> str:
        return _fmt_gh_bytes(self.size) if self.size > 0 else ""


@dataclass
class GitHubRelease:
    repo: str
    tag_name: str
    version: str
    name: str
    body: str
    html_url: str
    assets: list[GitHubAsset]
    etag: str = ""
    published_at: str = ""
    asset_downloads: dict[str, int] = field(default_factory=dict)


@dataclass
class GitHubBinding:
    repo: str
    asset_kind: str  # "deb" | "appimage"
    package: str
    app_name: str
    version: str
    asset_name: str = ""
    appimage_path: str = ""
    etag: str = ""
    cached_release: dict | None = None
    not_found_count: int = 0
    next_check_after: float = 0.0


_GITHUB_NOT_FOUND_BACKOFF_SECS = (6 * 3600, 24 * 3600, 7 * 86400)


def _github_not_found_msg() -> str:
    return _("GitHub repository or release not found")


def parse_github_repo_input(raw: str) -> str:
    """Parse 'owner/repo' or a GitHub repo/releases URL; return '' for ordinary search queries."""
    import urllib.parse

    text = (raw or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return ""
    owner = ""
    repo = ""
    low_text = text.lower()
    if low_text.startswith("git@github.com:"):
        ssh_path = text.split(":", 1)[1].strip("/")
        parts = [p for p in ssh_path.split("/") if p]
        if len(parts) != 2:
            return ""
        owner, repo = parts[0], parts[1]
    elif low_text.startswith("ssh://"):
        parsed = urllib.parse.urlsplit(text)
        if (parsed.hostname or "").lower() != "github.com":
            return ""
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) != 2:
            return ""
        owner, repo = parts[0], parts[1]
    elif low_text.startswith(("https://github.com/", "http://github.com/", "github.com/")):
        norm_url = text if "://" in text else f"https://{text}"
        parsed = urllib.parse.urlsplit(norm_url)
        if (parsed.hostname or "").lower() != "github.com":
            return ""
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 2:
            return ""
        if len(parts) > 2:
            if parts[2].lower() != "releases":
                return ""
            if len(parts) > 3 and parts[3].lower() not in ("latest", "tag"):
                return ""
        owner, repo = parts[0], parts[1]
    elif text.count("/") == 1:
        owner, repo = text.split("/", 1)
    else:
        return ""
    repo = repo.removesuffix(".git")
    if not owner or not repo or repo in (".", ".."):
        return ""
    if not _GH_OWNER_RE.match(owner) or not _GH_REPO_RE.match(repo):
        return ""
    return f"{owner}/{repo}"


_GH_DISTRO_PIN_RE = re.compile(
    r"(?:^|[^a-z0-9])(debian|ubuntu|fedora)(\d+(?:\.\d+)?)(?:$|[^a-z0-9])",
    re.IGNORECASE,
)


def _detect_host_distro() -> tuple[str, str]:
    try:
        text = Path("/etc/os-release").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", ""
    d_id = ""
    ver_id = ""
    for line in text.splitlines():
        if line.startswith("ID="):
            d_id = line.split("=", 1)[1].strip().strip('"').lower()
        elif line.startswith("VERSION_ID="):
            ver_id = line.split("=", 1)[1].strip().strip('"').lower()
    return d_id, ver_id


def _distro_pin_rank(filename_low: str, host_distro: tuple[str, str]) -> int:
    """0=exact distro match, 1=generic (no pin), 2=other distro pin."""
    m = _GH_DISTRO_PIN_RE.search(filename_low)
    if not m:
        return 1
    pin_id = m.group(1).lower()
    pin_ver = m.group(2).lower()
    host_id, host_ver = host_distro
    if host_id and pin_id == host_id and (not host_ver or host_ver == pin_ver or host_ver.startswith(pin_ver + ".") or pin_ver.startswith(host_ver + ".")):
        return 0
    return 2


def select_github_release_assets(
    raw_assets: list,
    *,
    arch: str | None = None,
    distro: tuple[str, str] | None = None,
    preferred_name: str = "",
) -> list[GitHubAsset]:
    """Keep host-compatible .deb / .AppImage HTTPS assets, collapsing distro variants to best match."""
    target_arch = _normalize_appimage_arch(arch)
    host_distro = _detect_host_distro() if distro is None else distro
    exclude_re = _GH_ARM64_EXCLUDE_RE if target_arch == "aarch64" else _GH_X64_EXCLUDE_RE
    match_re = _GH_ARM64_MATCH_RE if target_arch == "aarch64" else _GH_X64_MATCH_RE
    matched: list[tuple[tuple[int, int, int, int, str], GitHubAsset, int]] = []
    for raw in raw_assets:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or "").strip()
        url = str(raw.get("browser_download_url") or "").strip()
        if not name or not url.startswith("https://"):
            continue
        low = name.lower()
        if any(low.endswith(ext) for ext in _GH_BAD_EXTS):
            continue
        if low.endswith(".deb"):
            kind = "deb"
        elif low.endswith(".appimage"):
            kind = "appimage"
        else:
            continue
        if exclude_re.search(low):
            continue
        pref_rank = 0 if (preferred_name and name == preferred_name) else 1
        distro_rank = _distro_pin_rank(low, host_distro)
        exact_arch = 0 if match_re.search(low) else 1
        kind_rank = 0 if kind == "deb" else 1
        raw_sz = raw.get("size")
        size = raw_sz if isinstance(raw_sz, int) and not isinstance(raw_sz, bool) and raw_sz > 0 else 0
        matched.append(
            (
                (kind_rank, pref_rank, distro_rank, exact_arch, low),
                GitHubAsset(name=name, url=url, kind=kind, size=size),
                distro_rank,
            )
        )
    # Collapse distro-pinned variants (e.g. -debian12.deb on Ubuntu) when a better match exists for that format.
    out: list[tuple[tuple[int, int, int, str], GitHubAsset]] = []
    for kind in ("deb", "appimage"):
        group = [(key, asset, drank) for key, asset, drank in matched if asset.kind == kind]
        if not group:
            continue
        if preferred_name and any(a.name == preferred_name for _k, a, _d in group):
            group = [g for g in group if g[1].name == preferred_name]
        else:
            best_drank = min(g[2] for g in group)
            group = [g for g in group if g[2] == best_drank]
        group.sort(key=lambda g: (g[0][3], len(g[1].name), g[0][4]))
        for key, asset, _drank in group:
            out.append(((key[3], key[0], len(asset.name), key[4]), asset))
    out.sort(key=lambda pair: pair[0])
    return [asset for _key, asset in out]


_GH_STRIP_EXT_RE = re.compile(r"\.(?:deb|appimage)$", re.IGNORECASE)
_GH_STRIP_ARCH_RE = re.compile(r"(?:[_-](?:amd64|arm64|aarch64|x86_64|x86-64|x64|all|linux|ubuntu|debian))+$", re.IGNORECASE)
_GH_STRIP_VER_RE = re.compile(r"[_-]v?\d+(?:\.\d+)+(?:[-+~._a-z0-9]*)?$", re.IGNORECASE)


_DPKG_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]*$")


def query_installed_deb_versions(packages: list[str]) -> dict[str, tuple[str, str]]:
    """Query live dpkg status for candidate .deb package names; returns {pkg: (version, arch)}."""
    clean: list[str] = []
    seen: set[str] = set()
    for raw in packages:
        pkg = (raw or "").strip().lower()
        if pkg and pkg not in seen and _DPKG_PKG_RE.match(pkg):
            seen.add(pkg)
            clean.append(pkg)
    if not clean or not shutil.which("dpkg-query"):
        return {}
    try:
        res = subprocess.run(
            ["dpkg-query", "-W", "-f=${Package}\t${db:Status-Abbrev}\t${Version}\t${Architecture}\n", "--", *clean],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_clean_c_env(),
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    out: dict[str, tuple[str, str]] = {}
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        pkg, status, ver, arch = parts[0].strip(), parts[1].strip(), parts[2].strip(), parts[3].strip()
        if pkg and status.startswith("ii"):
            out[pkg] = (ver, arch)
    return out


def github_asset_candidate_names(
    asset_name: str,
    repo: str = "",
    *,
    allow_repo_fallback: bool = False,
) -> list[str]:
    """Return conservative lowercase package-name candidates derived from a release asset and repo."""
    cands: list[str] = []
    stem = _GH_STRIP_EXT_RE.sub("", (asset_name or "").strip())
    # Iteratively trim trailing arch/os and version tokens (e.g. foo_1.2.3-1_amd64.deb -> foo).
    cur = stem
    for _ in range(3):
        nxt = _GH_STRIP_ARCH_RE.sub("", cur)
        nxt = _GH_STRIP_VER_RE.sub("", nxt)
        if nxt == cur:
            break
        cur = nxt
    cur_low = cur.strip("._- ").lower()
    repo_low = (repo.rsplit("/", 1)[-1] if "/" in repo else repo).strip("._- ").lower()
    sources: list[str] = [cur, stem]
    # Avoid falling back to the repo name for distinct sibling subpackages (e.g. kiri-lite must not match kiri)
    # unless the caller confirms this is the sole asset of its kind in the release (e.g. opencode-desktop.deb).
    if repo_low and (allow_repo_fallback or not cur_low.startswith((f"{repo_low}-", f"{repo_low}_"))):
        sources.append(repo_low)
    for raw in sources:
        low = raw.strip("._- ").lower()
        if len(low) >= 2 and low not in cands:
            cands.append(low)
    return cands


def match_github_asset_for_binding(rel: GitHubRelease, binding: GitHubBinding) -> GitHubAsset | None:
    """Pick the best matching asset in rel for binding (exact asset name, package stem, then kind fallback)."""
    same_kind = [a for a in rel.assets if a.kind == binding.asset_kind]
    if not same_kind:
        return None
    if binding.asset_name:
        exact = next((a for a in same_kind if a.name == binding.asset_name), None)
        if exact is not None:
            return exact
    pkg_low = (binding.package or "").strip().lower()
    if pkg_low:
        for asset in same_kind:
            cands = github_asset_candidate_names(asset.name, rel.repo)
            if cands and cands[0] == pkg_low:
                return asset
        for asset in same_kind:
            if pkg_low in github_asset_candidate_names(asset.name, rel.repo):
                return asset
    return same_kind[0]


def select_github_companion_debs(
    rel: GitHubRelease,
    primary_asset: GitHubAsset,
    installed_versions: dict[str, tuple[str, str]] | None = None,
) -> list[GitHubAsset]:
    """Return sibling .deb assets in the same release that are already installed and older than rel.version."""
    if primary_asset.kind != "deb" or not rel.version:
        return []
    siblings = [a for a in rel.assets if a.kind == "deb" and a.name != primary_asset.name]
    if not siblings:
        return []
    prim_by_asset: dict[str, str] = {}
    cand_pkgs: list[str] = []
    for asset in siblings:
        cands = github_asset_candidate_names(asset.name, rel.repo)
        if cands:
            prim_by_asset[asset.name] = cands[0]
            cand_pkgs.append(cands[0])
    if not cand_pkgs:
        return []
    inst_map = query_installed_deb_versions(cand_pkgs) if installed_versions is None else installed_versions
    companions: list[GitHubAsset] = []
    for asset in siblings:
        pkg = prim_by_asset.get(asset.name, "")
        entry = inst_map.get(pkg) if pkg else None
        if entry is not None and is_version_newer(rel.version, entry[0]):
            companions.append(asset)
    return companions


def _release_to_cache_dict(rel: GitHubRelease) -> dict:
    return {
        "repo": rel.repo,
        "tag_name": rel.tag_name,
        "version": rel.version,
        "name": rel.name,
        "body": rel.body[:16384],
        "html_url": rel.html_url,
        "assets": [asdict(a) for a in rel.assets],
        "published_at": rel.published_at,
        "asset_downloads": dict(rel.asset_downloads),
    }


def _release_from_cache_dict(raw: dict | None, etag: str = "") -> GitHubRelease | None:
    if not isinstance(raw, dict):
        return None
    repo = str(raw.get("repo") or "").strip()
    if not repo:
        return None
    assets: list[GitHubAsset] = []
    for a in raw.get("assets") or []:
        if isinstance(a, dict) and a.get("name") and str(a.get("url") or "").startswith("https://"):
            kind = str(a.get("kind") or "")
            if kind in ("deb", "appimage"):
                sz = a.get("size")
                assets.append(
                    GitHubAsset(
                        name=str(a["name"]),
                        url=str(a["url"]),
                        kind=kind,
                        size=(sz if isinstance(sz, int) and not isinstance(sz, bool) and sz > 0 else 0),
                    )
                )
    raw_dl = raw.get("asset_downloads")
    asset_downloads: dict[str, int] = {}
    if isinstance(raw_dl, dict):
        for k, v in raw_dl.items():
            if isinstance(k, str) and k and isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                asset_downloads[k] = v
    return GitHubRelease(
        repo=repo,
        tag_name=str(raw.get("tag_name") or ""),
        version=str(raw.get("version") or ""),
        name=str(raw.get("name") or repo),
        body=str(raw.get("body") or ""),
        html_url=str(raw.get("html_url") or f"https://github.com/{repo}/releases"),
        assets=assets,
        etag=etag,
        published_at=str(raw.get("published_at") or "")[:10],
        asset_downloads=asset_downloads,
    )


def _github_token() -> str:
    return os.environ.get("APPPILOT_GITHUB_TOKEN", "").strip()


def fetch_github_latest_release(
    repo: str,
    *,
    etag: str = "",
    cached_release: dict | None = None,
    token: str = "",
    timeout: float = 12.0,
    arch: str | None = None,
) -> tuple[GitHubRelease | None, str]:
    """Fetch latest GitHub release with ETag (304 consumes 0 quota) and friendly error reporting."""
    import http.client
    import urllib.error
    import urllib.request

    norm_repo = parse_github_repo_input(repo)
    if not norm_repo:
        return None, _("Invalid GitHub repository format (expected owner/repo)")
    api_url = f"https://api.github.com/repos/{norm_repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "AppPilot",
    }
    if etag:
        headers["If-None-Match"] = etag
    eff_token = (token or _github_token()).strip()
    if eff_token:
        headers["Authorization"] = f"Bearer {eff_token}"
    req = urllib.request.Request(api_url, headers=headers)
    try:
        with _open_https_strict(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None, f"HTTP {resp.status}"
            new_etag = str(resp.headers.get("ETag") or "").strip()
            raw = resp.read(_MAX_RELEASE_JSON_BYTES + 1)
            if len(raw) > _MAX_RELEASE_JSON_BYTES:
                return None, _("GitHub release metadata is too large")
            data = json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            cached = _release_from_cache_dict(cached_release, etag=etag)
            if cached is not None:
                return cached, ""
            return None, _("No cached release data available")
        if exc.code == 404:
            return None, _github_not_found_msg()
        if exc.code in (403, 429):
            remaining = exc.headers.get("X-RateLimit-Remaining", "") if exc.headers else ""
            if remaining == "0" or exc.code == 429:
                reset_raw = exc.headers.get("X-RateLimit-Reset", "") if exc.headers else ""
                if reset_raw.isdigit():
                    reset_hm = time.strftime("%H:%M", time.localtime(int(reset_raw)))
                    return None, _("GitHub API rate limit reached; resets around {time}").format(time=reset_hm)
                return None, _("GitHub API rate limit reached; please try again later")
        return None, f"HTTP {exc.code}"
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
        return None, str(exc)

    if not isinstance(data, dict):
        return None, _("Unexpected GitHub response")
    tag_name = str(data.get("tag_name") or "").strip()
    version = parse_release_version(tag_name)
    raw_html = str(data.get("html_url") or "")
    html_url = raw_html if raw_html.startswith("https://") else f"https://github.com/{norm_repo}/releases"
    raw_assets = data.get("assets") or []
    assets = select_github_release_assets(raw_assets, arch=arch)
    asset_downloads: dict[str, int] = {}
    if isinstance(raw_assets, list):
        for entry in raw_assets[:80]:
            if not isinstance(entry, dict):
                continue
            aname = str(entry.get("name") or "").strip()
            dc = entry.get("download_count")
            if aname and isinstance(dc, int) and not isinstance(dc, bool) and dc >= 0:
                asset_downloads[aname] = dc
    raw_pub = str(data.get("published_at") or "").strip()
    published_at = raw_pub[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", raw_pub) else ""
    rel = GitHubRelease(
        repo=norm_repo,
        tag_name=tag_name,
        version=version or tag_name,
        name=str(data.get("name") or "").strip() or norm_repo.split("/", 1)[1],
        body=str(data.get("body") or "").strip(),
        html_url=html_url,
        assets=assets,
        etag=new_etag,
        published_at=published_at,
        asset_downloads=asset_downloads,
    )
    return rel, ""


def download_github_asset(
    download_url: str,
    dest_dir: Path,
    filename: str,
    *,
    kind: str,
    progress_cb: Callable[[float | None, str], None] | None = None,
    timeout: float = 120.0,
    expected_arch: str | None = None,
) -> tuple[bool, str]:
    """Download a GitHub .deb or .AppImage asset over HTTPS and verify magic bytes."""
    import http.client
    import urllib.error
    import urllib.request

    if not download_url.startswith("https://"):
        return False, _("Refusing non-HTTPS download URL")
    safe_name = os.path.basename(filename or "").strip()
    if not safe_name or safe_name in (".", "..") or "/" in safe_name:
        return False, _("Invalid asset filename")
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / safe_name
    tmp_path: Path | None = None
    fd = -1
    req = urllib.request.Request(download_url, headers={"User-Agent": "AppPilot"})
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".gh-dl-", suffix=".part", dir=dest_dir)
        tmp_path = Path(tmp_name)
        with _open_https_strict(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise OSError(f"HTTP {resp.status}")
            raw_len = resp.headers.get("Content-Length", "")
            total = int(raw_len) if raw_len.isdigit() and int(raw_len) > 0 else 0
            if total > _MAX_APPIMAGE_DOWNLOAD_BYTES:
                raise OSError(_("Downloaded file exceeds maximum allowed size"))
            written = 0
            last_emit_at = 0.0
            last_emit_pct = -1
            dl_label = _("Downloading {name}…").format(name=safe_name)
            with os.fdopen(fd, "wb") as fh:
                fd = -1
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > _MAX_APPIMAGE_DOWNLOAD_BYTES:
                        raise OSError(_("Downloaded file exceeds maximum allowed size"))
                    fh.write(chunk)
                    if progress_cb:
                        now = time.monotonic()
                        if total > 0:
                            frac = min(0.99, written / total)
                            pct_int = int(frac * 100)
                            if (
                                last_emit_pct < 0
                                or pct_int != last_emit_pct
                                or (now - last_emit_at) >= 0.1
                                or written >= total
                            ):
                                last_emit_at = now
                                last_emit_pct = pct_int
                                progress_cb(frac, f"{dl_label} ({_fmt_gh_bytes(written)} / {_fmt_gh_bytes(total)})")
                        elif last_emit_at == 0.0 or (now - last_emit_at) >= 0.15:
                            last_emit_at = now
                            progress_cb(None, f"{dl_label} ({_fmt_gh_bytes(written)})")
        if written < 20:
            raise OSError(_("Downloaded file is empty"))
        if total > 0 and written != total:
            raise OSError(_("Downloaded file is incomplete"))
        if kind == "deb":
            with open(tmp_path, "rb") as fh:
                magic = fh.read(8)
            if magic != b"!<arch>\n":
                raise OSError(_("Downloaded file is not a valid .deb package"))
        elif kind == "appimage":
            arch_to_check = expected_arch if expected_arch is not None else os.uname().machine
            if not _is_valid_appimage_elf(tmp_path, arch_to_check):
                raise OSError(_("Downloaded file is not a valid AppImage"))
            os.chmod(tmp_path, 0o755)
        else:
            raise OSError(_("Unsupported package type"))
        os.replace(tmp_path, target)
        return True, str(target)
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


def github_sources_path() -> Path:
    cfg_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(cfg_home) if cfg_home else Path.home() / ".config"
    return base / "apppilot" / "github_sources.json"


def load_github_bindings() -> dict[str, GitHubBinding]:
    path = github_sources_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(data, dict) or data.get("schema") != GITHUB_SOURCES_SCHEMA:
        return {}
    raw_repos = data.get("repos")
    if not isinstance(raw_repos, dict):
        return {}
    out: dict[str, GitHubBinding] = {}
    for key, val in raw_repos.items():
        if not isinstance(val, dict):
            continue
        repo = parse_github_repo_input(str(val.get("repo") or key))
        kind = str(val.get("asset_kind") or "")
        pkg = str(val.get("package") or "").strip()
        if not repo or kind not in ("deb", "appimage") or not pkg:
            continue
        cached_rel = val.get("cached_release")
        raw_nf = val.get("not_found_count", 0)
        nf_count = raw_nf if isinstance(raw_nf, int) and not isinstance(raw_nf, bool) and raw_nf > 0 else 0
        raw_next = val.get("next_check_after", 0.0)
        next_after = (
            float(raw_next)
            if isinstance(raw_next, (int, float)) and not isinstance(raw_next, bool) and raw_next > 0
            else 0.0
        )
        out[repo.lower()] = GitHubBinding(
            repo=repo,
            asset_kind=kind,
            package=pkg,
            app_name=str(val.get("app_name") or pkg).strip(),
            version=str(val.get("version") or "").strip(),
            asset_name=str(val.get("asset_name") or "").strip(),
            appimage_path=str(val.get("appimage_path") or "").strip(),
            etag=str(val.get("etag") or "").strip(),
            cached_release=cached_rel if isinstance(cached_rel, dict) else None,
            not_found_count=nf_count,
            next_check_after=next_after,
        )
    return out


def save_github_bindings(bindings: dict[str, GitHubBinding]) -> None:
    path = github_sources_path()
    payload = {
        "schema": GITHUB_SOURCES_SCHEMA,
        "repos": {b.repo: asdict(b) for b in bindings.values()},
    }
    tmp_path = path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, path)
    except OSError:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def upsert_github_binding(binding: GitHubBinding) -> None:
    bindings = load_github_bindings()
    bindings[binding.repo.lower()] = binding
    save_github_bindings(bindings)


def remove_github_binding(repo: str) -> None:
    norm = parse_github_repo_input(repo)
    if not norm:
        return
    bindings = load_github_bindings()
    if bindings.pop(norm.lower(), None) is not None:
        save_github_bindings(bindings)


def get_github_binding_for_app(pkg_kind: str, package: str) -> GitHubBinding | None:
    if pkg_kind not in ("deb", "appimage") or not package:
        return None
    for b in load_github_bindings().values():
        if b.asset_kind == pkg_kind and b.package == package:
            return b
    return None


def discover_github_updates(
    *,
    arch: str | None = None,
    force_refresh: bool = False,
) -> tuple[list[UpdateItem], str]:
    """Check tracked GitHub repositories for newer releases using ETags and 404 backoff."""
    bindings = load_github_bindings()
    if not bindings:
        return [], ""

    now = time.time()
    not_found_msg = _github_not_found_msg()
    to_check: list[GitHubBinding] = []
    results: list[tuple[GitHubBinding, GitHubRelease | None, str, bool]] = []
    for b in bindings.values():
        if not force_refresh and b.not_found_count > 0 and now < b.next_check_after:
            results.append((b, None, not_found_msg, True))
        else:
            to_check.append(b)

    def _check_one(b: GitHubBinding) -> tuple[GitHubBinding, GitHubRelease | None, str, bool]:
        eff_etag = b.etag
        # One-time backfill: bypass a stale ETag when cached release notes contain shields.io
        # download badges but asset_downloads hasn't been populated yet.
        needs_dl_backfill = (
            bool(eff_etag)
            and isinstance(b.cached_release, dict)
            and not b.cached_release.get("asset_downloads")
            and "img.shields.io/github/downloads/" in str(b.cached_release.get("body") or "")
        )
        if needs_dl_backfill:
            eff_etag = ""
        elif not force_refresh and isinstance(b.cached_release, dict) and b.not_found_count == 0:
            cached_tag = str(b.cached_release.get("tag_name") or "").strip()
            if cached_tag:
                remote_tag, tag_status = fetch_github_latest_tag_redirect(b.repo)
                if tag_status == "not_found":
                    return b, None, not_found_msg, False
                if tag_status == "ok" and remote_tag == cached_tag:
                    cached_rel = _release_from_cache_dict(b.cached_release, etag=b.etag)
                    if cached_rel is not None:
                        return b, cached_rel, "", True
        rel, err = fetch_github_latest_release(
            b.repo,
            etag=eff_etag,
            cached_release=b.cached_release,
            arch=arch,
        )
        return b, rel, err, False

    if to_check:
        with ThreadPoolExecutor(max_workers=min(4, len(to_check))) as pool:
            results.extend(pool.map(_check_one, to_check))

    updates: list[UpdateItem] = []
    errors: list[str] = []
    changed = False
    for b, rel, err, skipped in results:
        if err:
            if not skipped and err == not_found_msg:
                b.not_found_count += 1
                idx = min(b.not_found_count - 1, len(_GITHUB_NOT_FOUND_BACKOFF_SECS) - 1)
                b.next_check_after = now + _GITHUB_NOT_FOUND_BACKOFF_SECS[idx]
                changed = True
            errors.append(f"{b.repo}: {err}")
            continue
        if rel is None:
            continue
        new_cache = _release_to_cache_dict(rel)
        if (
            rel.etag != b.etag
            or new_cache != b.cached_release
            or b.not_found_count != 0
            or b.next_check_after != 0.0
        ):
            b.etag = rel.etag
            b.cached_release = new_cache
            b.not_found_count = 0
            b.next_check_after = 0.0
            changed = True
        if b.version and rel.version and is_version_newer(rel.version, b.version):
            preferred = match_github_asset_for_binding(rel, b)
            if preferred is None:
                continue
            updates.append(
                UpdateItem(
                    pkg_kind="github",
                    package=b.repo,
                    name=b.app_name or rel.name or b.repo,
                    current_version=b.version,
                    new_version=rel.version,
                    origin="GitHub",
                    size_text=preferred.size_text,
                    install_scope=("user" if b.asset_kind == "appimage" else "system"),
                    is_app=True,
                )
            )
    if changed:
        save_github_bindings(bindings)
    return updates, "; ".join(errors)
