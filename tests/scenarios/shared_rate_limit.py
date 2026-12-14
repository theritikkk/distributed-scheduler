"""Three API replicas share one per-user task budget through Redis.

Three APIs (ports 3341-3343) run with RATE_LIMIT_MODE=enforce and a per-user
task budget of burst 10, refilling 1 per second. One user sends 60 task
creations round-robin across the replicas as fast as possible. With Redis the
whole cluster should allow about 10 plus refill, not 10 per replica. The same
run against an unreachable Redis shows the documented fallback: each replica
uses its own smaller local bucket.
Writes results/shared_rate_limit.json.
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

from harness import REDIS_URL, Stack, metric, register, request, reset, save

BODY = {
    "task_name": "limited",
    "command_payload": {"command": "true"},
    "schedule_type": "one-time",
    "next_execution_time": "2030-01-01T00:00:00Z",
}
LIMITS = dict(
    RATE_LIMIT_ENABLED="true",
    RATE_LIMIT_MODE="enforce",
    RATE_LIMIT_USER_TASKS_BURST=10,
    RATE_LIMIT_USER_TASKS_PER_MIN=60,
    RATE_LIMIT_LOGIN_BURST=100,
    RATE_LIMIT_LOGIN_PER_MIN=1000,
    LOCAL_FALLBACK_RPS=2,
    IDEMPOTENCY_ENFORCE="false",
)


def run(redis_url: str, label: str) -> dict:
    reset()
    with Stack(f"shared-limit-{label}") as stack:
        apis = [stack.api(3340 + n, REDIS_URL=redis_url, **LIMITS) for n in (1, 2, 3)]
        token = register(apis[0])
        started = time.monotonic()

        def one(i: int) -> tuple[int, int]:
            status, _ = request("POST", f"{apis[i % 3]}/api/v1/tasks", BODY, token)
            return i % 3, status

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(one, range(60)))
        elapsed = time.monotonic() - started
        allowed = [replica for replica, status in results if status == 201]
        return {
            "requests": 60,
            "seconds": round(elapsed, 2),
            "allowed": len(allowed),
            "denied_429": sum(1 for _, status in results if status == 429),
            "allowed_per_replica": [allowed.count(r) for r in range(3)],
            "fallback_active_per_replica": [
                metric(f"{api}/metrics", "scheduler_ratelimit_fallback_active") for api in apis
            ],
        }


def main() -> None:
    save("shared_rate_limit", {
        "settings": "per-user tasks: burst 10, 60/min; LOCAL_FALLBACK_RPS=2; 3 replicas",
        "with_redis": run(REDIS_URL, "redis"),
        "redis_unreachable": run("redis://127.0.0.1:6399", "no-redis"),
    })


if __name__ == "__main__":
    main()
