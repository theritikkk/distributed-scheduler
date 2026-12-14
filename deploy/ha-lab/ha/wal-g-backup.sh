#!/usr/bin/env bash
# Take a WAL-G base backup on the current Patroni primary and publish backup
# health to the node_exporter textfile collector.
#
# Installed by deploy.sh as /usr/local/bin/scheduler-wal-g-backup and run by
# scheduler-wal-g-backup.timer on every node. Replicas exit without doing work,
# so whichever node currently holds the primary role takes the backup.

set -euo pipefail

APP_DIR="${APP_DIR:-/home/ec2-user/app}"
COMPOSE=(docker compose -f "$APP_DIR/docker-compose.ha-data.yml")
TEXTFILE_DIR="${TEXTFILE_DIR:-/var/lib/node_exporter/textfile}"
STATE_DIR="${STATE_DIR:-/var/lib/scheduler}"
STATE_FILE="$STATE_DIR/pitr-last-success"
ATTEMPT_FILE="$STATE_DIR/pitr-last-attempt-success"
DURATION_FILE="$STATE_DIR/pitr-last-duration"
RETENTION_FULL="${WALG_RETENTION_FULL:-}"
if [ -z "$RETENTION_FULL" ] && [ -f "$APP_DIR/.env" ]; then
  RETENTION_FULL="$(sed -n 's/^WALG_RETENTION_FULL=//p' "$APP_DIR/.env" | tail -1)"
fi
RETENTION_FULL="${RETENTION_FULL:-7}"
METRIC_PREFIX="scheduler"

mkdir -p "$TEXTFILE_DIR" "$STATE_DIR"

last_success=0
if [ -s "$STATE_FILE" ]; then
  last_success="$(cat "$STATE_FILE" 2>/dev/null || echo 0)"
fi
attempt_ok=1
if [ -s "$ATTEMPT_FILE" ]; then
  attempt_ok="$(cat "$ATTEMPT_FILE" 2>/dev/null || echo 1)"
fi
duration=0
if [ -s "$DURATION_FILE" ]; then
  duration="$(cat "$DURATION_FILE" 2>/dev/null || echo 0)"
fi

write_state() {
  local file="$1" value="$2" tmp
  tmp="$(mktemp "$STATE_DIR/.state.XXXXXX")"
  printf '%s\n' "$value" > "$tmp"
  mv "$tmp" "$file"
}

write_metrics() {
  local is_primary="$1"
  local attempt_ok="$2"
  local duration="$3"
  local archive_failed="$4"
  local archive_age="$5"
  local tmp
  tmp="$(mktemp "$TEXTFILE_DIR/.pitr.XXXXXX")"

  cat > "$tmp" <<EOF
# HELP ${METRIC_PREFIX}_pitr_is_primary Whether this node is the current Patroni primary.
# TYPE ${METRIC_PREFIX}_pitr_is_primary gauge
${METRIC_PREFIX}_pitr_is_primary{topology="ha"} ${is_primary}
# HELP ${METRIC_PREFIX}_pitr_last_attempt_success Whether the most recent backup attempt succeeded (1) or failed (0).
# TYPE ${METRIC_PREFIX}_pitr_last_attempt_success gauge
${METRIC_PREFIX}_pitr_last_attempt_success{topology="ha"} ${attempt_ok}
# HELP ${METRIC_PREFIX}_pitr_last_success_timestamp_seconds Unix timestamp of the last successful base backup.
# TYPE ${METRIC_PREFIX}_pitr_last_success_timestamp_seconds gauge
${METRIC_PREFIX}_pitr_last_success_timestamp_seconds{topology="ha"} ${last_success}
# HELP ${METRIC_PREFIX}_pitr_backup_duration_seconds Duration of the most recent successful backup.
# TYPE ${METRIC_PREFIX}_pitr_backup_duration_seconds gauge
${METRIC_PREFIX}_pitr_backup_duration_seconds{topology="ha"} ${duration}
# HELP ${METRIC_PREFIX}_wal_archive_failed_total PostgreSQL archive_command failures since startup.
# TYPE ${METRIC_PREFIX}_wal_archive_failed_total gauge
${METRIC_PREFIX}_wal_archive_failed_total{topology="ha"} ${archive_failed}
# HELP ${METRIC_PREFIX}_wal_archive_last_archived_age_seconds Age of the last archived WAL segment, or -1 if none.
# TYPE ${METRIC_PREFIX}_wal_archive_last_archived_age_seconds gauge
${METRIC_PREFIX}_wal_archive_last_archived_age_seconds{topology="ha"} ${archive_age}
EOF

  # node_exporter runs as an unprivileged user and must be able to read the
  # textfile after the atomic rename.
  chmod 644 "$tmp"
  mv "$tmp" "$TEXTFILE_DIR/pitr.prom"
}

archive_stats() {
  local row
  row="$("${COMPOSE[@]}" exec -T patroni \
    psql -U postgres -d distributed_scheduler -tAc \
    "SELECT failed_count || ' ' || COALESCE(EXTRACT(EPOCH FROM (now() - last_archived_time))::bigint, -1) FROM pg_stat_archiver" \
    2>/dev/null | tr -d '\r' | head -1 || true)"
  if [ -n "$row" ]; then
    printf '%s\n' "$row"
  else
    printf '0 -1\n'
  fi
}

# Refresh-only mode used by scheduler-wal-g-metrics.timer. Keeping the metric
# refresh separate from the 6-hour backup job means WAL-stall and backup-age
# alerts see fresh values every two minutes.
if [ "${1:-}" = "--metrics-only" ]; then
  if curl -fsS --max-time 5 http://127.0.0.1:8008/primary >/dev/null 2>&1; then
    is_primary=1
  else
    is_primary=0
  fi
  read -r archive_failed archive_age < <(archive_stats)
  write_metrics "$is_primary" "$attempt_ok" "$duration" "${archive_failed:-0}" "${archive_age:--1}"
  echo "refreshed PITR metrics (primary=$is_primary)"
  exit 0
fi

# Only the primary should push a base backup. A replica has no write traffic to
# capture and WAL-G refuses a backup from a standby in this configuration.
if ! curl -fsS --max-time 5 http://127.0.0.1:8008/primary >/dev/null 2>&1; then
  read -r archive_failed archive_age < <(archive_stats)
  write_metrics 0 "$attempt_ok" "$duration" "${archive_failed:-0}" "${archive_age:--1}"
  echo "not the Patroni primary; skipping base backup"
  exit 0
fi

started="$(date +%s)"

echo "starting WAL-G base backup on the primary"
if timeout 7200 "${COMPOSE[@]}" exec -T -u postgres patroni \
    wal-g backup-push /var/lib/postgresql/data; then
  finished="$(date +%s)"
  duration=$((finished - started))
  last_success="$finished"
  attempt_ok=1
  write_state "$STATE_FILE" "$last_success"
  write_state "$ATTEMPT_FILE" "1"
  write_state "$DURATION_FILE" "$duration"
  echo "base backup succeeded in ${duration}s; applying retention FULL=${RETENTION_FULL}"
  timeout 600 "${COMPOSE[@]}" exec -T -u postgres patroni \
    wal-g delete retain FULL "$RETENTION_FULL" --confirm || true
else
  attempt_ok=0
  write_state "$ATTEMPT_FILE" "0"
  echo "WAL-G base backup failed" >&2
fi

read -r archive_failed archive_age < <(archive_stats)
write_metrics 1 "$attempt_ok" "$duration" "${archive_failed:-0}" "${archive_age:--1}"

if [ "$attempt_ok" -ne 1 ]; then
  exit 1
fi
