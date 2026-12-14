#!/usr/bin/env bash
# Run the WAL-G restore drill on node1 and print the measured result.
#
#   ./deploy/ha-lab/drills/pitr-restore.sh
#   TARGET_TIME=2026-12-11T12:00:00Z ./deploy/ha-lab/drills/pitr-restore.sh
#
# The heavy lifting runs on node1 (see pitr-restore-node.sh). This wrapper
# keeps the AWS credentials and SSM plumbing on the operator machine.

set -euo pipefail

# shellcheck disable=SC1091
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

load_topology
init_drill pitr-restore

TARGET_TIME="${TARGET_TIME:-}"
if [ -n "$TARGET_TIME" ] && ! [[ "$TARGET_TIME" =~ ^[0-9T:.Z+-]+$ ]]; then
  echo "TARGET_TIME must look like 2026-12-11T12:00:00Z" >&2
  exit 1
fi
KEEP="${KEEP:-0}"
if [ "$KEEP" != "0" ] && [ "$KEEP" != "1" ]; then
  echo "KEEP must be 0 or 1" >&2
  exit 1
fi

echo "    backup prefix: ${WALG_S3_PREFIX:-unknown}"
echo "    target time:   ${TARGET_TIME:-end of archived WAL}"

result="$(ssm_run 0 "
  cd $APP_DIR
  TARGET_TIME='$TARGET_TIME' KEEP='$KEEP' bash deploy/ha-lab/drills/pitr-restore-node.sh
" "scheduler PITR restore drill" 1800)"

printf '%s\n' "$result"

cat <<EOF

PITR restore drill completed on ${NODE_NAMES[0]}.
The result JSON is also stored on the node at /var/lib/scheduler/pitr-restore-result.json.
EOF
