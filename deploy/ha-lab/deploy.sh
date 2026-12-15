#!/usr/bin/env bash
# Deploy the current working tree to the three-node HA lab.
#
# Prerequisites:
#   - Terraform has been applied in deploy/ha-lab.
#   - AWS credentials are available to the shell.
#   - The operator IP in allowed_cidr can reach the API and monitoring ports.
#
# The generated .env is uploaded to the encrypted artifact bucket only for the
# duration of the deploy. Do not run this with `bash -x`.

set -euo pipefail

REGION="${AWS_REGION:-ap-south-1}"
TF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$TF_DIR/../.." && pwd)"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/scheduler-ha-deploy.XXXXXX")"
KEY=""
BUNDLE="$STAGE/scheduler-ha.tgz"
cleanup() {
  if [ -n "$KEY" ]; then
    aws s3 rm "s3://${BUCKET:-}/$KEY" --region "$REGION" >/dev/null 2>&1 || true
  fi
  rm -rf "$STAGE"
}
trap cleanup EXIT

log() {
  printf '==> %s\n' "$*"
}

require_command() {
  command -v "$1" >/dev/null 2>&1 || {
    echo "missing required command: $1" >&2
    exit 1
  }
}

require_command aws
require_command terraform
require_command rsync
require_command openssl
require_command python3
require_command tar
require_command curl

log "reading Terraform outputs"

# Preserve an explicit WAL-G prefix. The Terraform output block below is eval'd
# and also exports WALG_S3_PREFIX; without this snapshot the output would
# overwrite the operator's choice after a clean rebuild.
WALG_S3_PREFIX_REQUESTED="${WALG_S3_PREFIX:-}"

TF_JSON="$(terraform -chdir="$TF_DIR" output -json)"
eval "$(TF_JSON="$TF_JSON" python3 - <<'PY'
import json
import os
import shlex

data = json.loads(os.environ["TF_JSON"])
required = [
    "api_urls",
    "artifact_bucket",
    "backup_bucket",
    "node_ids",
    "node_private_ips",
    "node_public_ips",
    "node_availability_zones",
    "walg_s3_prefix",
]
missing = [name for name in required if name not in data]
if missing:
    raise SystemExit(f"missing Terraform outputs: {', '.join(missing)}")

for name in ("node_ids", "node_private_ips", "node_public_ips", "node_availability_zones"):
    values = data[name]["value"]
    if sorted(values) != ["node1", "node2", "node3"]:
        raise SystemExit(f"{name} must contain node1, node2, and node3")

for name in ("artifact_bucket", "backup_bucket", "walg_s3_prefix"):
    print(f"{name.upper()}={shlex.quote(str(data[name]['value']))}")
if data.get("api_dns_url", {}).get("value"):
    print(f"API_DNS_URL={shlex.quote(str(data['api_dns_url']['value']))}")
if data.get("api_dns_name", {}).get("value"):
    print(f"API_DNS_NAME={shlex.quote(str(data['api_dns_name']['value']))}")
for name in ("node_ids", "node_private_ips", "node_public_ips", "node_availability_zones"):
    for node in ("node1", "node2", "node3"):
        key = name.replace("node_", "").replace("availability_zones", "az").upper()
        prefix = {
            "node_ids": "ID",
            "node_private_ips": "IP",
            "node_public_ips": "PUBLIC_IP",
            "node_availability_zones": "AZ",
        }[name]
        print(f"{node.upper()}_{prefix}={shlex.quote(str(data[name]['value'][node]))}")
PY
)"

BUCKET="$ARTIFACT_BUCKET"
WALG_S3_PREFIX="${WALG_S3_PREFIX_REQUESTED:-${WALG_S3_PREFIX:-s3://$BACKUP_BUCKET/wal}}"
# The Patroni image is RHEL 8.10 (glibc 2.28). Published WAL-G assets need
# glibc 2.31+, so the lab ships a static CGO_ENABLED=0 build in the bundle.
WALG_VERSION="${WALG_VERSION:-v3.0.10}"
WALG_SHA256="${WALG_SHA256:-5072ce5882ab983d7cd46891430dee6c673e7e4438af2979ef850911eba4297c}"
REDIS_MODE="${REDIS_MODE:-sentinel}"
case "$REDIS_MODE" in
  sentinel|cluster) ;;
  *)
    echo "REDIS_MODE must be sentinel or cluster, got: $REDIS_MODE" >&2
    exit 1
    ;;
esac
# RESET_DATA=1 discards the etcd/Patroni/RabbitMQ/Redis Docker volumes before
# deploying. Use it only when intentionally bootstrapping a new cluster (for
# example after instance replacement); pair it with a fresh WAL-G prefix so the
# new database system identifier never sees another cluster's WAL.
RESET_DATA="${RESET_DATA:-0}"
case "$RESET_DATA" in
  0|1) ;;
  *)
    echo "RESET_DATA must be 0 or 1, got: $RESET_DATA" >&2
    exit 1
    ;;
esac
if [ "$RESET_DATA" = "1" ] && [ -z "$WALG_S3_PREFIX_REQUESTED" ]; then
  echo "RESET_DATA=1 requires an explicit fresh WALG_S3_PREFIX; reusing the default prefix mixes database system identifiers" >&2
  exit 1
fi
ETCD_INITIAL_CLUSTER="node1=http://$NODE1_IP:2380,node2=http://$NODE2_IP:2380,node3=http://$NODE3_IP:2380"
NODE_IDS=("$NODE1_ID" "$NODE2_ID" "$NODE3_ID")
NODE_NAMES=("node1" "node2" "node3")
NODE_IPS=("$NODE1_IP" "$NODE2_IP" "$NODE3_IP")
API_URLS=(
  "http://$NODE1_IP:8080"
  "http://$NODE2_IP:8080"
  "http://$NODE3_IP:8080"
)
HTTPS_URLS=(
  "https://$NODE1_PUBLIC_IP:8443"
  "https://$NODE2_PUBLIC_IP:8443"
  "https://$NODE3_PUBLIC_IP:8443"
)

