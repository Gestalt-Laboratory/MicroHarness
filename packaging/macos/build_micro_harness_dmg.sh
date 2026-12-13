#!/usr/bin/env bash
set -euo pipefail

# Build standalone MicroHarness.app and MicroHarness-<version>-macos-<arch>.dmg
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VERSION="${MICROHARNESS_VERSION:-${OMNILLM_VERSION:-1.0.2}}"
ARCH="$(uname -m)"
PY_BIN="${PYTHON_BIN:-$ROOT_DIR/.venv/bin/python}"

if [[ ! -x "$PY_BIN" ]]; then
  PY_BIN="$(command -v python3)"
fi

if [[ "${SKIP_FRONTEND:-0}" != "1" ]]; then
  echo "[1/4] Building React frontend..."
  (cd "$ROOT_DIR/frontend" && npm ci && npm run build)
fi

ICON_PNG="$ROOT_DIR/frontend/public/logo-icon.png"
ICONSET_DIR="$ROOT_DIR/packaging/macos/MicroHarness.iconset"
ICNS_FILE="$ROOT_DIR/packaging/macos/MicroHarness.icns"

echo "[2/4] Generating macOS .icns icon..."
rm -rf "$ICONSET_DIR" "$ICNS_FILE"
mkdir -p "$ICONSET_DIR"
if command -v sips >/dev/null 2>&1 && command -v iconutil >/dev/null 2>&1; then
  sips -z 16 16     "$ICON_PNG" --out "$ICONSET_DIR/icon_16x16.png" >/dev/null
  sips -z 32 32     "$ICON_PNG" --out "$ICONSET_DIR/icon_16x16@2x.png" >/dev/null
  sips -z 32 32     "$ICON_PNG" --out "$ICONSET_DIR/icon_32x32.png" >/dev/null
  sips -z 64 64     "$ICON_PNG" --out "$ICONSET_DIR/icon_32x32@2x.png" >/dev/null
  sips -z 128 128   "$ICON_PNG" --out "$ICONSET_DIR/icon_128x128.png" >/dev/null
  sips -z 256 256   "$ICON_PNG" --out "$ICONSET_DIR/icon_128x128@2x.png" >/dev/null
  sips -z 256 256   "$ICON_PNG" --out "$ICONSET_DIR/icon_256x256.png" >/dev/null
  cp "$ICON_PNG"    "$ICONSET_DIR/icon_256x256@2x.png"
  cp "$ICON_PNG"    "$ICONSET_DIR/icon_512x512.png"
  iconutil -c icns "$ICONSET_DIR" -o "$ICNS_FILE"
  rm -rf "$ICONSET_DIR"
fi

echo "[3/4] Bundling MicroHarness.app with PyInstaller..."
(cd "$ROOT_DIR" && "$PY_BIN" -m PyInstaller --noconfirm --clean "$ROOT_DIR/packaging/MicroHarness.spec")

if [[ ! -d "$ROOT_DIR/dist/MicroHarness.app" ]]; then
  echo "Error: $ROOT_DIR/dist/MicroHarness.app was not generated." >&2
  exit 1
fi

echo "[4/4] Creating .dmg installer..."
mkdir -p "$ROOT_DIR/release"
STAGE_DIR="$(mktemp -d)"
trap 'rm -rf "$STAGE_DIR"' EXIT
cp -R "$ROOT_DIR/dist/MicroHarness.app" "$STAGE_DIR/MicroHarness.app"
ln -s /Applications "$STAGE_DIR/Applications"

DMG_PATH="$ROOT_DIR/release/MicroHarness-${VERSION}-macos-${ARCH}.dmg"
rm -f "$DMG_PATH"
hdiutil create \
  -volname "MicroHarness" \
  -srcfolder "$STAGE_DIR" \
  -ov \
  -format UDZO \
  "$DMG_PATH"

echo "macOS DMG created: $DMG_PATH"
