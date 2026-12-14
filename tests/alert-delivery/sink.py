#!/usr/bin/env python3
"""Tiny webhook sink used by the alert-delivery test.

It records the JSON body of every request under a path and returns a response
that Alertmanager accepts. Run it on the host; the Alertmanager container
reaches it through host.docker.internal.
"""

from __future__ import annotations

import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

_lock = threading.Lock()
_receipts: list[dict[str, Any]] = []


class Handler(BaseHTTPRequestHandler):
    server_version = "scheduler-alert-sink/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[sink] {self.address_string()} {fmt % args}", flush=True)

    def _read_json(self) -> Any:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"_raw": raw.decode("utf-8", "replace")}

    def _send(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        if self.path.rstrip("/") in ("/receipts", "/"):
            with _lock:
                body = json.dumps(_receipts, indent=2).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        payload = self._read_json()
        with _lock:
            _receipts.append(
                {
                    "path": path,
                    "headers": {
                        key: value
                        for key, value in self.headers.items()
                        if key.lower() in {"content-type", "user-agent"}
                    },
                    "body": payload,
                }
            )
        if path == "/pagerduty":
            self._send(
                202,
                {
                    "status": "success",
                    "message": "Event processed",
                    "dedup_key": "scheduler-test",
                },
            )
        elif path == "/slack":
            self._send(200, {"ok": True})
        else:
            self._send(200, {"received": True})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=19099)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[sink] listening on http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
