#!/usr/bin/env bash
# Form and verify the optional six-node Redis Cluster (3 masters, 3 replicas).
#
# Called on node1 by deploy.sh after every node has started its two local Redis
# cluster processes. Safe to rerun: an existing healthy cluster is left alone.

set -euo pipefail

APP_DIR="${APP_DIR:-/home/ec2-user/app}"
COMPOSE=(docker compose -f "$APP_DIR/docker-compose.ha-data.yml")

# deploy.sh sources the app .env before invoking this script, but shell
# variables are not exported to a child process. Load the file directly when
# the topology variables are absent (for example when running this script by
# hand on a node).
if [ -z "${NODE1_IP:-}" ] && [ -f "$APP_DIR/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$APP_DIR/.env"
  set +a
fi
NODE1_IP="${NODE1_IP:?NODE1_IP is required}"
NODE2_IP="${NODE2_IP:?NODE2_IP is required}"
NODE3_IP="${NODE3_IP:?NODE3_IP is required}"

cluster_info() {
  "${COMPOSE[@]}" exec -T redis-cluster-1 \
    redis-cli -p 7001 cluster info 2>/dev/null | tr -d '\r' || true
}

state="$(cluster_info | awk -F: '/^cluster_state:/{print $2}')"
if [ "$state" = "ok" ]; then
  echo "Redis Cluster already healthy"
else
  echo "forming Redis Cluster across three nodes"
  # Masters: node1:7001, node2:7001, node3:7001. Replicas are deliberately
  # listed cross-node so each master's replica lives in a different AZ:
  # node2:7002 -> node1:7001, node3:7002 -> node2:7001, node1:7002 -> node3:7001.
  # Listing node1:7002 first would put node1's replica on node1 and leave the
  # cluster without AZ-level failover capacity.
  "${COMPOSE[@]}" exec -T redis-cluster-1 \
    redis-cli --cluster create \
      "$NODE1_IP:7001" "$NODE2_IP:7001" "$NODE3_IP:7001" \
      "$NODE2_IP:7002" "$NODE3_IP:7002" "$NODE1_IP:7002" \
      --cluster-replicas 1 --cluster-yes
fi

for _ in $(seq 1 120); do
  info="$(cluster_info)"
  state="$(printf '%s\n' "$info" | awk -F: '/^cluster_state:/{print $2}')"
  known="$(printf '%s\n' "$info" | awk -F: '/^cluster_known_nodes:/{print $2}')"
  if [ "$state" = "ok" ] && [ "$known" = "6" ]; then
    break
  fi
  sleep 2
done

if [ "$state" != "ok" ] || [ "$known" != "6" ]; then
  echo "Redis Cluster did not converge (state=$state known=$known)" >&2
  cluster_info >&2
  "${COMPOSE[@]}" exec -T redis-cluster-1 redis-cli -p 7001 cluster nodes >&2 || true
  exit 1
fi

masters="$("${COMPOSE[@]}" exec -T redis-cluster-1 \
  redis-cli -p 7001 cluster nodes | awk '$3 ~ /master/ {count++} END {print count+0}')"
echo "Redis Cluster healthy: 6 nodes, ${masters} masters"
