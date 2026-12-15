"""End-to-end check of a running stack: one command task, one HTTP task and one
missing executable, through the API, the coordinator and a worker.

    python tests/compose-smoke/smoke.py --compose --expect-isolation

With --compose it also checks the worker containers: they run as uid 10001,
commands cannot read the worker's environment, and (with --expect-isolation)
commands run in their own namespaces. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone

SECRET_NAMES = (
    "DATABASE_URL",
    "RABBITMQ_URL",
    "JWT_SECRET",
    "POSTGRES_PASSWORD",
    "HTTP_TASK_SIGNING_SECRET",
)

PROBE_SCRIPT = (
    "printenv; "
    'echo "uid=$(id -u)"; '
    'echo "hostname=$(hostname)"; '
    'cat /proc/1/environ >/dev/null 2>&1 && echo "worker-environ=readable" '
    '|| echo "worker-environ=denied"; '
    'getent hosts postgres >/dev/null 2>&1 && echo "postgres=resolved" '
    '|| echo "postgres=unreachable"; '
    'touch /app/smoke 2>/dev/null && echo "app=writable" || echo "app=read-only"; '
    "exit 0"
)


class SmokeFailure(AssertionError):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailure(message)
    print(f"ok   {message}")


def request(method: str, url: str, body=None, token: str | None = None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, raw.decode(errors="replace")


def wait_for(fn, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = fn()
            if last:
                return last
        except (OSError, urllib.error.URLError) as exc:
            last = exc
        time.sleep(2)
    raise SmokeFailure(f"timed out waiting for {what} (last: {last!r})")


def compose(*args: str) -> str:
    out = subprocess.run(
        ["docker", "compose", *args], capture_output=True, text=True, timeout=60
    )
    if out.returncode != 0:
        raise SmokeFailure(f"docker compose {' '.join(args)} failed: {out.stderr.strip()}")
    return out.stdout


def create(api: str, token: str, name: str, payload: dict) -> str:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    status, body = request(
        "POST",
        f"{api}/api/v1/tasks",
        {
            "task_name": f"smoke {name}",
            "command_payload": payload,
            "schedule_type": "one-time",
            "next_execution_time": now,
        },
        token,
    )
    check(status == 201, f"created the {name} task (HTTP {status})")
    return body["id"]


def finished(api: str, token: str, task_id: str):
    def poll():
        status, body = request("GET", f"{api}/api/v1/tasks/{task_id}/executions", token=token)
        if status != 200:
            return None
        done = [e for e in body["executions"] if e["status"] in ("completed", "failed", "timeout")]
        return done[0] if done else None

    return poll


def run(args: argparse.Namespace) -> None:
    api = args.api.rstrip("/")
    wait_for(lambda: request("GET", f"{api}/health")[0] == 200, args.timeout, "the API")
    print(f"ok   API healthy at {api}")

    status, body = request(
        "POST",
        f"{api}/api/v1/auth/register",
        {"email": f"smoke-{uuid.uuid4()}@example.com", "password": "Smoke1!password"},
    )
    check(status == 201, f"registered a user (HTTP {status})")
    token = body["token"]

    tasks = {
        "command": create(api, token, "command", {"argv": ["sh", "-c", PROBE_SCRIPT]}),
        "missing": create(api, token, "missing", {"command": "smoke_command_that_does_not_exist"}),
    }
    if args.http_url:
        tasks["http"] = create(api, token, "http", {"http": {"url": args.http_url, "method": "GET"}})

    results = {
        name: wait_for(finished(api, token, task_id), args.timeout, f"the {name} task")
        for name, task_id in tasks.items()
    }

    command = results["command"]
    output = command.get("output") or ""
    check(command["status"] == "completed", f"command task completed ({command['status']})")
    check("SCHEDULER_EXECUTION_ID=" in output, "command got its execution id")
    leaked = [name for name in SECRET_NAMES if f"{name}=" in output]
    check(not leaked, f"command environment has no worker secrets (leaked: {leaked})")

    missing = results["missing"]
    check(missing["status"] == "failed", f"missing executable failed ({missing['status']})")
    check(
        "command not found" in (missing.get("error_message") or ""),
        f"missing executable was rejected, not retried ({missing.get('error_message')!r})",
    )
    check(missing.get("attempt") == 1, f"missing executable ran once (attempt {missing.get('attempt')})")

    if "http" in results:
        http = results["http"]
        check(
            http["status"] == "completed",
            f"HTTP task completed ({http['status']}: {http.get('error_message')})",
        )

    if args.compose:
        lines = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        check(lines.get("uid") == "10001", f"command ran as uid 10001 ({lines.get('uid')})")
        check(
            lines.get("worker-environ") == "denied",
            f"command cannot read the worker's environment ({lines.get('worker-environ')})",
        )
        check(
            compose("exec", "-T", args.worker, "id", "-u").strip() == "10001",
            f"{args.worker} runs as uid 10001",
        )
        logs = compose("logs", "--no-color", args.worker)
        if args.expect_isolation:
            check("run in their own namespaces" in logs, f"{args.worker} logged namespace isolation")
            check(lines.get("hostname") == "task", f"command had its own hostname ({lines.get('hostname')})")
            check(lines.get("postgres") == "unreachable", "command could not reach postgres")
            check(lines.get("app") == "read-only", "command saw a read-only filesystem")
            metrics = urllib.request.urlopen(args.worker_metrics, timeout=10).read().decode()
            gauge = [
                m
                for m in metrics.splitlines()
                if m.startswith("scheduler_worker_command_isolation{") and m.endswith(" 1.0")
            ]
            check(
                any('mode="namespaces"' in m for m in gauge),
                f"isolation metric reports namespaces ({gauge})",
            )
        else:
            print("note isolation not required: " + ("namespaces on" if "own namespaces" in logs else "namespaces off"))

    print(json.dumps({name: r["status"] for name, r in results.items()}))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default=os.environ.get("SMOKE_API_URL", "http://localhost:3000"))
    parser.add_argument("--http-url", default=None, help="URL for the HTTP task (GET)")
    parser.add_argument("--compose", action="store_true", help="also inspect the Compose containers")
    parser.add_argument("--worker", default="worker-1")
    parser.add_argument("--worker-metrics", default="http://localhost:9101/metrics")
    parser.add_argument("--expect-isolation", action="store_true")
    parser.add_argument("--timeout", type=float, default=180)
    args = parser.parse_args()
    try:
        run(args)
    except SmokeFailure as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 1
    print("smoke test passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
