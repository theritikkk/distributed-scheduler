#!/usr/bin/env bash
# End-to-end Alertmanager delivery test.
#
#   ./tests/alert-delivery/run.sh
#   SLACK_WEBHOOK_URL=https://webhook.site/<uuid> ./tests/alert-delivery/run.sh
#   PAGERDUTY_ROUTING_KEY=<real-key> SLACK_WEBHOOK_URL=<real-hook> ./tests/alert-delivery/run.sh
#
# The default run sends a critical alert to the real PagerDuty Events API v2
# with a generated 32-character test routing key, and sends warning/info alerts
# to a local sink. PagerDuty accepts and deduplicates the event (HTTP 202), but
# a generated key is not attached to a PagerDuty service, so no human is paged.
# Set PAGERDUTY_ROUTING_KEY to a real integration key to page a real service.
#
# Set SLACK_WEBHOOK_URL to a real Slack incoming webhook (or any Slack-compatible
# receiver) to send the Slack payload to that endpoint instead of the sink.
# The test asserts the local sink receipts and the Alertmanager delivery logs.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
IMAGE="prom/alertmanager:v0.27.0"
AM_PORT="${AM_PORT:-19093}"
SINK_PORT="${SINK_PORT:-19099}"
SINK_BIND="${SINK_BIND:-0.0.0.0}"
SINK_HOST="${SINK_HOST:-127.0.0.1}"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/alert-delivery.XXXXXX")"
CONTAINER="scheduler-alert-delivery-$$"
SINK_PID=""
KEEP="${KEEP:-0}"

cleanup() {
  if [ -n "$SINK_PID" ]; then
    kill "$SINK_PID" >/dev/null 2>&1 || true
    wait "$SINK_PID" >/dev/null 2>&1 || true
  fi
  if [ "$KEEP" != "1" ]; then
    docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  fi
  rm -rf "$TMP"
}
trap cleanup EXIT

command -v docker >/dev/null 2>&1 || {
  echo "docker is required" >&2
  exit 1
}
docker info >/dev/null 2>&1 || {
  echo "docker daemon is not running" >&2
  exit 1
}
command -v curl >/dev/null 2>&1 || {
  echo "curl is required" >&2
  exit 1
}

# PagerDuty routing keys are 32 characters. A generated key exercises the real
# Events API without requiring an account; it is not linked to a service.
PD_KEY="${PAGERDUTY_ROUTING_KEY:-$(openssl rand -hex 16)}"
if [ "${#PD_KEY}" -ne 32 ]; then
  echo "PAGERDUTY_ROUTING_KEY must be 32 characters (got ${#PD_KEY})" >&2
  exit 1
fi

SLACK_URL="${SLACK_WEBHOOK_URL:-http://host.docker.internal:$SINK_PORT/slack}"
DEFAULT_URL="${ALERTMANAGER_DEFAULT_WEBHOOK:-http://host.docker.internal:$SINK_PORT/alerts}"
SLACK_CHANNEL="${SLACK_CHANNEL:-#alerts-test}"

# An external Slack-compatible receiver can be inspected if it exposes a JSON
# request log. webhook.site is the receiver used by the live lab test.
webhook_site_inspect() {
  local url="${1%%\?*}"
  case "$url" in
    https://webhook.site/token/*) printf '%s\n' "$url" ;;
    https://webhook.site/*)
      local token="${url##*/}"
      if [ -n "$token" ]; then
        printf 'https://webhook.site/token/%s/requests\n' "$token"
      fi
      ;;
  esac
}
SLACK_INSPECT="${SLACK_INSPECT_URL:-$(webhook_site_inspect "$SLACK_URL")}"
DEFAULT_INSPECT="${DEFAULT_INSPECT_URL:-$(webhook_site_inspect "$DEFAULT_URL")}"

# Use a short group wait so the test completes quickly.
# shellcheck disable=SC2016
sed \
  -e "s|\${PAGERDUTY_ROUTING_KEY}|$PD_KEY|g" \
  -e "s|\${SLACK_WEBHOOK_URL}|$SLACK_URL|g" \
  -e "s|\${SLACK_CHANNEL}|$SLACK_CHANNEL|g" \
  -e "s|\${ALERTMANAGER_DEFAULT_WEBHOOK}|$DEFAULT_URL|g" \
  -e 's|group_wait: 30s|group_wait: 1s|' \
  -e 's|group_interval: 5m|group_interval: 1s|' \
  -e 's|repeat_interval: 4h|repeat_interval: 1h|' \
  "$ROOT/monitoring/alertmanager/alertmanager.yml" > "$TMP/alertmanager.yml"

