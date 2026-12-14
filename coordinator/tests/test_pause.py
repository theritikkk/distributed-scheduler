"""Paused tasks: timers, results and the reaper leave them paused."""
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from internal.queue.reaper import reap_stale_executions
from internal.queue.result_consumer import apply_result
from internal.scheduled_events import materialize_event

from test_dispatch_and_result import _seed_execution, _seed_task


def _timer(cur, task_id, kind: str) -> int:
    cur.execute(
        """
        INSERT INTO scheduled_events
            (aggregate_id, kind, destination, dedupe_key, payload, available_at)
        VALUES (%s, %s, %s, %s, %s, NOW() + INTERVAL '1 hour')
        RETURNING id
        """,
        (
            str(task_id),
            kind,
            "scheduler.due" if kind == "wakeup" else "scheduler.tasks",
            f"test:{kind}:{uuid4()}",
            json.dumps({"taskId": str(task_id)}),
        ),
    )
    return cur.fetchone()[0]


def test_pause_cancels_wakeups_but_not_retries(db_conn) -> None:
    task_id = _seed_task(db_conn)
    with db_conn.cursor() as cur:
        wakeup = _timer(cur, task_id, "wakeup")
        retry = _timer(cur, task_id, "retry")
        result = materialize_event(
            cur,
            outbox_id=1,
            aggregate_id=str(task_id),
            event_type="task.paused",
            payload={"taskId": str(task_id)},
        )
        cur.execute(
            "SELECT id, status FROM scheduled_events WHERE id IN (%s, %s) ORDER BY id",
            (wakeup, retry),
        )
        statuses = dict(cur.fetchall())
    assert result.outcome == "cancelled" and result.cancelled == 1
    assert statuses == {wakeup: "cancelled", retry: "pending"}


def test_result_of_a_paused_recurring_task_does_not_reschedule(db_conn) -> None:
    scheduled_for = (datetime.now(timezone.utc) - timedelta(minutes=1)).replace(
        second=0, microsecond=0
    )
    task_id = _seed_task(
        db_conn,
        schedule_type="recurring",
        cron="* * * * *",
        next_execution_time=scheduled_for,
        status="paused",
    )
    execution_id = _seed_execution(db_conn, task_id, scheduled_for=scheduled_for)
    with db_conn.cursor() as cur:
        cur.execute("SELECT lease_id FROM task_executions WHERE id = %s", (execution_id,))
        lease_id = str(cur.fetchone()[0])
    db_conn.commit()

    result = apply_result(
        db_conn,
        {
            "taskId": str(task_id),
            "executionId": str(execution_id),
            "leaseId": lease_id,
            "status": "completed",
        },
    )
    db_conn.commit()

    assert result.applied is True
    assert result.next_run is None
    with db_conn.cursor() as cur:
        cur.execute("SELECT status FROM tasks WHERE id = %s", (task_id,))
        assert cur.fetchone()[0] == "paused"
        cur.execute("SELECT status FROM task_executions WHERE id = %s", (execution_id,))
        assert cur.fetchone()[0] == "completed"
        cur.execute("SELECT COUNT(*) FROM outbox WHERE aggregate_id = %s", (task_id,))
        assert cur.fetchone()[0] == 0


def test_reaper_requeues_a_paused_task_execution_without_unpausing(db_conn) -> None:
    task_id = _seed_task(db_conn, status="paused")
    _seed_execution(
        db_conn,
        task_id,
        status="running",
        attempt=1,
        lease_id=str(uuid4()),
        lease_expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    db_conn.commit()

    actions = reap_stale_executions(db_conn, max_retries=3, pending_grace_sec=300)
    db_conn.commit()

    assert [a.kind for a in actions] == ["requeue"]
    with db_conn.cursor() as cur:
        cur.execute("SELECT status FROM tasks WHERE id = %s", (task_id,))
        assert cur.fetchone()[0] == "paused"
