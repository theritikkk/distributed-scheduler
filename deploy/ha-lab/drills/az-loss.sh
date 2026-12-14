#!/usr/bin/env bash
# Simulate the loss of one node / availability zone and verify recovery.
#
#   ./deploy/ha-lab/drills/az-loss.sh
#   TARGET_NODE=node2 ./deploy/ha-lab/drills/az-loss.sh
#   TARGET_NODE=node1 ./deploy/ha-lab/drills/az-loss.sh   # also moves monitoring
#   LOSS_MODE=instance TARGET_NODE=node3 ./deploy/ha-lab/drills/az-loss.sh
#
# LOSS_MODE=containers (default) stops every container on the target node. It
# is fast and tests the data/application planes without touching EC2.
#
# LOSS_MODE=instance stops the EC2 instance with the AWS API. The OS, Docker,
# every container, and all in-memory state disappear at once, and the node is
# unreachable until it is started again. The EBS root volume survives, so this
# is the closest safe analogue to a single-AZ power loss in a one-account lab.
# A true AZ outage also removes the EBS volume and the host; one-time Spot
# instances cannot be stopped by EC2 at all. Use drills/node-termination.sh for
# the real instance-loss path on this lab.

set -euo pipefail

# shellcheck disable=SC1091
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

load_topology

TARGET_NODE="${TARGET_NODE:-node3}"
LOSS_MODE="${LOSS_MODE:-containers}"
case "$TARGET_NODE" in
  node1) target=0 ;;
  node2) target=1 ;;
  node3) target=2 ;;
  *)
    echo "TARGET_NODE must be node1, node2, or node3" >&2
    exit 1
    ;;
esac
case "$LOSS_MODE" in
  containers|instance) ;;
  *)
    echo "LOSS_MODE must be containers or instance" >&2
    exit 1
    ;;
esac

init_drill "az-loss-${LOSS_MODE}-${TARGET_NODE}"

if [ "$LOSS_MODE" = "instance" ]; then
  spot_type="$(aws ec2 describe-spot-instance-requests \
    --region "$REGION" \
    --filters "Name=instance-id,Values=${NODE_IDS[$target]}" \
    --query 'SpotInstanceRequests[0].Type' \
    --output text 2>/dev/null || true)"
  if [ "$spot_type" = "one-time" ]; then
    echo "LOSS_MODE=instance cannot stop ${NODE_NAMES[$target]}: it is a one-time Spot instance." >&2
    echo "Use ./deploy/ha-lab/drills/node-termination.sh for a real instance loss," >&2
    echo "or switch the lab to persistent Spot/On-Demand instances first." >&2
    exit 1
  fi
fi

observer=$(( (target + 1) % 3 ))
survivor=$(( (target + 2) % 3 ))
APP_PROFILE=""
if [ "$target" = "0" ]; then
  APP_PROFILE="--profile monitoring"
fi

instance_state() {
  aws ec2 describe-instances \
    --region "$REGION" \
    --instance-ids "${NODE_IDS[$target]}" \
    --query 'Reservations[0].Instances[0].State.Name' \
    --output text 2>/dev/null || echo unknown
}

wait_instance_state() {
  local wanted="$1" timeout="${2:-300}" deadline state
  deadline=$((SECONDS + timeout))
  while (( SECONDS < deadline )); do
    state="$(instance_state)"
    if [ "$state" = "$wanted" ]; then
      echo "    ${NODE_NAMES[$target]} is $state"
      return 0
    fi
    sleep 5
  done
  echo "timed out waiting for ${NODE_NAMES[$target]} to become $wanted (last: $(instance_state))" >&2
  return 1
}

wait_for_ssm() {
  local timeout="${1:-600}" deadline ping
  deadline=$((SECONDS + timeout))
  while (( SECONDS < deadline )); do
    ping="$(aws ssm describe-instance-information \
      --region "$REGION" \
      --filters "Key=InstanceIds,Values=${NODE_IDS[$target]}" \
      --query 'InstanceInformationList[0].PingStatus' \
      --output text 2>/dev/null || true)"
    if [ "$ping" = "Online" ]; then
      return 0
    fi
    sleep 5
  done
  echo "SSM agent did not come back online on ${NODE_NAMES[$target]}" >&2
  return 1
}

start_services_on_target() {
  ssm_run "$target" "
    cd $APP_DIR
    source ./.env
    case \"\${REDIS_MODE:-sentinel}\" in
      cluster) PROFILE_ARGS='--profile redis-cluster' ;;
      *)       PROFILE_ARGS='--profile sentinel' ;;
    esac
    $COMPOSE_DATA \$PROFILE_ARGS --profile lb up -d
    $COMPOSE_APP $APP_PROFILE up -d
    echo started
  " "az loss restart ${NODE_NAMES[$target]}" 600
}

