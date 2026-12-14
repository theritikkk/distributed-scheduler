#!/usr/bin/env bash
# Measure a Redis master failure on the live HA lab.
#
#   REDIS_MODE=sentinel ./deploy/ha-lab/drills/redis-failover.sh
#   REDIS_MODE=cluster  ./deploy/ha-lab/drills/redis-failover.sh
#
# Sentinel mode kills the current master and waits for Sentinel to promote a
# replica. Cluster mode kills one cluster master and waits for the replica on a
# different node to take over its slots. In both modes the drill measures RTO,
# checks the API through the TLS entry point, restarts the old master, and
# verifies it rejoins.

set -euo pipefail

# shellcheck disable=SC1091
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

load_topology
init_drill redis-failover

MODE="${REDIS_MODE:-}"
if [ -z "$MODE" ]; then
  MODE="$(ssm_run 0 "grep -m1 '^REDIS_MODE=' $APP_DIR/.env | cut -d= -f2" "read REDIS_MODE" 60 2>/dev/null || true)"
fi
MODE="${MODE:-sentinel}"
echo "    mode:    $MODE"

case "$MODE" in
  sentinel) ;;
  cluster) ;;
  *)
    echo "REDIS_MODE must be sentinel or cluster" >&2
    exit 1
    ;;
esac

if ! ssm_run 0 "test -f $APP_DIR/.env" "check app env" 60 >/dev/null; then
  echo "The app is not staged on node1; deploy the lab first." >&2
  exit 1
fi

