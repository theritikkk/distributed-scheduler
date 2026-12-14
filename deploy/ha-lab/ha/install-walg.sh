#!/usr/bin/env bash
# Install the static WAL-G PostgreSQL binary used by Patroni.
#
# The published Linux release assets are linked against glibc 2.31+ while the
# Patroni image is RHEL 8.10 / glibc 2.28, so a release binary fails with
# "GLIBC_2.29 not found" and every archive_command attempt fails. The deploy
# bundle therefore carries a static CGO_ENABLED=0 build and this script only
# installs and verifies that file. Build/upload it with ha/build-walg.sh.
#
# The binary is mounted read-only into the Patroni container at
# /usr/local/bin/wal-g. It is intentionally pinned and checksum-verified.

set -euo pipefail

APP_DIR="${APP_DIR:-/home/ec2-user/app}"
VERSION="${WALG_VERSION:-v3.0.10}"
# sha256 of the static v3.0.10 wal-g-pg-linux-amd64 build (main/pg,
# disable_grpc_modules/grpcnotrace). Rebuild and update this if the source
# changes; the deploy script verifies the same value on the operator side.
SHA256="${WALG_SHA256:-5072ce5882ab983d7cd46891430dee6c673e7e4438af2979ef850911eba4297c}"

BUNDLED="$APP_DIR/wal-g-static"
DEST_DIR="$APP_DIR/runtime"
DEST="$DEST_DIR/wal-g"
VERSION_FILE="$DEST_DIR/wal-g.version"

mkdir -p "$DEST_DIR"

if [ -f "$VERSION_FILE" ] && [ "$(cat "$VERSION_FILE")" = "$VERSION" ] \
  && [ -x "$DEST" ] \
  && echo "$SHA256  $DEST" | sha256sum -c - >/dev/null 2>&1; then
  echo "WAL-G $VERSION already installed"
  exit 0
fi

if [ ! -x "$BUNDLED" ]; then
  echo "static WAL-G $VERSION is missing from the bundle ($BUNDLED)" >&2
  echo "The Ubuntu release asset cannot run in the RHEL 8 Patroni image." >&2
  echo "Run deploy/ha-lab/ha/build-walg.sh on the operator machine first." >&2
  exit 1
fi

echo "verifying bundled WAL-G $VERSION"
echo "$SHA256  $BUNDLED" | sha256sum -c -
install -m 755 "$BUNDLED" "$DEST"
printf '%s\n' "$VERSION" > "$VERSION_FILE"
echo "installed $DEST"
