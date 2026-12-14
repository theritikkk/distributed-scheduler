#!/usr/bin/env bash
# Restore the latest WAL-G base backup on an HA-lab node and measure how long
# it takes to reach a queryable, promoted PostgreSQL instance.
#
# This script runs ON a lab node (deploy.sh ships it with the app bundle):
#
#   TARGET_TIME=2026-12-11T12:00:00Z ./deploy/ha-lab/drills/pitr-restore-node.sh
#   KEEP=1 ./deploy/ha-lab/drills/pitr-restore-node.sh
#
# It restores into a separate Docker volume on port 55432. The live Patroni
# cluster is not modified. TARGET_TIME is optional; without it PostgreSQL
# replays all available WAL and promotes at the end.

set -euo pipefail

APP_DIR="${APP_DIR:-/home/ec2-user/app}"
IMAGE="${PATRONI_IMAGE:-ongres/patroni:v4.0.4-pg16.6-build-6.39}"
RESTORE_PORT="${RESTORE_PORT:-55432}"
RESTORE_NAME="scheduler-pitr-restore"
RESTORE_VOLUME="scheduler_pitr_restore"
TARGET_TIME="${TARGET_TIME:-}"
KEEP="${KEEP:-0}"
RESULT_FILE="${RESULT_FILE:-/var/lib/scheduler/pitr-restore-result.json}"

if [ -n "$TARGET_TIME" ] && ! [[ "$TARGET_TIME" =~ ^[0-9T:.Z+-]+$ ]]; then
  echo "TARGET_TIME contains unexpected characters: $TARGET_TIME" >&2
  exit 1
fi

cd "$APP_DIR"
# shellcheck disable=SC1091
source ./.env

: "${WALG_S3_PREFIX:?WALG_S3_PREFIX is not set in $APP_DIR/.env}"
: "${AWS_REGION:?AWS_REGION is not set in $APP_DIR/.env}"
: "${POSTGRES_SUPERUSER_PASSWORD:?POSTGRES_SUPERUSER_PASSWORD is not set}"

COMPOSE_DATA=(docker compose -f "$APP_DIR/docker-compose.ha-data.yml")
mkdir -p "$(dirname "$RESULT_FILE")"