# Fetch the static WAL-G build on the operator machine and put it in the
# bundle. The node cannot download it from the artifact bucket directly (its
# instance role only reads the backup bucket); the presigned bundle already
# carries everything else. build-walg.sh can regenerate this object.
WALG_LOCAL="${WALG_STATIC_BINARY:-$TF_DIR/runtime/wal-g}"
if [ ! -x "$WALG_LOCAL" ]; then
  log "fetching static WAL-G $WALG_VERSION from s3://$ARTIFACT_BUCKET"
  mkdir -p "$TF_DIR/runtime"
  aws s3 cp "s3://$ARTIFACT_BUCKET/wal-g/$WALG_VERSION/wal-g-pg-linux-amd64-static" "$WALG_LOCAL" --only-show-errors
fi
if command -v sha256sum >/dev/null 2>&1; then
  echo "$WALG_SHA256  $WALG_LOCAL" | sha256sum -c -
else
  echo "$WALG_SHA256  $WALG_LOCAL" | shasum -a 256 -c -
fi

log "staging working tree"
mkdir -p "$STAGE/app"
rsync -a \
  --exclude '.git' \
  --exclude '.terraform' \
  --exclude 'screenshots' \
  --exclude '.pytest_cache' \
  --exclude '.ruff_cache' \
  --exclude '*.tfplan' \
  --exclude '*.tfstate' \
  --exclude '*.tfstate.*' \
  --exclude 'node_modules' \
  --exclude 'dist' \
  --exclude '.env' \
  --exclude '.env.save' \
  --exclude '__pycache__' \
  --exclude '*.pyc' \
  --exclude '.venv' \
  --exclude 'venv' \
  --exclude 'coverage' \
  --exclude '.coverage' \
  --exclude 'htmlcov' \
  --exclude '*.log' \
  --exclude '.DS_Store' \
  --exclude '._*' \
  --exclude 'monitoring/targets' \
  --exclude 'runtime' \
  "$ROOT/" "$STAGE/app/"

# The static WAL-G binary travels in the bundle so every node installs the same
# checksum-verified file without needing artifact-bucket read permission.
install -m 755 "$WALG_LOCAL" "$STAGE/app/wal-g-static"

# TLS for the per-node nginx entry point. Supply a real certificate with
# TLS_CERT_FILE/TLS_KEY_FILE; otherwise generate a self-signed lab certificate
# with every node IP in the SAN list. The lab certificate is intentionally not
# a production trust chain.
TLS_DIR="$STAGE/app/deploy/ha-lab/tls"
mkdir -p "$TLS_DIR"
if [ -n "${TLS_CERT_FILE:-}" ] || [ -n "${TLS_KEY_FILE:-}" ]; then
  if [ -z "${TLS_CERT_FILE:-}" ] || [ -z "${TLS_KEY_FILE:-}" ]; then
    echo "set both TLS_CERT_FILE and TLS_KEY_FILE, or neither" >&2
    exit 1
  fi
  install -m 644 "$TLS_CERT_FILE" "$TLS_DIR/tls.crt"
  install -m 600 "$TLS_KEY_FILE" "$TLS_DIR/tls.key"
  echo "using operator-supplied TLS certificate"
else
  SAN="DNS:localhost,DNS:scheduler-ha-lab,IP:127.0.0.1,IP:$NODE1_IP,IP:$NODE2_IP,IP:$NODE3_IP,IP:$NODE1_PUBLIC_IP,IP:$NODE2_PUBLIC_IP,IP:$NODE3_PUBLIC_IP"
  if [ -n "${API_DNS_NAME:-}" ]; then
    SAN="$SAN,DNS:$API_DNS_NAME"
  fi
  openssl req -x509 -newkey rsa:2048 -sha256 -days 825 -nodes \
    -keyout "$TLS_DIR/tls.key" -out "$TLS_DIR/tls.crt" \
    -subj "/CN=scheduler-ha-lab" \
    -addext "subjectAltName=$SAN" >/dev/null 2>&1
  chmod 600 "$TLS_DIR/tls.key"
  echo "generated a self-signed TLS certificate for the lab"
fi

ENV_FILE="$TF_DIR/.env"
if [ -f "$ENV_FILE" ]; then
  log "reusing deployment .env from $ENV_FILE"
  install -m 600 "$ENV_FILE" "$STAGE/app/.env"
else
log "generating deployment .env"
PG_PASS="$(openssl rand -hex 24)"
PG_REPL_PASS="$(openssl rand -hex 24)"
PG_SUPER_PASS="$(openssl rand -hex 24)"
RMQ_PASS="$(openssl rand -hex 24)"
RMQ_COOKIE="$(openssl rand -hex 32)"
JWT_SECRET="$(openssl rand -hex 32)"
GF_PASS="$(openssl rand -hex 16)"
cat > "$STAGE/app/.env" <<EOF
POSTGRES_USER=scheduler
POSTGRES_PASSWORD=$PG_PASS
POSTGRES_DB=distributed_scheduler
POSTGRES_REPLICATION_PASSWORD=$PG_REPL_PASS
POSTGRES_SUPERUSER_PASSWORD=$PG_SUPER_PASS
RABBITMQ_DEFAULT_USER=scheduler
RABBITMQ_DEFAULT_PASS=$RMQ_PASS
RABBITMQ_ERLANG_COOKIE=$RMQ_COOKIE
JWT_SECRET=$JWT_SECRET
# Application traffic uses the local PgBouncer (transaction pooling); migrations
# and replication checks use HAProxy :5433 directly.
DATABASE_URL=postgresql://scheduler:$PG_PASS@host.docker.internal:6432/distributed_scheduler
RABBITMQ_URL=amqp://scheduler:$RMQ_PASS@host.docker.internal:5673
REDIS_URL=redis://host.docker.internal:6380/0
GF_SECURITY_ADMIN_USER=admin
GF_SECURITY_ADMIN_PASSWORD=$GF_PASS