echo "==> starting the local receipt sink"
python3 "$HERE/sink.py" --host "$SINK_BIND" --port "$SINK_PORT" >"$TMP/sink.log" 2>&1 &
SINK_PID=$!
for _ in $(seq 1 50); do
  if curl -fsS "http://$SINK_HOST:$SINK_PORT/receipts" >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done
curl -fsS "http://$SINK_HOST:$SINK_PORT/receipts" >/dev/null

echo "==> starting Alertmanager"
docker run -d --name "$CONTAINER" \
  -p "127.0.0.1:$AM_PORT:9093" \
  --add-host=host.docker.internal:host-gateway \
  -v "$TMP/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro" \
  "$IMAGE" --config.file=/etc/alertmanager/alertmanager.yml --log.level=debug >/dev/null

for _ in $(seq 1 100); do
  if curl -fsS "http://127.0.0.1:$AM_PORT/-/ready" >/dev/null 2>&1; then
    break
  fi
  sleep 0.2
done
curl -fsS "http://127.0.0.1:$AM_PORT/-/ready" >/dev/null

echo "==> firing critical, warning, and info alerts"
now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
ends="$(date -u -v+15S +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date -u -d '+15 seconds' +%Y-%m-%dT%H:%M:%SZ)"
cat >"$TMP/alerts.json" <<JSON
[
  {
    "labels": {"alertname": "DeliveryTestCritical", "severity": "critical", "instance": "lab", "job": "delivery-test"},
    "annotations": {"summary": "Critical delivery test", "description": "Critical alert from tests/alert-delivery/run.sh"},
    "startsAt": "$now",
    "endsAt": "$ends"
  },
  {
    "labels": {"alertname": "DeliveryTestWarning", "severity": "warning", "instance": "lab", "job": "delivery-test"},
    "annotations": {"summary": "Warning delivery test", "description": "Warning alert from tests/alert-delivery/run.sh"},
    "startsAt": "$now",
    "endsAt": "$ends"
  },
  {
    "labels": {"alertname": "DeliveryTestInfo", "severity": "info", "instance": "lab", "job": "delivery-test"},
    "annotations": {"summary": "Info delivery test", "description": "Info alert from tests/alert-delivery/run.sh"},
    "startsAt": "$now",
    "endsAt": "$ends"
  }
]
JSON
curl -fsS -X POST "http://127.0.0.1:$AM_PORT/api/v2/alerts" \
  -H 'Content-Type: application/json' \
  --data-binary "@$TMP/alerts.json" >/dev/null

echo "==> waiting for notifications and the resolved lifecycle"
# The assert helper polls both the local sink and any external inspection API,
# and waits for the resolved notification after the 15-second alert window.
python3 "$HERE/assert.py" \
  --local-sink "http://$SINK_HOST:$SINK_PORT/receipts" \
  --slack-inspect "$SLACK_INSPECT" \
  --default-inspect "$DEFAULT_INSPECT" \
  --timeout 45

echo "==> checking the real PagerDuty Events API delivery"
# PagerDuty occasionally needs a retry from this network; the notifier can take
# ~15s before the successful attempt is logged.
pd_ok=0
for _ in $(seq 1 45); do
  docker logs "$CONTAINER" >"$TMP/alertmanager.log" 2>&1 || true
  grep -E 'PagerDuty|pagerduty|Notify' "$TMP/alertmanager.log" >"$TMP/alertmanager-notify.log" || true
  if grep -qE 'integration=pagerduty.*Notify success|integration=pagerduty.*status=202' "$TMP/alertmanager-notify.log"; then
    pd_ok=1
    break
  fi
  sleep 1
done
if [ "$pd_ok" != "1" ]; then
  echo "PagerDuty did not accept the event (expected HTTP 202). Alertmanager log:" >&2
  tail -80 "$TMP/alertmanager-notify.log" >&2 || true
  echo "Set PAGERDUTY_ROUTING_KEY to a real integration key, or inspect outbound access." >&2
  exit 1
fi

echo "    PagerDuty accepted the critical event with HTTP 202"
echo "    Slack and default payloads reached the sink"
echo
echo "Alert delivery passed."
echo "  PagerDuty: real Events API v2 endpoint (generated test key unless PAGERDUTY_ROUTING_KEY was supplied)"
echo "  Slack:     ${SLACK_URL%%\?*} (set SLACK_WEBHOOK_URL to a real workspace hook to page a channel)"
if [ -n "$SLACK_INSPECT" ]; then
  echo "  Slack receipts: $SLACK_INSPECT"
fi