cleanup() {
  if [ "$KEEP" != "1" ]; then
    docker rm -f "$RESTORE_NAME" >/dev/null 2>&1 || true
    docker volume rm "$RESTORE_VOLUME" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

echo "==> checking WAL-G backups at $WALG_S3_PREFIX"
latest="$("${COMPOSE_DATA[@]}" exec -T -u postgres patroni \
  wal-g backup-list --json 2>/dev/null \
  | python3 -c '
import json, sys
raw = sys.stdin.read().strip()
if not raw:
    raise SystemExit("no base backups found")
try:
    backups = json.loads(raw)
except json.JSONDecodeError:
    backups = [json.loads(line) for line in raw.splitlines() if line.strip()]
if isinstance(backups, dict):
    backups = backups.get("backups") or [backups]
if not backups:
    raise SystemExit("no base backups found")
latest = max(backups, key=lambda item: item.get("time", ""))
print(latest["backup_name"])
')"
if [ -z "$latest" ]; then
  echo "no WAL-G base backup found" >&2
  exit 1
fi
echo "    latest base backup: $latest"
if [ -n "$TARGET_TIME" ]; then
  echo "    recovery target:    $TARGET_TIME"
else
  echo "    recovery target:    end of archived WAL"
fi

echo "==> preparing the restore volume"
docker rm -f "$RESTORE_NAME" >/dev/null 2>&1 || true
docker volume rm "$RESTORE_VOLUME" >/dev/null 2>&1 || true
docker volume create "$RESTORE_VOLUME" >/dev/null

restore_script="$(cat <<EOF
set -euo pipefail
rm -rf /var/lib/postgresql/data/* /var/lib/postgresql/data/.[!.]* 2>/dev/null || true
wal-g backup-fetch /var/lib/postgresql/data '$latest'
{
  echo "restore_command = 'wal-g wal-fetch %f %p'"
  echo "recovery_target_action = 'promote'"
} >> /var/lib/postgresql/data/postgresql.auto.conf
if [ -n "$TARGET_TIME" ]; then
  echo "recovery_target_time = '$TARGET_TIME'" >> /var/lib/postgresql/data/postgresql.auto.conf
fi
touch /var/lib/postgresql/data/recovery.signal
chown -R postgres:postgres /var/lib/postgresql/data
if command -v gosu >/dev/null 2>&1; then
  exec gosu postgres postgres -D /var/lib/postgresql/data -p $RESTORE_PORT
fi
if command -v runuser >/dev/null 2>&1; then
  exec runuser -u postgres -- postgres -D /var/lib/postgresql/data -p $RESTORE_PORT
fi
# The RHEL-based Patroni image ships neither gosu nor su. Drop root in Python.
exec python3 -c 'import os,pwd; u=pwd.getpwnam("postgres"); os.initgroups("postgres",u.pw_gid); os.setgid(u.pw_gid); os.setuid(u.pw_uid); os.execvp("postgres",["postgres","-D","/var/lib/postgresql/data","-p","$RESTORE_PORT"])'
EOF
)"

echo "==> starting the restore container on port $RESTORE_PORT"
started="$(date +%s)"
docker run -d --name "$RESTORE_NAME" --network host --user root \
  -e WALG_S3_PREFIX="$WALG_S3_PREFIX" \
  -e AWS_REGION="$AWS_REGION" \
  -e AWS_DEFAULT_REGION="$AWS_REGION" \
  -e WALG_COMPRESSION_METHOD="${WALG_COMPRESSION_METHOD:-lz4}" \
  -e PGPASSWORD="$POSTGRES_SUPERUSER_PASSWORD" \
  -v "$APP_DIR/runtime/wal-g:/usr/local/bin/wal-g:ro" \
  -v "$RESTORE_VOLUME:/var/lib/postgresql/data" \
  --entrypoint bash \
  "$IMAGE" -c "$restore_script" >/dev/null

echo "==> waiting for promotion"
promoted=""
for _ in $(seq 1 300); do
  if [ "$(docker inspect -f '{{.State.Running}}' "$RESTORE_NAME" 2>/dev/null || true)" != "true" ]; then
    echo "restore container exited before promotion" >&2
    docker logs --tail=120 "$RESTORE_NAME" >&2 2>&1 || true
    exit 1
  fi
  if docker exec "$RESTORE_NAME" pg_isready -h 127.0.0.1 -p "$RESTORE_PORT" \
      -U postgres -d distributed_scheduler >/dev/null 2>&1; then
    recovery="$(docker exec "$RESTORE_NAME" \
      psql -h 127.0.0.1 -p "$RESTORE_PORT" -U postgres -d distributed_scheduler \
      -tAc 'SELECT pg_is_in_recovery()' 2>/dev/null | tr -d '[:space:]' || true)"
    if [ "$recovery" = "f" ]; then
      promoted=1
      break
    fi
  fi
  sleep 2
done
if [ -z "$promoted" ]; then
  echo "restored instance did not promote in time" >&2
  docker logs --tail=120 "$RESTORE_NAME" >&2 2>&1 || true
  exit 1
fi

finished="$(date +%s)"
elapsed=$((finished - started))
rows="$(docker exec "$RESTORE_NAME" \
  psql -h 127.0.0.1 -p "$RESTORE_PORT" -U postgres -d distributed_scheduler \
  -tAc 'SELECT count(*) FROM tasks' | tr -d '[:space:]')"
tables="$(docker exec "$RESTORE_NAME" \
  psql -h 127.0.0.1 -p "$RESTORE_PORT" -U postgres -d distributed_scheduler \
  -tAc "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public'" \
  | tr -d '[:space:]')"

python3 - "$RESULT_FILE" "$latest" "$TARGET_TIME" "$elapsed" "$rows" "$tables" <<'PY'
import json
import sys
from datetime import datetime, timezone

path, backup, target, elapsed, rows, tables = sys.argv[1:]
result = {
    "timestamp": datetime.now(timezone.utc).isoformat(),
    "latest_backup": backup,
    "target_time": target or "end-of-wal",
    "restore_seconds": int(elapsed),
    "task_rows": int(rows),
    "public_tables": int(tables),
    "status": "promoted",
}
with open(path, "w", encoding="utf-8") as handle:
    json.dump(result, handle, indent=2)
    handle.write("\n")
print(json.dumps(result, indent=2))
PY

if [ "$KEEP" = "1" ]; then
  echo "keeping $RESTORE_NAME on port $RESTORE_PORT; remove with:"
  echo "  docker rm -f $RESTORE_NAME && docker volume rm $RESTORE_VOLUME"
fi

echo
echo "PITR restore drill passed: promoted in ${elapsed}s, tasks rows=$rows, public tables=$tables."