APP_ENV=production
NODE_ENV=production
PORT=3000
CORS_ORIGIN=*
TRUST_PROXY=1
LOG_REQUESTS=true

# Entry point / TLS / deployment identity
AWS_REGION=$REGION
REDIS_MODE=$REDIS_MODE
WALG_S3_PREFIX=$WALG_S3_PREFIX
WALG_RETENTION_FULL=7

TASK_MAX_RETRIES=3
SCHEDULER_RECONCILE_INTERVAL_SEC=120
RECONCILE_INTERVAL_JITTER_RATIO=0.2
SCHEDULER_JITTER_ENABLED=false
RETRY_JITTER_MODE=full
IDEMPOTENCY_ENFORCE=true

OUTBOX_ENABLED=true
OUTBOX_POLL_INTERVAL_SEC=1
OUTBOX_BATCH_SIZE=100
OUTBOX_MAX_ATTEMPTS=10
OUTBOX_BACKOFF_BASE_SEC=1
OUTBOX_BACKOFF_MAX_SEC=60
OUTBOX_MAX_PUBLISH_PER_SEC=100
OUTBOX_RETENTION_DAYS=7
OUTBOX_CLEANUP_INTERVAL_SEC=3600

SCHEDULED_EVENTS_ENABLED=true
SCHEDULED_EVENT_POLL_INTERVAL_SEC=1.0
SCHEDULED_EVENT_BATCH_SIZE=100
SCHEDULED_EVENT_MAX_ATTEMPTS=10
SCHEDULED_EVENT_BACKOFF_BASE_SEC=1
SCHEDULED_EVENT_BACKOFF_MAX_SEC=60
SCHEDULED_EVENT_RETENTION_DAYS=7
SCHEDULED_EVENT_CLEANUP_INTERVAL_SEC=3600
SCHEDULED_EVENT_MAX_PUBLISH_PER_SEC=100
RABBITMQ_QUEUE_TYPE=quorum

REAPER_ENABLED=true
REAPER_INTERVAL_SEC=15
PENDING_RETRY_GRACE_SEC=300
IDEMPOTENCY_CLEANUP_INTERVAL_SEC=3600
EXECUTION_LEASE_SEC=60
LEASE_HEARTBEAT_SEC=20

DB_POOL_MAX=15
DB_POOL_MAX_WAITERS=10
DB_POOL_HIGH_WATERMARK=0.80
DB_POOL_RESUME_WATERMARK=0.60
DISPATCH_RATE_PER_SEC=200
DISPATCH_BURST=20
RECONCILE_BATCH=100
RECONCILE_PACE_SEC=0.01

RATE_LIMIT_ENABLED=false
RATE_LIMIT_MODE=observe
RATE_LIMIT_LOGIN_PER_MIN=5
RATE_LIMIT_LOGIN_BURST=2
RATE_LIMIT_USER_TASKS_PER_MIN=60
RATE_LIMIT_USER_TASKS_BURST=10
ADMISSION_ENABLED=false
QUEUE_BACKLOG_HIGH=5000
QUEUE_BACKLOG_LOW=1000

BACKPRESSURE_MODE=observe
BACKPRESSURE_TASKS_HIGH=5000
BACKPRESSURE_TASKS_LOW=1000
BACKPRESSURE_RESULTS_HIGH=2000
BACKPRESSURE_RESULTS_LOW=500
BACKPRESSURE_DUE_HIGH=2000
BACKPRESSURE_POLL_SEC=5
BACKPRESSURE_STALE_PAUSE_SEC=15

WORKER_CONCURRENCY=2
MAX_OUTPUT_BYTES=1048576
EOF
chmod 600 "$STAGE/app/.env"
install -m 600 "$STAGE/app/.env" "$ENV_FILE"
fi

# The deployment .env may predate newer settings. Update the values that must
# follow the current Terraform topology while leaving credentials untouched.
set_env() {
  local key="$1" value="$2"
  sed -i.bak "/^${key}=/d" "$STAGE/app/.env"
  printf '%s=%s\n' "$key" "$value" >> "$STAGE/app/.env"
}
ensure_env() {
  local key="$1" value="$2"
  grep -q "^${key}=" "$STAGE/app/.env" || printf '%s=%s\n' "$key" "$value" >> "$STAGE/app/.env"
}

set_env TRUST_PROXY 1
set_env AWS_REGION "$REGION"
set_env REDIS_MODE "$REDIS_MODE"
set_env WALG_S3_PREFIX "$WALG_S3_PREFIX"
ensure_env WALG_RETENTION_FULL 7
if [ "$REDIS_MODE" = "cluster" ]; then
  set_env REDIS_CLUSTER_NODES "$NODE1_IP:7001,$NODE2_IP:7001,$NODE3_IP:7001"
  set_env REDIS_EXPORTER_ADDR "redis://127.0.0.1:7001"
else
  sed -i.bak '/^REDIS_CLUSTER_NODES=/d' "$STAGE/app/.env"
  set_env REDIS_EXPORTER_ADDR "redis://127.0.0.1:6379"
fi
ensure_env PAGERDUTY_ROUTING_KEY "${PAGERDUTY_ROUTING_KEY:-}"
ensure_env SLACK_WEBHOOK_URL "${SLACK_WEBHOOK_URL:-}"
ensure_env SLACK_CHANNEL "${SLACK_CHANNEL:-#alerts}"
ensure_env ALERTMANAGER_DEFAULT_WEBHOOK "${ALERTMANAGER_DEFAULT_WEBHOOK:-}"
# Task commands must run in their own namespaces here: the instance metadata
# service allows two hops (containers need the instance role for WAL-G), so a
# command on the worker's network could fetch the role's credentials.
ensure_env COMMAND_ISOLATION namespaces
ensure_env COMMAND_NETWORK none
ensure_env COMMAND_ENV_PASSTHROUGH ""
# HTTP tasks: on, signed, and limited to public addresses. An explicit
# HTTP_TASKS_ENABLED=false in an existing deployment .env is kept.
ensure_env HTTP_TASKS_ENABLED true
ensure_env HTTP_TASK_SIGNING_SECRET "$(openssl rand -hex 32)"
ensure_env HTTP_TASK_ALLOW_PRIVATE false
ensure_env HTTP_TASK_ALLOWED_HOSTS ""
rm -f "$STAGE/app/.env.bak"
chmod 600 "$STAGE/app/.env"
install -m 600 "$STAGE/app/.env" "$ENV_FILE"

