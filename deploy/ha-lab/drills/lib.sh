#!/usr/bin/env bash
# Shared helpers for HA-lab drills. Source this file; do not execute it.
#
# The drill scripts run from the operator machine and reach the nodes through
# SSM, so no inbound SSH or drill-specific security-group rules are needed.
# They read the live topology from `terraform output` and write a timestamped
# log under deploy/ha-lab/drills/results/.

set -euo pipefail

DRILL_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$DRILL_ROOT/../../.." && pwd)"
TF_DIR="${TF_DIR:-$REPO_ROOT/deploy/ha-lab}"
REGION="${AWS_REGION:-$(terraform -chdir="$TF_DIR" output -raw aws_region 2>/dev/null || echo ap-south-1)}"
APP_DIR="${APP_DIR:-/home/ec2-user/app}"
# Used by the drill scripts that source this file.
# shellcheck disable=SC2034
COMPOSE_DATA="docker compose -f $APP_DIR/docker-compose.ha-data.yml"
# shellcheck disable=SC2034
COMPOSE_APP="docker compose -f $APP_DIR/docker-compose.ha-app.yml"

require_command() {
  command -v "$1" >/dev/null 2>&1 || {
    echo "$1 is required" >&2
    exit 1
  }
}

require_command aws
require_command terraform
require_command python3
require_command curl

load_topology() {
  local json
  if ! json="$(terraform -chdir="$TF_DIR" output -json 2>/dev/null)" || [ -z "$json" ]; then
    echo "No Terraform outputs found in $TF_DIR. Deploy the lab first." >&2
    exit 1
  fi

  # shellcheck disable=SC2046
  eval "$(python3 - "$json" <<'PY'
import json
import os
import shlex
import sys

data = json.loads(sys.argv[1])

def value(name):
    entry = data.get(name) or {}
    result = entry.get("value")
    if result in (None, "", {}):
        raise SystemExit(f"missing Terraform output: {name}")
    return result

names = ["node1", "node2", "node3"]
ids = value("node_ids")
ips = value("node_private_ips")
public_ips = value("node_public_ips")

for var, source in (("NODE_IDS", ids), ("NODE_IPS", ips), ("NODE_PUBLIC_IPS", public_ips)):
    print(f"{var}=(" + " ".join(shlex.quote(str(source[name])) for name in names) + ")")

for var, name in (
    ("BACKUP_BUCKET", "backup_bucket"),
    ("API_DNS_URL", "api_dns_url"),
):
    entry = data.get(name) or {}
    print(f"{var}=" + shlex.quote(str(entry.get("value") or "")))

# Preserve an explicit WALG_S3_PREFIX (used after a clean rebuild with a new
# prefix); only fall back to the Terraform output otherwise.
entry = data.get("walg_s3_prefix") or {}
walg_prefix = os.environ.get("WALG_S3_PREFIX") or entry.get("value") or ""
print("WALG_S3_PREFIX=" + shlex.quote(str(walg_prefix)))
PY
)"

  NODE_NAMES=(node1 node2 node3)
  if [ -z "${NODE_IDS[0]:-}" ] || [ -z "${NODE_IDS[1]:-}" ] || [ -z "${NODE_IDS[2]:-}" ]; then
    echo "Terraform outputs are incomplete; the lab may be destroyed." >&2
    exit 1
  fi
}

node_index_for_ip() {
  local ip="$1" index
  for index in 0 1 2; do
    if [ "${NODE_IPS[$index]}" = "$ip" ]; then
      echo "$index"
      return 0
    fi
  done
  echo "unknown node IP: $ip" >&2
  return 1
}

init_drill() {
  local name="$1"
  local stamp
  stamp="$(date -u +%Y%m%dT%H%M%SZ)"
  mkdir -p "$DRILL_ROOT/results"
  DRILL_LOG="$DRILL_ROOT/results/${name}-${stamp}.log"
  # Tee everything so the measured result survives a failed assertion.
  exec > >(tee -a "$DRILL_LOG") 2>&1
  echo "==> $name"
  echo "    started: $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "    log:     $DRILL_LOG"
}

ssm_run() {
  local index="$1"
  local script="$2"
  local comment="${3:-scheduler HA drill}"
  local timeout="${4:-900}"
  local instance_id="${NODE_IDS[$index]}"
  local params command_id status stdout stderr deadline

  params="$(printf '%s' "$script" | python3 -c 'import json, sys; print(json.dumps({"commands": [sys.stdin.read()]}))')"

  command_id="$(aws ssm send-command \
    --region "$REGION" \
    --instance-ids "$instance_id" \
    --document-name AWS-RunShellScript \
    --comment "$comment" \
    --timeout-seconds "$timeout" \
    --parameters "$params" \
    --query 'Command.CommandId' \
    --output text)"

  deadline=$((SECONDS + timeout + 120))
  status="Pending"
  while (( SECONDS < deadline )); do
    status="$(aws ssm get-command-invocation \
      --region "$REGION" \
      --command-id "$command_id" \
      --instance-id "$instance_id" \
      --query 'Status' \
      --output text 2>/dev/null || echo Pending)"
    case "$status" in
      Success|Failed|Cancelled|TimedOut) break ;;
    esac
    sleep 5
  done

  stdout="$(aws ssm get-command-invocation \
    --region "$REGION" \
    --command-id "$command_id" \
    --instance-id "$instance_id" \
    --query 'StandardOutputContent' \
    --output text 2>/dev/null || true)"
  stderr="$(aws ssm get-command-invocation \
    --region "$REGION" \
    --command-id "$command_id" \
    --instance-id "$instance_id" \
    --query 'StandardErrorContent' \
    --output text 2>/dev/null || true)"

  if [ "$status" != "Success" ]; then
    echo "SSM command failed on ${NODE_NAMES[$index]} ($status): $comment" >&2
    printf '%s\n' "$stdout" >&2
    printf '%s\n' "$stderr" >&2
    return 1
  fi

  # SSM returns "None" for empty output.
  [ "$stdout" = "None" ] && stdout=""
  printf '%s' "$stdout"
}

wait_https_ready() {
  local url="$1"
  local timeout="${2:-180}"
  local deadline=$((SECONDS + timeout))
  while (( SECONDS < deadline )); do
    if curl -kfsS --max-time 5 "$url/ready" >/dev/null 2>&1; then
      return 0
    fi
    sleep 3
  done
  echo "timed out waiting for $url/ready" >&2
  return 1
}

wait_until() {
  # wait_until <timeout-seconds> <description> <command...>
  local timeout="$1" description="$2"
  shift 2
  local deadline=$((SECONDS + timeout))
  while (( SECONDS < deadline )); do
    if "$@" >/dev/null 2>&1; then
      return 0
    fi
    sleep 3
  done
  echo "timed out waiting for: $description" >&2
  return 1
}
