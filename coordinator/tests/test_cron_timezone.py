"""Cron evaluation in a task's time zone, against the cases the API also checks."""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from internal.scheduling import cron_period_seconds, next_cron, next_run_for_task

CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "tests/scheduling/cron-timezone-cases.json").read_text()
)["cases"]


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


@pytest.mark.parametrize("case", CASES, ids=[c["why"] for c in CASES])
def test_shared_time_zone_cases(case) -> None:
    current = _utc(case["after"])
    produced = []
    for _ in case["expected"]:
        current = next_cron(current, case["cron"], case["timezone"])
        produced.append(current.isoformat().replace("+00:00", "Z"))
    assert produced == case["expected"]


def test_unknown_time_zone_falls_back_to_utc() -> None:
    base = _utc("2026-12-15T10:15:00Z")
    assert next_cron(base, "0 * * * *", "Mars/Olympus_Mons") == _utc("2026-12-15T11:00:00Z")


def test_period_follows_the_local_day_across_dst() -> None:
    # 23-hour day on the spring-forward date in New York.
    base = _utc("2026-03-07T12:00:00Z")
    assert cron_period_seconds("0 12 * * *", base, "America/New_York") == 23 * 3600


def test_next_run_for_task_uses_the_time_zone() -> None:
    scheduled_for = _utc("2026-12-15T03:30:00Z")  # 09:00 IST
    base, dispatch = next_run_for_task(
        "task-1",
        "0 9 * * *",
        scheduled_for,
        _utc("2026-12-15T03:31:00Z"),
        0,
        "stable",
        jitter_enabled=False,
        tz="Asia/Calcutta",
    )
    assert base == dispatch == _utc("2026-12-16T03:30:00Z")
    assert base.tzinfo == timezone.utc


def test_timezone_data_check(monkeypatch) -> None:
    from internal import scheduling

    assert scheduling.timezone_data_available()

    def missing(name):
        raise scheduling.ZoneInfoNotFoundError(name)

    monkeypatch.setattr(scheduling, "ZoneInfo", missing)
    assert not scheduling.timezone_data_available()
    assert "pip install -r coordinator/requirements.txt" in scheduling.TZDATA_MISSING
