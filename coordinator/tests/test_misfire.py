"""Missed-run (misfire) policies for recurring tasks."""
from datetime import datetime, timedelta, timezone

import pytest

from internal.queue.result_consumer import apply_result
from internal.scheduling import plan_next_slot

UTC = timezone.utc
START = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
NOW = datetime(2026, 1, 1, 12, 5, 30, tzinfo=UTC)  # five per-minute slots missed


def _at(minute: int) -> datetime:
    return datetime(2026, 1, 1, 12, minute, tzinfo=UTC)


def test_skip_moves_to_the_next_future_slot() -> None:
    plan = plan_next_slot("* * * * *", START, NOW, policy="skip")
    assert (plan.slot, plan.missed, plan.skipped) == (_at(6), 5, 5)


def test_run_once_runs_only_the_latest_missed_slot() -> None:
    plan = plan_next_slot("* * * * *", START, NOW, policy="run_once")
    assert (plan.slot, plan.missed, plan.skipped) == (_at(5), 5, 4)


def test_catch_up_runs_missed_slots_oldest_first_within_the_limit() -> None:
    plan = plan_next_slot("* * * * *", START, NOW, policy="catch_up", catch_up_limit=3)
    assert (plan.slot, plan.missed, plan.skipped) == (_at(3), 5, 2)

    # Each finished run plans from its own slot, so the backlog drains in order.
    following = plan_next_slot("* * * * *", _at(3), NOW, policy="catch_up", catch_up_limit=3)
    assert (following.slot, following.skipped) == (_at(4), 0)


def test_catch_up_with_a_large_limit_runs_every_missed_slot() -> None:
    plan = plan_next_slot("* * * * *", START, NOW, policy="catch_up", catch_up_limit=100)
    assert (plan.slot, plan.skipped) == (_at(1), 0)


@pytest.mark.parametrize("policy", ["skip", "run_once", "catch_up"])
def test_nothing_missed_means_the_next_slot(policy) -> None:
    plan = plan_next_slot("* * * * *", START, START + timedelta(seconds=30), policy=policy)
    assert (plan.slot, plan.missed, plan.skipped) == (_at(1), 0, 0)


def test_unknown_policy_behaves_like_skip() -> None:
    assert plan_next_slot("* * * * *", START, NOW, policy="later").slot == _at(6)


def test_long_outage_is_bounded_and_keeps_the_most_recent_slots() -> None:
    now = datetime(2026, 1, 20, tzinfo=UTC)  # 19 days of per-minute slots
    plan = plan_next_slot(
        "* * * * *", datetime(2026, 1, 1, tzinfo=UTC), now, policy="catch_up", catch_up_limit=10
    )
    assert plan.slot == now - timedelta(minutes=9)
    assert plan.skipped > 1000


def test_policies_respect_the_task_time_zone() -> None:
    # Weekdays 09:00 IST, last run Monday 2026-12-14; coordinator back Thursday.
    plan = plan_next_slot(
        "0 9 * * 1-5",
        datetime(2026, 12, 14, 3, 30, tzinfo=UTC),
        datetime(2026, 12, 17, 6, 0, tzinfo=UTC),
        tz="Asia/Calcutta",
        policy="run_once",
    )
    assert plan.slot == datetime(2026, 12, 17, 3, 30, tzinfo=UTC)
    assert plan.skipped == 2


def test_result_consumer_applies_the_task_policy(db_conn) -> None:
    from test_dispatch_and_result import _seed_execution, _seed_task

    scheduled_for = (datetime.now(UTC) - timedelta(minutes=5)).replace(second=0, microsecond=0)
    task_id = _seed_task(
        db_conn,
        schedule_type="recurring",
        cron="* * * * *",
        next_execution_time=scheduled_for,
        status="running",
    )
    with db_conn.cursor() as cur:
        cur.execute(
            "UPDATE tasks SET misfire_policy = 'catch_up', misfire_catch_up_limit = 2 WHERE id = %s",
            (task_id,),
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
    # Four or five slots passed; catch_up with limit 2 keeps the newest two
    # and schedules the older of them, which is already due.
    assert result.next_run is not None
    assert result.next_run <= datetime.now(UTC)
    assert result.next_run > scheduled_for + timedelta(minutes=2)
    with db_conn.cursor() as cur:
        cur.execute("SELECT status, next_execution_time FROM tasks WHERE id = %s", (task_id,))
        status, next_execution_time = cur.fetchone()
    assert status == "scheduled"
    assert next_execution_time == result.next_run
