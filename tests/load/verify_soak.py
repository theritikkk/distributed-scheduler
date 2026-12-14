#!/usr/bin/env python3
"""Count completed executions for one soak run.

`soak.js` names every task ``soak-<RUN_ID>-<vu>-<iteration>``. After the run,
this script waits until those tasks reach a terminal state (or a timeout) and
then checks the run against PostgreSQL, the way the test-7 drills were checked:

- every submitted task exists and is ``completed``;
- every task has exactly one execution and it is ``completed``;
- no duplicate ``(task_id, scheduled_for)`` slot and no second live execution.

    python3 tests/load/verify_soak.py --summary tests/load/results/soak-summary.json
    python3 tests/load/verify_soak.py --run-id 1765632000000 --expected 20167

``DATABASE_URL`` (or ``--database-url``) must reach the scheduler database; in
the HA lab use HAProxy ``:5433`` from inside the VPC. Exit status is 0 when the
run passes and 1 when it does not, so the script can gate a CI or drill step.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import asdict, dataclass

RUN_ID = re.compile(r"^[A-Za-z0-9-]{1,40}$")
OPEN_STATUSES = ("pending", "scheduled", "running")


@dataclass
class SoakReport:
    run_id: str
    expected: int | None
    tasks: int
    tasks_completed: int
    tasks_failed: int
    tasks_open: int
    tasks_other: int
    executions: int
    executions_completed: int
    tasks_without_execution: int
    tasks_with_multiple_executions: int
    executions_retried: int
    duplicate_slots: int
    duplicate_active: int

    def problems(self) -> list[str]:
        found: list[str] = []
        if self.tasks == 0:
            found.append("no tasks found for this run id")
        if self.expected is not None and self.tasks != self.expected:
            found.append(f"expected {self.expected} tasks, found {self.tasks}")
        if self.tasks_open:
            found.append(f"{self.tasks_open} tasks still open")
        if self.tasks_failed:
            found.append(f"{self.tasks_failed} tasks failed")
        if self.tasks_other:
            found.append(f"{self.tasks_other} tasks in another status")
        if self.tasks_without_execution:
            found.append(f"{self.tasks_without_execution} tasks have no execution")
        if self.tasks_with_multiple_executions:
            found.append(
                f"{self.tasks_with_multiple_executions} tasks have more than one execution"
            )
        if self.executions_completed != self.tasks:
            found.append(
                f"{self.executions_completed} completed executions for {self.tasks} tasks"
            )
        if self.duplicate_slots:
            found.append(f"{self.duplicate_slots} duplicate execution slots")
        if self.duplicate_active:
            found.append(f"{self.duplicate_active} tasks with two live executions")
        return found


def name_pattern(run_id: str) -> str:
    """LIKE pattern for this run's task names (run ids contain no wildcards)."""
    if not RUN_ID.match(run_id):
        raise ValueError("run id may contain only letters, digits and dashes")
    return f"soak-{run_id}-%"


