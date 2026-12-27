"""Lightweight app search across local AppStream/APT, Flatpak, and Snap."""

from __future__ import annotations

import datetime
import glob
import hashlib
import html
import http.client
import ipaddress
import json
import mmap
import os
import re
import shutil
import socket
import subprocess
import tarfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path


def _default_translate(text: str) -> str:
    return text


_ = _default_translate


def set_translator(fn: Callable[[str], str]) -> None:
    global _
    _ = fn


MAX_SEARCH_RESULTS = 40
NOISE_PKG_RE = re.compile(r"^(?:lib.+-dev$|lib.+-dbg$|.*-dbgsym$|.*-doc$|.*-l10n-.*$)", re.IGNORECASE)


@dataclass
class SearchResult:
    pkg_kind: str  # "deb" | "flatpak" | "snap"
    package: str
    name: str
    summary: str = ""
    version: str = ""
    origin: str = ""
    icon_hint: str = ""
    icon_file: str = ""
    icon_bytes: bytes = b""
    icon_path: str = ""
    icon_url: str = ""
    is_desktop_app: bool = False
    snap_classic: bool = False
    cached_details: AppDetails | None = None


def search_result_uid(item: SearchResult) -> str:
    return f"{item.pkg_kind}:{item.package}"


def _clean_c_env() -> dict[str, str]:
    env = os.environ.copy()
    env["LANG"] = "C.UTF-8"
    env["LC_ALL"] = "C.UTF-8"
    env["LANGUAGE"] = "C"
    return env


def parse_appstream_search(stdout: str) -> list[SearchResult]:
    results: list[SearchResult] = []
    seen_pkgs: set[str] = set()
    blocks = re.split(r"(?m)^---\s*$", stdout or "")
    for block in blocks:
        fields: dict[str, str] = {}
        is_desktop = False
        for raw in block.splitlines():
            line = raw.strip()
            if not line or ":" not in line:
                continue
            key, val = line.split(":", 1)
            k = key.strip().lower()
            v = val.strip()
            if k == "identifier":
                if "[desktop-application]" in v.lower():
                    is_desktop = True
                fields["identifier"] = v.split()[0] if v else ""
            elif k in ("name", "summary", "package", "icon"):
                fields[k] = v
        pkg = fields.get("package", "").strip()
        if not pkg or pkg in seen_pkgs:
            continue
        seen_pkgs.add(pkg)
        name = fields.get("name", "").strip() or pkg
        icon_raw = fields.get("icon", "").strip()
        icon_stem = os.path.splitext(icon_raw)[0] if icon_raw else ""
        # Ubuntu DEP-11 prefixes icon filenames with "<pkg>_"
        if icon_stem.startswith(f"{pkg}_"):
            icon_stem = icon_stem[len(pkg) + 1 :]
        results.append(
            SearchResult(
                pkg_kind="deb",
                package=pkg,
                name=name,
                summary=fields.get("summary", "").strip(),
                icon_hint=icon_stem or pkg,
                icon_file=icon_raw,
                is_desktop_app=is_desktop,
            )
        )
    return results


def parse_apt_cache_search(stdout: str, query: str, exclude_pkgs: set[str] | None = None) -> list[SearchResult]:
    skip = exclude_pkgs or set()
    q_low = query.strip().lower()
    allow_libs = q_low.startswith("lib")
    results: list[SearchResult] = []
    for raw in (stdout or "").splitlines():
        if " - " not in raw:
            continue
        pkg, summary = raw.split(" - ", 1)
        pkg = pkg.strip()
        if not pkg or pkg in skip:
            continue
        if not allow_libs and NOISE_PKG_RE.match(pkg):
            continue
        results.append(
            SearchResult(
                pkg_kind="deb",
                package=pkg,
                name=pkg,
                summary=summary.strip(),
                icon_hint=pkg,
                is_desktop_app=False,
            )
        )
        if len(results) >= 20:
            break
    return results


def parse_snap_find(stdout: str) -> list[SearchResult]:
    results: list[SearchResult] = []
    seen: set[str] = set()
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if low.startswith("no matching snaps"):
            return []
        parts = line.split(None, 4)
        if len(parts) < 2:
            continue
        if parts[0].lower() == "name" and parts[1].lower() == "version":
            continue
        name = parts[0].strip()
        if not name or name in seen:
            continue
        seen.add(name)
        version = parts[1].strip()
        publisher = parts[2].strip() if len(parts) > 2 else ""
        notes = parts[3].strip() if len(parts) > 3 else ""
        summary = parts[4].strip() if len(parts) > 4 else ""
        results.append(
            SearchResult(
                pkg_kind="snap",
                package=name,
                name=name,
                summary=summary,
                version=version,
                origin=publisher,
                icon_hint=name,
                is_desktop_app=True,
                snap_classic=("classic" in notes.lower()),
            )
        )
    return results


def parse_flatpak_search(stdout: str) -> list[SearchResult]:
    results: list[SearchResult] = []
    seen: set[str] = set()
    for raw in (stdout or "").splitlines():
        line = raw.rstrip("\r\n")
        if not line.strip():
            continue
        if line.strip().lower().startswith("no matches found"):
            return []
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        app_id = parts[0].strip()
        if not app_id or app_id.lower() in ("application id", "application"):
            continue
        if app_id in seen:
            continue
        seen.add(app_id)
        name = parts[1].strip() or app_id
        summary = parts[2].strip() if len(parts) > 2 else ""
        version = parts[3].strip() if len(parts) > 3 else ""
        remotes = parts[5].strip() if len(parts) > 5 else ""
        origin = remotes.split(",")[0].strip() if remotes else ""
        results.append(
            SearchResult(
                pkg_kind="flatpak",
                package=app_id,
                name=name,
                summary=summary,
                version=version,
                origin=origin,
                icon_hint=app_id,
                is_desktop_app=True,
            )
        )
    return results


def _starts_with_word(text: str, q: str) -> bool:
    return bool(q) and text.startswith(q) and (len(text) == len(q) or not text[len(q)].isalnum())


def _has_word_match(text: str, q: str) -> bool:
    if not text or not q:
        return False
    start = 0
    qlen = len(q)
    tlen = len(text)
    while True:
        pos = text.find(q, start)
        if pos < 0:
            return False
        end = pos + qlen
        left_ok = pos == 0 or not text[pos - 1].isalnum()
        right_ok = end == tlen or not text[end].isalnum()
        if left_ok and right_ok:
            return True
        start = pos + 1


