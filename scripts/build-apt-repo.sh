#!/usr/bin/env bash
set -euo pipefail

# Build a static APT repository from built .deb package(s).
# Usage: scripts/build-apt-repo.sh [DEB_SOURCE_DIR] [OUT_DIR] [--gpg-key KEY_ID]

DEB_SRC="${1:-..}"
OUT_DIR="${2:-apt-repo}"
GPG_KEY="${GPG_KEY_ID:-}"

if [[ "${3:-}" == "--gpg-key" && -n "${4:-}" ]]; then
    GPG_KEY="$4"
fi

mkdir -p "$OUT_DIR/pool/main" "$OUT_DIR/dists/stable/main/binary-all"

shopt -s nullglob
debs=("$DEB_SRC"/apppilot_*.deb)
if [[ ${#debs[@]} -eq 0 ]]; then
    echo "错误: 在 $DEB_SRC 中未找到 apppilot_*.deb 文件，请先执行 make deb" >&2
    exit 1
fi

for deb in "${debs[@]}"; do
    cp -f "$deb" "$OUT_DIR/pool/main/"
done

(
    cd "$OUT_DIR"
    dpkg-scanpackages --multiversion pool/main > dists/stable/main/binary-all/Packages
    gzip -9 -n -c dists/stable/main/binary-all/Packages > dists/stable/main/binary-all/Packages.gz

    if command -v apt-ftparchive >/dev/null 2>&1; then
        apt-ftparchive \
            -o APT::FTPArchive::Release::Origin="AppPilot" \
            -o APT::FTPArchive::Release::Label="AppPilot APT Repository" \
            -o APT::FTPArchive::Release::Suite="stable" \
            -o APT::FTPArchive::Release::Codename="stable" \
            -o APT::FTPArchive::Release::Architectures="all" \
            -o APT::FTPArchive::Release::Components="main" \
            release dists/stable > dists/stable/Release
    else
        python3 - <<'PY'
import datetime
import hashlib
import os

dist_dir = "dists/stable"
rel_files = [
    "main/binary-all/Packages",
    "main/binary-all/Packages.gz",
]

now = datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S UTC")
lines = [
    "Origin: AppPilot",
    "Label: AppPilot APT Repository",
    "Suite: stable",
    "Codename: stable",
    f"Date: {now}",
    "Architectures: all",
    "Components: main",
    "Description: AppPilot static APT repository",
]

for label, algo in (("MD5Sum", "md5"), ("SHA1", "sha1"), ("SHA256", "sha256")):
    lines.append(f"{label}:")
    for rel in rel_files:
        full = os.path.join(dist_dir, rel)
        data = open(full, "rb").read()
        digest = getattr(hashlib, algo)(data).hexdigest()
        lines.append(f" {digest} {len(data):16d} {rel}")

with open(os.path.join(dist_dir, "Release"), "w", encoding="utf-8") as fh:
    fh.write("\n".join(lines) + "\n")
PY
    fi

    if [[ -n "$GPG_KEY" ]]; then
        gpg --batch --yes --armor --detach-sign -u "$GPG_KEY" -o dists/stable/Release.gpg dists/stable/Release
        gpg --batch --yes --clearsign -u "$GPG_KEY" -o dists/stable/InRelease dists/stable/Release
        gpg --batch --yes --export "$GPG_KEY" > apppilot.gpg
        gpg --batch --yes --armor --export "$GPG_KEY" > apppilot.asc
    fi

    python3 - <<'PY'
import glob
import html
import os

debs = sorted(glob.glob("pool/main/*.deb"))
deb_items = "\n".join(
    f'      <li><a href="{html.escape(p)}">{html.escape(os.path.basename(p))}</a></li>'
    for p in debs
)
gpg_link = '<li><a href="apppilot.gpg">apppilot.gpg</a> (<a href="apppilot.asc">ASCII armor</a>)</li>' if os.path.exists("apppilot.gpg") else ""

page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>AppPilot APT Repository</title>
  <style>
    :root {{ color-scheme: light dark; font-family: system-ui, -apple-system, sans-serif; }}
    body {{ max-width: 760px; margin: 3rem auto; padding: 0 1.25rem; line-height: 1.6; }}
    pre {{ padding: 1rem; border-radius: 10px; overflow-x: auto; background: rgba(127, 127, 127, 0.12); }}
    a {{ color: #3584e4; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
  </style>
</head>
<body>
  <h1>AppPilot APT Repository</h1>
  <p>Static APT repository for <a href="https://github.com/jiujiujiur0000/AppPilot">AppPilot</a>, a GTK 4 / Libadwaita GUI installer for local <code>.deb</code> packages.</p>
  <h2>Install via APT</h2>
  <pre><code>sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://jiujiujiur0000.github.io/AppPilot/apppilot.gpg | sudo tee /etc/apt/keyrings/apppilot.gpg &gt;/dev/null
echo "Types: deb
URIs: https://jiujiujiur0000.github.io/AppPilot
Suites: stable
Components: main
Architectures: all
Signed-By: /etc/apt/keyrings/apppilot.gpg" | sudo tee /etc/apt/sources.list.d/apppilot.sources &gt;/dev/null

sudo apt update &amp;&amp; sudo apt install apppilot</code></pre>
  <h2>Packages &amp; Metadata</h2>
  <ul>
{deb_items}
      {gpg_link}
      <li><a href="dists/stable/Release">dists/stable/Release</a></li>
      <li><a href="dists/stable/main/binary-all/Packages">dists/stable/main/binary-all/Packages</a></li>
  </ul>
</body>
</html>
"""

with open("index.html", "w", encoding="utf-8") as fh:
    fh.write(page)
PY
)

echo "静态 APT 仓库已生成到: $OUT_DIR"
