"""Run the scheduler's processes locally for scenario measurements.

No Docker: the API (node dist/index.js), coordinators and workers run as plain
processes against a PostgreSQL, RabbitMQ and (optionally) Redis you already
have. Every scenario script in this directory uses this module; see README.md.

Environment:
    SCENARIO_DATABASE_URL  database to use; it is wiped (TRUNCATE) per scenario
    RABBITMQ_URL           broker; the scheduler queues are purged per scenario
    REDIS_URL              needed by the shared-limit scenario only
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg2

ROOT = Path(__file__).resolve().parents[2]
RESULTS = Path(__file__).resolve().parent / "results"
LOGS = RESULTS / "logs"
QUEUES = (
    "scheduler.due",
    "scheduler.tasks",
    "scheduler.results",
    "scheduler.tasks.dlq",
)

DATABASE_URL = os.environ.get(
    "SCENARIO_DATABASE_URL",
    "postgresql://scheduler:scheduler_secret@localhost:5432/scenarios",
)
RABBITMQ_URL = os.environ.get("RABBITMQ_URL", "amqp://scheduler:scheduler_secret@localhost:5672")
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379")
JWT_SECRET = "scenario-only-jwt-secret-0123456789abcdef"


def base_env(**extra: Any) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", "/tmp"),
        "APP_ENV": "development",
        "NODE_ENV": "development",
        "DATABASE_URL": DATABASE_URL,
        "RABBITMQ_URL": RABBITMQ_URL,
        "JWT_SECRET": JWT_SECRET,
        "LOG_REQUESTS": "false",
        "PYTHONUNBUFFERED": "1",
    }
    env.update({k: str(v) for k, v in extra.items()})
    return env


@dataclass
class Stack:
    """Processes started for one scenario; ``stop()`` ends them all."""

    name: str
    procs: list[tuple[str, subprocess.Popen]] = field(default_factory=list)

    def _start(self, label: str, cmd: list[str], cwd: Path, env: dict[str, str]):
        LOGS.mkdir(parents=True, exist_ok=True)
        log = open(LOGS / f"{self.name}-{label}.log", "w")
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
        )
        self.procs.append((label, proc))
        return proc

    def api(self, port: int, **env: Any) -> str:
        self._start(
            f"api-{port}",
            ["node", "dist/index.js"],
            ROOT / "api-gateway",
            base_env(PORT=port, **env),
        )
        url = f"http://127.0.0.1:{port}"
        wait_http(f"{url}/health")
        return url

    def coordinator(self, label: str, metrics_port: int, **env: Any) -> str:
        self._start(
            label,
            [sys.executable, "main.py"],
            ROOT / "coordinator",
            base_env(COORDINATOR_ID=label, METRICS_PORT=metrics_port, **env),
        )
        url = f"http://127.0.0.1:{metrics_port}/metrics"
        wait_http(url)
        return url

    def worker(self, label: str, metrics_port: int, **env: Any) -> str:
        self._start(
            label,
            [sys.executable, "main.py"],
            ROOT / "worker",
            base_env(WORKER_ID=label, METRICS_PORT=metrics_port, **env),
        )
        url = f"http://127.0.0.1:{metrics_port}/metrics"
        wait_http(url)
        return url

    def stop(self, label: str | None = None) -> None:
        for name, proc in list(self.procs):
            if label is not None and name != label:
                continue
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
            self.procs.remove((name, proc))

    def __enter__(self) -> "Stack":
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()


def wait_http(url: str, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2):
                return
        except urllib.error.HTTPError:
            return
        except Exception as exc:  # noqa: BLE001 - keep polling until the deadline
            last = exc
            time.sleep(0.25)
    raise RuntimeError(f"{url} did not come up: {last}")


_SAMPLE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+([-+0-9.eEinfNa]+)")


def metrics(url: str) -> list[tuple[str, dict[str, str], float]]:
    with urllib.request.urlopen(url, timeout=5) as resp:
        text = resp.read().decode()
    samples = []
    for line in text.splitlines():
        match = _SAMPLE.match(line)
        if not match:
            continue
        name, raw_labels, value = match.groups()
        labels = dict(re.findall(r'(\w+)="([^"]*)"', raw_labels or ""))
        samples.append((name, labels, float(value)))
    return samples


def metric(url: str, name: str, **labels: str) -> float:
    total = 0.0
    for sample_name, sample_labels, value in metrics(url):
        if sample_name == name and all(sample_labels.get(k) == v for k, v in labels.items()):
            total += value
    return total


def request(
    method: str, url: str, body: Any = None, token: str | None = None, timeout: float = 30
) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw) if raw else None
        except json.JSONDecodeError:
            return exc.code, raw.decode(errors="replace")


def register(api: str) -> str:
    status, body = request(
        "POST",
        f"{api}/api/v1/auth/register",
        {"email": f"scenario-{uuid.uuid4()}@example.com", "password": "Scenario1!pass"},
    )
    if status != 201:
        raise RuntimeError(f"register failed: {status} {body}")
    return body["token"]


def connect():
    return psycopg2.connect(DATABASE_URL)


def query(sql: str, params: tuple = ()) -> list[tuple]:
    with connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall() if cur.description else []


def migrate() -> None:
    subprocess.run(
        [sys.executable, "scripts/migrate.py", "--url", DATABASE_URL, "bootstrap"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )


def reset() -> None:
    """Empty the database tables and the scheduler queues."""
    migrate()
    query(
        "TRUNCATE users, workers, outbox, scheduled_events, idempotency_keys "
        "RESTART IDENTITY CASCADE"
    )
    import pika

    connection = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
    try:
        channel = connection.channel()
        for queue in QUEUES:
            try:
                channel.queue_purge(queue)
            except Exception:  # noqa: BLE001 - queue may not exist yet
                channel = connection.channel()
    finally:
        connection.close()


def queue_depth(queue: str) -> int:
    import pika

    connection = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
    try:
        return connection.channel().queue_declare(queue, passive=True).method.message_count
    finally:
        connection.close()


def wait_for(predicate, timeout: float, interval: float = 0.5, what: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise TimeoutError(f"timed out waiting for {what}")


def save(name: str, result: dict[str, Any]) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    result = {"scenario": name, "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **result}
    path = RESULTS / f"{name}.json"
    path.write_text(json.dumps(result, indent=2, sort_keys=False) + "\n")
    print(json.dumps(result, indent=2))
    return path
