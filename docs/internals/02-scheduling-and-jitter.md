# 02 — scheduling and jitter

## The three timestamps

| Timestamp | Meaning | Written by |
| --- | --- | --- |
| `next_execution_time` | The base schedule: the cron occurrence or the requested one-time time | API |
| `dispatch_at` | `next_execution_time` plus the stable jitter offset; the earliest time a worker should see the task | API |
| `scheduled_for` | The base slot copied onto the execution row; part of the unique slot identity | Due consumer |

Jitter moves the **dispatch** time, not the logical schedule. A task scheduled
for 12:00 with 60 s of jitter is still the 12:00 slot; it may be released between
12:00:00 and 12:01:00.

The offset is applied only when the master switch `SCHEDULER_JITTER_ENABLED=true` (API
and coordinator). It defaults to `false`: the API still validates and stores
`jitter_seconds` and `jitter_policy`, but `dispatch_at` equals `next_execution_time`.

## Computing `dispatch_at`

```mermaid
flowchart TD
    Start[Create task] --> Type{schedule_type}
    Type -->|recurring| Cron[parse next cron occurrence in UTC]
    Type -->|one-time| Time[parse next_execution_time]
    Cron --> Base[base timestamp]
    Time --> Base
    Base --> Period{recurring?}
    Period -->|yes| Cap["window = min(jitter_seconds, period_seconds - 1)"]
    Period -->|no| NoCap["window = jitter_seconds"]
    Cap --> Jitter{policy + enabled?}
    NoCap --> Jitter
    Jitter -->|none / disabled / 0| Same["dispatch_at = base"]
    Jitter -->|stable| Hash["offset = uint32_be(sha256(task_id)[0:4]) % (window + 1)"]
    Hash --> Add["dispatch_at = base + offset seconds"]
    Same --> Store[store task]
    Add --> Store
```

The implementation exists twice and must stay in sync:

- TypeScript: `api-gateway/src/scheduling.ts`
- Python: `coordinator/internal/scheduling.py`

```text
stableOffset(task_id, window) =
    uint32_be(SHA-256(task_id)[0..3]) % (window + 1)
```

`window + 1` is inclusive, so both the base time and `base + window` are
reachable. For recurring tasks the window is capped at `period - 1`; otherwise a
one-minute task with 90 s of jitter could be dispatched after the next occurrence
has already become due.

## Due decision

The due consumer does not trust the application clock. While holding the task row
lock it asks PostgreSQL:

```sql
(COALESCE(dispatch_at, next_execution_time) <= NOW()) AS is_due
```

- If the row is not due, it returns a `redeliver` action with the effective
  dispatch time.
- If the row is due and the task is `scheduled`, it inserts one execution for the
  base slot.
- If the insert conflicts on `(task_id, scheduled_for)`, the wakeup was a
  duplicate and the action is `slot_conflict`.
- If the task is no longer `scheduled` (cancelled, already running), it skips.

```mermaid
sequenceDiagram
    participant D as scheduler.due
    participant C as Due consumer
    participant P as PostgreSQL

    D->>C: {taskId}
    C->>P: BEGIN; SELECT ... FOR UPDATE
    P-->>C: task row + is_due
    alt not due
        C->>P: ROLLBACK
        C-->>C: leave the DB timer in place (TTL republish only with DB timers off)
    else due and scheduled
        C->>P: INSERT task_executions (task_id, scheduled_for)
        alt slot already exists
            C->>P: ROLLBACK
            C-->>C: slot_conflict (duplicate wakeup)
        else new slot
            C->>P: UPDATE tasks SET status='running'
            C->>P: INSERT outbox task.dispatch (or direct publish)
            C->>P: COMMIT
            C->>D: ACK
        end
    end
```

## Recurring tasks

