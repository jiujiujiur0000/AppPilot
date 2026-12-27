"""AppImage, Flatpak, and Snap inspection, installation, discovery, and removal backend."""

from __future__ import annotations

import configparser
import ctypes.util
import glob
import os
import posixpath
import re
import shlex
import shutil
import struct
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path


def _default_translator(text: str) -> str:
    return text


_ = _default_translator


def set_translator(fn: Callable[[str], str]) -> None:
    global _
    _ = fn


APPIMAGE_EXTS = (".appimage",)
FLATPAK_EXTS = (".flatpakref", ".flatpak")
ALL_SUPPORTED_EXTS = (".deb", ".appimage", ".flatpakref", ".flatpak")

VALID_FLATPAK_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]+\.[A-Za-z0-9_-]+$")
VALID_SNAP_NAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:_[a-z0-9]{1,10})?$")
FLATHUB_REPO_URL = "https://dl.flathub.org/repo/flathub.flatpakrepo"
SNAP_DESKTOP_DIR = Path("/var/lib/snapd/desktop/applications")
SNAP_FILES_DIR = Path("/var/lib/snapd/snaps")
SYSTEM_SNAP_NAMES = frozenset(
    {
        "snap-store",
        "firmware-updater",
        "desktop-security-center",
        "snapd-desktop-integration",
        "prompting-client",
        "ubuntu-desktop-bootstrap",
    }
)

SUPPORTED_ICON_EXTS = (".svg", ".svgz", ".png", ".ico", ".xpm", ".webp", ".jpg", ".jpeg")
MAX_ICON_BYTES = 2 * 1024 * 1024
MAX_DESKTOP_BYTES = 128 * 1024
ICON_SIZE_RE = re.compile(r"/(?:(\d+)x\1|(\d+))/")
EXT_QUALITY = {
    ".svg": 5,
    ".svgz": 5,
    ".png": 4,
    ".webp": 4,
    ".jpg": 3,
    ".jpeg": 3,
    ".ico": 2,
    ".xpm": 1,
}
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]")
_FIELD_CODES = frozenset({"%f", "%F", "%u", "%U", "%d", "%D", "%n", "%N", "%i", "%c", "%k", "%v", "%m"})

_ELF_MACHINE_ARCH = {
    3: "i386",
    40: "armhf",
    62: "amd64",
    183: "arm64",
    243: "riscv64",
}

_VERSION_TOKEN_RE = re.compile(r"^[vV]?\d+(?:\.\d+)+(?:[-+._~][A-Za-z0-9._~+-]*)?$")
_ARCH_TOKENS = frozenset(
    {
        "x86_64",
        "x86-64",
        "amd64",
        "x64",
        "i386",
        "i686",
        "x86",
        "arm64",
        "aarch64",
        "armhf",
        "armv7l",
        "linux",
        "gnu",
        "appimage",
    }
)


def _format_bytes(size: int) -> str:
    value = float(max(0, size))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{size} B"


def _parse_human_size_bytes(raw: str) -> int | None:
    text = (raw or "").strip()
    if not text:
        return None
    cleaned = text.replace("\xa0", " ").replace(",", "")
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?i?B|bytes?)$", cleaned, re.IGNORECASE)
    if not m:
        return None
    num = float(m.group(1))
    unit = m.group(2).lower()
    factors = {
        "b": 1,
        "byte": 1,
        "bytes": 1,
        "kb": 1000,
        "kib": 1024,
        "mb": 1000**2,
        "mib": 1024**2,
        "gb": 1000**3,
        "gib": 1024**3,
        "tb": 1000**4,
        "tib": 1024**4,
    }
    factor = factors.get(unit)
    if factor is None:
        return None
    return round(num * factor)


def _xdg_data_home() -> Path:
    raw = os.environ.get("XDG_DATA_HOME", "").strip()
    if raw:
        return Path(raw)
    return Path.home() / ".local" / "share"


def appimage_apps_dir() -> Path:
    return Path.home() / "Applications"


def user_applications_dir() -> Path:
    return _xdg_data_home() / "applications"


def user_appimage_icons_dir() -> Path:
    return _xdg_data_home() / "icons" / "apppilot-appimage"


def detect_target_kind(path: str) -> str:
    """Return 'dir', 'deb', 'appimage', 'flatpakref', 'flatpak', or 'unknown'."""
    if not path:
        return "unknown"
    if os.path.isdir(path):
        return "dir"
    lower = path.lower()
    if lower.endswith(".deb"):
        return "deb"
    if lower.endswith(APPIMAGE_EXTS):
        return "appimage"
    if lower.endswith(".flatpakref"):
        return "flatpakref"
    if lower.endswith(".flatpak"):
        return "flatpak"
    if os.path.isfile(path):
        try:
            with open(path, "rb") as fh:
                head = fh.read(16)
            if len(head) >= 11 and head[:4] == b"\x7fELF" and head[8:11] in (b"AI\x02", b"AI\x01"):
                return "appimage"
        except OSError:
            pass
    return "unknown"


@dataclass
class AppImageInfo:
    path: str
    app_id: str
    app_name: str
    version: str
    arch: str
    summary: str
    categories: str
    mime_types: str
    terminal: bool
    startup_wm_class: str
    raw_desktop: str
    has_embedded_desktop: bool
    appimage_type: int
    squashfs_offset: int | None
    file_size_bytes: int
    file_size: str
    extracted_icon: object | None = None
    installed_path: str = ""
    installed_desktop_path: str = ""
    installed_version: str | None = None
    installed_extract_and_run: bool = False
    installed_no_sandbox: bool = False
    relation: str = "new"  # new | upgrade | same | downgrade
    fuse2_available: bool = True
    needs_fuse2: bool = False


@dataclass
class AppImageInstallResult:
    dest_path: str
    desktop_path: str
    icon_path: str = ""


@dataclass
class FlatpakInfo:
    path: str
    file_kind: str  # flatpakref | flatpak
    app_id: str
    app_name: str
    version: str
    branch: str
    arch: str
    remote_name: str
    remote_url: str
    summary: str
    description: str
    file_size_bytes: int
    file_size: str
    icon_url: str = ""
    extracted_icon: object | None = None
    flatpak_available: bool = False
    installed_scope: str = ""
    installed_version: str | None = None
    installed_branch: str | None = None
    relation: str = "new"  # new | same


def check_fuse2_available() -> bool:
    """Return True when libfuse.so.2 can be found on the host."""
    try:
        if ctypes.util.find_library("fuse"):
            return True
    except (OSError, RuntimeError):
        pass
    candidates = (
        "/lib/x86_64-linux-gnu/libfuse.so.2",
        "/usr/lib/x86_64-linux-gnu/libfuse.so.2",
        "/lib/aarch64-linux-gnu/libfuse.so.2",
        "/usr/lib/aarch64-linux-gnu/libfuse.so.2",
        "/lib/i386-linux-gnu/libfuse.so.2",
        "/usr/lib/i386-linux-gnu/libfuse.so.2",
        "/lib64/libfuse.so.2",
        "/usr/lib64/libfuse.so.2",
        "/usr/lib/libfuse.so.2",
    )
    return any(os.path.exists(p) for p in candidates)


