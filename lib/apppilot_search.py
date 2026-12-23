"""Lightweight app search across local AppStream/APT, Flatpak, and Snap."""

from __future__ import annotations

import glob
import hashlib
import http.client
import ipaddress
import json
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
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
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
        results.append(
            SearchResult(
                pkg_kind="snap",
                package=name,
                name=name,
                summary=str(entry.get("summary") or "").strip(),
                version=str(entry.get("version") or "").strip(),
                origin=pub_name,
                icon_hint=name,
                icon_path=cached_path,
                icon_url=icon_url,
                is_desktop_app=True,
                snap_classic=(str(entry.get("confinement") or "").lower() == "classic"),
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


def _search_flatpak(query: str) -> tuple[list[SearchResult], str]:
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
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_apt = pool.submit(_search_apt, q)
        f_fp = pool.submit(_search_flatpak, q)
        f_snap = pool.submit(_search_snap, q)
        apt_items, apt_err = f_apt.result()
        fp_items, fp_err = f_fp.result()
        snap_items, snap_err = f_snap.result()
    if apt_err:
        notes["apt"] = apt_err
    if fp_err:
        notes["flatpak"] = fp_err
    if snap_err:
        notes["snap"] = snap_err
    sorted_items = sort_search_results(apt_items + fp_items + snap_items, q)
    populate_dep11_icons(sorted_items)
    for it in sorted_items:
        if it.pkg_kind == "flatpak" and not it.icon_path:
            it.icon_path = resolve_flatpak_appstream_icon(it.package, it.origin)
    return sorted_items, notes
