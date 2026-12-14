"""DB pool saturation: the API answers 503 before database work piles up.

One API with admission control on and a deliberately small pool
(DB_POOL_MAX=4, high watermark 0.75, at most 2 waiters). Three phases:
  1. burst: 80 concurrent task creations
  2. idle: after the burst, one request a second for 10 s; the pool has idle
     connections but no load, so every request should be admitted
  3. control: the same burst with admission off, to show the queueing it avoids
Writes results/db_pool_saturation.json.
"""
from __future__ import annotations

import statistics
import time
from concurrent.futures import ThreadPoolExecutor

from harness import Stack, metric, register, request, reset, save

BODY = {
    "task_name": "pool",
    "command_payload": {"command": "true"},
    "schedule_type": "one-time",
    "next_execution_time": "2030-01-01T00:00:00Z",
}


def create(api: str, token: str) -> tuple[int, float]:
    started = time.perf_counter()
    status, _ = request("POST", f"{api}/api/v1/tasks", BODY, token, timeout=60)
    return status, (time.perf_counter() - started) * 1000


def burst(api: str, token: str, n: int = 80) -> dict:
    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(lambda _: create(api, token), range(n)))
    latencies = sorted(ms for _, ms in results)
    codes: dict[str, int] = {}
    for status, _ in results:
        codes[str(status)] = codes.get(str(status), 0) + 1
    return {
        "requests": n,
        "status_counts": codes,
        "p50_ms": round(statistics.median(latencies), 1),
        "p99_ms": round(latencies[int(0.99 * (len(latencies) - 1))], 1),
        "max_ms": round(latencies[-1], 1),
    }


def trickle(api: str, token: str, seconds: int = 10) -> dict:
    codes: dict[str, int] = {}
    for _ in range(seconds):
        status, _ = create(api, token)
        codes[str(status)] = codes.get(str(status), 0) + 1
        time.sleep(1)
    return {"requests": seconds, "status_counts": codes}


def run(admission: bool) -> dict:
    reset()
    env = dict(
        ADMISSION_ENABLED=str(admission).lower(),
        DB_POOL_MAX=4,
        DB_POOL_HIGH_WATERMARK=0.75,
        DB_POOL_MAX_WAITERS=2,
        DB_IDLE_TIMEOUT_MS=30000,
        DB_CONNECTION_TIMEOUT_MS=30000,
        IDEMPOTENCY_ENFORCE="false",
    )
    with Stack(f"db-pool-{'on' if admission else 'off'}") as stack:
        api = stack.api(3310, **env)
        token = register(api)
        out = {"burst": burst(api, token)}
        out["idle_after_burst"] = trickle(api, token) if admission else None
        out["rejected_db_pool_total"] = metric(
            f"{api}/metrics", "scheduler_admission_rejected_total", reason="db_pool"
        )
    return out


def main() -> None:
    save(
        "db_pool_saturation",
        {
            "settings": "DB_POOL_MAX=4, DB_POOL_HIGH_WATERMARK=0.75, DB_POOL_MAX_WAITERS=2",
            "admission_on": run(True),
            "admission_off": run(False),
        },
    )


if __name__ == "__main__":
    main()
