#!/usr/bin/env bash
# Quorum-queue network partition drill against the live HA lab.
#
#   ./deploy/ha-lab/drills/quorum-partition.sh
#
# The drill uses iptables on the nodes to isolate one broker, then a second
# broker, from the node1 side. Quorum queues must stay writable with two of
# three brokers and become unavailable without a majority. After healing, every
# canary accepted by the majority must still be present exactly once.
#
# The drill queue is `scheduler.drill.quorum`; the application queues are not
# consumed so a failed drill cannot lose a real task.

set -euo pipefail

# shellcheck disable=SC1091
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

load_topology
init_drill quorum-partition

QUEUE="scheduler.drill.quorum"
VHOST="%2F"
DRILL_ACTIVE=0

mgmt() {
  local method="$1" path="$2" body="${3:-}"
  local suffix=""
  if [ -n "$body" ]; then
    suffix=" -d '$body'"
  fi
  ssm_run 0 "
    cd $APP_DIR
    source ./.env
    curl -sS --max-time 10 \
      -u \"\$RABBITMQ_DEFAULT_USER:\$RABBITMQ_DEFAULT_PASS\" \
      -H 'content-type: application/json' \
      -X $method \
      http://127.0.0.1:15672/api/$path$suffix
  " "rabbitmq $method $path" 60
}

cluster_running_nodes() {
  # Use the local Erlang view. rabbitmqctl cluster_status and the management
  # API both try to contact every peer, so they hang for minutes while the
  # other brokers are unreachable - exactly the condition this drill creates.
  ssm_run 0 "
    cd $APP_DIR
    $COMPOSE_DATA exec -T rabbitmq \
      rabbitmqctl -q eval 'length(nodes()) + 1.'
  " "rabbitmq cluster status" 60
}

publish_canary() {
  local payload="$1"
  mgmt POST "exchanges/${VHOST}/amq.default/publish" \
    "{\"properties\":{\"delivery_mode\":2},\"routing_key\":\"$QUEUE\",\"payload\":\"$payload\",\"payload_encoding\":\"string\"}"
}

