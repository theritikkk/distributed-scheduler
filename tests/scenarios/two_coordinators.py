"""Two coordinators share the work without running anything twice.

Two coordinator processes and two workers (two slots each). Phase 1 submits
400 one-time tasks due over the next 20 seconds. Phase 2 submits 200 tasks
due at one instant and, at that instant, injects three extra wakeups per task
straight into scheduler.due, so both coordinators race on the same tasks.
Phase 3 submits 200 more and stops coordinator-1 halfway through. Every task
must complete with exactly one execution.
Writes results/two_coordinators.json.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from harness import Stack, metric, query, register, request, reset, save, wait_for


def submit(api: str, token: str, n: int, spread_s: int, prefix: str) -> list[str]:
    base = time.time() + 2

    def one(i: int) -> str:
        due = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(base + (i % spread_s))) + "Z"
        status, body = request("POST", f"{api}/api/v1/tasks", {
            "task_name": f"{prefix}-{i}", "command_payload": {"command": "true"},
            "schedule_type": "one-time", "next_execution_time": due}, token)
        assert status == 201, body
        return body["id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(one, range(n)))


def check(ids: list[str]) -> dict:
    total, completed, duplicates = query(
        """
        SELECT COUNT(*), COUNT(*) FILTER (WHERE status = 'completed'),
               COUNT(*) - COUNT(DISTINCT task_id)
        FROM task_executions WHERE task_id = ANY(%s::uuid[])
        """,
        (ids,),
    )[0]
    return {"tasks": len(ids), "executions": total, "completed": completed,
            "extra_executions": duplicates}


def done(ids: list[str]):
    return lambda: check(ids)["completed"] == len(ids)


def main() -> None:
    reset()
    with Stack("two-coordinators") as stack:
        api = stack.api(3330)
        c1 = stack.coordinator("coordinator-1", 9331, REAPER_INTERVAL_SEC=5)
        c2 = stack.coordinator("coordinator-2", 9332, REAPER_INTERVAL_SEC=5)
        for n in (1, 2):
            stack.worker(f"worker-{n}", 9340 + n, WORKER_CONCURRENCY=2)
        token = register(api)

        started = time.monotonic()
        phase1 = submit(api, token, 400, 20, "p1")
        wait_for(done(phase1), 180, 1, "phase 1")
        phase1_s = round(time.monotonic() - started, 1)
        dispatched_p1 = {
            name: metric(url, "scheduler_coordinator_due_dispatched_total")
            for name, url in (("coordinator-1", c1), ("coordinator-2", c2))
        }
        conflicts = sum(metric(u, "scheduler_task_slot_conflicts_total") for u in (c1, c2))

        burst = submit(api, token, 200, 1, "dup")
        import json as _json
        import pika as _pika
        from harness import RABBITMQ_URL
        time.sleep(2.2)
        connection = _pika.BlockingConnection(_pika.URLParameters(RABBITMQ_URL))
        channel = connection.channel()
        for _ in range(3):
            for task_id in burst:
                channel.basic_publish("", "scheduler.due", _json.dumps({"taskId": task_id}))
        connection.close()
        wait_for(done(burst), 120, 1, "duplicate wakeups")
        duplicates = {**check(burst), "extra_wakeups_injected": 3 * len(burst),
                      "slot_conflicts_seen": sum(
                          metric(u, "scheduler_task_slot_conflicts_total") for u in (c1, c2)) - conflicts}
        dispatched = {
            name: metric(url, "scheduler_coordinator_due_dispatched_total")
            for name, url in (("coordinator-1", c1), ("coordinator-2", c2))
        }

        phase2 = submit(api, token, 200, 20, "p2")
        time.sleep(10)
        stack.stop("coordinator-1")
        stopped_at = time.monotonic()
        wait_for(done(phase2), 180, 1, "phase 2")
        dispatched_after = metric(c2, "scheduler_coordinator_due_dispatched_total")

        save("two_coordinators", {
            "setup": "2 coordinators, 2 workers x 2 slots, one-time tasks due over 20 s",
            "phase1": {**check(phase1), "seconds_to_complete": phase1_s,
                       "due_dispatched_by": dispatched_p1,
                       "slot_conflicts_avoided": conflicts},
            "phase2_duplicate_wakeups": duplicates,
            "phase3_coordinator_1_stopped": {
                **check(phase2),
                "seconds_after_stop_to_complete": round(time.monotonic() - stopped_at, 1),
                "coordinator_2_dispatched_in_phase3": dispatched_after - dispatched["coordinator-2"],
            },
        })


if __name__ == "__main__":
    main()
