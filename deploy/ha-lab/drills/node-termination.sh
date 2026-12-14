#!/usr/bin/env bash
# Terminate one EC2 instance and measure how the surviving two nodes behave.
#
#   ./deploy/ha-lab/drills/node-termination.sh
#   TARGET_NODE=node2 ./deploy/ha-lab/drills/node-termination.sh
#
# This is deliberately different from az-loss.sh: a one-time Spot instance
# cannot be stopped by the EC2 API, so the only real instance-level loss is a
# termination. The root EBS volume is deleted on termination; the node must be
# rebuilt with Terraform and re-joined, which is a deliberate operator step.
#
# The script does not rebuild the node. It records the outage and the
# two-node steady state so the rebuild can be measured separately. See
# deploy/ha-lab/README.md and docs/runbooks/failover.md for the rebuild paths.

set -euo pipefail

# shellcheck disable=SC1091
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

load_topology

TARGET_NODE="${TARGET_NODE:-node3}"
case "$TARGET_NODE" in
  node1) target=0 ;;
  node2) target=1 ;;
  node3) target=2 ;;
  *)
    echo "TARGET_NODE must be node1, node2, or node3" >&2
    exit 1
    ;;
esac
observer=$(( (target + 1) % 3 ))
survivor=$(( (target + 2) % 3 ))
REDIS_MODE="$(ssm_run 0 "grep -m1 '^REDIS_MODE=' $APP_DIR/.env | cut -d= -f2" "read REDIS_MODE" 60 2>/dev/null || true)"
REDIS_MODE="${REDIS_MODE:-sentinel}"

init_drill "node-termination-${TARGET_NODE}"

instance_state() {
  aws ec2 describe-instances \
    --region "$REGION" \
    --instance-ids "${NODE_IDS[$target]}" \
    --query 'Reservations[0].Instances[0].State.Name' \
    --output text 2>/dev/null || echo unknown
}

echo "    target:   ${NODE_NAMES[$target]} (${NODE_IPS[$target]}, ${NODE_IDS[$target]})"
echo "    observer: ${NODE_NAMES[$observer]}"
echo "    survivor: ${NODE_NAMES[$survivor]}"
echo "    redis:    $REDIS_MODE"

echo "==> checking the pre-termination steady state"
for index in 0 1 2; do
  wait_https_ready "https://${NODE_PUBLIC_IPS[$index]}:8443" 120
  echo "    ${NODE_NAMES[$index]} /ready is healthy"
done
running="$(ssm_run "$observer" "
  cd $APP_DIR
  $COMPOSE_DATA exec -T rabbitmq rabbitmqctl -q eval 'length(nodes()) + 1.'
" "rabbitmq pre-termination status" 60)"
echo "    RabbitMQ running nodes: $running"
if [ "$running" != "3" ]; then
  echo "RabbitMQ is not healthy before the drill" >&2
  exit 1
fi

echo "==> terminating ${NODE_NAMES[$target]}"
start_epoch="$(date +%s)"
aws ec2 terminate-instances --region "$REGION" \
  --instance-ids "${NODE_IDS[$target]}" \
  --query 'TerminatingInstances[0].{PreviousState:PreviousState.Name,CurrentState:CurrentState.Name}' \
  --output text
for _ in $(seq 1 120); do
  state="$(instance_state)"
  if [ "$state" = "terminated" ]; then
    break
  fi
  sleep 3
done
echo "    EC2 state: $state"
if [ "$state" != "terminated" ]; then
  echo "instance did not reach terminated (last: $state)" >&2
  exit 1
fi

echo "==> waiting for PostgreSQL writes through the surviving HAProxy"
db_epoch="$(ssm_run "$observer" "
  cd $APP_DIR
  source ./.env
  for _ in \$(seq 1 120); do
    if $COMPOSE_DATA exec -T -e PGPASSWORD=\"\$POSTGRES_PASSWORD\" patroni \
        psql -h 127.0.0.1 -p 5433 -U scheduler -d distributed_scheduler \
        -tAc 'SELECT 1' 2>/dev/null | grep -qx 1; then
      echo \"\$(date +%s)\"
      exit 0
    fi
    sleep 2
  done
  exit 1