DRILL_DONE=0
restart_target() {
  if [ "$DRILL_DONE" != "1" ]; then
    echo "==> drill interrupted; restoring ${NODE_NAMES[$target]}" >&2
    if [ "$LOSS_MODE" = "instance" ]; then
      if [ "$(instance_state)" != "running" ]; then
        aws ec2 start-instances --region "$REGION" \
          --instance-ids "${NODE_IDS[$target]}" >/dev/null 2>&1 || true
        wait_instance_state running 600 || true
      fi
      wait_for_ssm 600 || true
    fi
    start_services_on_target >/dev/null 2>&1 || true
  fi
}
trap restart_target EXIT

echo "    mode:     $LOSS_MODE"
echo "    target:   ${NODE_NAMES[$target]} (${NODE_IPS[$target]}, ${NODE_IDS[$target]})"
echo "    observer: ${NODE_NAMES[$observer]}"
echo "    survivor: ${NODE_NAMES[$survivor]}"

echo "==> checking the pre-drill steady state"
for index in 0 1 2; do
  wait_https_ready "https://${NODE_PUBLIC_IPS[$index]}:8443" 120
  echo "    ${NODE_NAMES[$index]} /ready is healthy"
done
running="$(ssm_run "$observer" "
  cd $APP_DIR
  $COMPOSE_DATA exec -T rabbitmq rabbitmqctl -q eval 'length(nodes()) + 1.'
" "rabbitmq pre-drill status" 60)"
echo "    RabbitMQ running nodes: $running"
if [ "$running" != "3" ]; then
  echo "RabbitMQ is not healthy before the drill" >&2
  exit 1
fi

echo "==> injecting the loss on ${NODE_NAMES[$target]} ($LOSS_MODE)"
start_epoch="$(date +%s)"
if [ "$LOSS_MODE" = "instance" ]; then
  aws ec2 stop-instances --region "$REGION" \
    --instance-ids "${NODE_IDS[$target]}" \
    --query 'StoppingInstances[0].{PreviousState:PreviousState.Name,CurrentState:CurrentState.Name}' \
    --output text
  wait_instance_state stopped 300
else
  ssm_run "$target" "
    containers=\$(docker ps -q)
    if [ -n \"\$containers\" ]; then
      docker stop \$containers
    fi
    echo stopped
  " "az loss stop ${NODE_NAMES[$target]}" 300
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
" "az loss wait postgres" 400)"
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
  " "rabbitmq post-loss status" 60 2>/dev/null || echo 0)"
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

if [ "$LOSS_MODE" = "instance" ]; then
  echo "==> starting the EC2 instance again"
  aws ec2 start-instances --region "$REGION" \
    --instance-ids "${NODE_IDS[$target]}" >/dev/null
  wait_instance_state running 300
  wait_for_ssm 600
  echo "    SSM agent is online"
fi

echo "==> restarting services on ${NODE_NAMES[$target]}"
start_services_on_target

echo "==> waiting for the restarted node to rejoin"
wait_https_ready "https://${NODE_PUBLIC_IPS[$target]}:8443" 420
rejoin_epoch="$(date +%s)"
rejoin=$((rejoin_epoch - start_epoch))

echo "==> verifying three RabbitMQ nodes and three HTTPS endpoints"
for _ in $(seq 1 120); do
  running="$(ssm_run "$observer" "
    cd $APP_DIR
    $COMPOSE_DATA exec -T rabbitmq rabbitmqctl -q eval 'length(nodes()) + 1.'
  " "rabbitmq rejoin status" 60 2>/dev/null || echo 0)"
  if [ "$running" = "3" ]; then
    break
  fi
  sleep 3
done
if [ "$running" != "3" ]; then
  echo "RabbitMQ did not return to three running nodes" >&2
  exit 1
fi
for index in 0 1 2; do
  wait_https_ready "https://${NODE_PUBLIC_IPS[$index]}:8443" 240
done

cat <<EOF

AZ loss drill measured:
  mode:                 ${LOSS_MODE}
  lost node:            ${NODE_NAMES[$target]} (${NODE_IPS[$target]})
  PostgreSQL write RTO: ${db_rto}s
  API readiness RTO:    ${api_rto}s
  RabbitMQ quorum RTO:  ${rmq_rto}s
  node rejoin:          ${rejoin}s
  after rejoin:         3 RabbitMQ nodes, 3 healthy HTTPS endpoints
EOF

DRILL_DONE=1

echo
echo "AZ loss drill passed ($LOSS_MODE mode)."