log "generating Prometheus file_sd targets"
mkdir -p "$STAGE/app/monitoring/targets"
python3 - "$STAGE/app/monitoring/targets" "$NODE1_IP" "$NODE2_IP" "$NODE3_IP" <<'PY'
import json
import pathlib
import sys

out = pathlib.Path(sys.argv[1])
ips = {"node1": sys.argv[2], "node2": sys.argv[3], "node3": sys.argv[4]}

def write(name, groups):
    (out / name).write_text(json.dumps(groups, indent=2) + "\n", encoding="utf-8")

write(
    "api.json",
    [
        {"targets": [f"{ip}:3000"], "labels": {"node": node, "topology": "ha"}}
        for node, ip in ips.items()
    ],
)
write(
    "coordinator.json",
    [
        {"targets": [f"{ip}:9090"], "labels": {"node": node, "topology": "ha"}}
        for node, ip in ips.items()
    ],
)
workers = []
for node, ip in ips.items():
    for index, port in enumerate((9101, 9102, 9103), start=1):
        workers.append({
            "targets": [f"{ip}:{port}"],
            "labels": {
                "node": node,
                "worker": f"{node}-worker-{index}",
                "topology": "ha",
            },
        })
write("worker.json", workers)
write(
    "rabbitmq.json",
    [
        {
            "targets": [f"{ips['node1']}:9419"],
            "labels": {"node": "node1", "topology": "ha"},
        }
    ],
)
write(
    "patroni.json",
    [
        {"targets": [f"{ip}:8008"], "labels": {"node": node, "topology": "ha"}}
        for node, ip in ips.items()
    ],
)
write(
    "haproxy.json",
    [
        {"targets": [f"{ip}:8404"], "labels": {"node": node, "topology": "ha"}}
        for node, ip in ips.items()
    ],
)
write(
    "pgbouncer.json",
    [
        {"targets": [f"{ip}:9127"], "labels": {"node": node, "topology": "ha"}}
        for node, ip in ips.items()
    ],
)
write(
    "redis.json",
    [
        {"targets": [f"{ip}:9121"], "labels": {"node": node, "topology": "ha"}}
        for node, ip in ips.items()
    ],
)
write(
    "nginx.json",
    [
        {"targets": [f"{ip}:9113"], "labels": {"node": node, "topology": "ha"}}
        for node, ip in ips.items()
    ],
)
write(
    "node.json",
    [
        {"targets": [f"{ip}:9100"], "labels": {"node": node, "topology": "ha"}}
        for node, ip in ips.items()
    ],
)
PY

log "creating bundle"
TAR_FLAGS=()
if grep -qi bsdtar <<<"$(tar --version 2>/dev/null)"; then
  TAR_FLAGS=(--no-mac-metadata --no-xattrs)
fi
COPYFILE_DISABLE=1 tar "${TAR_FLAGS[@]}" -C "$STAGE/app" -czf "$BUNDLE" .

KEY="ha-deploy/$(date -u +%Y%m%dT%H%M%SZ)-$$.tgz"
log "uploading bundle to s3://$BUCKET/$KEY"
aws s3 cp "$BUNDLE" "s3://$BUCKET/$KEY" --region "$REGION" --sse AES256 >/dev/null
URL="$(aws s3 presign "s3://$BUCKET/$KEY" --region "$REGION" --expires-in 7200)"

log "waiting for EC2 status checks"
aws ec2 wait instance-status-ok --instance-ids "${NODE_IDS[@]}" --region "$REGION"

wait_for_ssm() {
  local instance_id="$1"
  local ping=""
  for _ in $(seq 1 120); do
    ping="$(aws ssm describe-instance-information \
      --region "$REGION" \
      --filters "Key=InstanceIds,Values=$instance_id" \
      --query 'InstanceInformationList[0].PingStatus' --output text 2>/dev/null || true)"
    if [ "$ping" = "Online" ]; then
      return 0
    fi
    sleep 5
  done
  echo "SSM agent did not come online for $instance_id" >&2
  return 1
}

for index in 0 1 2; do
  log "waiting for SSM on ${NODE_NAMES[$index]} (${NODE_IDS[$index]})"
  wait_for_ssm "${NODE_IDS[$index]}"
done

send_ssm() {
  local instance_id="$1"
  local script="$2"
  local comment="$3"
  local b64
  local json_file
  b64="$(printf '%s' "$script" | base64 | tr -d '\n')"
  json_file="$(mktemp "$STAGE/ssm.XXXXXX")"
  python3 - "$b64" "$instance_id" "$comment" > "$json_file" <<'PY'
import json
import sys

b64, instance_id, comment = sys.argv[1], sys.argv[2], sys.argv[3]
command = f"echo '{b64}' | base64 -d | bash"
print(json.dumps({
    "DocumentName": "AWS-RunShellScript",
    "InstanceIds": [instance_id],
    "TimeoutSeconds": 7200,
    "Parameters": {"commands": [command]},
    "Comment": comment,
}))
PY
  aws ssm send-command \
    --region "$REGION" \
    --cli-input-json "file://$json_file" \
    --query 'Command.CommandId' --output text
}

