#!/usr/bin/env bash
set -euo pipefail

# Build a portable Type 2 AppImage for AppPilot (reuses system Python 3 + GTK 4 / Libadwaita).
# Usage: scripts/build-appimage.sh [OUT_DIR] [--version VER] [--runtime PATH] [--arch x86_64|aarch64]

REPO_DIR="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
OUT_DIR="dist"
VERSION=""
RUNTIME_PATH="${APPIMAGE_RUNTIME:-}"
RUNTIME_SHA256="${APPIMAGE_RUNTIME_SHA256:-}"
ARCH="x86_64"

if [[ $# -gt 0 && "${1:-}" != --* ]]; then
    OUT_DIR="$1"
    shift
fi

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "Error: --version requires a non-empty value" >&2
                exit 2
            fi
            VERSION="$2"
            shift 2
            ;;
        --runtime)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "Error: --runtime requires a non-empty value" >&2
                exit 2
            fi
            RUNTIME_PATH="$2"
            shift 2
            ;;
        --arch)
            if [[ $# -lt 2 || -z "${2:-}" ]]; then
                echo "Error: --arch requires a non-empty value" >&2
                exit 2
            fi
            ARCH="$2"
            shift 2
            ;;
        *)
            echo "Error: Unknown argument: $1" >&2
            exit 2
            ;;
    esac
done

if [[ -z "$OUT_DIR" ]]; then
    echo "Error: OUT_DIR cannot be empty" >&2
    exit 2
fi

case "$ARCH" in
    x86_64|aarch64) ;;
    *)
        echo "Error: Unsupported --arch: $ARCH (expected x86_64 or aarch64)" >&2
        exit 2
        ;;
esac