After a result is applied, the result consumer computes the next base slot from
the cron expression and the current run, applies the same stable offset, and
writes either an outbox `task.scheduled` row or a direct delay publish. The
`task_executions` unique slot index prevents two coordinators from materializing
the same occurrence.

```mermaid
flowchart LR
    R[result applied] --> Next["next_run_for_task()"]
    Next --> Base["plan_next_slot(): cron in task timezone + misfire policy"]
    Base --> Offset["stable offset for task"]
    Offset --> Dispatch["next dispatch_at"]
    Dispatch --> Outbox["outbox task.scheduled"]
    Outbox --> Timer["scheduled_events wakeup"]
    Timer --> Due["scheduler.due at dispatch_at"]
```

### Time zones

A recurring task's cron fields match the wall clock of its `timezone` (IANA name,
default `UTC`). `next_cron` in `coordinator/internal/scheduling.py` and `parseCronNext`
in `api-gateway/src/scheduling.ts` iterate the cron sequence on naive local wall times
and map each one to an instant with Python's fold=0 rule (PEP 495):

| Local wall time | Example (America/New_York) | Runs at |
| --- | --- | --- |
| Normal | 09:00 | 09:00 local |
| Skipped by spring-forward | 02:30 on 2026-03-08 | 03:30 EDT (keeps the earlier offset) |
| Repeated by fall-back | 01:30 on 2026-11-01 | 01:30 EDT, once |

A sub-hourly schedule pauses for the repeated hour, because its next wall time after
01:45 EDT is 02:00 EST. `tests/scheduling/cron-timezone-cases.json` holds DST cases for
New York, London, Lord Howe (a 30-minute shift) and Kolkata; vitest and pytest both
check them. The API stores the canonical name (`Asia/Kolkata` becomes
`Asia/Calcutta`); the coordinator image installs `tzdata` because slim images have no
zoneinfo, and an unknown name falls back to UTC with a warning.

### Missed runs

`plan_next_slot()` decides what follows a finished run when cron slots have already
passed (an outage, or a run longer than the period):

| `misfire_policy` | Next slot |
| --- | --- |
| `skip` (default) | the next future slot |
| `run_once` | the most recent missed slot, due now |
| `catch_up` | the oldest of the most recent `misfire_catch_up_limit` missed slots |

Each missed slot that runs keeps its own `(task_id, scheduled_for)` identity, and the
next result plans from it, so a catch-up backlog drains in order. The slot that was
already due when an outage began still runs on recovery; the policy covers the slots
after it. If the last run is older than a look-back window
(`3 × (kept + 1) × period + 1 day`), the scan starts there, which bounds the work: a
per-minute task down for 19 days is planned in about 0.1 s.
`scheduler_recurring_slots_skipped_total{policy}` counts slots that will never run
(a lower bound after a look-back jump).

## Retry jitter is separate

Worker retry backoff has its own jitter (`RETRY_JITTER_MODE`):

- `full` (default): uniform `0..ceiling`
- `equal`: uniform `ceiling/2..ceiling`
- `none`: deterministic ceiling

The ceiling is `min(5 min, 5 s × 2^n)`, where `n` is the number of retries already
scheduled (0 for the first), so the first three ceilings are 5 s, 10 s and 20 s; the
exponent is capped at 20
(`_BASE_BACKOFF_MS=5000`, `_MAX_BACKOFF_MS=300000` in `worker/main.py`). This
spreads retry storms; it does not change `dispatch_at` or the execution slot
identity.

## Metrics that expose scheduling behavior

- `scheduler_task_schedule_lag_seconds` — base time to actual dispatch.
- `scheduler_task_dispatch_delay_seconds` — `dispatch_at` to actual dispatch.
- `scheduler_task_jitter_seconds` — observed jitter.
- `scheduler_task_slot_conflicts_total` — duplicate wakeups absorbed by the
  unique slot.

A positive jitter value with a near-zero schedule lag means jitter is working as
designed; a growing schedule lag means the due consumer or the broker is behind.
