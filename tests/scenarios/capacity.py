"""Load at 1x and 2x a nominal peak: DB pool below 80 %, queues bounded.

Full local stack (one API, one coordinator, two workers with two slots each)
on one 2-vCPU machine. k6 submits one-time tasks due immediately at a constant
rate for 60 s: 20 tasks/s (the nominal peak for this setup) and then 40 tasks/s.
Every 0.5 s the run samples the API and coordinator DB pool utilization and
the depth of scheduler.due and scheduler.tasks. After the load stops it waits
for every task to finish and checks exactly-once execution.
Needs k6 on PATH (or K6=/path/to/k6). Writes results/capacity.json.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from harness import RESULTS, Stack, metric, query, queue_depth, register, reset, save, wait_for

HERE = Path(__file__).resolve().parent
K6 = os.environ.get("K6") or shutil.which("k6") or "k6"


def run(rate: int, label: str) -> dict:
    reset()
    with Stack(f"capacity-{label}") as stack:
        api = stack.api(3370)
        coordinator = stack.coordinator("coordinator-1", 9371, REAPER_INTERVAL_SEC=15)
        for n in (1, 2):
            stack.worker(f"worker-{n}", 9371 + n, WORKER_CONCURRENCY=2)
        token = register(api)
        samples: list[dict] = []
        stop = threading.Event()

        def sample() -> None:
            while not stop.is_set():
                try:
                    samples.append({
                        "api_db_pool": metric(f"{api}/metrics", "scheduler_db_pool_utilization"),
                        "coordinator_db_pool": metric(coordinator, "scheduler_db_pool_utilization"),
                        "due": queue_depth("scheduler.due"),
                        "tasks": queue_depth("scheduler.tasks"),
                    })
                except Exception:  # noqa: BLE001 - a missed sample is fine
                    pass
                stop.wait(0.5)

        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        summary_path = RESULTS / "logs" / f"capacity-{label}-k6.json"
        summary_path.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        subprocess.run(
            [K6, "run", "--quiet", "--summary-export", str(summary_path), str(HERE / "capacity.js")],
            env={**os.environ, "K6_NO_USAGE_REPORT": "true", "BASE_URL": api, "TOKEN": token, "RATE": str(rate),
                 "DURATION": "60s", "RUN_ID": label},
            check=False,
            capture_output=True,
        )
        load_s = time.monotonic() - started

        def finished():
            total, done = query(
                "SELECT COUNT(*), COUNT(*) FILTER (WHERE status IN ('completed', 'failed')) "
                "FROM tasks WHERE task_name LIKE %s", (f"capacity-{label}-%",))[0]
            return total if total and total == done else None

        submitted = wait_for(finished, 600, 1, "capacity drain")
        drain_s = time.monotonic() - started - load_s
        stop.set()
        sampler.join()

        k6 = json.loads(summary_path.read_text())["metrics"]
        duration = k6["http_req_duration"]
        executions = query(
            "SELECT COUNT(*), COUNT(*) - COUNT(DISTINCT e.task_id), "
            "percentile_cont(0.95) WITHIN GROUP (ORDER BY EXTRACT(EPOCH FROM (e.completed_at - t.created_at))) "
            "FROM task_executions e JOIN tasks t ON t.id = e.task_id WHERE t.task_name LIKE %s",
            (f"capacity-{label}-%",))[0]
        return {
            "rate_per_s": rate,
            "submitted": submitted,
            "http_failed_rate": round(k6["http_req_failed"]["value"], 4),
            "http_p95_ms": round(duration["p(95)"], 1),
            "http_p99_ms": round(duration["p(99)"], 1),
            "executions": executions[0],
            "extra_executions": executions[1],
            "submit_to_complete_p95_s": round(float(executions[2]), 2),
            "drain_after_load_s": round(drain_s, 1),
            "max_api_db_pool_utilization": max((s["api_db_pool"] for s in samples), default=0),
            "max_coordinator_db_pool_utilization": max((s["coordinator_db_pool"] for s in samples), default=0),
            "max_due_depth": max((s["due"] for s in samples), default=0),
            "max_task_depth": max((s["tasks"] for s in samples), default=0),
            "samples": len(samples),
        }


def main() -> None:
    save("capacity", {
        "setup": "1 API, 1 coordinator, 2 workers x 2 slots, one 2-vCPU machine; tasks run `true`",
        "nominal_1x": run(20, "1x"),
        "double_2x": run(40, "2x"),
    })


if __name__ == "__main__":
    main()
