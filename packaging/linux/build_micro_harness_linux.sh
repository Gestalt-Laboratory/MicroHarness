#!/usr/bin/env bash
set -euo pipefail

# Build standalone Linux packages for MicroHarness (.tar.gz, .deb, .AppImage)
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
VERSION="${MICROHARNESS_VERSION:-${OMNILLM_VERSION:-1.0.2}}"
ARCH_UNAME="$(uname -m)"
PY_BIN="${PYTHON_BIN:-$ROOT_DIR/.venv/bin/python}"

case "$ARCH_UNAME" in
  x86_64) DEB_ARCH="amd64" ;;
  aarch64|arm64) DEB_ARCH="arm64" ;;
  *) DEB_ARCH="$ARCH_UNAME" ;;
esac

if [[ ! -x "$PY_BIN" ]]; then
  PY_BIN="$(command -v python3)"
fi

if [[ "${SKIP_FRONTEND:-0}" != "1" ]]; then
  echo "[1/4] Building React frontend..."
  (cd "$ROOT_DIR/frontend" && npm ci && npm run build)
fi

echo "[2/4] Bundling MicroHarness with PyInstaller..."
(cd "$ROOT_DIR" && "$PY_BIN" -m PyInstaller --noconfirm --clean "$ROOT_DIR/packaging/MicroHarness.spec")

DIST_APP="$ROOT_DIR/dist/MicroHarness"
if [[ ! -x "$DIST_APP/MicroHarness" ]]; then
  echo "Error: $DIST_APP/MicroHarness was not generated." >&2
  exit 1
fi

mkdir -p "$ROOT_DIR/release"

echo "[3/4] Creating portable Linux .tar.gz..."
STAGE_TAR="$(mktemp -d)"
trap 'rm -rf "$STAGE_TAR"' EXIT
mkdir -p "$STAGE_TAR/MicroHarness"
cp -R "$DIST_APP"/* "$STAGE_TAR/MicroHarness/"
cp "$ROOT_DIR/frontend/public/logo-icon.png" "$STAGE_TAR/MicroHarness/micro-harness.png"
chmod +x "$STAGE_TAR/MicroHarness/MicroHarness"

TAR_PATH="$ROOT_DIR/release/MicroHarness-${VERSION}-linux-${ARCH_UNAME}.tar.gz"
tar -C "$STAGE_TAR" -czf "$TAR_PATH" MicroHarness
echo "Created: $TAR_PATH"

echo "[4/4] Creating .deb and .AppImage (when tools are available)..."
if command -v dpkg-deb >/dev/null 2>&1; then
  DEB_ROOT="$(mktemp -d)"
  mkdir -p "$DEB_ROOT/DEBIAN" \
    "$DEB_ROOT/usr/lib/micro-harness" \
    "$DEB_ROOT/usr/bin" \
    "$DEB_ROOT/usr/share/applications" \
    "$DEB_ROOT/usr/share/icons/hicolor/256x256/apps"

  cp -R "$DIST_APP"/* "$DEB_ROOT/usr/lib/micro-harness/"
  chmod +x "$DEB_ROOT/usr/lib/micro-harness/MicroHarness"
  ln -s /usr/lib/micro-harness/MicroHarness "$DEB_ROOT/usr/bin/micro-harness"
  cp "$ROOT_DIR/packaging/linux/micro-harness.desktop" "$DEB_ROOT/usr/share/applications/micro-harness.desktop"
  cp "$ROOT_DIR/frontend/public/logo-icon.png" "$DEB_ROOT/usr/share/icons/hicolor/256x256/apps/micro-harness.png"

  cat > "$DEB_ROOT/DEBIAN/control" <<EOF
Package: micro-harness
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: ${DEB_ARCH}
Maintainer: OmniLLm Contributors
Description: Lightweight & Transparent Agentic Harness
 Standalone desktop and CLI agent harness with editable Markdown prompts,
 MCP (stdio/HTTP) support, and local (OmniLLm, Ollama, llama.cpp) + cloud AI providers.
EOF

  DEB_PATH="$ROOT_DIR/release/micro-harness_${VERSION}_${DEB_ARCH}.deb"
  dpkg-deb --build "$DEB_ROOT" "$DEB_PATH"
  rm -rf "$DEB_ROOT"
  echo "Created: $DEB_PATH"
fi

if command -v appimagetool >/dev/null 2>&1; then
  APPDIR="$(mktemp -d)"
  mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/share/icons/hicolor/256x256/apps"
  cp -R "$DIST_APP"/* "$APPDIR/usr/bin/"
  chmod +x "$APPDIR/usr/bin/MicroHarness"
  cp "$ROOT_DIR/frontend/public/logo-icon.png" "$APPDIR/micro-harness.png"
  cp "$ROOT_DIR/frontend/public/logo-icon.png" "$APPDIR/.DirIcon"
  cp "$ROOT_DIR/packaging/linux/micro-harness.desktop" "$APPDIR/micro-harness.desktop"
  cat > "$APPDIR/AppRun" <<'EOF'
#!/usr/bin/env bash
HERE="$(dirname "$(readlink -f "${0}")")"
exec "$HERE/usr/bin/MicroHarness" "$@"
EOF
  chmod +x "$APPDIR/AppRun"

  APPIMAGE_PATH="$ROOT_DIR/release/MicroHarness-${VERSION}-${ARCH_UNAME}.AppImage"
  ARCH="$ARCH_UNAME" appimagetool "$APPDIR" "$APPIMAGE_PATH"
  rm -rf "$APPDIR"
  echo "Created: $APPIMAGE_PATH"
fi