def sort_search_results(items: list[SearchResult], query: str) -> list[SearchResult]:
    q = (query or "").strip().lower()
    kind_order = {"deb": 0, "flatpak": 1, "snap": 2}

    def key(item: SearchResult) -> tuple[int, int, int, int, str]:
        name_l = item.name.lower()
        pkg_l = item.package.lower()
        summary_l = item.summary.lower()
        pkg_short = pkg_l.rsplit(".", 1)[-1] if item.pkg_kind == "flatpak" and "." in pkg_l else pkg_l
        if not q or name_l == q or pkg_short == q or ("." in q and pkg_l == q):
            match_tier = 0
        elif _starts_with_word(name_l, q) or _starts_with_word(pkg_short, q):
            match_tier = 1
        elif _has_word_match(name_l, q) or _has_word_match(pkg_short, q):
            match_tier = 2
        elif name_l.startswith(q) or pkg_short.startswith(q):
            match_tier = 3
        elif q in name_l or q in pkg_short:
            match_tier = 4
        elif q in summary_l:
            match_tier = 5
        else:
            match_tier = 6
        exact = 0 if (q and match_tier == 0) else 1
        app_rank = 0 if item.is_desktop_app else 1
        return (exact, app_rank, match_tier, kind_order.get(item.pkg_kind, 9), name_l)

    return sorted(items, key=key)[:MAX_SEARCH_RESULTS]


def _search_apt(query: str) -> tuple[list[SearchResult], str]:
    env = _clean_c_env()
    items: list[SearchResult] = []
    seen_pkgs: set[str] = set()
    err = ""
    if shutil.which("appstreamcli"):
        try:
            res = subprocess.run(
                ["appstreamcli", "search", "--", query],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=15,
                check=False,
            )
            if res.returncode == 0:
                items = parse_appstream_search(res.stdout)
                seen_pkgs = {it.package for it in items}
            elif res.stderr.strip():
                err = res.stderr.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            err = str(exc)

    desktop_cnt = sum(1 for it in items if it.is_desktop_app)
    if desktop_cnt < 5 and shutil.which("apt-cache"):
        try:
            res = subprocess.run(
                ["apt-cache", "search", "--", query],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=15,
                check=False,
            )
            if res.returncode == 0:
                items.extend(parse_apt_cache_search(res.stdout, query, exclude_pkgs=seen_pkgs))
        except (OSError, subprocess.SubprocessError) as exc:
            if not err:
                err = str(exc)
    return items, err


_DEP11_LOCK = threading.Lock()
_DEP11_FINGERPRINT: tuple[tuple[str, int, int], ...] | None = None
_DEP11_INDEX: dict[str, tuple[str, str]] = {}
MAX_SEARCH_ICON_BYTES = 512 * 1024


def search_icon_cache_dir() -> Path:
    cache_home = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(cache_home) if cache_home else Path.home() / ".cache"
    return base / "apppilot" / "search_icons"


def _dep11_icon_tarballs() -> list[str]:
    # Prefer 64x64@2 HiDPI tarballs first, falling back to 64x64
    hidpi = sorted(glob.glob("/var/lib/apt/lists/*dep11_icons-64x64%402.tar.gz"))
    std = sorted(glob.glob("/var/lib/apt/lists/*dep11_icons-64x64.tar.gz"))
    return hidpi + std


