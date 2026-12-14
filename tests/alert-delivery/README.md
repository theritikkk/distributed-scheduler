# Alert delivery test

This harness verifies that Alertmanager actually sends notifications, not just
that the routing table selects a receiver.

```bash
./tests/alert-delivery/run.sh
make alert-delivery-test
```

The default run:

1. Starts a local receipt sink for Slack and default-webhook payloads.
2. Starts Alertmanager with the production template rendered for the test.
3. Fires one critical, one warning, and one info alert through the v2 API.
4. Sends the critical alert to the **real PagerDuty Events API v2** using a
   generated 32-character routing key.
5. Asserts the PagerDuty event was accepted with HTTP 202 and that the Slack
   and default payloads, including the resolved notification, reached the sink.

A generated PagerDuty key is valid for the Events API but is not attached to a
PagerDuty service, so it proves the outbound request and response path without
paging a person. Set `PAGERDUTY_ROUTING_KEY` to a real integration key to page a
real service:

```bash
PAGERDUTY_ROUTING_KEY=<real-key> \
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/... \
./tests/alert-delivery/run.sh
```

`SLACK_WEBHOOK_URL` can also be any Slack-compatible HTTPS receiver. The
`tests/alertmanager/run.sh` harness remains the fast config/route test; this
one is the delivery test.

## What is asserted

- Alertmanager's PagerDuty notifier reaches `events.pagerduty.com` and receives
  HTTP 202 for a critical alert.
- The Slack notifier posts the expected title/text to the configured webhook.
- The default webhook receives the info alert.
- Resolved notifications are sent for alerts with an `endsAt` in the past.
- A critical alert does not also go to Slack for the same alert group.

The test needs Docker and outbound HTTPS access to PagerDuty. It does not need
a PagerDuty or Slack account unless you supply real credentials.
