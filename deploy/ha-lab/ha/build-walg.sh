#!/usr/bin/env bash
# Build the static WAL-G PostgreSQL binary used by the HA lab and upload it to
# the artifact bucket. Run this on the operator machine when the pinned version
# or build tags change.
#
# The published WAL-G Linux assets require glibc 2.31+, but the Patroni image is
# RHEL 8.10 with glibc 2.28. A CGO-disabled build (pure-Go lz4) is the only
# release-independent option.

set -euo pipefail

TF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ROOT="$(cd "$TF_DIR/../.." && pwd)"
VERSION="${WALG_VERSION:-v3.0.10}"
BUILD_DIR="${BUILD_DIR:-$TF_DIR/runtime}"
OUT="$BUILD_DIR/wal-g-pg-linux-amd64-static"
ARTIFACT_BUCKET="${ARTIFACT_BUCKET:-}"

command -v go >/dev/null 2>&1 || {
  echo "go is required to build WAL-G" >&2
  exit 1
}
command -v aws >/dev/null 2>&1 || {
  echo "aws is required to upload the artifact" >&2
  exit 1
}
if [ -z "$ARTIFACT_BUCKET" ]; then
  ARTIFACT_BUCKET="$(terraform -chdir="$TF_DIR" output -raw artifact_bucket 2>/dev/null || true)"
fi
if [ -z "$ARTIFACT_BUCKET" ]; then
  echo "set ARTIFACT_BUCKET or apply Terraform in $TF_DIR first" >&2
  exit 1
fi

tmp="$(mktemp -d "${TMPDIR:-/tmp}/wal-g-build.XXXXXX")"
trap 'rm -rf "$tmp"' EXIT

echo "==> cloning WAL-G $VERSION"
git clone --depth 1 --branch "$VERSION" https://github.com/wal-g/wal-g "$tmp/src"

echo "==> building a static linux/amd64 binary"
mkdir -p "$BUILD_DIR"
(
  cd "$tmp/src"
  CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
    go build -tags 'disable_grpc_modules grpcnotrace' -o "$OUT" ./main/pg
)

if ! file "$OUT" | grep -q 'statically linked'; then
  echo "build is not statically linked; refusing to publish it" >&2
  file "$OUT" >&2
  exit 1
fi

sha="$(sha256sum "$OUT" 2>/dev/null | awk '{print $1}' || shasum -a 256 "$OUT" | awk '{print $1}')"
echo "==> sha256 $sha"
echo "==> uploading to s3://$ARTIFACT_BUCKET/wal-g/$VERSION/wal-g-pg-linux-amd64-static"
aws s3 cp "$OUT" \
  "s3://$ARTIFACT_BUCKET/wal-g/$VERSION/wal-g-pg-linux-amd64-static" \
  --sse AES256 --only-show-errors
printf '%s\n' "$sha" > "$OUT.sha256"

cat <<EOF

Built and uploaded:
  $OUT
  s3://$ARTIFACT_BUCKET/wal-g/$VERSION/wal-g-pg-linux-amd64-static

Set WALG_SHA256=$sha when deploying if this is a new build.
EOF
