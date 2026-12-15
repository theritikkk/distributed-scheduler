"""Schedule calculations shared by coordinator paths.

The stable offset is intentionally identical to api-gateway/src/scheduling.ts:
the first four bytes of SHA-256(task_id) modulo (window + 1).
"""
from __future__ import annotations

import hashlib
import logging
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)

MAX_JITTER_SEC = 3600
_MAX_MISSED_SLOT_ADVANCES = 10_000


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def stable_offset(task_id: str, window_sec: int) -> int:
    if window_sec <= 0:
        return 0
    digest = hashlib.sha256(task_id.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big") % (window_sec + 1)


def compute_dispatch_at(
    base: datetime,
    task_id: str,
    jitter_seconds: int,
    period_seconds: int | None,
    *,
    enabled: bool = True,
) -> datetime:
    base = as_utc(base) or base
    if not enabled or jitter_seconds <= 0:
        return base

    window = jitter_seconds
    if period_seconds is not None and period_seconds > 1:
        window = min(jitter_seconds, period_seconds - 1)
    if window <= 0:
        return base

    return base + timedelta(seconds=stable_offset(task_id, window))


TZDATA_MISSING = (
    "IANA time zone data is missing, so tasks with a time zone would run on UTC "
    "wall-clock times. Install it with `pip install -r coordinator/requirements.txt` "
    "(the tzdata package) or the operating system's tzdata package."
)


def timezone_data_available(probe: str = "America/New_York") -> bool:
    """True when zoneinfo can load a real zone. Slim images and some virtualenvs
    have no system zoneinfo, and the tzdata package is then the only source."""
    try:
        ZoneInfo(probe)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False
    return True


@lru_cache(maxsize=256)
def _zone(name: str) -> ZoneInfo | None:
    if name in ("", "UTC"):
        return None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("unknown timezone %r; evaluating cron in UTC", name)
        return None


def cron_period_seconds(
    cron_expression: str, base: datetime, tz: str = "UTC"
) -> int:
    """Return the gap from one cron occurrence to the next after ``base``."""
    try:
        first = next_cron(base, cron_expression, tz)
        second = next_cron(first, cron_expression, tz)
        return max(1, int((second - first).total_seconds()))
    except Exception:
        return 60


def next_cron(base: datetime, cron_expression: str, tz: str = "UTC") -> datetime:
    """Return the next cron occurrence strictly after ``base``, in UTC.

    Cron fields match the wall clock of ``tz``. Local times are mapped with
    fold=0 (PEP 495), as api-gateway/src/scheduling.ts does: a time skipped by
    a spring-forward change keeps the earlier offset (02:30 becomes 03:30), and
    a repeated time resolves to its first occurrence.
    """
    base = as_utc(base) or base
    zone = _zone(tz)
    try:
        if zone is None:
            candidate = croniter(cron_expression, base).get_next(datetime)
            return as_utc(candidate) or candidate
        wall = base.astimezone(zone).replace(tzinfo=None)
        iterator = croniter(cron_expression, wall)
        for _ in range(_MAX_MISSED_SLOT_ADVANCES):
            local = iterator.get_next(datetime)
            instant = local.replace(tzinfo=zone).astimezone(timezone.utc)
            if instant > base:
                return instant
    except Exception:
        logger.warning("invalid cron expression %r; using a one-minute fallback", cron_expression)
        return base + timedelta(minutes=1)
    logger.error("cron %r found no future time in %s; using now+1m", cron_expression, tz)
    return base + timedelta(minutes=1)


def next_future_cron_slot(
    cron_expression: str,
    scheduled_for: datetime,
    now: datetime,
    tz: str = "UTC",
) -> datetime:
    """Advance the base cron sequence until the next slot is in the future.

    Missed slots are skipped by default. This bounds catch-up work after a
    long worker or coordinator outage.
    """
    scheduled_for = as_utc(scheduled_for) or scheduled_for
    now = as_utc(now) or now
    candidate = next_cron(scheduled_for, cron_expression, tz)

    for _ in range(_MAX_MISSED_SLOT_ADVANCES):
        if candidate > now:
            return candidate
        candidate = next_cron(candidate, cron_expression, tz)

    logger.error(
        "cron %r did not advance past now after %s attempts; using now+1m",
        cron_expression,
        _MAX_MISSED_SLOT_ADVANCES,
    )
    return now + timedelta(minutes=1)


MISFIRE_POLICIES = ("skip", "run_once", "catch_up")


@dataclass(frozen=True)
class SlotPlan:
    """Next base slot for a recurring task after one run finishes."""

    slot: datetime
    missed: int  # slots after the finished run that are already in the past
    skipped: int  # of those, how many will never run


def plan_next_slot(
    cron_expression: str,
    scheduled_for: datetime,
    now: datetime,
    tz: str = "UTC",
    policy: str = "skip",
    catch_up_limit: int = 10,
) -> SlotPlan:
    """Choose the next slot when runs were missed (an outage, or a slow run).

    - ``skip``: the next future slot; missed slots never run (the default).
    - ``run_once``: the most recent missed slot runs now, then the schedule
      resumes; older missed slots are skipped.
    - ``catch_up``: missed slots run one after another, oldest first, but only
      the most recent ``catch_up_limit`` of them; older ones are skipped.

    The slot that was already due when an outage began still runs when the
    system recovers; the policy decides what happens to the slots after it.
    After a very long outage the scan starts a bounded look-back window before
    ``now`` instead of at ``scheduled_for``, so ``skipped`` is then a lower bound.
    """
    scheduled_for = as_utc(scheduled_for) or scheduled_for
    now = as_utc(now) or now
    if policy not in MISFIRE_POLICIES:
        policy = "skip"
    keep = {"skip": 0, "run_once": 1}.get(policy, max(1, int(catch_up_limit)))

    start = scheduled_for
    period = cron_period_seconds(cron_expression, now, tz)
    lookback = timedelta(seconds=3 * (keep + 1) * period) + timedelta(days=1)
    if now - start > lookback:
        start = now - lookback

    recent: deque[datetime] = deque(maxlen=keep or 1)
    missed = 0
    candidate = next_cron(start, cron_expression, tz)
    for _ in range(_MAX_MISSED_SLOT_ADVANCES):
        if candidate > now:
            break
        missed += 1
        recent.append(candidate)
        candidate = next_cron(candidate, cron_expression, tz)
    else:
        logger.error(
            "cron %r did not advance past now after %s attempts; using now+1m",
            cron_expression,
            _MAX_MISSED_SLOT_ADVANCES,
        )
        return SlotPlan(now + timedelta(minutes=1), missed, missed)

    if keep and missed:
        return SlotPlan(recent[0], missed, missed - len(recent))
    return SlotPlan(candidate, missed, missed)


def next_run_for_task(
    task_id: str,
    cron_expression: str,
    scheduled_for: datetime,
    now: datetime,
    jitter_seconds: int,
    jitter_policy: str,
    *,
    jitter_enabled: bool,
    tz: str = "UTC",
    misfire_policy: str = "skip",
    catch_up_limit: int = 10,
) -> tuple[datetime, datetime]:
    """Return ``(next_base_slot, next_dispatch_at)`` for a recurring task."""
    plan, dispatch_at = schedule_after_run(
        task_id,
        cron_expression,
        scheduled_for,
        now,
        jitter_seconds,
        jitter_policy,
        jitter_enabled=jitter_enabled,
        tz=tz,
        misfire_policy=misfire_policy,
        catch_up_limit=catch_up_limit,
    )
    return plan.slot, dispatch_at


def schedule_after_run(
    task_id: str,
    cron_expression: str,
    scheduled_for: datetime,
    now: datetime,
    jitter_seconds: int,
    jitter_policy: str,
    *,
    jitter_enabled: bool,
    tz: str = "UTC",
    misfire_policy: str = "skip",
    catch_up_limit: int = 10,
) -> tuple[SlotPlan, datetime]:
    """Plan the next slot and its dispatch time (base slot plus stable jitter)."""
    plan = plan_next_slot(
        cron_expression, scheduled_for, now, tz, misfire_policy, catch_up_limit
    )
    base_next = plan.slot
    effective_jitter = (
        0
        if jitter_policy == "none" or not jitter_enabled
        else jitter_seconds
    )
    dispatch_at = compute_dispatch_at(
        base_next,
        task_id,
        effective_jitter,
        cron_period_seconds(cron_expression, base_next, tz),
        enabled=jitter_enabled,
    )
    return plan, dispatch_at
