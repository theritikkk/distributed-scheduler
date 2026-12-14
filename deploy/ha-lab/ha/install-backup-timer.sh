#!/usr/bin/env bash
# Install the WAL-G backup job and its systemd timer on an HA-lab node.

set -euo pipefail

APP_DIR="${APP_DIR:-/home/ec2-user/app}"
SRC_DIR="$APP_DIR/deploy/ha-lab/ha"

install -m 755 "$SRC_DIR/wal-g-backup.sh" /usr/local/bin/scheduler-wal-g-backup
install -m 644 "$SRC_DIR/scheduler-wal-g-backup.service" /etc/systemd/system/scheduler-wal-g-backup.service
install -m 644 "$SRC_DIR/scheduler-wal-g-backup.timer" /etc/systemd/system/scheduler-wal-g-backup.timer
install -m 644 "$SRC_DIR/scheduler-wal-g-metrics.service" /etc/systemd/system/scheduler-wal-g-metrics.service
install -m 644 "$SRC_DIR/scheduler-wal-g-metrics.timer" /etc/systemd/system/scheduler-wal-g-metrics.timer

mkdir -p /var/lib/node_exporter/textfile /var/lib/scheduler
chmod 755 /var/lib/node_exporter /var/lib/node_exporter/textfile /var/lib/scheduler

systemctl daemon-reload
systemctl enable --now scheduler-wal-g-metrics.timer
systemctl enable --now scheduler-wal-g-backup.timer

# Publish the first metrics snapshot immediately, then run one backup attempt.
# On a replica the backup script exits successfully without taking a backup.
systemctl start scheduler-wal-g-metrics.service || true
systemctl start scheduler-wal-g-backup.service || true
systemctl status --no-pager --lines=5 scheduler-wal-g-backup.timer || true
systemctl status --no-pager --lines=5 scheduler-wal-g-metrics.timer || true