if [[ -z "$VERSION" ]]; then
    VERSION="$(sed -n 's/^APP_VERSION = "\([^"]*\)"/\1/p' "$REPO_DIR/bin/apppilot" | head -n 1)"
fi
if [[ -z "$VERSION" || ! "$VERSION" =~ ^[A-Za-z0-9][A-Za-z0-9._+~-]*$ ]]; then
    echo "Error: Invalid or missing VERSION: ${VERSION:-<empty>}" >&2
    exit 1
fi

if ! command -v mksquashfs >/dev/null 2>&1; then
    echo "Error: mksquashfs is required (install squashfs-tools)" >&2
    exit 1
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/apppilot-build-appimage-XXXXXX")"
cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

if [[ -z "$RUNTIME_PATH" ]]; then
    CACHE_DIR="$REPO_DIR/build/cache"
    mkdir -p "$CACHE_DIR"
    RUNTIME_PATH="$CACHE_DIR/runtime-${ARCH}"
    if [[ ! -s "$RUNTIME_PATH" ]]; then
        RUNTIME_URL="https://github.com/AppImage/type2-runtime/releases/download/continuous/runtime-${ARCH}"
        RUNTIME_TMP="$WORK_DIR/runtime-${ARCH}.tmp"
        echo "Downloading AppImage Type 2 runtime: $RUNTIME_URL"
        curl -fSL --proto '=https' --tlsv1.2 --retry 3 --retry-delay 2 -o "$RUNTIME_TMP" "$RUNTIME_URL"
        mv -f "$RUNTIME_TMP" "$RUNTIME_PATH"
    fi
fi

if [[ ! -f "$RUNTIME_PATH" ]]; then
    echo "Error: Runtime binary not found: $RUNTIME_PATH" >&2
    exit 1
fi

if [[ -n "$RUNTIME_SHA256" ]]; then
    echo "${RUNTIME_SHA256}  ${RUNTIME_PATH}" | sha256sum -c -
fi

python3 - "$RUNTIME_PATH" "$ARCH" <<'PY'
import struct, sys
path, arch = sys.argv[1], sys.argv[2]
expected = {"x86_64": 0x3E, "aarch64": 0xB7}[arch]
with open(path, "rb") as fh:
    hdr = fh.read(20)
if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
    raise SystemExit(f"Error: Runtime is not a valid ELF file: {path}")
endian = "<" if hdr[5] == 1 else (">" if hdr[5] == 2 else "")
if not endian:
    raise SystemExit(f"Error: Invalid ELF endianness in runtime: {path}")
e_machine = struct.unpack_from(f"{endian}H", hdr, 18)[0]
if e_machine != expected:
    raise SystemExit(f"Error: Runtime ELF machine mismatch (got 0x{e_machine:x}, expected 0x{expected:x} for {arch})")
PY

APPDIR="$WORK_DIR/AppPilot.AppDir"
mkdir -p "$APPDIR"

make -C "$REPO_DIR" install PREFIX=/usr DESTDIR="$APPDIR"
install -m 0644 "$REPO_DIR/LICENSE" "$APPDIR/usr/share/apppilot/LICENSE"

# Root-level desktop entry and icon for AppImage integration
sed \
    -e 's|^Exec=.*|Exec=apppilot %F|' \
    "$REPO_DIR/data/dev.apppilot.AppPilot.desktop" > "$APPDIR/dev.apppilot.AppPilot.desktop"
printf 'X-AppImage-Version=%s\n' "$VERSION" >> "$APPDIR/dev.apppilot.AppPilot.desktop"
if command -v desktop-file-validate >/dev/null 2>&1; then
    desktop-file-validate "$APPDIR/dev.apppilot.AppPilot.desktop"
fi

cp -f "$REPO_DIR/data/apppilot.svg" "$APPDIR/apppilot.svg"
ln -sfn "apppilot.svg" "$APPDIR/.DirIcon"

cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

APPDIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
export APPPILOT_APPDIR="$APPDIR"
export APPPILOT_LIB_DIR="$APPDIR/usr/share/apppilot"
export APPPILOT_LOCALE_DIR="$APPDIR/usr/share/locale"
export PATH="$APPDIR/usr/bin:${PATH:-/usr/bin:/bin}"
export XDG_DATA_DIRS="$APPDIR/usr/share:${XDG_DATA_DIRS:-/usr/local/share:/usr/share}"

if [[ "${1:-}" == "--cli" ]]; then
    shift
    exec "$APPDIR/usr/bin/apppilot-cli" "$@"
fi

# Prefer the root-owned installed helper (matches polkit policy path) when present.
if [[ -f /usr/libexec/apppilot/apppilot-root-helper && "$(stat -c %u /usr/libexec/apppilot/apppilot-root-helper 2>/dev/null || echo -1)" == "0" ]]; then
    unset APPPILOT_ROOT_HELPER || true
    exec "$APPDIR/usr/bin/apppilot" "$@"
fi

# Fallback: stage helper and locales into a private 0700 dir outside the FUSE mount for pkexec.
STAGE_DIR="$(mktemp -d "${TMPDIR:-/tmp}/apppilot-appimage-XXXXXX")"
chmod 0700 "$STAGE_DIR"
cleanup() {
    rm -rf "$STAGE_DIR"
}
trap cleanup EXIT

if [[ -f "$APPDIR/usr/libexec/apppilot/apppilot-root-helper" ]]; then
    cp -f "$APPDIR/usr/libexec/apppilot/apppilot-root-helper" "$STAGE_DIR/apppilot-root-helper"
    chmod 0755 "$STAGE_DIR/apppilot-root-helper"
    if [[ -d "$APPDIR/usr/share/locale" ]]; then
        cp -R "$APPDIR/usr/share/locale" "$STAGE_DIR/locale"
    fi
    export APPPILOT_ROOT_HELPER="$STAGE_DIR/apppilot-root-helper"
fi

"$APPDIR/usr/bin/apppilot" "$@"
EOF
chmod 0755 "$APPDIR/AppRun"

SQFS="$WORK_DIR/apppilot.squashfs"
mksquashfs "$APPDIR" "$SQFS" -root-owned -noappend -comp gzip -quiet

mkdir -p "$OUT_DIR"
OUT_FILE="$OUT_DIR/AppPilot-${VERSION}-${ARCH}.AppImage"
OUT_TMP="$(mktemp "$OUT_DIR/.AppPilot-${VERSION}-${ARCH}.XXXXXX.tmp")"
cat "$RUNTIME_PATH" "$SQFS" > "$OUT_TMP"
chmod 0755 "$OUT_TMP"
mv -f "$OUT_TMP" "$OUT_FILE"

echo "Built AppImage: $OUT_FILE"