if [ "$MODE" = "sentinel" ]; then
  echo "==> locating the current Sentinel master"
  address="$(ssm_run 0 "
    cd $APP_DIR
    $COMPOSE_DATA --profile sentinel exec -T redis-sentinel \
      redis-cli -p 26379 sentinel get-master-addr-by-name scheduler
  " "redis sentinel master" 120)"
  master_ip="$(printf '%s\n' "$address" | tr -d '\r' | sed -n '1p')"
  master_port="$(printf '%s\n' "$address" | tr -d '\r' | sed -n '2p')"
  if [ -z "$master_ip" ] || [ -z "$master_port" ]; then
    echo "could not resolve the Sentinel master" >&2
    exit 1
  fi
  master_index="$(node_index_for_ip "$master_ip")"
  echo "    master:  $master_ip:$master_port (${NODE_NAMES[$master_index]})"

  echo "==> killing the Redis master container"
  kill_epoch="$(date +%s)"
  ssm_run "$master_index" "
    cd $APP_DIR
    $COMPOSE_DATA --profile sentinel kill redis
  " "redis kill master" 120

  echo "==> waiting for Sentinel to promote a replica"
  promoted="$(ssm_run 0 "
    cd $APP_DIR
    for _ in \$(seq 1 150); do
      addr=\$($COMPOSE_DATA --profile sentinel exec -T redis-sentinel \
        redis-cli -p 26379 sentinel get-master-addr-by-name scheduler 2>/dev/null | tr -d '\r')
      ip=\$(printf '%s\n' \"\$addr\" | sed -n '1p')
      port=\$(printf '%s\n' \"\$addr\" | sed -n '2p')
      if [ -n \"\$ip\" ] && [ \"\$ip\" != \"$master_ip\" ]; then
        if $COMPOSE_DATA --profile sentinel exec -T redis-sentinel \
            redis-cli -h \"\$ip\" -p \"\$port\" ping 2>/dev/null | grep -qx PONG; then
          echo \"\$ip \$port \$(date +%s)\"
          exit 0
        fi
      fi
      sleep 2
    done
    exit 1
  " "redis wait sentinel promotion" 400)"

  read -r new_ip new_port observed_epoch <<<"$promoted"
  rto=$((observed_epoch - kill_epoch))
  new_index="$(node_index_for_ip "$new_ip")"
  echo "    new:     $new_ip:$new_port (${NODE_NAMES[$new_index]})"
  echo "    RTO:     ${rto}s"

  echo "==> checking Sentinel quorum"
  ssm_run 0 "
    cd $APP_DIR
    $COMPOSE_DATA --profile sentinel exec -T redis-sentinel \
      redis-cli -p 26379 sentinel ckquorum scheduler
  " "redis sentinel quorum" 120

  echo "==> restarting the old master"
  ssm_run "$master_index" "
    cd $APP_DIR
    $COMPOSE_DATA --profile sentinel up -d redis
  " "redis restart old master" 180

  echo "==> waiting for the old master to rejoin as a replica"
  ssm_run "$master_index" "
    cd $APP_DIR
    for _ in \$(seq 1 90); do
      role=\$($COMPOSE_DATA --profile sentinel exec -T redis \
        redis-cli info replication 2>/dev/null | awk -F: '/^role:/{print \$2}' | tr -d '\r')
      if [ \"\$role\" = \"slave\" ]; then
        exit 0
      fi
      sleep 2
    done
    echo \"old master did not rejoin as a replica\" >&2
    exit 1
  " "redis wait replica rejoin" 300

  echo "==> verifying the API through node1 TLS"
  wait_https_ready "https://${NODE_PUBLIC_IPS[0]}:8443" 120
  echo "    https://${NODE_PUBLIC_IPS[0]}:8443/ready is healthy"

  cat <<EOF

Redis Sentinel failover measured:
  old master: $master_ip:$master_port (${NODE_NAMES[$master_index]})
  new master: $new_ip:$new_port (${NODE_NAMES[$new_index]})
  RTO:        ${rto}s
  old master rejoined as a replica; Sentinel quorum OK; API ready.
EOF
else
  echo "==> locating a Redis Cluster master"
  nodes_output="$(ssm_run 0 "
    cd $APP_DIR
    $COMPOSE_DATA --profile redis-cluster exec -T redis-cluster-1 \
      redis-cli -p 7001 cluster nodes
  " "redis cluster nodes" 120)"
  master_addr="$(printf '%s\n' "$nodes_output" | tr -d '\r' \
    | awk '$3 ~ /master/ {print $2; exit}')"
  if [ -z "$master_addr" ]; then
    echo "could not find a cluster master" >&2
    exit 1
  fi
  master_addr="${master_addr%@*}"
  master_ip="${master_addr%:*}"
  master_port="${master_addr##*:}"
  master_index="$(node_index_for_ip "$master_ip")"
  if [ "$master_port" = "7001" ]; then
    service="redis-cluster-1"
  else
    service="redis-cluster-2"
  fi
  # Query a surviving node: if the killed master is node1:7001, node1's
  # redis-cluster-1 container is gone and cannot report cluster health.
  witness_index=$(( (master_index + 1) % 3 ))
  echo "    master:  $master_ip:$master_port (${NODE_NAMES[$master_index]}, $service)"
  echo "    witness: ${NODE_NAMES[$witness_index]}"

  master_id="$(ssm_run "$master_index" "
    cd $APP_DIR
    $COMPOSE_DATA --profile redis-cluster exec -T $service \
      redis-cli -p $master_port cluster myid
  " "redis cluster master id" 60 | tr -d '\r\n')"
  replica_id="$(ssm_run "$witness_index" "
    cd $APP_DIR
    $COMPOSE_DATA --profile redis-cluster exec -T redis-cluster-1 \
      redis-cli -p 7001 cluster nodes \
      | awk '\$4 == \"$master_id\" && \$3 ~ /slave/ {print \$1; exit}'
  " "redis cluster replica id" 60 | tr -d '\r\n')"
  if [ -z "$master_id" ] || [ -z "$replica_id" ]; then
    echo "could not identify the cross-node replica for $master_ip:$master_port" >&2
    exit 1
  fi
  echo "    replica: $replica_id"

  echo "==> killing the cluster master container"
  kill_epoch="$(date +%s)"
  ssm_run "$master_index" "
    cd $APP_DIR
    $COMPOSE_DATA --profile redis-cluster kill $service
  " "redis cluster kill master" 120

  echo "==> waiting for the replica to be promoted"
  promoted="$(ssm_run "$witness_index" "
    cd $APP_DIR
    for _ in \$(seq 1 150); do
      role=\$($COMPOSE_DATA --profile redis-cluster exec -T redis-cluster-1 \
        redis-cli -p 7001 cluster nodes 2>/dev/null \
        | awk '\$1 == \"$replica_id\" && \$3 ~ /master/ {print \$3; exit}')
      if [ -n \"\$role\" ]; then
        echo \"\$(date +%s)\"
        exit 0
      fi
      sleep 2
    done
    exit 1
  " "redis cluster wait failover" 400)"

  observed_epoch="$(printf '%s\n' "$promoted" | tr -d '\r' | tail -1)"
  rto=$((observed_epoch - kill_epoch))
  echo "    RTO:     ${rto}s"

  echo "==> restarting the old master"
  ssm_run "$master_index" "
    cd $APP_DIR
    $COMPOSE_DATA --profile redis-cluster up -d $service
  " "redis cluster restart old master" 180

  echo "==> waiting for all six nodes and the old master to rejoin as a replica"
  ssm_run "$witness_index" "
    cd $APP_DIR
    for _ in \$(seq 1 120); do
      info=\$($COMPOSE_DATA --profile redis-cluster exec -T redis-cluster-1 \
        redis-cli -p 7001 cluster info 2>/dev/null | tr -d '\r')
      state=\$(printf '%s\n' \"\$info\" | awk -F: '/^cluster_state:/{print \$2}')
      known=\$(printf '%s\n' \"\$info\" | awk -F: '/^cluster_known_nodes:/{print \$2}')
      slots=\$(printf '%s\n' \"\$info\" | awk -F: '/^cluster_slots_assigned:/{print \$2}')
      role=\$($COMPOSE_DATA --profile redis-cluster exec -T redis-cluster-1 \
        redis-cli -p 7001 cluster nodes 2>/dev/null \
        | awk '\$1 == \"$master_id\" {print \$3; exit}')
      if [ \"\$state\" = \"ok\" ] && [ \"\$known\" = \"6\" ] && [ \"\$slots\" = \"16384\" ] \
          && printf '%s' \"\$role\" | grep -q 'slave'; then
        exit 0
      fi
      sleep 2
    done
    $COMPOSE_DATA --profile redis-cluster exec -T redis-cluster-1 redis-cli -p 7001 cluster nodes >&2 || true
    exit 1
  " "redis cluster rejoin" 400

  echo "==> verifying the API through node1 TLS"
  wait_https_ready "https://${NODE_PUBLIC_IPS[0]}:8443" 120
  echo "    https://${NODE_PUBLIC_IPS[0]}:8443/ready is healthy"

  cat <<EOF

Redis Cluster failover measured:
  failed master: $master_ip:$master_port (${NODE_NAMES[$master_index]})
  RTO:           ${rto}s
  cluster_state: ok, 16384 slots assigned, 6 nodes after rejoin
  API ready through node1 TLS.
EOF
fi

echo
echo "Redis failover drill passed ($MODE mode)."