wait_ssm_command() {
  local instance_id="$1"
  local command_id="$2"
  local status=""
  for _ in $(seq 1 900); do
    status="$(aws ssm get-command-invocation \
      --region "$REGION" \
      --command-id "$command_id" \
      --instance-id "$instance_id" \
      --query 'Status' --output text 2>/dev/null || echo Pending)"
    case "$status" in
      Success)
        aws ssm get-command-invocation \
          --region "$REGION" \
          --command-id "$command_id" \
          --instance-id "$instance_id" \
          --query 'StandardOutputContent' --output text | tail -30
        return 0
        ;;
      Failed|Cancelled|TimedOut)
        echo "SSM command $command_id on $instance_id ended with status $status" >&2
        aws ssm get-command-invocation \
          --region "$REGION" \
          --command-id "$command_id" \
          --instance-id "$instance_id" \
          --query 'StandardErrorContent' --output text >&2 || true
        aws ssm get-command-invocation \
          --region "$REGION" \
          --command-id "$command_id" \
          --instance-id "$instance_id" \
          --query 'StandardOutputContent' --output text >&2 || true
        return 1
        ;;
    esac
    sleep 5
  done
  echo "timed out waiting for SSM command $command_id on $instance_id" >&2
  return 1
}

prepare_script() {
  local node="$1"
  local ip="$2"
  cat <<EOF
#!/bin/bash
set -euo pipefail

for _ in {1..120}; do
  if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
    break
  fi
  sleep 5
done
command -v docker
docker compose version
docker buildx version

curl -fsSL '$URL' -o /tmp/scheduler-ha.tgz
if [ -d /home/ec2-user/app ]; then
  cd /home/ec2-user/app
  docker compose -f docker-compose.ha-app.yml --profile monitoring down --remove-orphans >/dev/null 2>&1 || true
  if [ "$RESET_DATA" = "1" ]; then
    echo "RESET_DATA=1: removing data volumes on $node"
    docker compose -f docker-compose.ha-data.yml \
      --profile sentinel --profile redis-cluster \
      down --volumes --remove-orphans >/dev/null 2>&1 || true
  else
    docker compose -f docker-compose.ha-data.yml \
      --profile sentinel --profile redis-cluster \
      down --remove-orphans >/dev/null 2>&1 || true
  fi
fi
rm -rf /home/ec2-user/app
mkdir -p /home/ec2-user/app
tar -xzf /tmp/scheduler-ha.tgz -C /home/ec2-user/app
rm -f /tmp/scheduler-ha.tgz
cd /home/ec2-user/app
chmod 600 .env

for key in NODE_NAME NODE_IP NODE1_IP NODE2_IP NODE3_IP ETCD_INITIAL_CLUSTER; do
  sed -i "/^\${key}=/d" .env
done
cat >> .env <<ENV
NODE_NAME=$node
NODE_IP=$ip
NODE1_IP=$NODE1_IP
NODE2_IP=$NODE2_IP
NODE3_IP=$NODE3_IP
ETCD_INITIAL_CLUSTER=$ETCD_INITIAL_CLUSTER
ENV
chmod 600 .env

if [ "\$(sysctl -n user.max_user_namespaces 2>/dev/null || echo 0)" = "0" ]; then
  echo 'user.max_user_namespaces=15000' > /etc/sysctl.d/98-scheduler-userns.conf
  sysctl -q -p /etc/sysctl.d/98-scheduler-userns.conf
  echo "enabled user namespaces for per-command isolation on $node"
fi

sed -i '/^# scheduler-ha-lab/,/^# end scheduler-ha-lab/d' /etc/hosts 2>/dev/null || true
cat >> /etc/hosts <<HOSTS
# scheduler-ha-lab
$NODE1_IP node1
$NODE2_IP node2
$NODE3_IP node3
# end scheduler-ha-lab
HOSTS

source ./.env
mkdir -p runtime
render() {
  sed \
    -e "s|__NODE_NAME__|\$NODE_NAME|g" \
    -e "s|__NODE_IP__|\$NODE_IP|g" \
    -e "s|__NODE1_IP__|\$NODE1_IP|g" \
    -e "s|__NODE2_IP__|\$NODE2_IP|g" \
    -e "s|__NODE3_IP__|\$NODE3_IP|g" \
    -e "s|__POSTGRES_DB__|\$POSTGRES_DB|g" \
    -e "s|__SCHEDULER_PASSWORD__|\$POSTGRES_PASSWORD|g" \
    -e "s|__REPLICATION_PASSWORD__|\$POSTGRES_REPLICATION_PASSWORD|g" \
    -e "s|__SUPERUSER_PASSWORD__|\$POSTGRES_SUPERUSER_PASSWORD|g" \
    "\$1" > "\$2"
}
render deploy/ha-lab/ha/patroni.yml.tmpl runtime/patroni.yml
render deploy/ha-lab/ha/patroni-post-bootstrap.sh.tmpl runtime/patroni-post-bootstrap.sh
render deploy/ha-lab/ha/haproxy.cfg.tmpl runtime/haproxy.cfg
render deploy/ha-lab/ha/nginx.conf.tmpl runtime/nginx.conf
render deploy/ha-lab/ha/redis-sentinel.conf.tmpl runtime/redis-sentinel.conf
render deploy/ha-lab/ha/rabbitmq.conf.tmpl runtime/rabbitmq.conf
render deploy/ha-lab/ha/pgbouncer.ini.tmpl runtime/pgbouncer.ini
render deploy/ha-lab/ha/pgbouncer-userlist.txt.tmpl runtime/pgbouncer-userlist.txt
chmod 755 runtime/patroni-post-bootstrap.sh

# TLS entry point. The certificate is generated once by deploy.sh and shipped
# in the bundle; every node terminates TLS locally.
mkdir -p runtime/tls
install -m 644 deploy/ha-lab/tls/tls.crt runtime/tls/tls.crt
install -m 600 deploy/ha-lab/tls/tls.key runtime/tls/tls.key

# WAL-G must exist before Patroni starts: Docker would otherwise create a
# directory at the read-only mount path. The binary is the static build carried
# in the bundle; the installer verifies its checksum.
WALG_VERSION='$WALG_VERSION' WALG_SHA256='$WALG_SHA256' \
  bash deploy/ha-lab/ha/install-walg.sh

mkdir -p /var/lib/node_exporter/textfile
chown -R ec2-user:ec2-user /home/ec2-user/app
# edoburu/pgbouncer runs as uid/gid 70 and must be able to read the auth file.
chown 70:70 runtime/pgbouncer.ini runtime/pgbouncer-userlist.txt
chmod 600 runtime/pgbouncer-userlist.txt

case "\${REDIS_MODE:-sentinel}" in
  cluster) PROFILE_ARGS=(--profile redis-cluster) ;;
  *)       PROFILE_ARGS=(--profile sentinel) ;;