" "termination wait postgres" 400)"
db_epoch="$(printf '%s\n' "$db_epoch" | tr -d '\r' | tail -1)"
db_rto=$((db_epoch - start_epoch))
echo "    PostgreSQL write RTO: ${db_rto}s"

echo "==> waiting for the surviving TLS endpoints"
for index in "$observer" "$survivor"; do
  wait_https_ready "https://${NODE_PUBLIC_IPS[$index]}:8443" 240
  echo "    ${NODE_NAMES[$index]} /ready is healthy"
done
api_epoch="$(date +%s)"
api_rto=$((api_epoch - start_epoch))

echo "==> waiting for a two-node RabbitMQ quorum"
rmq_rto=0
for _ in $(seq 1 120); do
  running="$(ssm_run "$observer" "
    cd $APP_DIR
    $COMPOSE_DATA exec -T rabbitmq rabbitmqctl -q eval 'length(nodes()) + 1.'
  " "rabbitmq post-termination status" 60 2>/dev/null || echo 0)"
  if [ "$running" = "2" ]; then
    break
  fi
  sleep 3
done
rmq_epoch="$(date +%s)"
rmq_rto=$((rmq_epoch - start_epoch))
echo "    RabbitMQ running nodes: $running"
if [ "$running" != "2" ]; then
  echo "RabbitMQ did not settle at two running nodes" >&2
  exit 1
fi

if [ "$REDIS_MODE" = "cluster" ]; then
  echo "==> waiting for the Redis Cluster to elect a replacement master"
  redis_rto=0
  redis_ok=0
  for _ in $(seq 1 120); do
    info="$(ssm_run "$observer" "
      cd $APP_DIR
      $COMPOSE_DATA --profile redis-cluster exec -T redis-cluster-1 \
        redis-cli -p 7001 cluster info 2>/dev/null
    " "redis cluster post-termination" 60 2>/dev/null || true)"
    state="$(printf '%s\n' "$info" | tr -d '\r' | awk -F: '/^cluster_state:/{print $2}')"
    fail="$(printf '%s\n' "$info" | tr -d '\r' | awk -F: '/^cluster_slots_fail:/{print $2}')"
    if [ "$state" = "ok" ] && [ "$fail" = "0" ]; then
      redis_ok=1
      break
    fi
    sleep 2
  done
  redis_epoch="$(date +%s)"
  redis_rto=$((redis_epoch - start_epoch))
  echo "    cluster_state=$state cluster_slots_fail=$fail"
  if [ "$redis_ok" != "1" ]; then
    echo "Redis Cluster did not recover its slots" >&2
    exit 1
  fi
  echo "    Redis Cluster slot-owner RTO: ${redis_rto}s"
else
  echo "==> Redis Sentinel mode: skipping cluster slot-owner measurement"
fi

echo "==> capturing the surviving topology"
ssm_run "$observer" "
  cd $APP_DIR
  echo '--- patroni'
  $COMPOSE_DATA exec -T patroni patronictl -c /etc/patroni/patroni.yml list 2>/dev/null || true
  echo '--- rabbitmq'
  $COMPOSE_DATA exec -T rabbitmq rabbitmqctl -q eval 'length(nodes()) + 1.'
  if [ \"$REDIS_MODE\" = cluster ]; then
    echo '--- redis cluster'
    $COMPOSE_DATA --profile redis-cluster exec -T redis-cluster-1 \
      redis-cli -p 7001 cluster nodes 2>/dev/null || true
  fi
" "termination topology" 120

cat <<EOF

Instance termination drill measured:
  terminated node:       ${NODE_NAMES[$target]} (${NODE_IPS[$target]})
  EC2 state:             terminated
  PostgreSQL write RTO:  ${db_rto}s
  API readiness RTO:     ${api_rto}s
  RabbitMQ quorum RTO:   ${rmq_rto}s
  Redis slot-owner RTO:  ${redis_rto}s
  surviving nodes:       ${NODE_NAMES[$observer]}, ${NODE_NAMES[$survivor]}
  surviving quorum:      2/3 RabbitMQ, 2/3 API, 2/3 etcd/Patroni
EOF

DRILL_DONE=1

echo
echo "Instance termination drill passed. Rebuild ${NODE_NAMES[$target]} before"
echo "running any three-node assertion or another drill."
