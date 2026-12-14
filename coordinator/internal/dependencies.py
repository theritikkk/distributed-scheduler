"""Trigger "dependent" tasks when the tasks they depend on succeed.

A dependent task waits (status ``waiting``) until every task it depends on has
a completed execution newer than the dependent's last trigger (or its creation).
The check runs inside the result consumer's transaction, right after an
upstream execution is marked completed, so the trigger, the task update and its
``task.scheduled`` outbox event commit together with the upstream result.

Triggers coalesce: a dependent that is already scheduled, running, paused or
cancelled is not triggered again; the next upstream success re-checks it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from internal.outbox import enqueue_event
from internal.scheduling import as_utc

logger = logging.getLogger(__name__)

TRIGGERABLE = ("waiting", "completed", "failed")


@dataclass(frozen=True)
class Triggered:
    task_id: str
    dispatch_at: datetime


def _iso(value: datetime) -> str:
    return (as_utc(value) or value).isoformat().replace("+00:00", "Z")


def trigger_dependents(
    cur, upstream_task_id: str, *, outbox_enabled: bool = True
) -> list[Triggered]:
    """Schedule each dependent of ``upstream_task_id`` whose dependencies are all met."""
    cur.execute(
        """
        SELECT task_id FROM task_dependencies
        WHERE depends_on_task_id = %s
        ORDER BY task_id
        """,
        (upstream_task_id,),
    )
    candidates = [str(row[0]) for row in cur.fetchall()]
    triggered: list[Triggered] = []

    for task_id in candidates:
        cur.execute(
            """
            SELECT status, COALESCE(last_triggered_at, created_at)
            FROM tasks
            WHERE id = %s AND schedule_type = 'dependent'
            FOR UPDATE
            """,
            (task_id,),
        )
        row = cur.fetchone()
        if row is None:
            continue
        status, since = row
        if status not in TRIGGERABLE:
            logger.info(
                "dependent task %s is %s; upstream %s success not queued",
                task_id,
                status,
                upstream_task_id,
            )
            continue

        cur.execute(
            """
            SELECT bool_and(EXISTS (
                SELECT 1 FROM task_executions e
                WHERE e.task_id = d.depends_on_task_id
                  AND e.status = 'completed'
                  AND e.completed_at > %s
            ))
            FROM task_dependencies d
            WHERE d.task_id = %s
            """,
            (since, task_id),
        )
        satisfied = cur.fetchone()
        if not satisfied or not satisfied[0]:
            continue

        cur.execute(
            """
            UPDATE tasks
            SET status = 'scheduled',
                next_execution_time = NOW(),
                dispatch_at = NOW(),
                last_triggered_at = NOW(),
                updated_at = NOW()
            WHERE id = %s
            RETURNING next_execution_time, dispatch_at
            """,
            (task_id,),
        )
        next_execution_time, dispatch_at = cur.fetchone()
        if outbox_enabled:
            enqueue_event(
                cur,
                aggregate_type="task",
                aggregate_id=task_id,
                event_type="task.scheduled",
                payload={
                    "taskId": task_id,
                    "nextExecutionTime": _iso(next_execution_time),
                    "dispatchAt": _iso(dispatch_at),
                    "trigger": {"dependsOn": upstream_task_id},
                },
            )
        triggered.append(Triggered(task_id, as_utc(dispatch_at) or dispatch_at))
        logger.info("dependent task %s triggered by %s", task_id, upstream_task_id)

    return triggered