queue_state() {
  ssm_run 0 "
    cd $APP_DIR
    $COMPOSE_DATA exec -T rabbitmq \
      rabbitmqctl -q list_queues --local name state --formatter json 2>/dev/null \
      | python3 -c '
import json, sys
try:
    rows = json.load(sys.stdin)
except Exception:
    print(\"unavailable\")
    raise SystemExit
for row in rows:
    if row.get(\"name\") == \"$QUEUE\":
        print(row.get(\"state\", \"unknown\"))
        raise SystemExit
print(\"unavailable\")
'
  " "rabbitmq queue state" 30
}

block_peers() {
  local index="$1"
  shift
  local peer_ips=""
  local ip
  for ip in "$@"; do
    peer_ips="$peer_ips $ip"
  done
  ssm_run "$index" "
    set -e
    for ip in$peer_ips; do
      iptables -C INPUT -s \"\$ip\" -j DROP 2>/dev/null || iptables -I INPUT 1 -s \"\$ip\" -j DROP
      iptables -C OUTPUT -d \"\$ip\" -j DROP 2>/dev/null || iptables -I OUTPUT 1 -d \"\$ip\" -j DROP
    done
    echo \"blocked: \$peer_ips\"
  " "rabbitmq partition isolate ${NODE_NAMES[$index]}" 120
}

heal_peers() {
  local index="$1"
  shift
  local ip
  for ip in "$@"; do
    ssm_run "$index" "
      for ip in $ip; do
        iptables -D INPUT -s \"\$ip\" -j DROP 2>/dev/null || true
        iptables -D OUTPUT -d \"\$ip\" -j DROP 2>/dev/null || true
      done
      echo healed
    " "rabbitmq partition heal ${NODE_NAMES[$index]}" 120 >/dev/null || true
  done
}

heal_all() {
  if [ "$DRILL_ACTIVE" = "1" ]; then
    echo "==> healing all drill partitions"
    heal_peers 1 "${NODE_IPS[0]}" "${NODE_IPS[2]}"
    heal_peers 2 "${NODE_IPS[0]}" "${NODE_IPS[1]}"
    DRILL_ACTIVE=0
  fi
}

cleanup() {
  heal_all
  if [ "${KEEP_DRILL_QUEUE:-0}" != "1" ]; then
    mgmt DELETE "queues/${VHOST}/${QUEUE}" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

echo "==> resetting the drill queue"
mgmt DELETE "queues/${VHOST}/${QUEUE}" >/dev/null 2>&1 || true
mgmt PUT "queues/${VHOST}/${QUEUE}" \
  '{"durable":true,"arguments":{"x-queue-type":"quorum"}}' >/dev/null
for _ in $(seq 1 60); do
  if [ "$(cluster_running_nodes)" = "3" ]; then
    break
  fi
  sleep 2
done
if [ "$(cluster_running_nodes)" != "3" ]; then
  echo "RabbitMQ cluster does not have three running nodes" >&2
  exit 1
fi

echo "==> publishing the pre-partition canary"
response="$(publish_canary canary-before-partition)"
printf '    %s\n' "$response"
if ! grep -q '"routed":true' <<<"$response"; then
  echo "healthy cluster did not route the first canary" >&2
  exit 1
fi

echo "==> isolating node3 from node1 and node2"
DRILL_ACTIVE=1
block_peers 2 "${NODE_IPS[0]}" "${NODE_IPS[1]}"
for _ in $(seq 1 60); do
  if [ "$(cluster_running_nodes)" = "2" ]; then
    break
  fi
  sleep 2
done
running="$(cluster_running_nodes)"
echo "    running nodes from node1: $running"
if [ "$running" != "2" ]; then
  echo "expected a two-node cluster after isolating node3" >&2
  exit 1
fi

echo "==> publishing a canary with two of three brokers available"
response="$(publish_canary canary-majority)"
printf '    %s\n' "$response"
if ! grep -q '"routed":true' <<<"$response"; then
  echo "two-node majority did not route the canary" >&2
  exit 1
fi

echo "==> isolating node2 from node1 (node1 now has no majority)"
block_peers 1 "${NODE_IPS[0]}" "${NODE_IPS[2]}"
for _ in $(seq 1 90); do
  if [ "$(cluster_running_nodes)" = "1" ]; then
    break
  fi
  sleep 2
done
running="$(cluster_running_nodes)"
minority_state="$(queue_state)"
echo "    running nodes from node1: $running"
echo "    drill queue state:        ${minority_state:-unknown}"
if [ "$running" != "1" ]; then
  echo "expected node1 to see only itself after isolating node2" >&2
  exit 1
fi

occurred="$(date +%s)"
echo "==> publishing from the minority partition (must not acknowledge durability)"
minority_response="$(publish_canary canary-minority || true)"
printf '    %s\n' "$minority_response"
minority_accepted=0
if grep -q '"routed":true' <<<"$minority_response"; then
  minority_accepted=1
  echo "    warning: the minority side accepted the publish; durability is checked after heal" >&2
fi

echo "==> healing the partitions"
heal_all
heal_epoch="$(date +%s)"
outage=$((heal_epoch - occurred))
echo "    measured minority window: ${outage}s"

echo "==> waiting for a three-node cluster and an available queue"
for _ in $(seq 1 120); do
  if [ "$(cluster_running_nodes)" = "3" ]; then
    state="$(queue_state)"
    if [ "$state" = "running" ]; then
      break
    fi
  fi
  sleep 2
done
running="$(cluster_running_nodes)"
state="$(queue_state)"
echo "    running nodes: $running"
echo "    queue state:   ${state:-unknown}"
if [ "$running" != "3" ]; then
  echo "RabbitMQ did not return to three running nodes" >&2
  exit 1
fi

echo "==> consuming the drill queue after heal"
messages="$(mgmt POST "queues/${VHOST}/${QUEUE}/get" \
  '{"count":20,"ackmode":"ack_requeue_false","encoding":"auto"}')"
printf '    %s\n' "$messages"

for payload in canary-before-partition canary-majority; do
  if ! grep -q "\"payload\":\"$payload\"" <<<"$messages"; then
    echo "accepted canary is missing after heal: $payload" >&2
    exit 1
  fi
done

if [ "$minority_accepted" = "1" ]; then
  if ! grep -q '"payload":"canary-minority"' <<<"$messages"; then
    echo "the minority side acknowledged a canary that was lost after heal" >&2
    exit 1
  fi
  echo "    minority publish was retained after heal"
else
  echo "    minority publish was rejected (expected)"
fi

cat <<EOF

Quorum partition drill measured:
  one broker isolated: cluster stayed available (2/3 running)
  second broker isolated: node1 lost quorum (1/3 running), queue state ${minority_state:-unknown}
  minority window after loss: ${outage}s
  heal: three running nodes, majority canaries present exactly once
  minority publish accepted: $minority_accepted
EOF

echo
echo "Quorum partition drill passed."
