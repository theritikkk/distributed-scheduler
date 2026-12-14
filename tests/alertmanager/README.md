# Alertmanager routing harness

Renders `monitoring/alertmanager/alertmanager.yml` with test values and uses
`amtool` to validate the config and routing table. It does not send a real page.

```bash
./tests/alertmanager/run.sh
```

## What is asserted

1. `amtool check-config` accepts the rendered config.
2. `severity="critical"` routes to the `pagerduty` receiver.
3. `severity="warning"` routes to the `slack` receiver.
4. Any other severity routes to the `default` webhook receiver.

The production container renders this template at start with
`monitoring/alertmanager/entrypoint.sh`; Alertmanager does not expand environment
variables itself. Set `PAGERDUTY_ROUTING_KEY`, `SLACK_WEBHOOK_URL`,
`SLACK_CHANNEL`, and `ALERTMANAGER_DEFAULT_WEBHOOK` in the environment before
starting Alertmanager.

For a real pager test, use a PagerDuty test service or a low-urgency escalation
policy, fire a synthetic alert with `amtool alert add`, and confirm both the
notification and the resolved notification. That step requires a real routing
key and is intentionally not automated here.