esac
docker compose -f docker-compose.ha-data.yml "\${PROFILE_ARGS[@]}" up -d
docker compose -f docker-compose.ha-data.yml ps
EOF
}

log "preparing all nodes (download, render, start data services)"
PREPARE_COMMANDS=()
for index in 0 1 2; do
  node="${NODE_NAMES[$index]}"
  id="${NODE_IDS[$index]}"
  ip="${NODE_IPS[$index]}"
  script="$(prepare_script "$node" "$ip")"
  cmd="$(send_ssm "$id" "$script" "scheduler HA prepare $node")"
  echo "$node: $cmd"
  PREPARE_COMMANDS+=("$id:$cmd")
done
for entry in "${PREPARE_COMMANDS[@]}"; do
  id="${entry%%:*}"
  cmd="${entry##*:}"
  wait_ssm_command "$id" "$cmd"
done

if [ "$REDIS_MODE" = "cluster" ]; then
  log "forming the six-node Redis Cluster"
  REDIS_SCRIPT="$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
set -a
source ./.env
set +a
bash deploy/ha-lab/ha/setup-redis-cluster.sh
EOF
)"
  REDIS_CMD="$(send_ssm "$NODE1_ID" "$REDIS_SCRIPT" "scheduler HA form redis cluster")"
  wait_ssm_command "$NODE1_ID" "$REDIS_CMD"
fi

wait_rabbit_ready() {
  local id="$1"
  local script
  script="$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
for _ in {1..120}; do
  if docker compose -f docker-compose.ha-data.yml exec -T rabbitmq rabbitmq-diagnostics -q ping >/dev/null 2>&1; then
    exit 0
  fi
  sleep 5
done
docker compose -f docker-compose.ha-data.yml ps || true
docker compose -f docker-compose.ha-data.yml logs --tail=80 rabbitmq || true
exit 1
EOF
)"
  local cmd
  cmd="$(send_ssm "$id" "$script" "scheduler HA wait rabbitmq")"
  wait_ssm_command "$id" "$cmd"
}

log "waiting for RabbitMQ on node1"
wait_rabbit_ready "$NODE1_ID"

rabbitmq_node_joined() {
  local node="$1"
  local script cmd out
  script="$(cat <<EOF
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
status="\$(docker compose -f docker-compose.ha-data.yml exec -T rabbitmq rabbitmqctl cluster_status --formatter json 2>/dev/null || true)"
printf '%s' "\$status" | python3 -c 'import json,sys; d=json.load(sys.stdin); print("joined" if "rabbit@$node" in d.get("running_nodes", []) else "stale")'
EOF
)"
  cmd="$(send_ssm "$NODE1_ID" "$script" "scheduler HA check rabbitmq $node")"
  out="$(wait_ssm_command "$NODE1_ID" "$cmd" || true)"
  grep -q '^joined$' <<<"$out"
}

rabbitmq_step() {
  local id="$1" node="$2" step="$3" script="$4"
  local cmd
  cmd="$(send_ssm "$id" "$script" "scheduler HA rabbitmq $step $node")"
  echo "$node $step: $cmd"
  wait_ssm_command "$id" "$cmd" || true
}

log "joining RabbitMQ nodes to the cluster"
for index in 1 2; do
  node="${NODE_NAMES[$index]}"
  id="${NODE_IDS[$index]}"
  if rabbitmq_node_joined "$node"; then
    echo "$node already in RabbitMQ cluster"
    continue
  fi
  # rabbitmqctl reset/join_cluster can terminate the SSM shell when the Erlang
  # node stops. Run each state transition as its own command so that a dead
  # shell cannot skip start_app.
  rabbitmq_step "$id" "$node" stop "$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
docker compose -f docker-compose.ha-data.yml exec -T rabbitmq rabbitmqctl stop_app || true
EOF
)"
  rabbitmq_step "$id" "$node" reset "$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
docker compose -f docker-compose.ha-data.yml exec -T rabbitmq rabbitmqctl reset || true
EOF
)"
  rabbitmq_step "$id" "$node" join "$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
docker compose -f docker-compose.ha-data.yml exec -T rabbitmq rabbitmqctl join_cluster rabbit@node1 || true
EOF
)"
  rabbitmq_step "$id" "$node" start "$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
docker compose -f docker-compose.ha-data.yml exec -T rabbitmq rabbitmqctl start_app
for _ in {1..60}; do
  if docker compose -f docker-compose.ha-data.yml exec -T rabbitmq rabbitmqctl status >/dev/null 2>&1; then
    exit 0
  fi
  sleep 2
done
exit 1
EOF
)"
done

log "waiting for three-node RabbitMQ cluster"
CLUSTER_SCRIPT="$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
for _ in {1..60}; do
  status="$(docker compose -f docker-compose.ha-data.yml exec -T rabbitmq rabbitmqctl cluster_status --formatter json 2>/dev/null || true)"
  if printf '%s' "$status" | python3 -c 'import json,sys; d=json.load(sys.stdin); r=set(d.get("running_nodes", [])); sys.exit(0 if {"rabbit@node1","rabbit@node2","rabbit@node3"} <= r else 1)' 2>/dev/null; then
    printf '%s\n' "$status"
    exit 0
  fi
  sleep 5