def collect(conn, run_id: str, expected: int | None = None) -> SoakReport:
    pattern = name_pattern(run_id)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*),
                   count(*) FILTER (WHERE status = 'completed'),
                   count(*) FILTER (WHERE status = 'failed'),
                   count(*) FILTER (WHERE status = ANY(%s)),
                   count(*) FILTER (
                     WHERE status NOT IN ('completed', 'failed')
                       AND NOT (status = ANY(%s))
                   )
            FROM tasks
            WHERE task_name LIKE %s
            """,
            (list(OPEN_STATUSES), list(OPEN_STATUSES), pattern),
        )
        tasks, completed, failed, open_, other = cur.fetchone()

        cur.execute(
            """
            SELECT count(e.id),
                   count(e.id) FILTER (WHERE e.status = 'completed'),
                   count(e.id) FILTER (WHERE e.attempt > 1)
            FROM tasks t
            JOIN task_executions e ON e.task_id = t.id
            WHERE t.task_name LIKE %s
            """,
            (pattern,),
        )
        executions, executions_completed, retried = cur.fetchone()

        cur.execute(
            """
            SELECT count(*) FILTER (WHERE n = 0),
                   count(*) FILTER (WHERE n > 1)
            FROM (
              SELECT t.id, count(e.id) AS n
              FROM tasks t
              LEFT JOIN task_executions e ON e.task_id = t.id
              WHERE t.task_name LIKE %s
              GROUP BY t.id
            ) per_task
            """,
            (pattern,),
        )
        without, multiple = cur.fetchone()

        cur.execute(
            """
            SELECT count(*) FROM (
              SELECT e.task_id, e.scheduled_for
              FROM task_executions e JOIN tasks t ON t.id = e.task_id
              WHERE t.task_name LIKE %s
              GROUP BY e.task_id, e.scheduled_for HAVING count(*) > 1
            ) dup
            """,
            (pattern,),
        )
        (duplicate_slots,) = cur.fetchone()

        cur.execute(
            """
            SELECT count(*) FROM (
              SELECT e.task_id
              FROM task_executions e JOIN tasks t ON t.id = e.task_id
              WHERE t.task_name LIKE %s AND e.status IN ('pending', 'running')
              GROUP BY e.task_id HAVING count(*) > 1
            ) dup
            """,
            (pattern,),
        )
        (duplicate_active,) = cur.fetchone()

    return SoakReport(
        run_id=run_id,
        expected=expected,
        tasks=tasks,
        tasks_completed=completed,
        tasks_failed=failed,
        tasks_open=open_,
        tasks_other=other,
        executions=executions,
        executions_completed=executions_completed,
        tasks_without_execution=without,
        tasks_with_multiple_executions=multiple,
        executions_retried=retried,
        duplicate_slots=duplicate_slots,
        duplicate_active=duplicate_active,
    )


def wait_for_completion(
    conn, run_id: str, expected: int | None, timeout_sec: float, poll_sec: float
) -> SoakReport:
    deadline = time.monotonic() + timeout_sec
    while True:
        report = collect(conn, run_id, expected)
        if report.tasks_open == 0 or time.monotonic() >= deadline:
            return report
        print(
            f"waiting: {report.tasks_open} of {report.tasks} tasks still open",
            file=sys.stderr,
        )
        time.sleep(poll_sec)


def read_summary(path: str) -> tuple[str, int]:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    run_id = (data.get("setup_data") or {}).get("runId")
    if not run_id:
        raise SystemExit(f"{path} has no setup_data.runId; pass --run-id instead")
    submitted = int(data["metrics"]["task_submitted"]["values"]["count"])
    return str(run_id), submitted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--summary", help="soak-summary.json written by soak.js")
    source.add_argument("--run-id", help="RUN_ID used for the soak")
    parser.add_argument("--expected", type=int, help="tasks submitted (overrides the summary)")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--wait", type=float, default=600, help="seconds to wait for open tasks")
    parser.add_argument("--poll", type=float, default=5)
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)

    if not args.database_url:
        parser.error("set DATABASE_URL or pass --database-url")

    if args.summary:
        run_id, submitted = read_summary(args.summary)
        expected = args.expected if args.expected is not None else submitted
    else:
        run_id, expected = args.run_id, args.expected

    import psycopg2  # imported here so --help works without the driver

    conn = psycopg2.connect(args.database_url)
    conn.autocommit = True
    try:
        report = wait_for_completion(conn, run_id, expected, args.wait, args.poll)
    finally:
        conn.close()

    problems = report.problems()
    if args.json:
        print(json.dumps({**asdict(report), "problems": problems}, indent=2))
    else:
        for key, value in asdict(report).items():
            print(f"{key:32} {value}")
        print("result                           " + ("PASS" if not problems else "FAIL"))
        for problem in problems:
            print(f"  - {problem}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
