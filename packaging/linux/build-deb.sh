#!/usr/bin/env bash
# Build a Debian (.deb) package for the freefall-linux desktop client and
# systemd user service + desktop metadata.
#
#   packaging/linux/build-deb.sh [--no-pipewire] [--debug] [--out DIR]
#
# Output: .scratch/deb/freefall-linux_<version>_amd64.deb (or inside --out DIR)
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/../.." && pwd)
OUT_DIR="$ROOT/.scratch/deb"
FEATURES=(--features pipewire)
PROFILE="release"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --no-pipewire)
      FEATURES=()
      shift
      ;;
    --debug)
      PROFILE="debug"
      shift
      ;;
    --out)
      [ "$#" -ge 2 ] || { echo "--out requires a directory" >&2; exit 2; }
      OUT_DIR="$2"
      shift 2
      ;;
    -h|--help)
      echo "usage: $0 [--no-pipewire] [--debug] [--out DIR]"
      exit 0
      ;;
    *)
      echo "unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

command -v cargo >/dev/null 2>&1 || { echo "cargo is required" >&2; exit 2; }
command -v dpkg-deb >/dev/null 2>&1 || { echo "dpkg-deb is required" >&2; exit 2; }

ARCH=$(dpkg-deb --print-architecture 2>/dev/null || uname -m)
case "$ARCH" in
  x86_64) ARCH="amd64" ;;
  aarch64) ARCH="arm64" ;;
esac

VERSION=$(sed -n 's/^version = "\([^"]*\)"/\1/p' "$ROOT/clients/Cargo.toml" | head -n1)
[ -n "$VERSION" ] || { echo "could not read version from clients/Cargo.toml" >&2; exit 2; }

CARGO_HOME_DIR="${CARGO_HOME:-$HOME/.cargo}"
export RUSTFLAGS="--remap-path-prefix=$HOME=/build-home --remap-path-prefix=$CARGO_HOME_DIR=/cargo --remap-path-prefix=$ROOT=/freefall"

BUILD_ARGS=(build --locked --manifest-path "$ROOT/clients/Cargo.toml" -p freefall-linux)
if [ "$PROFILE" = "release" ]; then
  BUILD_ARGS+=(--release)
fi
if [ "${#FEATURES[@]}" -gt 0 ]; then
  BUILD_ARGS+=("${FEATURES[@]}")
fi

echo "1/3 building freefall-linux ($PROFILE)..."
cargo "${BUILD_ARGS[@]}"

BIN_PATH="$ROOT/clients/target/$PROFILE/freefall-linux"
[ -x "$BIN_PATH" ] || { echo "missing binary: $BIN_PATH" >&2; exit 2; }

STAGE="$OUT_DIR/stage"
rm -rf "$STAGE"
mkdir -p \
  "$STAGE/DEBIAN" \
  "$STAGE/usr/bin" \
  "$STAGE/usr/share/applications" \
  "$STAGE/usr/share/icons/hicolor/scalable/apps" \
  "$STAGE/usr/lib/systemd/user" \
  "$STAGE/usr/share/doc/freefall-linux"

echo "2/3 staging Debian package files..."
install -m 0755 "$BIN_PATH" "$STAGE/usr/bin/freefall-linux"
install -m 0644 "$ROOT/clients/linux/packaging/freefall.svg" \
  "$STAGE/usr/share/icons/hicolor/scalable/apps/freefall-linux.svg"
install -m 0644 "$ROOT/packaging/linux/freefall-brain.service" \
  "$STAGE/usr/lib/systemd/user/freefall-brain.service"
install -m 0644 "$ROOT/README.md" "$STAGE/usr/share/doc/freefall-linux/README.md"
install -m 0644 "$ROOT/README.ru.md" "$STAGE/usr/share/doc/freefall-linux/README.ru.md"
install -m 0644 "$ROOT/docs/examples/config-linux-remote.toml" \
  "$STAGE/usr/share/doc/freefall-linux/config-linux-remote.toml"
install -m 0644 "$ROOT/LICENSE" "$STAGE/usr/share/doc/freefall-linux/copyright"
install -m 0644 "$ROOT/NOTICE" "$STAGE/usr/share/doc/freefall-linux/NOTICE"

cat >"$STAGE/usr/share/applications/freefall-linux.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Name=Freefall Linux
Comment=Voice and screen computer-use agent for Linux (persistent --listen mode)
Exec=freefall-linux --listen
Icon=freefall-linux
Terminal=true
Categories=Utility;
EOF
chmod 0644 "$STAGE/usr/share/applications/freefall-linux.desktop"

cat >"$STAGE/DEBIAN/control" <<EOF
Package: freefall-linux
Version: $VERSION
Section: utils
Priority: optional
Architecture: $ARCH
Maintainer: DontAskMeHow <noreply@users.noreply.github.com>
Depends: libc6
Recommends: libpipewire-0.3-0, xdg-desktop-portal, at-spi2-core
Description: Freefall Linux desktop client and remote-voice systemd unit
 Terminal screen capture and input client for Freefall on X11 and Wayland,
 with persistent --listen mode, --allow-drive consent flow, and Wayland
 restore_token persistence.
EOF
chmod 0644 "$STAGE/DEBIAN/control"

mkdir -p "$OUT_DIR"
DEB_PATH="$OUT_DIR/freefall-linux_${VERSION}_${ARCH}.deb"
echo "3/3 building $DEB_PATH..."
dpkg-deb --root-owner-group --build "$STAGE" "$DEB_PATH" >/dev/null
echo "built: $DEB_PATH"
