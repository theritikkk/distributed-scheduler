# 01 — request lifecycle

![Create-task sequence](../assets/diagrams/03-create-task.svg)

## Creating a task

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant A as API Gateway
    participant R as Redis / local bucket
    participant D as PostgreSQL
    participant M as RabbitMQ
    participant O as Outbox relay
    participant P as Scheduled-event poller

    C->>A: POST /api/v1/tasks + JWT + Idempotency-Key
    A->>A: authenticate + validate body
    A->>R: global ingress token
    R-->>A: allow / deny
    A->>R: per-user task-creation token
    R-->>A: allow / deny
    A->>A: admission check (DB pool + queue depth cache)
    A->>A: resolve jitter, compute base + dispatch_at
    A->>D: BEGIN
    A->>D: insert idempotency_keys (in_progress)
    A->>D: insert tasks (scheduled)
    A->>D: insert outbox task.scheduled
    A->>D: update idempotency_keys (completed)
    A->>D: COMMIT
    A-->>C: 201 task JSON
    O->>D: claim pending outbox rows (SKIP LOCKED)
    O->>D: materialize scheduled_events wakeup
    O->>D: mark outbox published
    P->>D: claim due scheduled_events
    P->>M: publish to scheduler.due
    P->>D: mark scheduled_event published
```

The API does **not** publish to RabbitMQ before the database commit. The task row
and the `task.scheduled` outbox row commit together, which closes the
database-to-broker dual-write gap. The relay may publish twice after a crash
between publish and commit; the due consumer is idempotent.

### Idempotency states

`idempotency_keys` is keyed by `(user_id, key)` and stores a hash of the request
body.

| Existing row | Result |
| --- | --- |
| no row | insert `in_progress`, continue |
| `completed`, same body | replay the stored status/body with `Idempotent-Replayed: true` |
| `completed`, different body | `409` — key reused with a different body |
| `in_progress` | `409` with `Retry-After: 1` |
| `failed` | `409` — use a new key |

The `ON CONFLICT DO NOTHING` insert is the race arbiter, so two concurrent
requests with the same key cannot both create a task.

### When the outbox is disabled

`OUTBOX_ENABLED=false` is the rollback path for the classic single-node stack.
After the task transaction commits, the API calls `publishScheduleWakeup`, which
publishes to `scheduler.delay` with a per-message TTL. That path is deliberately
not used together with quorum queues: quorum queues do not support per-message
TTL, and losing the publish after commit would lose the wakeup.

## Status transitions

```mermaid
stateDiagram-v2
    [*] --> scheduled: one-time or recurring task created
    [*] --> waiting: dependent task created
    scheduled --> running: due consumer creates slot
    running --> completed: result applied
    running --> failed: result after final attempt
    running --> scheduled: recurring result schedules next slot
    waiting --> scheduled: every dependency succeeded
    completed --> scheduled: POST /run, or a dependent re-triggered
    failed --> scheduled: POST /run, or a dependent re-triggered
    scheduled --> paused: POST /pause
    running --> paused: POST /pause (the run finishes)
    waiting --> paused: POST /pause
    paused --> scheduled: POST /resume
    paused --> waiting: POST /resume (dependent)
    scheduled --> cancelled: PUT status=cancelled
    running --> cancelled: PUT status=cancelled
    paused --> cancelled: PUT status=cancelled
    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

`task_executions` has its own status (`pending` → `running` → `completed` /
`failed` / `timeout` / `cancelled`). The task status is the aggregate view; the
execution row is the unit of work and the unit of lease protection.

### Cancel versus delete

Cancelling is `PUT /api/v1/tasks/:id` with `"status": "cancelled"`. It commits a
`task.cancelled` outbox row in the same transaction, and the relay marks the task's
pending `scheduled_events` rows cancelled; the task row and its history stay.
`DELETE /api/v1/tasks/:id` removes the task row (the foreign keys cascade to its
executions and attempts) and commits the same `task.cancelled` row in that transaction,
so its pending timer is cancelled too. Before 2026-12-14 `DELETE` wrote no event and the
timer was left to fire and be skipped by the due consumer.

### Pause, resume and run now

- `POST /api/v1/tasks/:id/pause` locks the row, sets `paused` and commits a
  `task.paused` outbox row. The relay cancels the task's pending `wakeup` timers but
  not a `retry` timer, so a run in progress finishes; the result consumer and the
  reaper never move a task out of `paused`.
- `POST /api/v1/tasks/:id/resume` plans from now: the next cron slot for a recurring
  task (slots that passed while paused are skipped), the stored time for a one-time
  task that has not run (or its earlier outcome if it ran while paused), `waiting` for
  a dependent task, and `running` if a run was still in progress.
- `POST /api/v1/tasks/:id/run` sets the next-run slot to the database's `NOW()` and
  commits `task.scheduled`. The run's result then plans the following cron slot, so a
  recurring schedule continues. `409` while a run is in progress or the task is
  paused or cancelled.

### Dependent tasks

A `dependent` task is created in `waiting` with its edges in `task_dependencies`
(1–20 tasks of the same user; the API refuses self-dependencies and cycles with a
recursive CTE under a per-user advisory lock). It has no timer. When a result marks an
upstream execution `completed`, `trigger_dependents()` (coordinator
`internal/dependencies.py`), in the same transaction, locks each dependent that is
`waiting`, `completed` or `failed` and schedules it if every dependency has a
completed execution newer than the dependent's `last_triggered_at` (or creation).
Failed runs never trigger, and a dependent that is already scheduled, running, paused
or cancelled is not queued twice. `DELETE` refuses (409) to remove a task that others
depend on.

## Why the ID is generated before the insert

The stable jitter offset is derived from the task UUID. Generating the UUID in
the API before `INSERT` means the same identity is used for:

- the `tasks.id` primary key,
- the jitter offset,
- the `dispatch_at` value,
- the outbox `aggregate_id`,
- the worker message `taskId`.

No later process has to recompute or guess the offset.

## Code references

- `api-gateway/src/routes/tasks.ts` — validation, idempotency, transaction.
- `api-gateway/src/scheduling.ts` — offset and `dispatch_at`.
- `api-gateway/src/outbox.ts` — event shape.
- `api-gateway/src/rate-limit/` — rate and admission middleware.
- `coordinator/internal/queue/outbox_relay.py` — relay.
- `coordinator/internal/queue/scheduled_event_poller.py` — due timer publisher.
