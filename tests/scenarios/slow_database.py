"""Slow and unavailable database: the coordinator pauses instead of piling up work.

The coordinator reaches PostgreSQL through a TCP proxy (latency_proxy.py); the
API and workers connect directly. Backpressure runs in enforce mode with a
small database bound (DB_POOL_MAX=4, high 0.75, resume 0.5).

  baseline  120 tasks due over 10 s, no added latency
  slow      120 tasks due over 10 s with 30 ms added to every packet each way
  outage    120 tasks due over 10 s; the proxy drops every connection for 15 s
            in the middle of the run, and a wakeup for every task is pushed
            onto scheduler.due while the database is gone

For each phase: completion time, executions per task, whether the coordinator
entered the paused state and why, and whether its RabbitMQ consumers had to
reconnect (they should not: heartbeats keep running while paused). During the
outage, due messages that fail on the database must be requeued, not acked,
so every task still runs exactly once.
Writes results/slow_database.json.
"""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pika

from harness import (
    DATABASE_URL,
    RABBITMQ_URL,
    Stack,
    metric,
    metrics,
    query,
    queue_depth,
    register,
    request,
    reset,
    save,
)
from latency_proxy import LatencyProxy

PROXY_PORT = 5440


def submit(api, token, n, spread_s, prefix):
    base = time.time() + 2

    def one(i):
        due = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(base + (i % spread_s))) + "Z"
        status, body = request("POST", f"{api}/api/v1/tasks", {
            "task_name": f"{prefix}-{i}", "command_payload": {"command": "true"},
            "schedule_type": "one-time", "next_execution_time": due}, token)
        assert status == 201, body
        return body["id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(one, range(n)))


def outcome(ids):
    total, completed, extra = query(
        "SELECT COUNT(*), COUNT(*) FILTER (WHERE status = 'completed'), "
        "COUNT(*) - COUNT(DISTINCT task_id) FROM task_executions WHERE task_id = ANY(%s::uuid[])",
        (ids,))[0]
    return {"tasks": len(ids), "executions": total, "completed": completed, "extra_executions": extra}


def counter(url, name, **labels):
    return metric(url, name, **labels)


def reconnects(url):
    return sum(v for n, _l, v in metrics(url) if n == "scheduler_consumer_reconnects_total")


def watch(url, ids, timeout):
    """Sample backpressure until every task completed; return a phase summary."""
    started = time.monotonic()
    paused_samples = 0
    max_util = 0.0
    while time.monotonic() - started < timeout:
        state_paused = counter(url, "scheduler_backpressure_state", state="paused")
        util = counter(url, "scheduler_db_pool_utilization")
        max_util = max(max_util, util)
        if state_paused:
            paused_samples += 1
        if outcome(ids)["completed"] == len(ids):
            break
        time.sleep(0.5)
    return {
        **outcome(ids),
        "seconds_to_complete": round(time.monotonic() - started, 1),
        "paused_samples": paused_samples,
        "max_db_pool_utilization": round(max_util, 2),
    }


def main() -> None:
    reset()
    proxy = LatencyProxy(PROXY_PORT, "127.0.0.1", 5432)
    proxied = DATABASE_URL.replace(":5432/", f":{PROXY_PORT}/")
    with Stack("slow-db") as stack:
        api = stack.api(3350)
        url = stack.coordinator(
            "coordinator-1", 9351, DATABASE_URL=proxied, BACKPRESSURE_MODE="enforce",
            DB_POOL_MAX=4, DB_POOL_HIGH_WATERMARK=0.75, DB_POOL_RESUME_WATERMARK=0.5,
            DB_POOL_MAX_WAITERS=1, BACKPRESSURE_POLL_SEC=0.5, REAPER_INTERVAL_SEC=5,
        )
        stack.worker("worker-1", 9352, WORKER_CONCURRENCY=2)
        stack.worker("worker-2", 9353, WORKER_CONCURRENCY=2)
        token = register(api)
        results = {}

        for phase in ("baseline", "slow", "outage"):
            reconnects_before = reconnects(url)
            transitions_before = counter(url, "scheduler_backpressure_transitions_total", to_state="paused")
            errors_before = counter(url, "scheduler_consumer_errors_total", kind="transient")
            proxy.delay = 0.03 if phase == "slow" else 0.0
            phase_started = time.monotonic()
            ids = submit(api, token, 120, 10, phase)
            if phase == "outage":
                time.sleep(6)
                proxy.down = True
                # Wakeups that arrive while the database is gone must fail,
                # be requeued, and run once the database is back.
                connection = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
                channel = connection.channel()
                for task_id in ids:
                    channel.basic_publish("", "scheduler.due", json.dumps({"taskId": task_id}))
                connection.close()
                time.sleep(15)
                summary_during = {"due_depth_during_outage": queue_depth("scheduler.due")}
                proxy.down = False
            summary = watch(url, ids, 600)
            summary["seconds_since_submit"] = round(time.monotonic() - phase_started, 1)
            if phase == "outage":
                summary.update(summary_during)
            summary["entered_paused"] = (
                counter(url, "scheduler_backpressure_transitions_total", to_state="paused")
                - transitions_before
            )
            summary["consumer_reconnects"] = reconnects(url) - reconnects_before
            summary["transient_consumer_errors"] = (
                counter(url, "scheduler_consumer_errors_total", kind="transient") - errors_before
            )
            results[phase] = summary
            proxy.delay = 0.0

        reasons = [
            labels for name, labels, value in metrics(url)
            if name == "scheduler_backpressure_transitions_total" and value
        ]
        results["transition_labels"] = reasons
        save("slow_database", {
            "setup": "coordinator via TCP proxy; DB_POOL_MAX=4, high 0.75, resume 0.5; enforce mode",
            **results,
        })


if __name__ == "__main__":
    main()
