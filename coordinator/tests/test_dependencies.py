"""Dependent tasks are triggered by the result consumer when all upstreams succeed."""
from datetime import datetime, timedelta, timezone

from internal.queue.result_consumer import apply_result

from test_dispatch_and_result import _seed_execution, _seed_task


def _dependent(conn, *upstream, status: str = "waiting"):
    task_id = _seed_task(conn, status=status)
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE tasks SET schedule_type = 'dependent', created_at = NOW() - INTERVAL '1 hour' "
            "WHERE id = %s",
            (task_id,),
        )
        for up in upstream:
            cur.execute(
                "INSERT INTO task_dependencies (task_id, depends_on_task_id) VALUES (%s, %s)",
                (task_id, up),
            )
    return task_id


def _complete(conn, task_id, status: str = "completed"):
    scheduled_for = datetime.now(timezone.utc) - timedelta(seconds=30)
    with conn.cursor() as cur:
        cur.execute("UPDATE tasks SET status = 'running' WHERE id = %s", (task_id,))
    execution_id = _seed_execution(conn, task_id, scheduled_for=scheduled_for)
    with conn.cursor() as cur:
        cur.execute("SELECT lease_id FROM task_executions WHERE id = %s", (execution_id,))
        lease_id = str(cur.fetchone()[0])
    conn.commit()
    result = apply_result(
        conn,
        {
            "taskId": str(task_id),
            "executionId": str(execution_id),
            "leaseId": lease_id,
            "status": status,
        },
    )
    conn.commit()
    assert result.applied is True
    return result


def _status(conn, task_id) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT status FROM tasks WHERE id = %s", (task_id,))
        return cur.fetchone()[0]


def _scheduled_events(conn, task_id) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT event_type FROM outbox WHERE aggregate_id = %s ORDER BY id", (task_id,)
        )
        return [row[0] for row in cur.fetchall()]


def test_single_dependency_triggers_on_success(db_conn) -> None:
    upstream = _seed_task(db_conn)
    dependent = _dependent(db_conn, upstream)

    result = _complete(db_conn, upstream)

    assert [t.task_id for t in result.triggered] == [str(dependent)]
    assert _status(db_conn, dependent) == "scheduled"
    assert _scheduled_events(db_conn, dependent) == ["task.scheduled"]
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT next_execution_time <= NOW(), last_triggered_at IS NOT NULL FROM tasks WHERE id = %s",
            (dependent,),
        )
        assert cur.fetchone() == (True, True)


def test_failed_upstream_does_not_trigger(db_conn) -> None:
    upstream = _seed_task(db_conn)
    dependent = _dependent(db_conn, upstream)

    result = _complete(db_conn, upstream, status="failed")

    assert result.triggered == ()
    assert _status(db_conn, dependent) == "waiting"


def test_join_waits_for_every_upstream(db_conn) -> None:
    first = _seed_task(db_conn)
    second = _seed_task(db_conn)
    dependent = _dependent(db_conn, first, second)

    assert _complete(db_conn, first).triggered == ()
    assert _status(db_conn, dependent) == "waiting"

    assert [t.task_id for t in _complete(db_conn, second).triggered] == [str(dependent)]
    assert _status(db_conn, dependent) == "scheduled"


def test_join_needs_fresh_successes_after_each_trigger(db_conn) -> None:
    first = _seed_task(db_conn)
    second = _seed_task(db_conn)
    dependent = _dependent(db_conn, first, second)
    _complete(db_conn, first)
    _complete(db_conn, second)
    with db_conn.cursor() as cur:
        cur.execute("UPDATE tasks SET status = 'completed' WHERE id = %s", (dependent,))
    db_conn.commit()

    # Only one upstream succeeds again: the earlier success of the other was
    # already used by the previous trigger.
    assert _complete(db_conn, first).triggered == ()
    assert _status(db_conn, dependent) == "completed"


def test_trigger_coalesces_while_dependent_is_busy_or_stopped(db_conn) -> None:
    upstream = _seed_task(db_conn)
    busy = _dependent(db_conn, upstream, status="running")
    paused = _dependent(db_conn, upstream, status="paused")
    cancelled = _dependent(db_conn, upstream, status="cancelled")

    assert _complete(db_conn, upstream).triggered == ()
    assert [_status(db_conn, t) for t in (busy, paused, cancelled)] == [
        "running",
        "paused",
        "cancelled",
    ]


def test_chain_runs_one_level_per_success(db_conn) -> None:
    extract = _seed_task(db_conn)
    load = _dependent(db_conn, extract)
    report = _dependent(db_conn, load)

    _complete(db_conn, extract)
    assert _status(db_conn, load) == "scheduled"
    assert _status(db_conn, report) == "waiting"

    _complete(db_conn, load)
    assert _status(db_conn, load) == "completed"
    assert _status(db_conn, report) == "scheduled"


def test_deleting_an_upstream_row_removes_the_edge(db_conn) -> None:
    # The API refuses this delete (409); at the database level the edge goes
    # with either task so deleting a user never fails on it.
    upstream = _seed_task(db_conn)
    dependent = _dependent(db_conn, upstream)
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM tasks WHERE id = %s", (upstream,))
        cur.execute("SELECT COUNT(*) FROM task_dependencies WHERE task_id = %s", (dependent,))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT COUNT(*) FROM tasks WHERE id = %s", (dependent,))
        assert cur.fetchone()[0] == 1
