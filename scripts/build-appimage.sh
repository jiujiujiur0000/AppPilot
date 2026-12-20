#!/usr/bin/env bash
set -euo pipefail

# Build a portable Type 2 AppImage for DebPilot (reuses system Python 3 + GTK 4 / Libadwaita).
# Usage: scripts/build-appimage.sh [OUT_DIR] [--version VER] [--runtime PATH] [--arch x86_64]

REPO_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
OUT_DIR="dist"
VERSION=""
RUNTIME_PATH="${APPIMAGE_RUNTIME:-}"
ARCH="x86_64"

if [[ $# -gt 0 && "${1:-}" != --* ]]; then
    OUT_DIR="$1"
    shift
fi

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version)
            VERSION="${2:-}"
            shift 2
            ;;
        --runtime)
            RUNTIME_PATH="${2:-}"
            shift 2
            ;;
        --arch)
            ARCH="${2:-}"
            shift 2
            ;;
        *)
            echo "Error: Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

if [[ -z "$VERSION" ]]; then
    VERSION="$(sed -n 's/^APP_VERSION = "\([^"]*\)"/\1/p' "$REPO_DIR/bin/debpilot" | head -n 1)"
fi
if [[ -z "$VERSION" ]]; then
    echo "Error: Unable to determine APP_VERSION from bin/debpilot" >&2
    exit 1
fi

if ! command -v mksquashfs >/dev/null 2>&1; then
    echo "Error: mksquashfs is required (install squashfs-tools)" >&2
    exit 1
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/debpilot-build-appimage-XXXXXX")"
trap 'rm -rf "$WORK_DIR"' EXIT INT TERM

if [[ -z "$RUNTIME_PATH" ]]; then
    CACHE_DIR="$REPO_DIR/build/cache"
    mkdir -p "$CACHE_DIR"
    RUNTIME_PATH="$CACHE_DIR/runtime-${ARCH}"
    if [[ ! -s "$RUNTIME_PATH" ]]; then
        RUNTIME_URL="https://github.com/AppImage/type2-runtime/releases/download/continuous/runtime-${ARCH}"
        echo "Downloading AppImage Type 2 runtime: $RUNTIME_URL"
        curl -fSL --retry 3 --retry-delay 2 -o "${RUNTIME_PATH}.tmp" "$RUNTIME_URL"
        mv -f "${RUNTIME_PATH}.tmp" "$RUNTIME_PATH"
    fi
fi

if [[ ! -f "$RUNTIME_PATH" ]]; then
    echo "Error: Runtime binary not found: $RUNTIME_PATH" >&2
    exit 1
fi

python3 - "$RUNTIME_PATH" <<'PY'
import sys
with open(sys.argv[1], "rb") as fh:
    magic = fh.read(4)
if magic != b"\x7fELF":
    raise SystemExit(f"Error: Runtime is not a valid ELF file: {sys.argv[1]}")
PY

APPDIR="$WORK_DIR/DebPilot.AppDir"
mkdir -p "$APPDIR"

make -C "$REPO_DIR" install PREFIX=/usr DESTDIR="$APPDIR"
install -m 0644 "$REPO_DIR/LICENSE" "$APPDIR/usr/share/debpilot/LICENSE"

# Root-level desktop entry and icon for AppImage integration
sed \
    -e 's|^Exec=.*|Exec=debpilot %F|' \
    "$REPO_DIR/data/dev.debpilot.DebPilot.desktop" > "$APPDIR/dev.debpilot.DebPilot.desktop"
printf 'X-AppImage-Version=%s\n' "$VERSION" >> "$APPDIR/dev.debpilot.DebPilot.desktop"
if command -v desktop-file-validate >/dev/null 2>&1; then
    desktop-file-validate "$APPDIR/dev.debpilot.DebPilot.desktop"
fi

cp -f "$REPO_DIR/data/debpilot.svg" "$APPDIR/debpilot.svg"
ln -sfn "debpilot.svg" "$APPDIR/.DirIcon"

cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

APPDIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
export DEBPILOT_APPDIR="$APPDIR"
export DEBPILOT_LIB_DIR="$APPDIR/usr/share/debpilot"
export DEBPILOT_LOCALE_DIR="$APPDIR/usr/share/locale"
export PATH="$APPDIR/usr/bin:${PATH:-/usr/bin:/bin}"
export XDG_DATA_DIRS="$APPDIR/usr/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"

# Stage root helper and locales outside the user-owned FUSE mount so pkexec/root can execute it.
STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/debpilot-appimage-XXXXXX")"
cleanup() {
    rm -rf "$STAGE_DIR"
}
trap cleanup EXIT INT TERM

if [[ -f "$APPDIR/usr/libexec/debpilot/debpilot-root-helper" ]]; then
    cp -f "$APPDIR/usr/libexec/debpilot/debpilot-root-helper" "$STAGE_DIR/debpilot-root-helper"
    chmod 0755 "$STAGE_DIR/debpilot-root-helper"
    if [[ -d "$APPDIR/usr/share/locale" ]]; then
        cp -R "$APPDIR/usr/share/locale" "$STAGE_DIR/locale"
    fi
    export DEBPILOT_ROOT_HELPER="$STAGE_DIR/debpilot-root-helper"
fi

if [[ "${1:-}" == "--cli" ]]; then
    shift
    "$APPDIR/usr/bin/debpilot-cli" "$@"
else
    "$APPDIR/usr/bin/debpilot" "$@"
fi
EOF
chmod 0755 "$APPDIR/AppRun"

SQFS="$WORK_DIR/debpilot.squashfs"
mksquashfs "$APPDIR" "$SQFS" -root-owned -noappend -comp gzip -quiet

mkdir -p "$OUT_DIR"
OUT_FILE="$OUT_DIR/DebPilot-${VERSION}-${ARCH}.AppImage"
cat "$RUNTIME_PATH" "$SQFS" > "$OUT_FILE"
chmod 0755 "$OUT_FILE"

echo "Built AppImage: $OUT_FILE"