def find_appimage_squashfs_offset(path: str) -> tuple[int, int | None, str, bool]:
    """Inspect ELF header of an AppImage.

    Returns (appimage_type, squashfs_offset, arch, needs_fuse2).
    """
    appimage_type = 0
    squashfs_offset: int | None = None
    arch = _("Unknown")
    needs_fuse2 = False

    file_size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(64)
        if len(head) < 52 or head[:4] != b"\x7fELF":
            return 0, None, arch, False

        ei_class = head[4]
        ei_data = head[5]
        endian = "<" if ei_data == 1 else ">" if ei_data == 2 else ""
        if not endian:
            return 0, None, arch, False

        if head[8:11] == b"AI\x02":
            appimage_type = 2
        elif head[8:11] == b"AI\x01":
            appimage_type = 1

        e_machine = struct.unpack_from(f"{endian}H", head, 18)[0]
        arch = _ELF_MACHINE_ARCH.get(e_machine, _("Unknown"))

        elf_end = 0
        if ei_class == 2 and len(head) >= 64:
            e_shoff = struct.unpack_from(f"{endian}Q", head, 40)[0]
            e_shentsize = struct.unpack_from(f"{endian}H", head, 58)[0]
            e_shnum = struct.unpack_from(f"{endian}H", head, 60)[0]
            elf_end = e_shoff + e_shentsize * e_shnum
        elif ei_class == 1 and len(head) >= 52:
            e_shoff = struct.unpack_from(f"{endian}I", head, 32)[0]
            e_shentsize = struct.unpack_from(f"{endian}H", head, 46)[0]
            e_shnum = struct.unpack_from(f"{endian}H", head, 48)[0]
            elf_end = e_shoff + e_shentsize * e_shnum

        if 0 < elf_end <= file_size - 4:
            fh.seek(elf_end)
            if fh.read(4) == b"hsqs":
                squashfs_offset = elf_end

        if squashfs_offset is None and appimage_type != 1:
            scan_start = max(0, elf_end) if elf_end > 0 and elf_end < file_size else 0
            scan_len = min(file_size - scan_start, 4 * 1024 * 1024)
            if scan_len >= 4:
                fh.seek(scan_start)
                buf = fh.read(scan_len)
                pos = buf.find(b"hsqs")
                if pos != -1:
                    squashfs_offset = scan_start + pos
                    if appimage_type == 0:
                        appimage_type = 2

        if squashfs_offset is not None:
            if appimage_type == 0:
                appimage_type = 2
            stub_len = min(squashfs_offset, 512 * 1024)
            fh.seek(0)
            stub = fh.read(stub_len)
            has_fuse2 = b"libfuse.so.2" in stub
            has_fuse3 = b"libfuse3.so" in stub
            needs_fuse2 = has_fuse2 and not has_fuse3
        elif appimage_type == 1:
            needs_fuse2 = True

    return appimage_type, squashfs_offset, arch, needs_fuse2


def _norm_sqfs_path(raw: str) -> str:
    norm = posixpath.normpath(raw.strip())
    while norm.startswith("./"):
        norm = norm[2:]
    if norm == "squashfs-root":
        return ""
    norm = norm.removeprefix("squashfs-root/")
    norm = norm.lstrip("/")
    return "" if norm == "." else norm


def _parse_unsquashfs_lls(stdout: str) -> tuple[list[str], dict[str, int], dict[str, str]]:
    """Parse `unsquashfs -q -o <off> -lls` output into (files, sizes, symlinks)."""
    files: list[str] = []
    sizes: dict[str, int] = {}
    symlinks: dict[str, str] = {}
    for line in stdout.splitlines():
        if not line or line[0] not in "-ldbcps":
            continue
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        mode = parts[0]
        try:
            size = int(parts[2])
        except ValueError:
            size = 0
        raw_entry = parts[5]
        if mode.startswith("l") and " -> " in raw_entry:
            src_raw, dst_raw = raw_entry.split(" -> ", 1)
            rel = _norm_sqfs_path(src_raw)
            if rel:
                symlinks[rel] = dst_raw.strip()
        elif mode.startswith("-"):
            rel = _norm_sqfs_path(raw_entry)
            if rel:
                files.append(rel)
                sizes[rel] = size
    return files, sizes, symlinks


def _resolve_sqfs_link(path: str, symlinks: dict[str, str]) -> str:
    cur = _norm_sqfs_path(path)
    seen: set[str] = set()
    for _step in range(8):
        if cur in seen or cur not in symlinks:
            break
        seen.add(cur)
        target = symlinks[cur]
        if target.startswith("/"):
            cur = _norm_sqfs_path(target)
        else:
            parent = posixpath.dirname(cur)
            cur = _norm_sqfs_path(posixpath.join(parent, target))
    return cur


