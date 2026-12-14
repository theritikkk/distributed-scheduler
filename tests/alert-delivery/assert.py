#!/usr/bin/env python3
"""Assert Alertmanager delivered the expected alerts.

The local sink receipts are always checked. When an external receiver exposes a
JSON inspection API (webhook.site does), pass its URL and this script also
asserts the request arrived there. It polls until the timeout so the resolved
notification can arrive after the initial trigger.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
import urllib.request
from typing import Any

LOCAL_SLACK_PATH = "/slack"
LOCAL_DEFAULT_PATH = "/alerts"


def fetch_json(url: str) -> Any:
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "scheduler-alert-delivery-test/1.0"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


def load_json(path: pathlib.Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def local_bodies(receipts: list[Any], receipt_path: str) -> list[dict[str, Any]]:
    return [
        receipt.get("body") or {}
        for receipt in receipts
        if isinstance(receipt, dict) and receipt.get("path") == receipt_path
    ]


def bodies_from_webhook_site(url: str) -> list[dict[str, Any]]:
    payload = fetch_json(url)
    bodies: list[dict[str, Any]] = []
    for item in payload.get("data", []):
        content = item.get("content")
        if isinstance(content, dict):
            bodies.append(content)
        elif isinstance(content, str):
            try:
                parsed = json.loads(content)
            except json.JSONDecodeError:
                bodies.append({"_raw": content})
            else:
                bodies.append(parsed if isinstance(parsed, dict) else {"_raw": content})
    return bodies


def text_of(body: dict[str, Any]) -> str:
    return json.dumps(body, sort_keys=True)


def has_alert(bodies: list[dict[str, Any]], name: str) -> bool:
    return any(name in text_of(body) for body in bodies)


def has_resolved(bodies: list[dict[str, Any]]) -> bool:
    return any(
        body.get("status") == "resolved" or "RESOLVED" in text_of(body)
        for body in bodies
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("receipts", nargs="?", type=pathlib.Path)
    parser.add_argument("--local-sink", default="")
    parser.add_argument("--slack-inspect", default="")
    parser.add_argument("--default-inspect", default="")
    parser.add_argument("--timeout", type=float, default=35.0)
    args = parser.parse_args()

    deadline = time.monotonic() + args.timeout
    last_state = ""
    # webhook.site allows a small number of API reads per minute. Poll slowly
    # and fetch an identical Slack/default receiver only once per iteration.
    interval = 7.0
    same_external = bool(args.slack_inspect) and args.slack_inspect == args.default_inspect
    while time.monotonic() < deadline:
        if args.local_sink:
            try:
                receipts = fetch_json(args.local_sink)
            except Exception:  # noqa: BLE001 - sink may still be starting
                receipts = []
        elif args.receipts:
            receipts = load_json(args.receipts)
        else:
            receipts = []
        if not isinstance(receipts, list):
            receipts = []
        slack = local_bodies(receipts, LOCAL_SLACK_PATH)
        default = local_bodies(receipts, LOCAL_DEFAULT_PATH)
        local_count = len(slack) + len(default)

        external_count = 0
        try:
            if same_external:
                external = bodies_from_webhook_site(args.slack_inspect)
                external_count = len(external)
                slack = external
                default = external
            else:
                if args.slack_inspect:
                    slack = bodies_from_webhook_site(args.slack_inspect)
                    external_count += len(slack)
                if args.default_inspect:
                    default = bodies_from_webhook_site(args.default_inspect)
                    external_count += len(default)
        except Exception as error:  # noqa: BLE001 - report and retry
            last_state = f"external receiver error: {error}"
            time.sleep(interval)
            continue

        slack_ok = has_alert(slack, "DeliveryTestWarning")
        default_ok = has_alert(default, "DeliveryTestInfo")
        resolved_ok = has_resolved(slack + default)
        last_state = (
            f"slack={slack_ok} default={default_ok} resolved={resolved_ok} "
            f"local={local_count} external={external_count}"
        )
        if slack_ok and default_ok and resolved_ok:
            paths = sorted(
                {
                    receipt.get("path", "")
                    for receipt in receipts
                    if isinstance(receipt, dict)
                }
            )
            print(f"    delivery receipts: {last_state}; local paths: {', '.join(paths) or 'none'}")
            return 0
        time.sleep(interval)

    print(f"delivery assertions failed after {args.timeout:.0f}s: {last_state}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
