#!/usr/bin/env bash
# Validate Alertmanager routing without sending a real page.
#
# Renders the production config with test values, checks it with amtool, then
# asserts that critical routes to PagerDuty, warning routes to Slack, and any
# other severity falls back to the default webhook.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
IMAGE="prom/alertmanager:v0.27.0"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/alertmanager-test.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT

command -v docker >/dev/null 2>&1 || {
  echo "docker is required" >&2
  exit 1
}
docker info >/dev/null 2>&1 || {
  echo "docker daemon is not running" >&2
  exit 1
}

# Single quotes are intentional: these are literal config placeholders, not
# shell expansions.
# shellcheck disable=SC2016
sed \
  -e 's|${PAGERDUTY_ROUTING_KEY}|test-pagerduty-key|g' \
  -e 's|${SLACK_WEBHOOK_URL}|https://hooks.slack.test/services/test|g' \
  -e 's|${SLACK_CHANNEL}|#alerts-test|g' \
  -e 's|${ALERTMANAGER_DEFAULT_WEBHOOK}|http://127.0.0.1:9099/alerts|g' \
  "$ROOT/monitoring/alertmanager/alertmanager.yml" > "$TMP/alertmanager.yml"

# The official images use prometheus/alertmanager as their entrypoint, so
# promtool/amtool must be selected explicitly instead of passed as arguments.
echo "==> validating the rendered Alertmanager config"
docker run --rm --entrypoint /bin/amtool -v "$TMP:/cfg:ro" "$IMAGE" \
  check-config /cfg/alertmanager.yml

route_for() {
  docker run --rm --entrypoint /bin/amtool -v "$TMP:/cfg:ro" "$IMAGE" \
    config routes test --config.file=/cfg/alertmanager.yml "$@"
}

echo "==> critical alert must route to pagerduty"
critical="$(route_for severity=critical alertname=TestCritical)"
printf '%s\n' "$critical" | sed 's/^/    /'
if ! grep -q 'pagerduty' <<<"$critical"; then
  echo "critical alert did not route to pagerduty" >&2
  exit 1
fi

echo "==> warning alert must route to slack"
warning="$(route_for severity=warning alertname=TestWarning)"
printf '%s\n' "$warning" | sed 's/^/    /'
if ! grep -q 'slack' <<<"$warning"; then
  echo "warning alert did not route to slack" >&2
  exit 1
fi

echo "==> unclassified alert must fall back to the default webhook"
fallback="$(route_for severity=info alertname=TestInfo)"
printf '%s\n' "$fallback" | sed 's/^/    /'
if ! grep -q 'default' <<<"$fallback"; then
  echo "unclassified alert did not route to the default receiver" >&2
  exit 1
fi

echo
echo "Alertmanager routing passed: critical -> pagerduty, warning -> slack, other -> default."