done
docker compose -f docker-compose.ha-data.yml exec -T rabbitmq rabbitmqctl cluster_status || true
exit 1
EOF
)"
CLUSTER_CMD="$(send_ssm "$NODE1_ID" "$CLUSTER_SCRIPT" "scheduler HA verify rabbitmq cluster")"
wait_ssm_command "$NODE1_ID" "$CLUSTER_CMD"

log "waiting for Patroni primary + replicas and enabling synchronous mode"
PATRONI_IMAGE="ongres/patroni:v4.0.4-pg16.6-build-6.39"
BOOTSTRAP_SCRIPT="$(cat <<EOF
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
source ./.env
primary=0
replicas=0
leader=""
for _ in \$(seq 1 120); do
  primary=0
  replicas=0
  leader=""
  for ip in "$NODE1_IP" "$NODE2_IP" "$NODE3_IP"; do
    code=\$(curl -s -o /dev/null -w '%{http_code}' "http://\$ip:8008/primary" || true)
    if [ "\$code" = "200" ]; then primary=\$((primary + 1)); leader="\$ip"; fi
    code=\$(curl -s -o /dev/null -w '%{http_code}' "http://\$ip:8008/replica" || true)
    if [ "\$code" = "200" ]; then replicas=\$((replicas + 1)); fi
  done
  if [ "\$primary" -eq 1 ] && [ "\$replicas" -ge 2 ]; then
    echo "leader=\$leader replicas=\$replicas"
    break
  fi
  sleep 5
done
if [ "\$primary" -ne 1 ] || [ "\$replicas" -lt 2 ]; then
  echo "Patroni cluster did not reach one primary and two replicas" >&2
  exit 1
fi
curl -fsS -X PATCH -H 'Content-Type: application/json' -d '{"synchronous_mode":true}' "http://\$leader:8008/config" >/dev/null
sync_names=""
for _ in \$(seq 1 60); do
  sync_names=\$(docker run --rm --network host -e PGPASSWORD="\$POSTGRES_PASSWORD" \
    --entrypoint /usr/lib/postgresql/16.6/bin/psql "$PATRONI_IMAGE" \
    -h 127.0.0.1 -p 5433 -U scheduler -d distributed_scheduler \
    -tAc "show synchronous_standby_names" 2>/dev/null || true)
  if [ -n "\$sync_names" ] && [ "\$sync_names" != "''" ]; then
    echo "synchronous_standby_names=\$sync_names"
    break
  fi
  sleep 2
done
if [ -z "\$sync_names" ] || [ "\$sync_names" = "''" ]; then
  echo "synchronous standby did not attach" >&2
  exit 1
fi
EOF
)"
BOOTSTRAP_CMD="$(send_ssm "$NODE1_ID" "$BOOTSTRAP_SCRIPT" "scheduler HA bootstrap postgres")"
wait_ssm_command "$NODE1_ID" "$BOOTSTRAP_CMD"

log "applying database bootstrap and migrations"
MIGRATE_SCRIPT="$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
source ./.env
docker run --rm --network host \
  -v /home/ec2-user/app:/app \
  -w /app \
  -e DATABASE_URL="postgresql://scheduler:${POSTGRES_PASSWORD}@127.0.0.1:5433/distributed_scheduler" \
  python:3.12-slim \
  sh -c 'pip install --no-cache-dir psycopg2-binary >/dev/null && python scripts/migrate.py bootstrap'
EOF
)"
MIGRATE_CMD="$(send_ssm "$NODE1_ID" "$MIGRATE_SCRIPT" "scheduler HA migrate")"
wait_ssm_command "$NODE1_ID" "$MIGRATE_CMD"

log "starting RabbitMQ exporter on node1"
EXPORTER_SCRIPT="$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
docker compose -f docker-compose.ha-data.yml --profile monitoring up -d rabbitmq-exporter
EOF
)"
EXPORTER_CMD="$(send_ssm "$NODE1_ID" "$EXPORTER_SCRIPT" "scheduler HA start exporter")"
wait_ssm_command "$NODE1_ID" "$EXPORTER_CMD"

wait_pgbouncer_ready() {
  local id="$1"
  local script
  script="$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
for _ in {1..120}; do
  if docker compose -f docker-compose.ha-data.yml exec -T pgbouncer \
      pg_isready -h 127.0.0.1 -p 6432 -U scheduler -d distributed_scheduler >/dev/null 2>&1; then
    exit 0
  fi
  sleep 5
done
docker compose -f docker-compose.ha-data.yml ps || true
docker compose -f docker-compose.ha-data.yml logs --tail=80 pgbouncer || true
exit 1
EOF
)"
  local cmd
  cmd="$(send_ssm "$id" "$script" "scheduler HA wait pgbouncer")"
  wait_ssm_command "$id" "$cmd"
}

log "waiting for PgBouncer on all nodes"
for index in 0 1 2; do
  wait_pgbouncer_ready "${NODE_IDS[$index]}"
done

log "building and starting application services on all nodes"
APP_COMMANDS=()
for index in 0 1 2; do
  node="${NODE_NAMES[$index]}"
  id="${NODE_IDS[$index]}"
  if [ "$node" = "node1" ]; then
    profile="--profile monitoring"
  else
    profile=""
  fi
  script="$(cat <<EOF
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
docker compose -f docker-compose.ha-app.yml $profile up -d --build
docker compose -f docker-compose.ha-app.yml $profile ps
EOF
)"
  cmd="$(send_ssm "$id" "$script" "scheduler HA start app $node")"
  echo "$node: $cmd"
  APP_COMMANDS+=("$id:$cmd")
done
for entry in "${APP_COMMANDS[@]}"; do
  id="${entry%%:*}"
  cmd="${entry##*:}"
  wait_ssm_command "$id" "$cmd"
done

