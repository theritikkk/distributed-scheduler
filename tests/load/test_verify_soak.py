"""Tests for tests/load/verify_soak.py against a real PostgreSQL schema."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path

import pytest

psycopg2 = pytest.importorskip("psycopg2")

TEST_URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not TEST_URL, reason="TEST_DATABASE_URL is not set")

_spec = importlib.util.spec_from_file_location(
    "verify_soak", Path(__file__).with_name("verify_soak.py")
)
verify_soak = importlib.util.module_from_spec(_spec)
sys.modules["verify_soak"] = verify_soak  # dataclasses look the module up by name
_spec.loader.exec_module(verify_soak)


@pytest.fixture()
def conn():
    connection = psycopg2.connect(TEST_URL)
    connection.autocommit = True
    with connection.cursor() as cur:
        cur.execute("SELECT to_regclass('public.tasks')")
        if cur.fetchone()[0] is None:
            schema = Path(__file__).resolve().parents[2] / "database" / "init.sql"
            cur.execute(schema.read_text())
    yield connection
    connection.close()


@pytest.fixture()
def user_id(conn):
    uid = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, email, password_hash) VALUES (%s, %s, 'x')",
            (uid, f"soak-{uid}@example.com"),
        )
    yield uid
    with conn.cursor() as cur:
        cur.execute("DELETE FROM users WHERE id = %s", (uid,))


def _task(conn, user_id: str, name: str, status: str, execution: str | None) -> str:
    task_id = str(uuid.uuid4())
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO tasks (id, user_id, task_name, command_payload, schedule_type,
                               next_execution_time, dispatch_at, status)
            VALUES (%s, %s, %s, '{"command": "echo soak"}', 'one-time', NOW(), NOW(), %s)
            """,
            (task_id, user_id, name, status),
        )
        if execution:
            cur.execute(
                """
                INSERT INTO task_executions (task_id, scheduled_for, status, attempt)
                VALUES (%s, NOW(), %s, 1)
                """,
                (task_id, execution),
            )
    return task_id


def test_passing_run(conn, user_id) -> None:
    run = f"t{uuid.uuid4().hex[:12]}"
    for i in range(3):
        _task(conn, user_id, f"soak-{run}-1-{i}", "completed", "completed")
    # A different run with a similar prefix must not be counted.
    _task(conn, user_id, f"soak-{run}x-1-0", "failed", None)

    report = verify_soak.collect(conn, run, expected=3)

    assert report.tasks == 3
    assert report.executions_completed == 3
    assert report.problems() == []


def test_failing_run_lists_every_problem(conn, user_id) -> None:
    run = f"t{uuid.uuid4().hex[:12]}"
    _task(conn, user_id, f"soak-{run}-1-0", "completed", "completed")
    _task(conn, user_id, f"soak-{run}-1-1", "scheduled", None)
    _task(conn, user_id, f"soak-{run}-1-2", "failed", "failed")

    report = verify_soak.collect(conn, run, expected=4)
    problems = " | ".join(report.problems())

    assert report.tasks_open == 1
    assert report.tasks_failed == 1
    assert report.tasks_without_execution == 1
    assert "expected 4 tasks, found 3" in problems
    assert "1 tasks still open" in problems
    assert "1 tasks failed" in problems


def test_reads_run_id_and_count_from_the_k6_summary(tmp_path) -> None:
    summary = tmp_path / "soak-summary.json"
    summary.write_text(
        json.dumps(
            {
                "setup_data": {"runId": "1765632000000"},
                "metrics": {"task_submitted": {"values": {"count": 20167}}},
            }
        )
    )
    assert verify_soak.read_summary(str(summary)) == ("1765632000000", 20167)


def test_rejects_run_ids_with_wildcards() -> None:
    with pytest.raises(ValueError):
        verify_soak.name_pattern("abc%")