def _get_dep11_icon_index(tarballs: list[str] | None = None) -> dict[str, tuple[str, str]]:
    global _DEP11_FINGERPRINT, _DEP11_INDEX
    paths = _dep11_icon_tarballs() if tarballs is None else list(tarballs)
    fp_list: list[tuple[str, int, int]] = []
    for p in paths:
        try:
            st = os.stat(p)
            fp_list.append((p, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    fp = tuple(fp_list)
    with _DEP11_LOCK:
        if tarballs is None and fp == _DEP11_FINGERPRINT:
            return _DEP11_INDEX
        index: dict[str, tuple[str, str]] = {}
        for p, _mtime, _size in fp:
            try:
                with tarfile.open(p, "r:gz") as tf:
                    for member in tf:
                        if not member.isfile():
                            continue
                        base = os.path.basename(member.name)
                        if base and base not in index:
                            index[base] = (p, member.name)
            except (tarfile.TarError, OSError):
                continue
        if tarballs is None:
            _DEP11_FINGERPRINT = fp
            _DEP11_INDEX = index
        return index


def populate_dep11_icons(items: list[SearchResult], *, tarballs: list[str] | None = None) -> None:
    deb_items = [it for it in items if it.pkg_kind == "deb" and not it.icon_bytes and it.icon_file]
    if not deb_items:
        return
    index = _get_dep11_icon_index(tarballs=tarballs)
    if not index:
        return
    by_tar: dict[str, list[tuple[SearchResult, str]]] = {}
    for it in deb_items:
        hit = index.get(os.path.basename(it.icon_file))
        if hit is not None:
            tar_path, member_name = hit
            by_tar.setdefault(tar_path, []).append((it, member_name))
    for tar_path, wanted in by_tar.items():
        wanted_map: dict[str, list[SearchResult]] = {}
        for it, member_name in wanted:
            wanted_map.setdefault(member_name, []).append(it)
        try:
            with tarfile.open(tar_path, "r:gz") as tf:
                for member in tf:
                    targets = wanted_map.get(member.name)
                    if not targets or not member.isfile() or member.size > MAX_SEARCH_ICON_BYTES:
                        continue
                    fh = tf.extractfile(member)
                    if fh is None:
                        continue
                    raw = fh.read(MAX_SEARCH_ICON_BYTES + 1)
                    if len(raw) > MAX_SEARCH_ICON_BYTES:
                        continue
                    for it in targets:
                        it.icon_bytes = raw
                    wanted_map.pop(member.name, None)
                    if not wanted_map:
                        break
        except (tarfile.TarError, OSError):
            continue


def resolve_flatpak_appstream_icon(app_id: str, origin: str = "") -> str:
    if not app_id or "/" in app_id or "\\" in app_id or ".." in app_id:
        return ""
    if origin and ("/" in origin or "\\" in origin or ".." in origin):
        return ""
    esc_app_id = glob.escape(app_id)
    roots = [Path("/var/lib/flatpak/appstream"), Path.home() / ".local/share/flatpak/appstream"]
    remotes = [origin] if origin else []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            cand_remotes = remotes or [p.name for p in root.iterdir() if p.is_dir()]
        except OSError:
            continue
        for rem in cand_remotes:
            if "/" in rem or "\\" in rem or ".." in rem:
                continue
            rem_dir = root / rem
            if not rem_dir.is_dir():
                continue
            for size in ("128x128", "64x64"):
                try:
                    for match in rem_dir.glob(f"*/active/icons/{size}/{esc_app_id}.png"):
                        if match.is_file():
                            return str(match)
                except OSError:
                    continue
    return ""


def _is_public_https_url(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "localhost.localdomain"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified)


def _is_safe_icon_payload(data: bytes, content_type: str = "") -> bool:
    if not data:
        return False
    if data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF8")):
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data.startswith(b"\x00\x00\x01\x00"):
        return True
    head = data[:512].lstrip().lower()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in head):
        return True
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    return ct.startswith("image/") and not ct.startswith("image/svg")


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_public_https_url(newurl):
            raise urllib.error.URLError(f"Refusing redirect to non-public HTTPS URL: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def snap_icon_cache_path(icon_url: str) -> Path:
    digest = hashlib.sha256(icon_url.encode("utf-8")).hexdigest()[:16]
    parsed = urllib.parse.urlparse(icon_url)
    ext = os.path.splitext(parsed.path)[1].lower()
    if ext not in (".png", ".svg", ".webp", ".jpg", ".jpeg", ".ico"):
        ext = ".png"
    return search_icon_cache_dir() / f"snap_{digest}{ext}"


def _file_nonempty(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


MAX_SCREENSHOT_BYTES = 8 * 1024 * 1024
MAX_SCREENSHOTS = 6


def screenshot_cache_dir() -> Path:
    cache_home = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(cache_home) if cache_home else Path.home() / ".cache"
    return base / "apppilot" / "screenshots"


def screenshot_cache_path(url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:20]
    ext = os.path.splitext(urllib.parse.urlparse(url).path)[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        ext = ".img"
    return screenshot_cache_dir() / f"{digest}{ext}"


def _is_safe_screenshot_payload(data: bytes, content_type: str = "") -> bool:
    if not data:
        return False
    if data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF8")):
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    return ct in ("image/png", "image/jpeg", "image/webp", "image/gif")


def download_app_screenshot(url: str, *, timeout: float = 10.0) -> str:
    """Download a raster screenshot over public HTTPS and return its local cached path."""
    if not url or not _is_public_https_url(url):
        return ""
    dest = screenshot_cache_path(url)
    if _file_nonempty(dest):
        return str(dest)
    tmp_path = dest.with_suffix(dest.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(url, headers={"User-Agent": "AppPilot"})
        opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
        with opener.open(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "") if getattr(resp, "headers", None) else ""
            data = resp.read(MAX_SCREENSHOT_BYTES + 1)
        if not data or len(data) > MAX_SCREENSHOT_BYTES or not _is_safe_screenshot_payload(data, ctype):
            return ""
        tmp_path.write_bytes(data)
        os.replace(tmp_path, dest)
        return str(dest)
    except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError):
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return ""


def fetch_snap_screenshot_urls(package: str, *, timeout: float = 8.0) -> list[tuple[str, str]]:
    """Fetch screenshot URLs for a Snap package from the Snap Store v2 API."""
    pkg = (package or "").strip()
    if not pkg or not _SAFE_PKG_RE.match(pkg):
        return []
    url = f"https://api.snapcraft.io/v2/snaps/info/{urllib.parse.quote(pkg, safe='')}?fields=media"
    if not _is_public_https_url(url):
        return []
    req = urllib.request.Request(
        url,
        headers={
            "Snap-Device-Series": "16",
            "User-Agent": "AppPilot",
        },
    )
    try:
        opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(512 * 1024)
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError, json.JSONDecodeError):
        return []
    media = (payload.get("snap") or {}).get("media") if isinstance(payload, dict) else None
    if not isinstance(media, list):
        return []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for entry in media:
        if not isinstance(entry, dict) or entry.get("type") != "screenshot":
            continue
        img_url = str(entry.get("url") or "").strip()
        if not img_url or img_url in seen or not _is_public_https_url(img_url):
            continue
        seen.add(img_url)
        out.append((img_url, img_url))
        if len(out) >= MAX_SCREENSHOTS:
            break
    return out


def download_snap_icon(icon_url: str, *, timeout: float = 8.0) -> str:
    if not icon_url or not _is_public_https_url(icon_url):
        return ""
    dest = snap_icon_cache_path(icon_url)
    if _file_nonempty(dest):
        return str(dest)
    tmp_path = dest.with_suffix(dest.suffix + f".tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(icon_url, headers={"User-Agent": "AppPilot"})
        opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
        with opener.open(req, timeout=timeout) as resp:
            ctype = resp.headers.get("Content-Type", "") if getattr(resp, "headers", None) else ""
            data = resp.read(MAX_SEARCH_ICON_BYTES + 1)
        if not data or len(data) > MAX_SEARCH_ICON_BYTES or not _is_safe_icon_payload(data, ctype):
            return ""
        tmp_path.write_bytes(data)
        os.replace(tmp_path, dest)
        return str(dest)
    except (OSError, urllib.error.URLError, http.client.HTTPException, ValueError):
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return ""


def parse_snapd_find_json(payload: dict) -> list[SearchResult]:
    results: list[SearchResult] = []
    seen: set[str] = set()
    raw_items = payload.get("result")
    if not isinstance(raw_items, list):
        return []
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        pub = entry.get("publisher") or {}
        pub_name = ""
        if isinstance(pub, dict):
            pub_name = str(pub.get("display-name") or pub.get("username") or "").strip()
        icon_url = str(entry.get("icon") or "").strip()
        cached_path = ""
        if icon_url:
            cand = snap_icon_cache_path(icon_url)
            if _file_nonempty(cand):
                cached_path = str(cand)
        summary = str(entry.get("summary") or "").strip()
        version = str(entry.get("version") or "").strip()
        confinement = str(entry.get("confinement") or "").strip().lower()
        raw_desc = str(entry.get("description") or "")
        lic = str(entry.get("license") or "").strip()
        if lic.lower() == "unset":
            lic = ""
        links = entry.get("links")
        link_site = ""
        if isinstance(links, dict):
            ws = links.get("website")
            if isinstance(ws, list) and ws:
                link_site = str(ws[0] or "")
        homepage = (
            _http_url_or_empty(str(entry.get("website") or ""))
            or _http_url_or_empty(link_site)
            or _http_url_or_empty(str(entry.get("contact") or ""))
            or _http_url_or_empty(str(entry.get("store-url") or ""))
        )
        raw_dl = entry.get("download-size")
        dl_size = _fmt_size_bytes(raw_dl) if isinstance(raw_dl, int) and not isinstance(raw_dl, bool) and raw_dl > 0 else ""
        details = AppDetails(
            pkg_kind="snap",
            package=name,
            summary=summary,
            description=_format_snap_description(raw_desc.splitlines()) if raw_desc.strip() else "",
            version=version,
            origin=pub_name,
            maintainer=pub_name,
            license=lic,
            homepage=homepage,
            download_size=dl_size,
            confinement=confinement,
        )
        results.append(
            SearchResult(
                pkg_kind="snap",
                package=name,
                name=name,
                summary=summary,
                version=version,
                origin=pub_name,
                icon_hint=name,
                icon_path=cached_path,
                icon_url=icon_url,
                is_desktop_app=True,
                snap_classic=(confinement == "classic"),
                cached_details=details,
            )
        )
    return results


_MAX_SNAPD_RESPONSE_BYTES = 16 * 1024 * 1024


def _search_snapd_socket(query: str) -> list[SearchResult] | None:
    sock_path = "/run/snapd.socket"
    if not os.path.exists(sock_path):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(12.0)
            sock.connect(sock_path)
            req = f"GET /v2/find?q={urllib.parse.quote(query)} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode("ascii")
            sock.sendall(req)
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _MAX_SNAPD_RESPONSE_BYTES:
                    return None
                chunks.append(chunk)
        raw = b"".join(chunks)
        hdr_b, sep, body_b = raw.partition(b"\r\n\r\n")
        if not sep:
            return None
        status_line = hdr_b.split(b"\r\n", 1)[0].decode("ascii", errors="replace")
        parts = status_line.split(None, 2)
        if len(parts) < 2 or parts[1] != "200":
            return None
        data = json.loads(body_b.decode("utf-8", errors="replace"))
        if not isinstance(data, dict) or data.get("type") == "error":
            return None
        return parse_snapd_find_json(data)
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _search_snap(query: str) -> tuple[list[SearchResult], str]:
    sock_res = _search_snapd_socket(query)
    if sock_res is not None:
        return sock_res, ""
    if not shutil.which("snap"):
        return [], ""
    try:
        res = subprocess.run(
            ["snap", "find", "--color=never", "--", query],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_clean_c_env(),
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], str(exc)
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip()
        if "no matching snaps" in err.lower():
            return [], ""
        return [], err
    return parse_snap_find(res.stdout), ""


_FLATPAK_INDEX_LOCK = threading.Lock()
_FLATPAK_INDEX_SIG: tuple[tuple[str, int, int], ...] = ()
_FLATPAK_INDEX_ROWS: list[tuple[str, str, str, str, str, bool, str]] = []
_AS_COMP_RE = re.compile(rb"<component\b([^>]*)>(.*?)</component>", re.DOTALL)
_AS_ID_RE = re.compile(rb"<id>([^<]+)</id>")
_AS_NAME_RE = re.compile(rb"<name>([^<]+)</name>")
_AS_SUM_RE = re.compile(rb"<summary>([^<]+)</summary>")
_AS_REL_STABLE_RE = re.compile(rb'<release\b[^>]*\btype="stable"[^>]*\bversion="([^"]+)"')
_AS_REL_ANY_RE = re.compile(rb'<release\b[^>]*\bversion="([^"]+)"')


def _list_flatpak_appstream_files() -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    seen_remotes: set[tuple[str, str]] = set()
    roots = [Path.home() / ".local/share/flatpak/appstream", Path("/var/lib/flatpak/appstream")]
    for root in roots:
        if not root.is_dir():
            continue
        try:
            rem_dirs = sorted(p for p in root.iterdir() if p.is_dir())
        except OSError:
            continue
        for rem_dir in rem_dirs:
            rem = rem_dir.name
            if "/" in rem or "\\" in rem or ".." in rem:
                continue
            try:
                xml_files = sorted(rem_dir.glob("*/active/appstream.xml"))
            except OSError:
                continue
            for xml_path in xml_files:
                arch = xml_path.parent.parent.name
                key = (rem, arch)
                if key in seen_remotes:
                    continue
                seen_remotes.add(key)
                found.append((rem, xml_path))
    return found


def _decode_xml_text(raw: bytes | None) -> str:
    if not raw:
        return ""
    return " ".join(html.unescape(raw.decode("utf-8", errors="replace")).split())


def parse_flatpak_appstream_index_bytes(
    data: bytes | mmap.mmap,
    remote: str,
) -> list[tuple[str, str, str, str, str, bool, str]]:
    rows: list[tuple[str, str, str, str, str, bool, str]] = []
    seen: set[str] = set()
    for match in _AS_COMP_RE.finditer(data):  # type: ignore[arg-type]
        hdr, body = match.group(1), match.group(2)
        is_desktop = b"desktop-application" in hdr
        if not is_desktop and b"console-application" not in hdr:
            continue
        im = _AS_ID_RE.search(body)
        if not im:
            continue
        app_id = _decode_xml_text(im.group(1)).removesuffix(".desktop")
        if not app_id or app_id in seen:
            continue
        seen.add(app_id)
        nm = _AS_NAME_RE.search(body)
        sm = _AS_SUM_RE.search(body)
        rm = _AS_REL_STABLE_RE.search(body) or _AS_REL_ANY_RE.search(body)
        name = _decode_xml_text(nm.group(1)) if nm else app_id
        summary = _decode_xml_text(sm.group(1)) if sm else ""
        version = _decode_xml_text(rm.group(1)) if rm else ""
        haystack = f"{app_id} {name} {summary}".lower()
        rows.append((app_id, name, summary, version, remote, is_desktop, haystack))
    return rows


def _ensure_flatpak_search_index() -> list[tuple[str, str, str, str, str, bool, str]] | None:
    global _FLATPAK_INDEX_SIG, _FLATPAK_INDEX_ROWS
    files = _list_flatpak_appstream_files()
    if not files:
        return None
    sig_parts: list[tuple[str, int, int]] = []
    for _rem, path in files:
        try:
            st = path.stat()
        except OSError:
            continue
        sig_parts.append((str(path), st.st_mtime_ns, st.st_size))
    sig = tuple(sig_parts)
    if not sig:
        return None
    with _FLATPAK_INDEX_LOCK:
        if sig == _FLATPAK_INDEX_SIG and _FLATPAK_INDEX_ROWS:
            return _FLATPAK_INDEX_ROWS
        built: list[tuple[str, str, str, str, str, bool, str]] = []
        seen_ids: set[str] = set()
        for rem, path in files:
            try:
                if path.stat().st_size == 0:
                    continue
                with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                    chunk_rows = parse_flatpak_appstream_index_bytes(mm, rem)
            except (OSError, ValueError):
                continue
            for row in chunk_rows:
                if row[0] not in seen_ids:
                    seen_ids.add(row[0])
                    built.append(row)
        _FLATPAK_INDEX_SIG = sig
        _FLATPAK_INDEX_ROWS = built
        return built


def warm_flatpak_search_index() -> None:
    """Build or refresh the lightweight in-memory Flatpak AppStream search index."""
    try:
        _ensure_flatpak_search_index()
    except OSError:
        pass


def search_flatpak_index(
    rows: list[tuple[str, str, str, str, str, bool, str]],
    query: str,
) -> list[SearchResult]:
    tokens = [t for t in query.strip().lower().split() if t]
    if not tokens:
        return []
    out: list[SearchResult] = []
    for app_id, name, summary, version, remote, is_desktop, haystack in rows:
        if all(tok in haystack for tok in tokens):
            out.append(
                SearchResult(
                    pkg_kind="flatpak",
                    package=app_id,
                    name=name,
                    summary=summary,
                    version=version,
                    origin=remote,
                    icon_hint=app_id,
                    is_desktop_app=is_desktop,
                )
            )
    return out


def _search_flatpak(query: str) -> tuple[list[SearchResult], str]:
    rows = _ensure_flatpak_search_index()
    if rows is not None:
        return search_flatpak_index(rows, query), ""
    if not shutil.which("flatpak"):
        return [], ""
    try:
        res = subprocess.run(
            [
                "flatpak",
                "search",
                "--columns=application,name,description,version,branch,remotes",
                "--",
                query,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_clean_c_env(),
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], str(exc)
    if res.returncode != 0:
        err = res.stderr.strip() or res.stdout.strip()
        if "no matches" in err.lower() or "no remotes" in err.lower():
            return [], ""
        return [], err
    return parse_flatpak_search(res.stdout), ""


def search_store_apps(query: str) -> tuple[list[SearchResult], dict[str, str]]:
    """Search APT (AppStream first), Flatpak, and Snap concurrently."""
    q = (query or "").strip()
    if not q:
        return [], {}
    notes: dict[str, str] = {}

    def _run_apt() -> tuple[list[SearchResult], str, set[str]]:
        items, err = _search_apt(q)
        checked: set[str] = set()
        if items:
            top_apt = sort_search_results(items, q)[:MAX_SEARCH_RESULTS]
            checked = {it.package for it in top_apt}
            populate_dep11_icons(top_apt)
        return items, err, checked

    def _run_fp() -> tuple[list[SearchResult], str]:
        items, err = _search_flatpak(q)
        if items:
            for it in sort_search_results(items, q)[:MAX_SEARCH_RESULTS]:
                if not it.icon_path:
                    it.icon_path = resolve_flatpak_appstream_icon(it.package, it.origin)
        return items, err

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_apt = pool.submit(_run_apt)
        f_fp = pool.submit(_run_fp)
        f_snap = pool.submit(_search_snap, q)
        apt_items, apt_err, checked_apt = f_apt.result()
        fp_items, fp_err = f_fp.result()
        snap_items, snap_err = f_snap.result()
    if apt_err:
        notes["apt"] = apt_err
    if fp_err:
        notes["flatpak"] = fp_err
    if snap_err:
        notes["snap"] = snap_err
    sorted_items = sort_search_results(apt_items + fp_items + snap_items, q)
    # Only scan DEP-11 for deb entries not already checked inside the APT worker.
    unchecked_deb = [it for it in sorted_items if it.pkg_kind == "deb" and it.package not in checked_apt]
    if unchecked_deb:
        populate_dep11_icons(unchecked_deb)
    for it in sorted_items:
        if it.pkg_kind == "flatpak" and not it.icon_path:
            it.icon_path = resolve_flatpak_appstream_icon(it.package, it.origin)
    return sorted_items, notes


_SAFE_PKG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+:-]*$")
_SAFE_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SNAP_SIZE_TOKEN_RE = re.compile(r"^\d+(?:\.\d+)?(?:B|kB|KB|MB|GB|TB)$")
_SNAP_CONFINEMENTS = {"classic", "strict", "devmode"}


@dataclass
class AppDetails:
    pkg_kind: str  # "deb" | "flatpak" | "snap"
    package: str
    summary: str = ""
    description: str = ""
    version: str = ""
    arch: str = ""
    origin: str = ""
    maintainer: str = ""
    license: str = ""
    homepage: str = ""
    download_size: str = ""
    installed_size: str = ""
    confinement: str = ""
    release_date: str = ""
    screenshots: list[tuple[str, str]] = field(default_factory=list)
    error: str = ""


def _fmt_size_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def _http_url_or_empty(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    parsed = urllib.parse.urlparse(val)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return val
    return ""


def _join_debian_desc_lines(lines: list[str]) -> str:
    paragraphs: list[str] = []
    cur: list[str] = []
    for raw in lines:
        stripped = raw[1:] if raw.startswith(" ") else raw.strip()
        if stripped == "." or not stripped:
            if cur:
                paragraphs.append(" ".join(cur))
                cur = []
            continue
        cur.append(stripped.strip())
    if cur:
        paragraphs.append(" ".join(cur))
    return "\n\n".join(paragraphs)


def parse_apt_show_details(stdout: str, package: str = "") -> AppDetails:
    text = (stdout or "").replace("\r\n", "\n").strip()
    if not text:
        return AppDetails(pkg_kind="deb", package=package)
    stanza = re.split(r"\n\s*\n", text, maxsplit=1)[0]
    fields: dict[str, list[str]] = {}
    cur_key = ""
    for line in stanza.splitlines():
        if line[:1] in (" ", "\t") and cur_key:
            fields[cur_key].append(line)
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        cur_key = key.strip().lower()
        fields[cur_key] = [val.strip()]

    def first(name: str) -> str:
        vals = fields.get(name)
        return vals[0].strip() if vals else ""

    desc_lines = fields.get("description-en") or fields.get("description") or []
    summary = desc_lines[0].strip() if desc_lines else ""
    description = _join_debian_desc_lines(desc_lines[1:]) if len(desc_lines) > 1 else ""

    dl_size = ""
    raw_sz = first("size")
    if raw_sz.isdigit():
        dl_size = _fmt_size_bytes(int(raw_sz))
    inst_size = ""
    raw_isz = first("installed-size")
    if raw_isz.isdigit():
        inst_size = _fmt_size_bytes(int(raw_isz) * 1024)

    return AppDetails(
        pkg_kind="deb",
        package=first("package") or package,
        summary=summary,
        description=description,
        version=first("version"),
        arch=first("architecture"),
        origin=first("origin") or first("section"),
        maintainer=first("maintainer"),
        homepage=_http_url_or_empty(first("homepage")),
        download_size=dl_size,
        installed_size=inst_size,
    )


def parse_flatpak_remote_info(stdout: str, package: str = "", remote: str = "") -> AppDetails:
    text = (stdout or "").replace("\r\n", "\n").replace("\xa0", " ").strip()
    if not text:
        return AppDetails(pkg_kind="flatpak", package=package, origin=remote)
    fields: dict[str, str] = {}
    summary = ""
    saw_id = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if not saw_id and ":" not in line and " - " in line and not summary:
            _title, summary = line.split(" - ", 1)
            summary = summary.strip()
            continue
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        k = key.strip().lower()
        v = val.strip()
        if k == "id":
            saw_id = True
        if k not in fields:
            fields[k] = v

    return AppDetails(
        pkg_kind="flatpak",
        package=fields.get("id") or package,
        summary=summary,
        version=fields.get("version", ""),
        arch=fields.get("arch", ""),
        origin=fields.get("origin") or remote,
        license=fields.get("license", ""),
        download_size=fields.get("download", ""),
        installed_size=fields.get("installed", ""),
    )


def _format_snap_description(lines: list[str]) -> str:
    non_empty = [ln for ln in lines if ln.strip()]
    if not non_empty:
        return ""
    min_indent = min(len(ln) - len(ln.lstrip(" ")) for ln in non_empty)
    dedented = [ln[min_indent:] if len(ln) >= min_indent else "" for ln in lines]
    paragraphs: list[str] = []
    cur: list[str] = []
    for ln in dedented:
        stripped = ln.strip()
        if not stripped:
            if cur:
                paragraphs.append(" ".join(cur))
                cur = []
            continue
        # Preserve bullet/list lines on their own lines
        if stripped.startswith(("- ", "* ", "• ")):
            if cur:
                paragraphs.append(" ".join(cur))
                cur = []
            paragraphs.append(stripped)
            continue
        cur.append(stripped)
    if cur:
        paragraphs.append(" ".join(cur))
    return "\n\n".join(paragraphs)


_SNAP_DATE_TOKEN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_snap_channel_line(rest: str) -> tuple[str, str, str, str]:
    tokens = rest.split()
    if not tokens or tokens[0] in ("–", "—", "-", "↑"):
        return "", "", "", ""
    version = tokens[0]
    size = ""
    confinement = ""
    release_date = ""
    for tok in tokens[1:]:
        clean = tok.strip(",;")
        if not release_date and _SNAP_DATE_TOKEN_RE.match(clean):
            release_date = clean
        if not size and _SNAP_SIZE_TOKEN_RE.match(clean):
            size = clean
        if clean.lower() in _SNAP_CONFINEMENTS:
            confinement = clean.lower()
    return version, size, confinement, release_date


def parse_snap_info(stdout: str, package: str = "") -> AppDetails:
    text = (stdout or "").replace("\r\n", "\n").replace("\xa0", " ").strip()
    if not text:
        return AppDetails(pkg_kind="snap", package=package)
    fields: dict[str, str] = {}
    desc_lines: list[str] = []
    channel_lines: list[tuple[str, str]] = []
    section = ""
    for line in text.splitlines():
        if section == "description":
            if line[:1] in (" ", "\t") or not line.strip():
                desc_lines.append(line)
                continue
            section = ""
        elif section == "channels":
            if line[:1] in (" ", "\t"):
                stripped = line.strip()
                if ":" in stripped:
                    ch, rest = stripped.split(":", 1)
                    channel_lines.append((ch.strip(), rest.strip()))
                continue
            section = ""

        if not line.strip() or ":" not in line or line[:1] in (" ", "\t"):
            continue
        key, val = line.split(":", 1)
        k = key.strip().lower()
        v = val.strip()
        if k == "description":
            if v in ("|", ">", "|-", ">-"):
                section = "description"
            elif v:
                desc_lines.append(v)
        elif k == "channels":
            section = "channels"
        elif k not in fields:
            fields[k] = v

    version = ""
    dl_size = ""
    confinement = ""
    release_date = ""
    tracking = fields.get("tracking", "").strip()
    track_keys: list[str] = []
    if tracking:
        track_keys.append(tracking)
        parts = tracking.split("/")
        if len(parts) >= 2:
            track_keys.append("/".join(parts[:2]))
    preferred = [rest for ch, rest in channel_lines if ch in track_keys]
    stable = [rest for ch, rest in channel_lines if ch == "latest/stable" and ch not in track_keys]
    fallback = [rest for _ch, rest in channel_lines if rest and not rest.startswith("↑")]
    for rest in preferred + stable + fallback:
        v, sz, conf, rel_date = _parse_snap_channel_line(rest)
        if v:
            version, dl_size, confinement, release_date = v, sz, conf, rel_date
            break

    lic = fields.get("license", "")
    if lic.lower() == "unset":
        lic = ""
    homepage = _http_url_or_empty(fields.get("contact", "")) or _http_url_or_empty(fields.get("store-url", ""))

    return AppDetails(
        pkg_kind="snap",
        package=fields.get("name") or package,
        summary=fields.get("summary", ""),
        description=_format_snap_description(desc_lines),
        version=version,
        origin=fields.get("publisher", ""),
        maintainer=fields.get("publisher", ""),
        license=lic,
        homepage=homepage,
        download_size=dl_size,
        confinement=confinement,
        release_date=release_date,
    )


_XML_LANG_ATTR = "{http://www.w3.org/XML/1998/namespace}lang"


def _lang_match_score(elem_lang: str, target_lang: str) -> int:
    if not target_lang:
        return 1 if not elem_lang else 0
    tl = target_lang.replace("_", "-").lower()
    t_base = tl.split("-", 1)[0]
    el = elem_lang.replace("_", "-").lower()
    if el == tl:
        return 4
    if el == t_base:
        return 3
    if not el:
        return 2
    if el.split("-", 1)[0] == t_base:
        return 1
    return 0


def _pick_appstream_elem(elems: list[ET.Element], lang: str = "") -> ET.Element | None:
    if not elems:
        return None
    best: ET.Element | None = None
    best_score = -1
    for el in elems:
        score = _lang_match_score(el.attrib.get(_XML_LANG_ATTR, ""), lang)
        if score > best_score:
            best_score = score
            best = el
    return best if best_score > 0 else next((e for e in elems if _XML_LANG_ATTR not in e.attrib), elems[0])


def _format_appstream_description(desc_elem: ET.Element, lang: str = "") -> str:
    blocks: list[str] = []
    # Group paragraphs/list items matching the best available xml:lang.
    children = list(desc_elem)
    if not children:
        return " ".join((desc_elem.text or "").split())
    best_score = max(_lang_match_score(c.attrib.get(_XML_LANG_ATTR, ""), lang) for c in children)
    use_default_only = best_score <= 0
    for child in children:
        c_lang = child.attrib.get(_XML_LANG_ATTR, "")
        if use_default_only:
            if c_lang:
                continue
        elif _lang_match_score(c_lang, lang) != best_score:
            continue
        tag = child.tag.lower()
        if tag == "p":
            txt = " ".join("".join(child.itertext()).split())
            if txt:
                blocks.append(txt)
        elif tag in ("ul", "ol"):
            for li in child.findall("li"):
                txt = " ".join("".join(li.itertext()).split())
                if txt:
                    blocks.append(f"- {txt}")
    return "\n\n".join(blocks)


def parse_flatpak_appstream_component(
    xml_bytes: bytes,
    package: str = "",
    remote: str = "",
    lang: str = "",
) -> AppDetails | None:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return None
    comp_id = (root.findtext("id") or "").strip()
    if comp_id.endswith(".desktop") and package and not package.endswith(".desktop"):
        comp_id = comp_id[:-8]
    summary_el = _pick_appstream_elem(root.findall("summary"), lang)
    summary = " ".join("".join(summary_el.itertext()).split()) if summary_el is not None else ""
    desc_el = root.find("description")
    description = _format_appstream_description(desc_el, lang) if desc_el is not None else ""
    lic = (root.findtext("project_license") or "").strip()

    maintainer = (root.findtext("developer_name") or "").strip()
    if not maintainer:
        dev_el = root.find("developer")
        if dev_el is not None:
            name_el = _pick_appstream_elem(dev_el.findall("name"), lang)
            if name_el is not None:
                maintainer = " ".join("".join(name_el.itertext()).split())

    homepage = ""
    for url_el in root.findall("url"):
        if url_el.attrib.get("type") == "homepage":
            homepage = _http_url_or_empty("".join(url_el.itertext()))
            if homepage:
                break

    version = ""
    release_date = ""
    releases_el = root.find("releases")
    if releases_el is not None:
        rels = releases_el.findall("release")
        stable = next((r for r in rels if r.attrib.get("type") == "stable" and r.attrib.get("version")), None)
        chosen = stable if stable is not None else next((r for r in rels if r.attrib.get("version")), None)
        if chosen is not None:
            version = chosen.attrib.get("version", "").strip()
            ts = chosen.attrib.get("timestamp", "").strip()
            raw_date = chosen.attrib.get("date", "").strip()
            if ts.isdigit():
                try:
                    release_date = datetime.datetime.fromtimestamp(int(ts), tz=datetime.UTC).strftime("%Y-%m-%d")
                except (OSError, OverflowError, ValueError):
                    release_date = ""
            elif raw_date and re.match(r"^\d{4}-\d{2}-\d{2}", raw_date):
                release_date = raw_date[:10]

    arch = ""
    bundle_text = (root.findtext("bundle") or "").strip()
    if "/" in bundle_text:
        parts = bundle_text.split("/")
        if len(parts) >= 3:
            arch = parts[2].strip()

    screenshots: list[tuple[str, str]] = []
    ss_el = root.find("screenshots")
    if ss_el is not None:
        shots = sorted(
            ss_el.findall("screenshot"),
            key=lambda el: (0 if el.attrib.get("type") == "default" else 1),
        )
        for shot in shots:
            cands: list[tuple[str, int, str]] = []
            for img in shot.findall("image"):
                u = (img.text or "").strip()
                if not u or not _is_public_https_url(u):
                    continue
                img_type = img.attrib.get("type", "").strip().lower()
                w_raw = img.attrib.get("width", "").strip()
                w = int(w_raw) if w_raw.isdigit() else 0
                cands.append((img_type, w, u))
            if not cands:
                continue
            thumbs = [(w, u) for t, w, u in cands if t == "thumbnail"]
            sources = [(w, u) for t, w, u in cands if t == "source"]
            if thumbs:
                mid = [item for item in thumbs if 500 <= item[0] <= 1100]
                thumb_url = (
                    min(mid, key=lambda x: abs(x[0] - 752))[1]
                    if mid
                    else max(thumbs, key=lambda x: x[0])[1]
                )
            elif sources:
                thumb_url = sources[0][1]
            else:
                thumb_url = cands[0][2]
            if sources:
                full_url = sources[0][1]
            elif thumbs:
                full_url = max(thumbs, key=lambda x: x[0])[1]
            else:
                full_url = thumb_url
            screenshots.append((thumb_url, full_url))
            if len(screenshots) >= MAX_SCREENSHOTS:
                break

    return AppDetails(
        pkg_kind="flatpak",
        package=comp_id or package,
        summary=summary,
        description=description,
        version=version,
        arch=arch,
        origin=remote,
        maintainer=maintainer,
        license=lic,
        homepage=homepage,
        release_date=release_date,
        screenshots=screenshots,
    )


def _extract_appstream_component_bytes(xml_path: Path, app_id: str) -> bytes | None:
    needles = (
        f"<id>{app_id}</id>".encode(),
        f"<id>{app_id}.desktop</id>".encode(),
    )
    try:
        with open(xml_path, "rb") as f:
            if xml_path.stat().st_size == 0:
                return None
            with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                idx = -1
                for needle in needles:
                    idx = mm.find(needle)
                    if idx != -1:
                        break
                if idx == -1:
                    return None
                start = mm.rfind(b"<component", 0, idx)
                end = mm.find(b"</component>", idx)
                if start == -1 or end == -1:
                    return None
                return mm[start : end + len(b"</component>")]
    except (OSError, ValueError):
        return None


def lookup_flatpak_appstream_details(app_id: str, remote: str = "", lang: str = "") -> AppDetails | None:
    """Read a single Flatpak component directly from local AppStream XML via mmap."""
    if not app_id or "/" in app_id or "\\" in app_id or ".." in app_id:
        return None
    if remote and ("/" in remote or "\\" in remote or ".." in remote):
        return None
    roots = [Path.home() / ".local/share/flatpak/appstream", Path("/var/lib/flatpak/appstream")]
    target_remotes = [remote] if remote else []
    for root in roots:
        if not root.is_dir():
            continue
        try:
            cand_remotes = target_remotes or [p.name for p in root.iterdir() if p.is_dir()]
        except OSError:
            continue
        for rem in cand_remotes:
            if "/" in rem or "\\" in rem or ".." in rem:
                continue
            rem_dir = root / rem
            if not rem_dir.is_dir():
                continue
            try:
                xml_files = sorted(rem_dir.glob("*/active/appstream.xml"))
            except OSError:
                continue
            for xml_path in xml_files:
                chunk = _extract_appstream_component_bytes(xml_path, app_id)
                if chunk is not None:
                    parsed = parse_flatpak_appstream_component(chunk, package=app_id, remote=rem, lang=lang)
                    if parsed is not None:
                        return parsed
    return None


def _parse_deb_stanzas_batch(stdout: str, *, require_installed: bool = False) -> dict[str, AppDetails]:
    out: dict[str, AppDetails] = {}
    for stanza in re.split(r"\r?\n\s*\r?\n", (stdout or "").strip()):
        if not stanza.strip():
            continue
        if require_installed:
            status_ok = False
            for line in stanza.splitlines():
                if line.lower().startswith("status:"):
                    status_ok = "install ok installed" in line.lower()
                    break
            if not status_ok:
                continue
        parsed = parse_apt_show_details(stanza)
        if parsed.package and parsed.package not in out:
            out[parsed.package] = parsed
    return out


def _clean_unique_pkgs(packages: list[str]) -> list[str]:
    clean_pkgs: list[str] = []
    seen: set[str] = set()
    for raw in packages:
        pkg = (raw or "").strip()
        if pkg and pkg not in seen and _SAFE_PKG_RE.match(pkg):
            seen.add(pkg)
            clean_pkgs.append(pkg)
    return clean_pkgs


def fetch_apt_details_batch(packages: list[str]) -> dict[str, AppDetails]:
    """Fetch APT metadata for multiple packages in a single apt-cache show call."""
    clean_pkgs = _clean_unique_pkgs(packages)
    if not clean_pkgs or not shutil.which("apt-cache"):
        return {}
    try:
        res = subprocess.run(
            ["apt-cache", "show", "--", *clean_pkgs],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_clean_c_env(),
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if not res.stdout.strip():
        return {}
    return _parse_deb_stanzas_batch(res.stdout)


def fetch_installed_deb_details_batch(packages: list[str]) -> dict[str, AppDetails]:
    """Fetch metadata for installed .deb packages via one fast dpkg-query -s call."""
    clean_pkgs = _clean_unique_pkgs(packages)
    if not clean_pkgs or not shutil.which("dpkg-query"):
        return {}
    try:
        res = subprocess.run(
            ["dpkg-query", "-s", "--", *clean_pkgs],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_clean_c_env(),
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if not res.stdout.strip():
        return {}
    return _parse_deb_stanzas_batch(res.stdout, require_installed=True)


def fetch_installed_deb_details(package: str) -> AppDetails | None:
    pkg = (package or "").strip()
    if not pkg or not _SAFE_PKG_RE.match(pkg):
        return None
    batch = fetch_installed_deb_details_batch([pkg])
    return batch.get(pkg)


def _strip_yaml_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        inner = s[1:-1]
        if s[0] == "'":
            return inner.replace("''", "'")
        return inner.replace("\\n", "\n").replace('\\"', '"')
    return s


def lookup_local_snap_details(package: str, *, snap_root: str = "/snap") -> AppDetails | None:
    """Read local installed Snap metadata from /snap/<pkg>/current/meta/snap.yaml."""
    pkg = (package or "").strip()
    if not pkg or not _SAFE_PKG_RE.match(pkg):
        return None
    yaml_path = os.path.join(snap_root, pkg, "current", "meta", "snap.yaml")
    try:
        with open(yaml_path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    fields: dict[str, str] = {}
    desc_lines: list[str] = []
    desc_mode = ""
    in_arch = False
    arch = ""
    for line in text.replace("\r\n", "\n").splitlines():
        if desc_mode:
            if line[:1] in (" ", "\t") or not line.strip():
                desc_lines.append(line)
                continue
            desc_mode = ""
        if in_arch:
            if line.lstrip().startswith("- "):
                if not arch:
                    arch = _strip_yaml_quotes(line.lstrip()[2:])
                continue
            if line[:1] in (" ", "\t"):
                continue
            in_arch = False
        if not line.strip() or line[:1] in (" ", "\t", "#") or ":" not in line:
            continue
        key, val = line.split(":", 1)
        k = key.strip().lower()
        v = val.strip()
        if k == "description":
            if v in ("|", ">", "|-", ">-"):
                desc_mode = v
            elif v.startswith(("'", '"')) and not (len(v) >= 2 and v.endswith(v[0])):
                desc_mode = "quoted"
                desc_lines.append(v[1:])
            elif v:
                desc_mode = "plain"
                desc_lines.append(_strip_yaml_quotes(v))
        elif k == "architectures":
            in_arch = True
        elif k in ("name", "version", "summary", "license", "confinement"):
            fields[k] = _strip_yaml_quotes(v)

    description = ""
    if desc_lines:
        # Trim trailing blank lines and common indentation
        non_empty = [ln for ln in desc_lines if ln.strip()]
        if non_empty:
            if desc_lines[-1].rstrip().endswith(("'", '"')) and len(desc_lines) > 1:
                tail = desc_lines[-1].rstrip()
                if tail in ("'", '"'):
                    desc_lines.pop()
                else:
                    desc_lines[-1] = tail[:-1]
            indents = [len(ln) - len(ln.lstrip(" ")) for ln in desc_lines if ln.strip() and ln[:1] == " "]
            strip_n = min(indents) if indents else 0
            cleaned = [ln[strip_n:] if len(ln) >= strip_n and ln[:1] == " " else ln.strip() for ln in desc_lines]
            description = "\n".join(cleaned).replace("\\n", "\n").strip()

    return AppDetails(
        pkg_kind="snap",
        package=fields.get("name") or pkg,
        summary=fields.get("summary", ""),
        description=description,
        version=fields.get("version", ""),
        arch=arch,
        license=fields.get("license", ""),
        confinement=fields.get("confinement", ""),
    )


def fetch_app_details(item: SearchResult, lang: str = "", *, prefer_local: bool = False) -> AppDetails:
    """Fetch extended metadata for a single search result (cached/local first)."""
    if item.cached_details is not None:
        return item.cached_details
    pkg = (item.package or "").strip()
    kind = item.pkg_kind
    if not pkg or not _SAFE_PKG_RE.match(pkg):
        return AppDetails(pkg_kind=kind, package=pkg, error=_("Invalid package identifier"))

    env = _clean_c_env()
    if kind == "deb":
        if prefer_local:
            local_deb = fetch_installed_deb_details(pkg)
            if local_deb is not None:
                return local_deb
        if not shutil.which("apt-cache"):
            return AppDetails(pkg_kind=kind, package=pkg, error=_("apt-cache is not available"))
        try:
            res = subprocess.run(
                ["apt-cache", "show", "--", pkg],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return AppDetails(pkg_kind=kind, package=pkg, error=str(exc))
        if res.returncode != 0 or not res.stdout.strip():
            err = res.stderr.strip() or res.stdout.strip() or _("No package details found")
            return AppDetails(pkg_kind=kind, package=pkg, error=err)
        return parse_apt_show_details(res.stdout, package=pkg)

    if kind == "flatpak":
        remote = (item.origin or "flathub").strip()
        if not _SAFE_REMOTE_RE.match(remote):
            remote = "flathub"
        local = lookup_flatpak_appstream_details(pkg, remote=remote, lang=lang)
        if local is not None:
            return local
        if not shutil.which("flatpak"):
            return AppDetails(pkg_kind=kind, package=pkg, error=_("Flatpak is not available"))
        last_err = ""
        for scope in ("--user", "--system"):
            try:
                res = subprocess.run(
                    ["flatpak", "remote-info", scope, "--", remote, pkg],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    env=env,
                    timeout=15,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                last_err = str(exc)
                continue
            if res.returncode == 0 and res.stdout.strip():
                return parse_flatpak_remote_info(res.stdout, package=pkg, remote=remote)
            last_err = res.stderr.strip() or res.stdout.strip()
        return AppDetails(
            pkg_kind=kind,
            package=pkg,
            origin=remote,
            error=last_err or _("No package details found"),
        )

    if kind == "snap":
        if not shutil.which("snap"):
            return AppDetails(pkg_kind=kind, package=pkg, error=_("Snap is not available"))
        try:
            res = subprocess.run(
                ["snap", "info", "--color=never", "--", pkg],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return AppDetails(pkg_kind=kind, package=pkg, error=str(exc))
        if res.returncode != 0 or not res.stdout.strip():
            err = res.stderr.strip() or res.stdout.strip() or _("No package details found")
            return AppDetails(pkg_kind=kind, package=pkg, error=err)
        return parse_snap_info(res.stdout, package=pkg)

    return AppDetails(pkg_kind=kind, package=pkg, error=_("Unsupported package type"))