log "installing the WAL-G backup timer on all nodes"
BACKUP_COMMANDS=()
for index in 0 1 2; do
  node="${NODE_NAMES[$index]}"
  id="${NODE_IDS[$index]}"
  script="$(cat <<EOF
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
bash deploy/ha-lab/ha/install-backup-timer.sh
EOF
)"
  cmd="$(send_ssm "$id" "$script" "scheduler HA install backup timer $node")"
  echo "$node: $cmd"
  BACKUP_COMMANDS+=("$id:$cmd")
done
for entry in "${BACKUP_COMMANDS[@]}"; do
  id="${entry%%:*}"
  cmd="${entry##*:}"
  wait_ssm_command "$id" "$cmd"
done

# Quorum queue membership is fixed when a queue is first declared. If the
# queues were originally created before all three brokers joined (for example
# during a partial redeploy), later declarations do not add replicas. Add any
# missing members explicitly so a single broker loss cannot lose messages.
log "ensuring quorum queue membership across all brokers"
QUEUE_MEMBERS_SCRIPT="$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
for _ in {1..60}; do
  if docker compose -f docker-compose.ha-data.yml exec -T rabbitmq rabbitmqctl list_queues name 2>/dev/null | grep -qx scheduler.tasks; then
    break
  fi
  sleep 2
done
for queue in scheduler.tasks scheduler.due scheduler.results scheduler.tasks.dlq; do
  for node in rabbit@node1 rabbit@node2 rabbit@node3; do
    docker compose -f docker-compose.ha-data.yml exec -T rabbitmq \
      rabbitmq-queues add_member --vhost / "$queue" "$node" >/dev/null 2>&1 || true
  done
done
docker compose -f docker-compose.ha-data.yml exec -T rabbitmq \
  rabbitmqctl list_queues name type leader members 2>/dev/null || true
EOF
)"
QUEUE_MEMBERS_CMD="$(send_ssm "$NODE1_ID" "$QUEUE_MEMBERS_SCRIPT" "scheduler HA ensure quorum members")"
wait_ssm_command "$NODE1_ID" "$QUEUE_MEMBERS_CMD"

# HAProxy :8080 is VPC-only, so check every local listener over SSM before
# exposing it through nginx.
log "waiting for the local API behind each HAProxy"
API_READY_COMMANDS=()
for index in 0 1 2; do
  node="${NODE_NAMES[$index]}"
  id="${NODE_IDS[$index]}"
  script="$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
for _ in {1..90}; do
  if curl -fsS http://127.0.0.1:8080/health >/dev/null 2>&1; then
    exit 0
  fi
  sleep 5
done
echo "local HAProxy API health check failed" >&2
docker compose -f /home/ec2-user/app/docker-compose.ha-app.yml ps || true
exit 1
EOF
)"
  cmd="$(send_ssm "$id" "$script" "scheduler HA check API $node")"
  echo "$node: $cmd"
  API_READY_COMMANDS+=("$id:$cmd")
done
for entry in "${API_READY_COMMANDS[@]}"; do
  id="${entry%%:*}"
  cmd="${entry##*:}"
  wait_ssm_command "$id" "$cmd"
done

log "starting the nginx TLS entry point on all nodes"
NGINX_COMMANDS=()
for index in 0 1 2; do
  node="${NODE_NAMES[$index]}"
  id="${NODE_IDS[$index]}"
  script="$(cat <<'EOF'
#!/bin/bash
set -euo pipefail
cd /home/ec2-user/app
docker compose -f docker-compose.ha-data.yml --profile lb up -d nginx nginx-exporter
for _ in {1..60}; do
  if curl -kfsS https://127.0.0.1:8443/health >/dev/null 2>&1 \
      && curl -kfsS https://127.0.0.1:8443/ready >/dev/null 2>&1; then
    exit 0
  fi
  sleep 2
done
docker compose -f docker-compose.ha-data.yml logs --tail=80 nginx || true
docker compose -f docker-compose.ha-data.yml logs --tail=40 nginx-exporter || true
exit 1
EOF
)"
  cmd="$(send_ssm "$id" "$script" "scheduler HA start nginx $node")"
  echo "$node: $cmd"
  NGINX_COMMANDS+=("$id:$cmd")
done
for entry in "${NGINX_COMMANDS[@]}"; do
  id="${entry%%:*}"
  cmd="${entry##*:}"
  wait_ssm_command "$id" "$cmd"
done

log "verifying HTTPS entry points on all nodes"
for url in "${HTTPS_URLS[@]}"; do
  ready=""
  for _ in $(seq 1 60); do
    if curl -kfsS "$url/ready" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 3
  done
  if [ -z "$ready" ]; then
    echo "HTTPS readiness check failed: $url/ready" >&2
    exit 1
  fi
  echo "  $url ready"
done

log "deployment complete"
echo "HTTPS entry points (nginx on every node):"
for url in "${HTTPS_URLS[@]}"; do
  echo "  $url"
done
echo "Internal HAProxy HTTP listeners (VPC-only):"
for url in "${API_URLS[@]}"; do
  echo "  $url"
done
if [ -n "${API_DNS_URL:-}" ]; then
  echo "Stable DNS endpoint: $API_DNS_URL"
fi
echo "Grafana:      http://$NODE1_PUBLIC_IP:3001"
echo "Prometheus:   http://$NODE1_PUBLIC_IP:9091"
echo "Alertmanager: http://$NODE1_PUBLIC_IP:9093"
echo "RabbitMQ:     http://$NODE1_PUBLIC_IP:15672"
echo "PGBouncer:    <node-ip>:6432 (local transaction pooler)"
echo "PITR prefix:  $WALG_S3_PREFIX"
echo "Backup timer: systemctl list-timers scheduler-wal-g-backup.timer"
echo "SSM:"
echo "  node1: aws ssm start-session --target $NODE1_ID --region $REGION"
echo "  node2: aws ssm start-session --target $NODE2_ID --region $REGION"
echo "  node3: aws ssm start-session --target $NODE3_ID --region $REGION"