def _unsquashfs_cat(path: str, offset: int, member_rel: str) -> bytes | None:
    if not member_rel or member_rel.startswith("-"):
        return None
    env = os.environ.copy()
    env["LC_ALL"] = "C.UTF-8"
    for candidate in (member_rel, f"squashfs-root/{member_rel}"):
        try:
            res = subprocess.run(
                ["unsquashfs", "-q", "-o", str(offset), "-cat", path, candidate],
                capture_output=True,
                timeout=15,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if res.returncode == 0 and res.stdout:
            return res.stdout
    return None


def _sqfs_icon_score(rel_path: str, exact_case: bool) -> tuple[int, int, int, int, int]:
    ext = posixpath.splitext(rel_path)[1].lower()
    lower = rel_path.lower()
    dir_prio = 0
    if "/" not in rel_path:
        dir_prio = 3
    elif "/icons/hicolor/" in lower:
        dir_prio = 2
    elif "/share/pixmaps/" in lower:
        dir_prio = 1
    size_score = 0
    m = ICON_SIZE_RE.search(lower)
    if m:
        size_score = int(m.group(1) or m.group(2) or 0)
    elif "/scalable/" in lower:
        size_score = 1024
    return (
        1 if exact_case else 0,
        EXT_QUALITY.get(ext, 0),
        dir_prio,
        size_score,
        -len(rel_path),
    )


def _select_sqfs_icon(
    path: str,
    offset: int,
    icon_name: str,
    files: list[str],
    sizes: dict[str, int],
    symlinks: dict[str, str],
    icon_cls=None,
):
    file_set = set(files)
    candidates: list[tuple[str, bool]] = []

    def _add_if_valid(rel: str, exact_case: bool) -> None:
        resolved = _resolve_sqfs_link(rel, symlinks)
        if resolved in file_set and 0 < sizes.get(resolved, 0) <= MAX_ICON_BYTES:
            ext = posixpath.splitext(resolved)[1].lower()
            if ext in SUPPORTED_ICON_EXTS:
                candidates.append((resolved, exact_case))

    # 1. Explicit Icon= matches
    tok = (icon_name or "").strip()
    if tok:
        tok_base = posixpath.basename(tok)
        tok_stem, tok_ext = posixpath.splitext(tok_base)
        tok_stem_l = tok_stem.lower()
        for entry in (*files, *symlinks.keys()):
            base = posixpath.basename(entry)
            stem, ext = posixpath.splitext(base)
            if ext.lower() not in SUPPORTED_ICON_EXTS:
                continue
            if stem == tok_stem and (not tok_ext or ext.lower() == tok_ext.lower()):
                _add_if_valid(entry, True)
            elif stem.lower() == tok_stem_l:
                _add_if_valid(entry, False)

    # 2. .DirIcon symlink/file
    if ".DirIcon" in symlinks or ".DirIcon" in file_set:
        _add_if_valid(".DirIcon", True)

    # 3. Root-level image files
    if not candidates:
        for entry in files:
            if "/" not in entry and posixpath.splitext(entry)[1].lower() in SUPPORTED_ICON_EXTS:
                _add_if_valid(entry, False)

    if not candidates:
        return None

    dedup: dict[str, bool] = {}
    for rel, exact in candidates:
        dedup[rel] = dedup.get(rel, False) or exact
    ranked = sorted(dedup.items(), key=lambda kv: _sqfs_icon_score(kv[0], kv[1]), reverse=True)
    for rel, _exact in ranked:
        data = _unsquashfs_cat(path, offset, rel)
        if data and len(data) <= MAX_ICON_BYTES:
            ext = posixpath.splitext(rel)[1].lower()
            if icon_cls is not None:
                return icon_cls(data=data, ext=ext, theme_name=tok, source_path=rel)
            return {"data": data, "ext": ext, "theme_name": tok, "source_path": rel}
    return None


def _parse_desktop_basic(content: str) -> dict[str, str]:
    out: dict[str, str] = {}
    in_main = False
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_main = line == "[Desktop Entry]"
            continue
        if in_main and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _derive_name_and_version(path: str) -> tuple[str, str]:
    stem = Path(path).name
    for ext in (".AppImage", ".appimage"):
        if stem.endswith(ext):
            stem = stem[: -len(ext)]
            break
    tokens = [t for t in re.split(r"[-_\s]+", stem) if t]
    name_parts: list[str] = []
    version = ""
    for tok in tokens:
        low = tok.lower()
        if not version and _VERSION_TOKEN_RE.match(tok):
            version = tok.lstrip("vV")
            continue
        if low in _ARCH_TOKENS:
            continue
        if not version:
            name_parts.append(tok)
    name = " ".join(name_parts).strip() or stem or "AppImage"
    return name, version


def _slugify_app_id(raw: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", (raw or "").strip())
    slug = re.sub(r"-{2,}", "-", slug).strip(".-_")
    return slug.lower() or "appimage-app"


def _compare_versions(ver_a: str, ver_b: str) -> str:
    a = (ver_a or "").strip()
    b = (ver_b or "").strip()
    if not a or not b:
        return "same"
    if a == b:
        return "same"
    if shutil.which("dpkg"):
        for op, rel in (("gt", "upgrade"), ("lt", "downgrade"), ("eq", "same")):
            try:
                res = subprocess.run(["dpkg", "--compare-versions", a, op, b], capture_output=True, timeout=5, check=False)
            except (OSError, subprocess.TimeoutExpired):
                break
            if res.returncode == 0:
                return rel

    def _key(v: str) -> tuple:
        parts = re.findall(r"\d+|[A-Za-z]+", v)
        return tuple((0, int(p)) if p.isdigit() else (1, p.lower()) for p in parts)

    ka, kb = _key(a), _key(b)
    if ka > kb:
        return "upgrade"
    if ka < kb:
        return "downgrade"
    return "same"


def _get_managed_meta(parsed: dict[str, str], suffix: str) -> str:
    return parsed.get(f"X-AppPilot-{suffix}", "").strip()


def _is_managed_appimage_entry(parsed: dict[str, str]) -> bool:
    return _get_managed_meta(parsed, "Managed").lower() == "appimage"


def _scan_installed_appimage_entries(apps_dir: Path | None = None) -> dict[str, dict[str, str]]:
    target_dir = apps_dir if apps_dir is not None else user_applications_dir()
    found: dict[str, dict[str, str]] = {}
    if not target_dir.is_dir():
        return found
    try:
        entries = sorted(os.listdir(target_dir))
    except OSError:
        return found
    for name in entries:
        if not name.endswith(".desktop"):
            continue
        full = target_dir / name
        if not full.is_file():
            continue
        try:
            content = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        parsed = _parse_desktop_basic(content)
        if not _is_managed_appimage_entry(parsed):
            continue
        aid = _get_managed_meta(parsed, "AppImage-Id")
        if not aid:
            continue
        app_path = _get_managed_meta(parsed, "AppImage-Path")
        found[aid] = {
            "desktop_path": str(full),
            "app_path": app_path,
            "version": _get_managed_meta(parsed, "AppImage-Version"),
            "extract_and_run": _get_managed_meta(parsed, "ExtractAndRun").lower(),
            "no_sandbox": _get_managed_meta(parsed, "NoSandbox").lower(),
            "icon_path": _get_managed_meta(parsed, "Icon-Path"),
        }
    return found


def inspect_appimage(
    path: str,
    lang: str | None = None,
    icon_cls=None,
    parse_desktop_fn: Callable[[str], dict[str, str]] | None = None,
) -> AppImageInfo:
    """Inspect an AppImage file without executing it."""
    real = os.path.realpath(path)
    if not os.path.isfile(real):
        raise ValueError(_("File not found: {path}").format(path=path))

    file_size_bytes = os.path.getsize(real)
    appimage_type, offset, arch, needs_fuse2 = find_appimage_squashfs_offset(real)
    if appimage_type == 0 and not real.lower().endswith(APPIMAGE_EXTS):
        raise ValueError(_("Not a valid AppImage file: {path}").format(path=real))

    fallback_name, fallback_ver = _derive_name_and_version(real)
    raw_desktop = ""
    has_embedded_desktop = False
    entry: dict[str, str] = {}
    desktop_stem = ""
    extracted_icon = None

    if offset is not None and shutil.which("unsquashfs"):
        env = os.environ.copy()
        env["LC_ALL"] = "C.UTF-8"
        try:
            res = subprocess.run(
                ["unsquashfs", "-q", "-o", str(offset), "-lls", real],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                env=env,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            res = None
        if res is not None and res.returncode == 0:
            files, sizes, symlinks = _parse_unsquashfs_lls(res.stdout)
            root_desktops = sorted(
                f for f in files if "/" not in f and f.lower().endswith(".desktop") and sizes.get(f, 0) <= MAX_DESKTOP_BYTES
            )
            usr_desktops = sorted(
                f
                for f in files
                if f.startswith("usr/share/applications/")
                and f.lower().endswith(".desktop")
                and sizes.get(f, 0) <= MAX_DESKTOP_BYTES
            )
            candidates = root_desktops or usr_desktops
            for dpath in candidates:
                raw_bytes = _unsquashfs_cat(real, offset, dpath)
                if not raw_bytes:
                    continue
                text = raw_bytes.decode("utf-8", errors="replace")
                parsed = parse_desktop_fn(text) if parse_desktop_fn is not None else _parse_desktop_basic(text)
                if parsed.get("Type", "Application") != "Application":
                    continue
                raw_desktop = text
                entry = parsed
                has_embedded_desktop = True
                desktop_stem = posixpath.splitext(posixpath.basename(dpath))[0]
                break
            icon_token = entry.get("Icon", "")
            extracted_icon = _select_sqfs_icon(real, offset, icon_token, files, sizes, symlinks, icon_cls=icon_cls)

    app_name = entry.get("Name", "").strip() or fallback_name
    version = (
        entry.get("X-AppImage-Version", "").strip()
        or entry.get("Version", "").strip()
        or fallback_ver
    )
    if version == "1.0" and fallback_ver and fallback_ver != "1.0" and not entry.get("X-AppImage-Version"):
        # Desktop Entry spec Version=1.0 describes the spec version, not app version.
        version = fallback_ver
    summary = entry.get("Comment", "").strip() or entry.get("GenericName", "").strip()
    categories = entry.get("Categories", "").strip() or "Utility;"
    if not categories.endswith(";"):
        categories += ";"
    mime_types = entry.get("MimeType", "").strip()
    terminal = entry.get("Terminal", "").strip().lower() == "true"
    startup_wm_class = entry.get("StartupWMClass", "").strip()

    raw_id = desktop_stem or fallback_name
    app_id = _slugify_app_id(raw_id)

    installed_map = _scan_installed_appimage_entries()
    prev = installed_map.get(app_id)
    installed_path = ""
    installed_desktop_path = ""
    installed_version: str | None = None
    installed_extract = False
    installed_no_sandbox = False
    relation = "new"
    if prev and prev.get("app_path") and os.path.isfile(prev["app_path"]):
        installed_path = prev["app_path"]
        installed_desktop_path = prev["desktop_path"]
        installed_version = prev["version"] or None
        installed_extract = prev["extract_and_run"] == "true"
        installed_no_sandbox = prev["no_sandbox"] == "true"
        if installed_version and version:
            relation = _compare_versions(version, installed_version)
        else:
            relation = "same"

    return AppImageInfo(
        path=real,
        app_id=app_id,
        app_name=app_name,
        version=version or _("Unknown"),
        arch=arch,
        summary=summary,
        categories=categories,
        mime_types=mime_types,
        terminal=terminal,
        startup_wm_class=startup_wm_class,
        raw_desktop=raw_desktop,
        has_embedded_desktop=has_embedded_desktop,
        appimage_type=appimage_type or 2,
        squashfs_offset=offset,
        file_size_bytes=file_size_bytes,
        file_size=_format_bytes(file_size_bytes),
        extracted_icon=extracted_icon,
        installed_path=installed_path,
        installed_desktop_path=installed_desktop_path,
        installed_version=installed_version,
        installed_extract_and_run=installed_extract,
        installed_no_sandbox=installed_no_sandbox,
        relation=relation,
        fuse2_available=check_fuse2_available(),
        needs_fuse2=needs_fuse2,
    )


def _strip_desktop_newlines(value: str) -> str:
    return (value or "").replace("\r", "").replace("\n", "")


def _desktop_quote_arg(arg: str) -> str:
    arg = _strip_desktop_newlines(arg)
    if not arg:
        return '""'
    # Per Desktop Entry spec, literal '%' in Exec arguments must be escaped as '%%'.
    arg = arg.replace("%", "%%")
    if re.search(r"[\s\"'`$\\><~|&;()*?#]", arg):
        escaped = arg.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
        return f'"{escaped}"'
    return arg


def _rewrite_desktop_exec(
    orig_exec: str,
    dest_path: str,
    extract_and_run: bool,
    no_sandbox: bool,
    *,
    preserve_args: bool = False,
) -> str:
    extra_args: list[str] = []
    if orig_exec:
        try:
            tokens = shlex.split(orig_exec)
        except ValueError:
            tokens = orig_exec.split()
        if preserve_args:
            for t in tokens[1:]:
                if t in _FIELD_CODES:
                    extra_args.append(t)
                else:
                    extra_args.append(_desktop_quote_arg(t))
        else:
            extra_args = [t for t in tokens[1:] if t in _FIELD_CODES]
    parts: list[str] = []
    if extract_and_run:
        parts.extend(["env", "APPIMAGE_EXTRACT_AND_RUN=1"])
    parts.append(_desktop_quote_arg(dest_path))
    if no_sandbox:
        parts.append("--no-sandbox")
    if extra_args:
        parts.extend(extra_args)
    elif not orig_exec:
        parts.append("%U")
    return " ".join(parts)


def _build_appimage_desktop_content(
    info: AppImageInfo,
    dest_path: str,
    icon_value: str,
    *,
    extract_and_run: bool,
    no_sandbox: bool,
) -> str:
    clean_dest = _strip_desktop_newlines(dest_path)
    clean_icon = _strip_desktop_newlines(icon_value)
    clean_name = _strip_desktop_newlines(info.app_name)
    extra_keys = {
        "X-AppPilot-Managed": "appimage",
        "X-AppPilot-AppImage-Id": _strip_desktop_newlines(info.app_id),
        "X-AppPilot-AppImage-Path": clean_dest,
        "X-AppPilot-AppImage-Version": "" if info.version == _("Unknown") else _strip_desktop_newlines(info.version),
        "X-AppPilot-AppImage-Source": _strip_desktop_newlines(info.path),
        "X-AppPilot-Icon-Path": clean_icon if os.path.isabs(clean_icon) else "",
        "X-AppPilot-ExtractAndRun": "true" if extract_and_run else "false",
        "X-AppPilot-NoSandbox": "true" if no_sandbox else "false",
    }

    if not info.raw_desktop.strip():
        lines = [
            "[Desktop Entry]",
            "Version=1.0",
            "Type=Application",
            f"Name={clean_name}",
        ]
        if info.summary:
            lines.append(f"Comment={_strip_desktop_newlines(info.summary)}")
        lines.append(
            f"Exec={_rewrite_desktop_exec('', clean_dest, extract_and_run, no_sandbox)}"
        )
        lines.append(f"Icon={clean_icon or 'application-x-executable'}")
        lines.append(f"Terminal={'true' if info.terminal else 'false'}")
        lines.append(f"Categories={_strip_desktop_newlines(info.categories) or 'Utility;'}")
        if info.mime_types:
            lines.append(f"MimeType={_strip_desktop_newlines(info.mime_types)}")
        if info.startup_wm_class:
            lines.append(f"StartupWMClass={_strip_desktop_newlines(info.startup_wm_class)}")
        lines.append("NoDisplay=false")
        lines.append("Hidden=false")
        for k, v in extra_keys.items():
            lines.append(f"{k}={v}")
        return "\n".join(lines) + "\n"

    sections: list[tuple[str, list[tuple[str, str]]]] = []
    cur_header = ""
    cur_items: list[tuple[str, str]] = []
    for raw_line in info.raw_desktop.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            if cur_header:
                sections.append((cur_header, cur_items))
            cur_header = stripped
            cur_items = []
        elif cur_header and "=" in stripped:
            k, v = stripped.split("=", 1)
            cur_items.append((k.strip(), v.strip()))
    if cur_header:
        sections.append((cur_header, cur_items))

    if not any(hdr == "[Desktop Entry]" for hdr, _ in sections):
        fallback_info = replace(info, raw_desktop="")
        return _build_appimage_desktop_content(
            fallback_info, dest_path, icon_value, extract_and_run=extract_and_run, no_sandbox=no_sandbox
        )

    out_lines: list[str] = []
    skip_main_keys = {
        "TryExec",
        "Exec",
        "Icon",
        "Type",
        "NoDisplay",
        "Hidden",
        "Categories",
        *extra_keys.keys(),
    }
    for hdr, items in sections:
        if hdr == "[Desktop Entry]":
            out_lines.append(hdr)
            orig_exec = ""
            orig_cats = ""
            has_name = False
            seen_keys: set[str] = set()
            for k, v in items:
                if k == "Exec" and not orig_exec:
                    orig_exec = v
                    continue
                if k == "Categories" and not orig_cats:
                    orig_cats = v
                    continue
                if k in skip_main_keys or k in seen_keys:
                    continue
                seen_keys.add(k)
                if k == "Name":
                    has_name = True
                out_lines.append(f"{k}={v}")
            if not has_name:
                out_lines.append(f"Name={clean_name}")
            cats = orig_cats or info.categories or "Utility;"
            cats = _strip_desktop_newlines(cats)
            if not cats.endswith(";"):
                cats += ";"
            out_lines.append("Type=Application")
            out_lines.append(
                f"Exec={_rewrite_desktop_exec(orig_exec, clean_dest, extract_and_run, no_sandbox)}"
            )
            out_lines.append(f"Icon={clean_icon or 'application-x-executable'}")
            out_lines.append(f"Categories={cats}")
            out_lines.append("NoDisplay=false")
            out_lines.append("Hidden=false")
            for k, v in extra_keys.items():
                out_lines.append(f"{k}={v}")
            out_lines.append("")
        elif hdr.startswith("[Desktop Action "):
            out_lines.append(hdr)
            orig_exec = ""
            seen_keys = set()
            for k, v in items:
                if k == "TryExec" or k in seen_keys:
                    continue
                if k == "Exec" and not orig_exec:
                    orig_exec = v
                    continue
                seen_keys.add(k)
                out_lines.append(f"{k}={v}")
            if orig_exec:
                out_lines.append(
                    f"Exec={_rewrite_desktop_exec(orig_exec, clean_dest, extract_and_run, no_sandbox, preserve_args=True)}"
                )
            out_lines.append("")

    return "\n".join(out_lines).rstrip() + "\n"


def _refresh_desktop_db(apps_dir: Path, log_cb: Callable[[str], None] | None = None) -> None:
    tool = shutil.which("update-desktop-database")
    if not tool:
        return
    try:
        res = subprocess.run(
            [tool, str(apps_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if log_cb and res.returncode == 0:
            log_cb(_("Updated desktop application database: {path}").format(path=apps_dir))
    except (OSError, subprocess.TimeoutExpired):
        pass


def validate_appimage_install_dir(dir_path: str | Path) -> tuple[bool, str]:
    """Validate that an AppImage install directory is absolute and writable."""
    raw = str(dir_path or "").strip()
    if not raw:
        return False, _("Install folder cannot be empty")
    expanded = os.path.expanduser(raw)
    if not os.path.isabs(expanded):
        return False, _("Install folder must be an absolute path: {path}").format(path=raw)
    target = Path(expanded)
    if target.exists():
        if not target.is_dir():
            return False, _("Install path is not a folder: {path}").format(path=target)
        if not os.access(target, os.W_OK | os.X_OK):
            return False, _("No write permission for folder: {path}").format(path=target)
        return True, ""
    ancestor = target.parent
    while ancestor != ancestor.parent and not ancestor.exists():
        ancestor = ancestor.parent
    if not ancestor.exists() or not ancestor.is_dir():
        return False, _("Parent folder does not exist: {path}").format(path=ancestor)
    if not os.access(ancestor, os.W_OK | os.X_OK):
        return False, _("No write permission to create folder under: {path}").format(path=ancestor)
    return True, ""


def install_appimage(
    info: AppImageInfo,
    *,
    extract_and_run: bool = False,
    no_sandbox: bool = False,
    install_dir: str | Path | None = None,
    progress_cb: Callable[[float, str], None] | None = None,
    log_cb: Callable[[str], None] | None = None,
) -> AppImageInstallResult:
    """Copy an AppImage into install_dir (default ~/Applications), write icon & .desktop shortcut."""
    apps_root = (
        Path(os.path.expanduser(str(install_dir).strip()))
        if install_dir is not None and str(install_dir).strip()
        else appimage_apps_dir()
    )
    ok, err = validate_appimage_install_dir(apps_root)
    if not ok:
        raise OSError(err)
    desktop_dir = user_applications_dir()
    icons_dir = user_appimage_icons_dir()
    apps_root.mkdir(parents=True, exist_ok=True)
    desktop_dir.mkdir(parents=True, exist_ok=True)
    icons_dir.mkdir(parents=True, exist_ok=True)

    dest_path = apps_root / f"{info.app_id}.AppImage"
    src_real = os.path.realpath(info.path)
    dst_real = os.path.realpath(str(dest_path))

    if src_real != dst_real:
        if progress_cb:
            progress_cb(0.05, _("Copying AppImage to {dir}…").format(dir=apps_root))
        if log_cb:
            log_cb(_("Copying {src} -> {dst}").format(src=src_real, dst=dest_path))
        fd, tmp_name = tempfile.mkstemp(prefix=f".{info.app_id}.", suffix=".AppImage.tmp", dir=apps_root)
        tmp_path = Path(tmp_name)
        total = max(1, os.path.getsize(src_real))
        copied = 0
        try:
            with open(src_real, "rb") as src_fh, os.fdopen(fd, "wb") as dst_fh:
                while True:
                    chunk = src_fh.read(1024 * 1024)
                    if not chunk:
                        break
                    dst_fh.write(chunk)
                    copied += len(chunk)
                    if progress_cb:
                        frac = 0.05 + 0.70 * min(1.0, copied / total)
                        progress_cb(frac, _("Copying AppImage… ({done} / {total})").format(
                            done=_format_bytes(copied),
                            total=_format_bytes(total),
                        ))
            os.chmod(tmp_path, 0o755)
            os.replace(tmp_path, dest_path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    else:
        os.chmod(dest_path, 0o755)
        if progress_cb:
            progress_cb(0.75, _("AppImage is already in {dir}").format(dir=apps_root))

    # Clean previous AppPilot-managed AppImage copy if upgraded to a different path or folder
    if info.installed_path:
        old_path = info.installed_path
        if os.path.islink(old_path):
            old_link_abs = os.path.abspath(old_path)
            if old_link_abs != os.path.abspath(str(dest_path)) and old_path.lower().endswith(APPIMAGE_EXTS):
                try:
                    os.unlink(old_path)
                    if log_cb:
                        log_cb(_("Removed previous AppImage file: {path}").format(path=old_path))
                except OSError:
                    pass
        else:
            old_real = os.path.realpath(old_path)
            if (
                old_real != dst_real
                and old_real != src_real
                and old_real.lower().endswith(APPIMAGE_EXTS)
                and os.path.isfile(old_real)
            ):
                try:
                    os.unlink(old_real)
                    if log_cb:
                        log_cb(_("Removed previous AppImage file: {path}").format(path=old_real))
                except OSError:
                    pass

    if progress_cb:
        progress_cb(0.80, _("Installing application icon…"))
    icon_path = ""
    icon_obj = info.extracted_icon
    icon_data = getattr(icon_obj, "data", None) if icon_obj is not None else (
        icon_obj.get("data") if isinstance(icon_obj, dict) else None
    )
    icon_ext = getattr(icon_obj, "ext", "") if icon_obj is not None else (
        icon_obj.get("ext", "") if isinstance(icon_obj, dict) else ""
    )
    # Remove any older managed icons for this app_id
    for old_ext in SUPPORTED_ICON_EXTS:
        old_ico = icons_dir / f"{info.app_id}{old_ext}"
        if old_ico.is_file() and old_ext != (icon_ext or "").lower():
            try:
                old_ico.unlink()
            except OSError:
                pass
    clean_icon_ext = (icon_ext or "").lower()
    if icon_data and clean_icon_ext in SUPPORTED_ICON_EXTS:
        ico_file = icons_dir / f"{info.app_id}{clean_icon_ext}"
        ico_fd, ico_tmp_name = tempfile.mkstemp(prefix=f".{info.app_id}.", suffix=f"{clean_icon_ext}.tmp", dir=icons_dir)
        ico_tmp = Path(ico_tmp_name)
        try:
            with os.fdopen(ico_fd, "wb") as ico_fh:
                ico_fh.write(icon_data)
            os.chmod(ico_tmp, 0o644)
            os.replace(ico_tmp, ico_file)
        except Exception:
            try:
                ico_tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        icon_path = str(ico_file)
        if log_cb:
            log_cb(_("Saved icon: {path}").format(path=icon_path))

    if progress_cb:
        progress_cb(0.90, _("Creating desktop shortcut…"))
    desktop_path = desktop_dir / f"apppilot-appimage-{info.app_id}.desktop"
    desktop_content = _build_appimage_desktop_content(
        info,
        str(dest_path),
        icon_path or "application-x-executable",
        extract_and_run=extract_and_run,
        no_sandbox=no_sandbox,
    )
    dt_fd, dt_tmp_name = tempfile.mkstemp(prefix=f".{info.app_id}.", suffix=".desktop.tmp", dir=desktop_dir)
    tmp_desktop = Path(dt_tmp_name)
    try:
        with os.fdopen(dt_fd, "w", encoding="utf-8") as dt_fh:
            dt_fh.write(desktop_content)
        os.chmod(tmp_desktop, 0o644)
        os.replace(tmp_desktop, desktop_path)
    except Exception:
        try:
            tmp_desktop.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if log_cb:
        log_cb(_("Created desktop shortcut: {path}").format(path=desktop_path))

    # Remove old desktop shortcut if its filename differed
    if info.installed_desktop_path:
        old_d = os.path.realpath(info.installed_desktop_path)
        if (
            old_d != os.path.realpath(str(desktop_path))
            and os.path.isfile(old_d)
            and old_d.startswith(os.path.realpath(str(desktop_dir)) + os.sep)
        ):
            try:
                os.unlink(old_d)
            except OSError:
                pass

    _refresh_desktop_db(desktop_dir, log_cb=log_cb)
    if progress_cb:
        progress_cb(1.0, _("Completed"))
    return AppImageInstallResult(
        dest_path=str(dest_path),
        desktop_path=str(desktop_path),
        icon_path=icon_path,
    )


def _extract_appimage_path_from_exec(exec_val: str) -> str:
    if not exec_val:
        return ""
    try:
        tokens = shlex.split(exec_val)
    except ValueError:
        tokens = exec_val.split()
    idx = 0
    if idx < len(tokens) and posixpath.basename(tokens[idx]) == "env":
        idx += 1
        while idx < len(tokens) and "=" in tokens[idx] and not tokens[idx].startswith("-"):
            idx += 1
    if idx >= len(tokens):
        return ""
    cand = tokens[idx]
    if cand.lower().endswith(APPIMAGE_EXTS) and os.path.isfile(cand):
        return os.path.realpath(cand)
    return ""


def discover_installed_appimages(
    lang: str | None = None,
    parse_desktop_fn: Callable[[str], dict[str, str]] | None = None,
    desktop_dir: Path | None = None,
) -> list[dict]:
    """Discover AppPilot-managed and user-integrated AppImage desktop entries."""
    target_dir = desktop_dir if desktop_dir is not None else user_applications_dir()
    if not target_dir.is_dir():
        return []
    results: list[dict] = []
    seen_ids: set[str] = set()
    try:
        entries = sorted(os.listdir(target_dir))
    except OSError:
        return []
    for name in entries:
        if not name.endswith(".desktop"):
            continue
        full = target_dir / name
        if not full.is_file():
            continue
        try:
            text = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        entry = parse_desktop_fn(text) if parse_desktop_fn is not None else _parse_desktop_basic(text)
        managed = _is_managed_appimage_entry(entry)
        appimage_path = _get_managed_meta(entry, "AppImage-Path") if managed else ""
        if appimage_path and not appimage_path.lower().endswith(APPIMAGE_EXTS):
            appimage_path = ""
        if not appimage_path:
            appimage_path = _extract_appimage_path_from_exec(entry.get("Exec", ""))
        if not appimage_path or not os.path.isfile(appimage_path):
            continue
        if not managed and (
            entry.get("NoDisplay", "").lower() == "true" or entry.get("Hidden", "").lower() == "true"
        ):
            continue
        app_id = _get_managed_meta(entry, "AppImage-Id") or _slugify_app_id(full.stem)
        if app_id in seen_ids:
            continue
        seen_ids.add(app_id)
        app_name = entry.get("Name", "").strip() or _derive_name_and_version(appimage_path)[0]
        version = (
            _get_managed_meta(entry, "AppImage-Version")
            or _derive_name_and_version(appimage_path)[1]
            or _("Unknown")
        )
        try:
            size_bytes = os.path.getsize(appimage_path)
        except OSError:
            size_bytes = None
        icon_val = _get_managed_meta(entry, "Icon-Path") or entry.get("Icon", "").strip()
        managed_icon = _get_managed_meta(entry, "Icon-Path") if managed else ""
        results.append(
            {
                "package": app_id,
                "app_name": app_name,
                "desktop_names": [app_name],
                "icon_value": icon_val,
                "version": version,
                "arch": "",
                "summary": entry.get("Comment", "").strip(),
                "installed_size_bytes": size_bytes,
                "installed_size": _format_bytes(size_bytes) if size_bytes is not None else _("Unknown"),
                "origin_kind": "appimage",
                "origin_detail": os.path.dirname(appimage_path),
                "is_manual": True,
                "is_essential": False,
                "pkg_kind": "appimage",
                "install_scope": "user",
                "appimage_path": appimage_path,
                "desktop_path": str(full),
                "managed_icon_path": managed_icon,
            }
        )
    return results


_GENERIC_DATA_DIR_NAMES = frozenset(
    {
        "app",
        "apps",
        "application",
        "applications",
        "bin",
        "cache",
        "config",
        "data",
        "apppilot-appimage",
        "demo",
        "desktop",
        "gui",
        "home",
        "icon",
        "icons",
        "linux",
        "local",
        "main",
        "run",
        "share",
        "system",
        "test",
        "tool",
        "tmp",
        "user",
    }
)


def _protected_user_roots(
    home: Path,
    cfg: Path | None = None,
    data: Path | None = None,
    cache: Path | None = None,
    *,
    include_host_defaults: bool = True,
) -> set[str]:
    roots = [
        home,
        home / ".config",
        home / ".local",
        home / ".local" / "share",
        home / ".cache",
        home / ".local" / "share" / "applications",
        home / ".local" / "share" / "icons" / "apppilot-appimage",
        home / "Applications",
    ]
    if include_host_defaults:
        roots.extend([
            user_applications_dir(),
            user_appimage_icons_dir(),
            appimage_apps_dir(),
        ])
        for env_key in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME"):
            raw = os.environ.get(env_key, "").strip()
            if raw:
                roots.append(Path(raw))
    for extra in (cfg, data, cache):
        if extra is not None:
            roots.append(extra)
    return {os.path.realpath(str(p)) for p in roots}


def discover_appimage_data_dirs(
    app_id: str,
    app_name: str = "",
    appimage_path: str = "",
    *,
    home_dir: Path | None = None,
    config_home: Path | None = None,
    data_home: Path | None = None,
    cache_home: Path | None = None,
) -> list[str]:
    """Detect high-confidence portable sidecar and exact-match XDG user data dirs for an AppImage."""
    home = home_dir if home_dir is not None else Path.home()
    cfg = config_home if config_home is not None else Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
    data = data_home if data_home is not None else Path(os.environ.get("XDG_DATA_HOME") or (home / ".local" / "share"))
    cache = cache_home if cache_home is not None else Path(os.environ.get("XDG_CACHE_HOME") or (home / ".cache"))
    protected = _protected_user_roots(home, cfg, data, cache, include_host_defaults=(home_dir is None))

    found: list[str] = []
    seen_real: set[str] = set()

    def _add_if_valid(path: Path) -> None:
        if path.is_symlink() or not path.is_dir():
            return
        real = os.path.realpath(str(path))
        if real in protected or real in seen_real:
            return
        seen_real.add(real)
        found.append(str(path))

    # 1. Official portable sidecar directories
    if appimage_path:
        for suffix in (".home", ".config"):
            _add_if_valid(Path(f"{appimage_path}{suffix}"))

    # 2. Exact-name matches directly inside XDG user dirs
    raw_tokens = [app_id.strip(), app_name.strip()]
    if " " in app_name.strip():
        raw_tokens.append(app_name.strip().replace(" ", "-"))
    candidates: set[str] = set()
    for raw in raw_tokens:
        low = raw.lower()
        if len(low) >= 3 and "/" not in low and "\\" not in low and ".." not in low and low not in _GENERIC_DATA_DIR_NAMES:
            candidates.add(low)

    if candidates:
        for root in (cfg, data, cache):
            if not root.is_dir():
                continue
            try:
                children = sorted(root.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for child in children:
                if child.name.lower() in candidates:
                    _add_if_valid(child)
    return found


def _is_safe_appimage_data_dir(
    dpath: str,
    appimage_path: str = "",
    *,
    home_dir: Path | None = None,
) -> bool:
    if not dpath or os.path.islink(dpath) or not os.path.isdir(dpath):
        return False
    real = os.path.realpath(dpath)
    if real == os.sep:
        return False
    home = home_dir if home_dir is not None else Path.home()
    home_real = os.path.realpath(str(home))
    cfg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config")) if home_dir is None else (home / ".config")
    data = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local" / "share")) if home_dir is None else (home / ".local" / "share")
    cache = Path(os.environ.get("XDG_CACHE_HOME") or (home / ".cache")) if home_dir is None else (home / ".cache")
    protected = _protected_user_roots(home, cfg, data, cache, include_host_defaults=(home_dir is None))
    if real in protected or any(p.startswith(real + os.sep) for p in protected):
        return False
    if appimage_path:
        sidecars: set[str] = set()
        for suffix in (".home", ".config"):
            sc = f"{appimage_path}{suffix}"
            if not os.path.islink(sc) and os.path.isdir(sc):
                sidecars.add(os.path.realpath(sc))
        if real in sidecars:
            return True
    if not real.startswith(home_real + os.sep):
        return False
    # Non-sidecar directories must be direct children of XDG config/data/cache roots.
    allowed_parents = {os.path.realpath(str(p)) for p in (cfg, data, cache)}
    return os.path.dirname(real) in allowed_parents


def uninstall_appimage(
    appimage_path: str,
    desktop_path: str,
    icon_path: str = "",
    log_cb: Callable[[str], None] | None = None,
    data_dirs: list[str] | None = None,
) -> tuple[bool, str]:
    """Remove an AppImage binary, its desktop shortcut, its managed icon, and optional data dirs."""
    errors: list[str] = []
    if desktop_path and desktop_path.lower().endswith(".desktop") and os.path.isfile(desktop_path):
        try:
            os.unlink(desktop_path)
            if log_cb:
                log_cb(_("Removed desktop shortcut: {path}").format(path=desktop_path))
        except OSError as exc:
            errors.append(str(exc))

    if appimage_path and appimage_path.lower().endswith(APPIMAGE_EXTS) and os.path.isfile(appimage_path):
        try:
            os.unlink(appimage_path)
            if log_cb:
                log_cb(_("Removed AppImage file: {path}").format(path=appimage_path))
        except OSError as exc:
            errors.append(str(exc))

    if icon_path and os.path.isfile(icon_path):
        try:
            ico_real = os.path.realpath(icon_path)
            icons_root = os.path.realpath(str(user_appimage_icons_dir()))
            if ico_real.startswith(icons_root + os.sep):
                os.unlink(ico_real)
                if log_cb:
                    log_cb(_("Removed managed icon: {path}").format(path=ico_real))
        except OSError as exc:
            errors.append(str(exc))

    for dpath in data_dirs or []:
        if not _is_safe_appimage_data_dir(dpath, appimage_path=appimage_path):
            continue
        try:
            shutil.rmtree(dpath)
            if log_cb:
                log_cb(_("Removed app data folder: {path}").format(path=dpath))
        except OSError as exc:
            errors.append(str(exc))

    if desktop_path:
        _refresh_desktop_db(Path(desktop_path).parent, log_cb=log_cb)
    else:
        _refresh_desktop_db(user_applications_dir(), log_cb=log_cb)

    return (len(errors) == 0, "; ".join(errors))


def is_flatpak_installed() -> bool:
    return shutil.which("flatpak") is not None


def has_flathub_remote(scope: str = "user", *, include_disabled: bool = False) -> bool:
    if not is_flatpak_installed():
        return False
    flag = "--system" if scope == "system" else "--user"
    cmd = ["flatpak", "remotes", flag]
    if include_disabled:
        cmd.append("--show-disabled")
    cmd.append("--columns=name")
    env = os.environ.copy()
    env["LC_ALL"] = "C.UTF-8"
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if res.returncode != 0:
        return False
    return "flathub" in {ln.strip().lower() for ln in res.stdout.splitlines() if ln.strip()}


def _query_flatpak_installed_map() -> dict[str, tuple[str, str, str]]:
    """Return {app_id: (scope, version, branch)}."""
    if not is_flatpak_installed():
        return {}
    env = os.environ.copy()
    env["LC_ALL"] = "C.UTF-8"
    try:
        res = subprocess.run(
            ["flatpak", "list", "--app", "--columns=application,version,branch,installation"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if res.returncode != 0:
        return {}
    out: dict[str, tuple[str, str, str]] = {}
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        aid, ver, branch, inst = (p.strip() for p in parts[:4])
        if aid:
            scope = "user" if inst.lower().startswith("user") else "system"
            # Prefer user entry if somehow present in both
            if aid not in out or scope == "user":
                out[aid] = (scope, ver, branch)
    return out


def inspect_flatpak_file(path: str) -> FlatpakInfo:
    """Inspect a .flatpakref or .flatpak bundle without requiring flatpak to be installed."""
    real = os.path.realpath(path)
    if not os.path.isfile(real):
        raise ValueError(_("File not found: {path}").format(path=path))

    lower = real.lower()
    if lower.endswith(".flatpakref"):
        file_kind = "flatpakref"
    elif lower.endswith(".flatpak"):
        file_kind = "flatpak"
    else:
        raise ValueError(_("Not a supported Flatpak file: {path}").format(path=real))

    file_size_bytes = os.path.getsize(real)
    app_id = ""
    app_name = ""
    version = ""
    branch = ""
    arch = ""
    remote_name = ""
    remote_url = ""
    summary = ""
    description = ""
    icon_url = ""

    if file_kind == "flatpakref":
        if file_size_bytes > MAX_DESKTOP_BYTES:
            raise ValueError(_("Invalid .flatpakref file: file is too large"))
        try:
            content = Path(real).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ValueError(_("Unable to read Flatpak file: {err}").format(err=exc)) from exc
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read_string(content)
        except configparser.Error as exc:
            raise ValueError(_("Invalid .flatpakref file: {err}").format(err=exc)) from exc
        if not cp.has_section("Flatpak Ref"):
            raise ValueError(_("Invalid .flatpakref file: missing [Flatpak Ref] section"))
        sec = cp["Flatpak Ref"]
        app_id = sec.get("Name", "").strip()
        app_name = sec.get("Title", "").strip() or (app_id.rsplit(".", 1)[-1] if app_id else Path(real).stem)
        branch = sec.get("Branch", "").strip() or "stable"
        summary = sec.get("Comment", "").strip()
        description = sec.get("Description", "").strip()
        remote_name = sec.get("SuggestRemoteName", "").strip() or "flathub"
        remote_url = sec.get("RuntimeRepo", "").strip() or sec.get("Url", "").strip()
        icon_url = sec.get("Icon", "").strip()
        if not app_id or not VALID_FLATPAK_ID_RE.match(app_id):
            raise ValueError(_("Invalid Flatpak application ID in .flatpakref: {app_id}").format(app_id=app_id or "?"))
    else:
        # Offline .flatpak single-file bundle: scan header for embedded [Application] metadata
        stem = Path(real).stem
        app_name = stem
        try:
            with open(real, "rb") as fh:
                chunk = fh.read(256 * 1024)
            text_chunk = chunk.decode("latin-1", errors="ignore")
            m = re.search(r"\[Application\]\s*(.*?)(?:\n\[|\x00)", text_chunk, re.DOTALL)
            if m:
                block = m.group(1)
                for raw in block.splitlines():
                    if "=" not in raw:
                        continue
                    k, v = raw.split("=", 1)
                    k = k.strip().lower()
                    v = v.strip()
                    if k == "name" and VALID_FLATPAK_ID_RE.match(v):
                        app_id = v
                    elif k == "runtime" and "/" in v:
                        rparts = v.split("/")
                        if len(rparts) >= 2 and not arch:
                            arch = rparts[1]
            if not app_id:
                m_id = re.search(r"app/([A-Za-z0-9_][A-Za-z0-9_.-]+\.[A-Za-z0-9_-]+)/([A-Za-z0-9_]+)/([A-Za-z0-9._-]+)", text_chunk)
                if m_id:
                    app_id = m_id.group(1)
                    arch = arch or m_id.group(2)
                    branch = branch or m_id.group(3)
        except OSError:
            pass
        if not app_id and VALID_FLATPAK_ID_RE.match(stem):
            app_id = stem
        if app_id:
            app_name = app_id.rsplit(".", 1)[-1]
        remote_name = _("Offline bundle")
        branch = branch or "stable"

    fp_avail = is_flatpak_installed()
    installed_scope = ""
    installed_version: str | None = None
    installed_branch: str | None = None
    relation = "new"
    if fp_avail and app_id:
        inst_map = _query_flatpak_installed_map()
        hit = inst_map.get(app_id)
        if hit:
            installed_scope, raw_ver, raw_branch = hit
            installed_version = raw_ver or None
            installed_branch = raw_branch or None
            relation = "same"

    return FlatpakInfo(
        path=real,
        file_kind=file_kind,
        app_id=app_id,
        app_name=app_name,
        version=version or branch or _("Unknown"),
        branch=branch,
        arch=arch or _("Unknown"),
        remote_name=remote_name,
        remote_url=remote_url,
        summary=summary,
        description=description,
        file_size_bytes=file_size_bytes,
        file_size=_format_bytes(file_size_bytes),
        icon_url=icon_url,
        flatpak_available=fp_avail,
        installed_scope=installed_scope,
        installed_version=installed_version,
        installed_branch=installed_branch,
        relation=relation,
    )


def parse_flatpak_progress(line: str) -> tuple[float | None, str]:
    """Extract (fraction_0_to_1, cleaned_message) from flatpak CLI output."""
    clean = ANSI_RE.sub("", line or "")
    clean = re.sub(r"[█▏▎▍▌▋▊▉░▓]+", " ", clean)
    clean = re.sub(r"\s{2,}", " ", clean).strip()
    if not clean:
        return None, ""
    m = re.search(r"\b(\d{1,3})%", clean)
    frac: float | None = None
    if m:
        frac = max(0.0, min(1.0, int(m.group(1)) / 100.0))
    return frac, clean


def _flatpak_export_roots(scope: str) -> list[Path]:
    if scope == "user":
        return [_xdg_data_home() / "flatpak" / "exports" / "share"]
    return [Path("/var/lib/flatpak/exports/share")]


def resolve_flatpak_icon(app_id: str, scope: str, desktop_icon: str = "") -> str:
    """Resolve a Flatpak app's icon path directly from its exported icons tree."""
    tok = (desktop_icon or app_id or "").strip()
    if not tok:
        return ""
    if os.path.isabs(tok) and os.path.isfile(tok):
        return tok
    if "/" in tok or ".." in tok:
        return tok
    esc_tok = glob.escape(tok)
    for share in _flatpak_export_roots(scope):
        hicolor = share / "icons" / "hicolor"
        for sub in ("scalable", "256x256", "128x128", "512x512", "64x64", "48x48"):
            for ext in (".svg", ".png", ".webp"):
                cand = hicolor / sub / "apps" / f"{tok}{ext}"
                if cand.is_file():
                    return str(cand)
        if hicolor.is_dir():
            for match in hicolor.glob(f"*/apps/{esc_tok}.*"):
                if match.is_file() and match.suffix.lower() in SUPPORTED_ICON_EXTS:
                    return str(match)
    return tok


def discover_installed_flatpaks(
    lang: str | None = None,
    parse_desktop_fn: Callable[[str], dict[str, str]] | None = None,
) -> list[dict]:
    """Discover installed Flatpak desktop apps; returns [] immediately if flatpak is absent."""
    if not is_flatpak_installed():
        return []
    env = os.environ.copy()
    env["LC_ALL"] = "C.UTF-8"
    try:
        res = subprocess.run(
            [
                "flatpak",
                "list",
                "--app",
                "--columns=application,name,version,arch,branch,origin,installation,size,description",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0:
        return []

    results: list[dict] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        while len(parts) < 9:
            parts.append("")
        app_id, app_name, version, arch, branch, origin, inst, raw_size, desc = (
            p.strip() for p in parts[:9]
        )
        if not app_id:
            continue
        scope = "user" if inst.lower().startswith("user") else "system"
        desktop_icon = ""
        desktop_path = ""
        localized_name = app_name
        localized_comment = desc
        for share in _flatpak_export_roots(scope):
            dfile = share / "applications" / f"{app_id}.desktop"
            if dfile.is_file():
                desktop_path = str(dfile)
                try:
                    text = dfile.read_text(encoding="utf-8", errors="replace")
                    parsed = parse_desktop_fn(text) if parse_desktop_fn is not None else _parse_desktop_basic(text)
                    localized_name = parsed.get("Name", "").strip() or localized_name
                    localized_comment = parsed.get("Comment", "").strip() or localized_comment
                    desktop_icon = parsed.get("Icon", "").strip()
                except OSError:
                    pass
                break
        icon_value = resolve_flatpak_icon(app_id, scope, desktop_icon)
        size_bytes = _parse_human_size_bytes(raw_size)
        results.append(
            {
                "package": app_id,
                "app_name": localized_name or app_id.rsplit(".", 1)[-1],
                "desktop_names": [localized_name or app_id],
                "icon_value": icon_value,
                "version": version or branch or _("Unknown"),
                "arch": arch or _("Unknown"),
                "summary": localized_comment,
                "installed_size_bytes": size_bytes,
                "installed_size": _format_bytes(size_bytes) if size_bytes is not None else (raw_size or _("Unknown")),
                "origin_kind": "flatpak",
                "origin_detail": origin or scope,
                "is_manual": True,
                "is_essential": False,
                "pkg_kind": "flatpak",
                "install_scope": scope,
                "appimage_path": "",
                "desktop_path": desktop_path,
                "managed_icon_path": "",
            }
        )
    return results


def is_snap_installed() -> bool:
    return shutil.which("snap") is not None


def _snap_file_size_bytes(snap_name: str, rev: str, snaps_dir: Path) -> int | None:
    candidates = [snaps_dir / f"{snap_name}_{rev}.snap"]
    if "_" in snap_name:
        candidates.append(snaps_dir / f"{snap_name.split('_', 1)[0]}_{rev}.snap")
    for cand in candidates:
        try:
            st = os.stat(cand)
        except OSError:
            continue
        if st.st_size > 0:
            return st.st_size
    return None


def discover_installed_snaps(
    lang: str | None = None,
    parse_desktop_fn: Callable[[str], dict[str, str]] | None = None,
    desktop_dir: Path | None = None,
    snaps_dir: Path | None = None,
) -> list[dict]:
    """Discover installed Snap desktop apps; returns [] immediately if snap is absent."""
    if not is_snap_installed():
        return []
    target_desktop_dir = desktop_dir if desktop_dir is not None else SNAP_DESKTOP_DIR
    target_snaps_dir = snaps_dir if snaps_dir is not None else SNAP_FILES_DIR
    if not target_desktop_dir.is_dir():
        return []

    grouped: dict[str, list[tuple[str, dict[str, str]]]] = {}
    try:
        desktop_names_list = sorted(os.listdir(target_desktop_dir))
    except OSError:
        return []
    for name in desktop_names_list:
        if not name.endswith(".desktop"):
            continue
        full = target_desktop_dir / name
        if not full.is_file():
            continue
        try:
            text = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        entry = parse_desktop_fn(text) if parse_desktop_fn is not None else _parse_desktop_basic(text)
        if entry.get("Type", "Application") != "Application":
            continue
        if entry.get("NoDisplay", "").lower() == "true" or entry.get("Hidden", "").lower() == "true":
            continue
        if not entry.get("Name", "").strip():
            continue
        snap_name = entry.get("X-SnapInstanceName", "").strip()
        if not snap_name and "_" in full.stem:
            snap_name = full.stem.split("_", 1)[0]
        if not snap_name or not VALID_SNAP_NAME_RE.match(snap_name):
            continue
        grouped.setdefault(snap_name, []).append((str(full), entry))

    if not grouped:
        return []

    env = os.environ.copy()
    env["LC_ALL"] = "C.UTF-8"
    env["LANG"] = "C.UTF-8"
    env["LANGUAGE"] = "C"
    try:
        res = subprocess.run(
            ["snap", "list", "--color=never"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0:
        return []

    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    snap_meta: dict[str, tuple[str, str, str, str]] = {}
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 5 or not re.fullmatch(r"x?\d+", parts[2]):
            continue
        name, ver, rev, tracking, publisher = parts[0], parts[1], parts[2], parts[3], parts[4]
        pub_clean = publisher.rstrip("*✓✪").strip()
        if pub_clean == "-":
            pub_clean = ""
        snap_meta[name] = (ver, rev, tracking, pub_clean)

    results: list[dict] = []
    for snap_name, entries in sorted(grouped.items()):
        if snap_name not in snap_meta:
            continue
        entries_sorted = sorted(
            entries,
            key=lambda item: (
                0 if item[1].get("X-SnapAppName", "").strip() == snap_name else 1,
                0 if Path(item[0]).stem == f"{snap_name}_{snap_name}" else 1,
                0 if item[1].get("Icon", "").strip() else 1,
                item[0],
            ),
        )
        primary_path, primary_entry = entries_sorted[0]
        app_name = primary_entry.get("Name", "").strip() or snap_name
        desktop_names = list(dict.fromkeys((e.get("Name", "").strip() or snap_name) for _p, e in entries_sorted))
        icon_val = primary_entry.get("Icon", "").strip()
        ver, rev, _tracking, publisher = snap_meta[snap_name]
        size_bytes = _snap_file_size_bytes(snap_name, rev, target_snaps_dir)
        base_name = snap_name.split("_", 1)[0]
        is_manual = base_name not in SYSTEM_SNAP_NAMES
        results.append(
            {
                "package": snap_name,
                "app_name": app_name,
                "desktop_names": desktop_names,
                "icon_value": icon_val,
                "version": ver or _("Unknown"),
                "arch": "",
                "summary": primary_entry.get("Comment", "").strip(),
                "installed_size_bytes": size_bytes,
                "installed_size": _format_bytes(size_bytes) if size_bytes is not None else _("Unknown"),
                "origin_kind": "snap",
                "origin_detail": publisher,
                "is_manual": is_manual,
                "is_essential": False,
                "pkg_kind": "snap",
                "install_scope": "system",
                "appimage_path": "",
                "desktop_path": primary_path,
                "managed_icon_path": "",
            }
        )
    return results
