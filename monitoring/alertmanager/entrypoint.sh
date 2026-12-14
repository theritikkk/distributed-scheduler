#!/bin/sh
# Render the Alertmanager config from environment variables at container start.
#
# Alertmanager has no --config.expand-env flag and does not interpolate
# environment variables in its config file. The repository keeps a template with
# ${...} placeholders; this entrypoint substitutes them into /tmp before exec.
set -eu

template="${ALERTMANAGER_TEMPLATE:-/etc/alertmanager/alertmanager.yml.tmpl}"
rendered="${ALERTMANAGER_CONFIG:-/tmp/alertmanager.yml}"

: "${PAGERDUTY_ROUTING_KEY:=disabled}"
: "${SLACK_WEBHOOK_URL:=http://127.0.0.1:9099/slack}"
: "${SLACK_CHANNEL:=#alerts}"
: "${ALERTMANAGER_DEFAULT_WEBHOOK:=http://127.0.0.1:9099/alerts}"

# Escape characters sed treats specially in the replacement text.
escape() {
  printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'
}

sed \
  -e "s|\${PAGERDUTY_ROUTING_KEY}|$(escape "$PAGERDUTY_ROUTING_KEY")|g" \
  -e "s|\${SLACK_WEBHOOK_URL}|$(escape "$SLACK_WEBHOOK_URL")|g" \
  -e "s|\${SLACK_CHANNEL}|$(escape "$SLACK_CHANNEL")|g" \
  -e "s|\${ALERTMANAGER_DEFAULT_WEBHOOK}|$(escape "$ALERTMANAGER_DEFAULT_WEBHOOK")|g" \
  "$template" > "$rendered"

exec /bin/alertmanager "$@"
