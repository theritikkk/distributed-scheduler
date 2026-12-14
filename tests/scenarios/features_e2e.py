"""End-to-end check of the v1.8.0 task features on a local stack.

Runs one API, one coordinator and two workers, then checks:
command sandbox, HTTP tasks, cron time zones, pause/resume/run-now and a
dependent chain. Writes results/features_e2e.json.
"""
from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from harness import Stack, query, register, request, reset, save, wait_for

SECRET = "scenario-signing-secret-0123456789abcdef"
received: list[dict] = []


class Hook(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        received.append({"headers": dict(self.headers), "body": body.decode()})
        code = 503 if self.path == "/flaky" and len(received) == 1 else 200
        self.send_response(code)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")


def task(api, token, **body):
    status, created = request("POST", f"{api}/api/v1/tasks", body, token)
    assert status == 201, (status, created)
    return created


def executions(task_id: str) -> list[tuple]:
    return query(
        "SELECT status, output, error_message FROM task_executions WHERE task_id = %s "
        "ORDER BY created_at",
        (task_id,),
    )


def done(task_id: str, count: int = 1):
    return lambda: (
        rows if len(rows := [r for r in executions(task_id) if r[0] in ("completed", "failed")]) >= count
        else None
    )


def main() -> None:
    reset()
    hook = ThreadingHTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=hook.serve_forever, daemon=True).start()
    hook_url = f"http://127.0.0.1:{hook.server_address[1]}"
    worker_env = dict(
        WORKER_CONCURRENCY=2,
        HTTP_TASKS_ENABLED="true",
        HTTP_TASK_ALLOW_PRIVATE="true",
        HTTP_TASK_SIGNING_SECRET=SECRET,
        TASK_MAX_RETRIES=2,
        DB_PASSWORD_FOR_LEAK_CHECK="do-not-leak",
    )
    results: dict[str, object] = {}

    with Stack("features") as stack:
        api = stack.api(3300, HTTP_TASKS_ENABLED="true")
        stack.coordinator("coordinator-1", 9301, REAPER_INTERVAL_SEC=5)
        stack.worker("worker-1", 9311, **worker_env)
        stack.worker("worker-2", 9312, **worker_env)
        token = register(api)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        # 1. Sandbox: the command cannot see the worker's environment.
        env_task = task(api, token, task_name="env", command_payload={"command": "printenv"},
                        schedule_type="one-time", next_execution_time=now)
        out = wait_for(done(env_task["id"]), 60, what="printenv run")[0][1]
        names = {line.split("=", 1)[0] for line in out.splitlines()}
        results["sandbox"] = {
            "variables_seen": sorted(names),
            "worker_secrets_visible": sorted(
                names & {"DATABASE_URL", "RABBITMQ_URL", "JWT_SECRET", "DB_PASSWORD_FOR_LEAK_CHECK"}
            ),
        }
        assert not results["sandbox"]["worker_secrets_visible"]

        # 2. HTTP task: first attempt gets 503 and is retried; the second succeeds.
        http_task = task(api, token, task_name="hook",
                         command_payload={"http": {"url": f"{hook_url}/flaky", "json": {"k": "v"}}},
                         schedule_type="one-time", next_execution_time=now)
        rows = wait_for(done(http_task["id"]), 90, what="http task")
        attempts = query(
            "SELECT a.attempt, a.status FROM task_execution_attempts a "
            "JOIN task_executions e ON e.id = a.execution_id WHERE e.task_id = %s ORDER BY a.attempt",
            (http_task["id"],),
        )
        results["http_task"] = {
            "final_status": rows[0][0],
            "attempts": [list(a) for a in attempts],
            "requests_received": len(received),
            "idempotency_keys_equal": len({r["headers"]["Idempotency-Key"] for r in received}) == 1,
            "signed": all(r["headers"].get("X-Scheduler-Signature", "").startswith("t=") for r in received),
        }
        status, blocked = request("POST", f"{api}/api/v1/tasks", {
            "task_name": "blocked", "schedule_type": "one-time", "next_execution_time": now,
            "command_payload": {"http": {"url": "ftp://example.com/"}}}, token)
        results["http_task"]["invalid_spec_status"] = status

        # 3. Time zone: stored canonically, first run at 09:00 local.
        tz = task(api, token, task_name="tz", command_payload={"command": "true"},
                  schedule_type="recurring", cron_expression="0 9 * * *", timezone="Asia/Kolkata")
        results["timezone"] = {"stored": tz["timezone"], "next_execution_time": tz["next_execution_time"]}

        # 4. Pause / resume / run now on a recurring task.
        rec = task(api, token, task_name="lifecycle", command_payload={"command": "echo manual"},
                   schedule_type="recurring", cron_expression="0 3 * * *")
        paused = request("POST", f"{api}/api/v1/tasks/{rec['id']}/pause", None, token)[1]
        timers_after_pause = wait_for(lambda: query(
            "SELECT status FROM scheduled_events WHERE aggregate_id = %s", (rec["id"],)) if all(
            r[0] == "cancelled" for r in query(
                "SELECT status FROM scheduled_events WHERE aggregate_id = %s", (rec["id"],))) and query(
                "SELECT 1 FROM scheduled_events WHERE aggregate_id = %s", (rec["id"],)) else None,
            30, what="timer cancelled")
        resumed = request("POST", f"{api}/api/v1/tasks/{rec['id']}/resume", None, token)[1]
        run_status, _ = request("POST", f"{api}/api/v1/tasks/{rec['id']}/run", None, token)
        wait_for(done(rec["id"]), 60, what="manual run")
        after = request("GET", f"{api}/api/v1/tasks/{rec['id']}", None, token)[1]
        results["pause_resume_run"] = {
            "paused_status": paused["status"],
            "timers_after_pause": [r[0] for r in timers_after_pause],
            "resumed_status": resumed["status"],
            "run_now_http_status": run_status,
            "manual_run_output": executions(rec["id"])[0][1],
            "next_run_after_manual": after["next_execution_time"],
            "status_after_manual": after["status"],
        }

        # 5. Dependent chain: extract -> load -> report, plus a join.
        extract = task(api, token, task_name="extract", command_payload={"command": "echo extract"},
                       schedule_type="one-time", next_execution_time=time.strftime(
                           "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3)))
        fetch = task(api, token, task_name="fetch", command_payload={"command": "echo fetch"},
                     schedule_type="one-time", next_execution_time=time.strftime(
                         "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3)))
        load = task(api, token, task_name="load", command_payload={"command": "echo load"},
                    schedule_type="dependent", depends_on=[extract["id"], fetch["id"]])
        report = task(api, token, task_name="report", command_payload={"command": "echo report"},
                      schedule_type="dependent", depends_on=[load["id"]])
        wait_for(done(report["id"]), 90, what="dependent chain")
        order = query(
            "SELECT t.task_name, e.completed_at FROM task_executions e JOIN tasks t ON t.id = e.task_id "
            "WHERE t.id = ANY(%s::uuid[]) ORDER BY e.completed_at",
            ([extract["id"], fetch["id"], load["id"], report["id"]],),
        )
        results["dependencies"] = {
            "completion_order": [r[0] for r in order],
            "runs_per_task": {name: [r[0] for r in order].count(name) for name in ("extract", "fetch", "load", "report")},
            "final_statuses": {
                t["task_name"]: request("GET", f"{api}/api/v1/tasks/{t['id']}", None, token)[1]["status"]
                for t in (load, report)
            },
        }
        assert [r[0] for r in order][-2:] == ["load", "report"]

    hook.shutdown()
    save("features_e2e", results)


if __name__ == "__main__":
    main()
