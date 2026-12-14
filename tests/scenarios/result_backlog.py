"""Result backlog: due dispatch pauses while results pile up and resumes after they drain.

The coordinator runs with backpressure in enforce mode and a low result
watermark (high 300, low 50). Before it starts, 3,000 synthetic results (stale
leases, so applying each is a cheap no-op) are queued on scheduler.results and
40 real tasks become due. Expected: the coordinator pauses due dispatch
(reason result_depth), keeps draining results, resumes once the queue is below
the low watermark, and then runs all 40 tasks exactly once.
Writes results/result_backlog.json.
"""
from __future__ import annotations

import json
import time
import uuid

import pika

from harness import (
    RABBITMQ_URL,
    Stack,
    metric,
    query,
    queue_depth,
    register,
    request,
    reset,
    save,
)

BACKLOG = 3000
TASKS = 40


def main() -> None:
    reset()
    with Stack("result-backlog") as stack:
        api = stack.api(3320)
        token = register(api)
        due = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        ids = []
        for i in range(TASKS):
            status, body = request("POST", f"{api}/api/v1/tasks", {
                "task_name": f"due-{i}", "command_payload": {"command": "true"},
                "schedule_type": "one-time", "next_execution_time": due}, token)
            assert status == 201, body
            ids.append(body["id"])

        connection = pika.BlockingConnection(pika.URLParameters(RABBITMQ_URL))
        channel = connection.channel()
        for _ in range(BACKLOG):
            channel.basic_publish("", "scheduler.results", json.dumps({
                "taskId": str(uuid.uuid4()), "executionId": str(uuid.uuid4()),
                "leaseId": str(uuid.uuid4()), "status": "completed"}))
        connection.close()
        backlog_start = queue_depth("scheduler.results")

        started = time.monotonic()
        metrics_url = stack.coordinator(
            "coordinator-1", 9321,
            BACKPRESSURE_MODE="enforce", BACKPRESSURE_RESULTS_HIGH=300,
            BACKPRESSURE_RESULTS_LOW=50, BACKPRESSURE_POLL_SEC=0.5,
            BACKPRESSURE_HIGH_CONSECUTIVE=1, BACKPRESSURE_LOW_CONSECUTIVE=2,
        )
        stack.worker("worker-1", 9322, WORKER_CONCURRENCY=2)

        samples = []
        drained_at = None
        first_dispatch_at = None
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            depth = queue_depth("scheduler.results")
            executions = query(
                "SELECT COUNT(*), COUNT(*) FILTER (WHERE status = 'completed') "
                "FROM task_executions WHERE task_id = ANY(%s::uuid[])", (ids,))[0]
            state = {
                s: metric(metrics_url, "scheduler_backpressure_state", state=s)
                for s in ("normal", "paused", "unknown")
            }
            t = round(time.monotonic() - started, 1)
            samples.append({"t": t, "results_depth": depth, "executions": executions[0],
                            "completed": executions[1],
                            "state": max(state, key=state.get)})
            if drained_at is None and depth <= 50:
                drained_at = t
            if first_dispatch_at is None and executions[0] > 0:
                first_dispatch_at = t
            if executions[1] == TASKS:
                break
            time.sleep(0.5)

        duplicates = query(
            "SELECT COUNT(*) FROM (SELECT task_id FROM task_executions "
            "WHERE task_id = ANY(%s::uuid[]) GROUP BY task_id HAVING COUNT(*) > 1) d", (ids,))[0][0]
        transitions = {
            s: metric(metrics_url, "scheduler_backpressure_transitions_total", to_state=s)
            for s in ("paused", "normal")
        }
        save("result_backlog", {
            "settings": "BACKPRESSURE_MODE=enforce, RESULTS_HIGH=300, RESULTS_LOW=50",
            "backlog_at_start": backlog_start,
            "tasks": TASKS,
            "results_below_low_watermark_after_s": drained_at,
            "first_dispatch_after_s": first_dispatch_at,
            "completed": samples[-1]["completed"],
            "tasks_with_duplicate_executions": duplicates,
            "transitions": transitions,
            "samples": samples[:: max(1, len(samples) // 25)],
        })


if __name__ == "__main__":
    main()
