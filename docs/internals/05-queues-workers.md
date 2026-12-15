# 05 — queues and workers

![One run, end to end](../assets/diagrams/07-end-to-end-run.svg)

## RabbitMQ topology

```mermaid
flowchart LR
    API[API] -.->|"OUTBOX_ENABLED=false only"| DELAY[scheduler.delay]
    DELAY -.->|TTL expiry| DUE[scheduler.due]
    COORD[Coordinator<br/>relay + timer poller<br/>+ reconciliation] -->|wakeups| DUE
    COORD -->|task.dispatch, retries| TASKS[scheduler.tasks]
    COORD -->|task.result| RESULTS[scheduler.results]
    COORD -->|task.dead_letter| DLX{{scheduler.dlx}}
    WORK[Worker] -.->|"OUTBOX_ENABLED=false only"| RESULTS
    WORK -.->|"OUTBOX_ENABLED=false only"| RETRY[scheduler.retry_delay]
    WORK -->|"nack (malformed message)"| DLX
    TASKS -->|nack / delivery limit| DLX
    DLX --> DLQ[scheduler.tasks.dlq]
    DUE -->|wakeup| COORD
    TASKS --> WORK
    RESULTS --> COORD

    subgraph Quorum
        DUE
        TASKS
        RESULTS
        DLQ
    end
```

- All messages are persistent (`delivery_mode=2`) and queues are durable.
- In `quorum` mode the four queues above are declared as quorum queues with
  queue-level TTL/delivery limits.
- `scheduler.delay` and `scheduler.retry_delay` are **classic-only** rollback
  paths. Quorum mode requires `OUTBOX_ENABLED=true`, so delayed work is in
  `scheduled_events`, not a per-message TTL queue.
- `scheduler.tasks` has no message TTL: accepted work must not expire. Poison
  messages are bounded by `x-delivery-limit=20` and dead-lettered.

## Worker lifecycle

```mermaid
sequenceDiagram
    autonumber
    participant Q as scheduler.tasks
    participant W as Worker
    participant P as PostgreSQL
    participant R as scheduler.results
    participant DLQ as scheduler.tasks.dlq

    Q->>W: task message (delivery_mode=2)
    W->>P: UPDATE task_executions ... RETURNING
    P-->>W: claim + lease_id + attempt
    W->>W: start LeaseHeartbeat
    W->>W: run command (no shell, minimal env, rlimits, timeout) or send HTTP request
    alt success
        W->>P: outbox task.result (lease-guarded)
        W->>Q: ACK
        Note over P,R: the coordinator's relay publishes task.result to scheduler.results
    else retryable failure and attempt <= maxRetries
        W->>P: execution pending, next_attempt_at
        W->>P: outbox task.retry
        W->>Q: ACK
    else final failure
        W->>P: outbox task.dead_letter + task.result
        W->>Q: ACK
        Note over P,DLQ: the relay routes task.dead_letter to the DLQ and task.result to scheduler.results
    end
```

With `OUTBOX_ENABLED=false` (rollback only) the worker publishes the result, retry and
dead letter directly instead of writing outbox rows.

The worker turns `command_payload` into an argument list (`command` split on whitespace,
or `argv` as given) and runs it with `subprocess.run`, without a shell
(`worker/main.py` `execute_task`):

- **Environment.** `sandbox.command_env()` builds the command's whole environment:
  `PATH=/usr/local/bin:/usr/bin:/bin`, `HOME=/tmp`, `LANG=C.UTF-8`, any names in
  `COMMAND_ENV_PASSTHROUGH`, and `SCHEDULER_TASK_ID`, `SCHEDULER_EXECUTION_ID`,
  `SCHEDULER_ATTEMPT`, `SCHEDULER_SCHEDULED_FOR`. Nothing else from the worker
  (database or broker URLs, `.env` secrets) reaches it.
- **Limits.** When any `COMMAND_*` limit is set, the argument list is prefixed with
  `prlimit --cpu=N:N+1 --fsize=... --` (`sandbox.prlimit_argv`; hard limits are capped
  at the worker's own). Where `prlimit` is missing (macOS) the older shim
  `python -I -S limits_exec.py CPU MEM NPROC FSIZE --` does the same. `subprocess`
  restores default `SIGPIPE`/`SIGXFSZ` handling in the child. A command stopped by a
  limit reports it (`CPU time limit exceeded (COMMAND_CPU_SEC)`, `file size limit
  exceeded`). The worker image runs as uid 10001.
- **Namespaces.** After the limits comes `bwrap --unshare-all ... --` (`sandbox.bwrap_argv`):
  new user, PID, IPC, UTS, cgroup and network namespaces, `/` bound read-only, a
  private `/tmp` and `/dev`, and `--share-net` only with `COMMAND_NETWORK=host`. At
  start-up `probe_isolation()` runs `bwrap ... true` with a fresh `/proc`, then with the
  container's `/proc` bound read-only (Docker hides parts of `/proc`, and the kernel then
  refuses a fresh proc mount); `main()` exits if neither works and
  `COMMAND_ISOLATION=namespaces`, and warns if it is `auto`. bubblewrap reports a
  signal death as `128+N`, which `describe_exit` turns back into the limit's name.
- **Worker process.** `protect_worker_process()` sets `PR_SET_DUMPABLE=0` at start-up, so
  commands running as uid 10001 cannot read the worker's `/proc/<pid>/environ` or memory.
- **Missing executables.** `execute_task` resolves the executable against the command's
  `PATH` first; one that is not on the image is rejected (`command_rejected`) rather than
  retried.
- **HTTP.** A `{"http": ...}` payload goes to `http_task.run_http_task()` instead: one
  request per attempt to an address checked to be public, with `Idempotency-Key` and
  an optional HMAC signature. 408/425/429/5xx and network errors retry; other 4xx and
  3xx fail at once.

A payload that can never run — malformed, an executable missing from
`COMMAND_ALLOWLIST` or from the worker image, HTTP tasks disabled, a refused host, an HTTP 4xx — skips the retry
branch: it is failed on the first attempt and dead-lettered with reason
`command_rejected` or `http_rejected`, and `scheduler_worker_tasks_rejected_total`
counts it.

Each worker slot has its own connection, channel, and prefetch of one. This
keeps a slow command from blocking other slots and bounds unacknowledged work to
the slot count.

### Claim SQL

The claim is a single conditional `UPDATE ... FROM tasks`:

- task must still be `running`,
- execution must be `pending`,
- `next_attempt_at` must be null or in the past,
- the update sets `running`, `worker_id`, `lease_id`, `lease_expires_at`,
  `attempt = attempt + 1`,
- a `task_execution_attempts` row records the claim.

A duplicate message therefore finds no claimable row and is acknowledged as an
idempotent skip. It does not run the command twice.

### Lease heartbeat

- Default execution lease: 60 s.
- Heartbeat interval: 20 s; the heartbeat extends `lease_expires_at` only while
  `lease_id` still matches and the execution is still `running`.
- If the heartbeat loses the lease, it stops extending and logs `lease lost`.
- The heartbeat stops before writing the result or retry, so the final update is
  guarded by the current lease id.

### Retry and dead letter

- Retry backoff: `min(5 min, 5 s × 2^attempt)` with full/equal/none jitter.
- The execution returns to `pending` with `next_attempt_at`, and an outbox
  `task.retry` row commits in the same transaction.
- After `max_retries + 1` attempts, the worker writes a `task.result` with
  `failed` and a `task.dead_letter` event. The poison message goes to
  `scheduler.dlx` → `scheduler.tasks.dlq`.

## Reaper

The reaper is the safety net for at-least-once delivery:

```mermaid
stateDiagram-v2
    [*] --> pending: execution created
    pending --> running: worker claim
    running --> completed: result applied
    running --> pending: retry scheduled
    running --> failed: final attempt
    pending --> pending: reaper requeue (expired grace)
    running --> pending: reaper requeue (expired lease)
    running --> failed: reaper finalizes after max attempts
```

It selects with `FOR UPDATE SKIP LOCKED`:

- `pending` executions older than `PENDING_RETRY_GRACE_SEC`,
- `running` executions whose `lease_expires_at < NOW()` (or whose attempt row is
  stale).

It either republishes the existing execution for another attempt or finalizes it
after `max_attempts`. It never creates a new execution row for the same slot.

## Exactly-once effect

RabbitMQ is at-least-once. Exactly-once **effects** come from database guards:

| Guard | Protects against |
| --- | --- |
| `uq_task_executions_slot (task_id, scheduled_for)` | duplicate wakeups creating two executions for one base slot |
| `uq_task_executions_active (task_id) WHERE pending/running` | two live executions for one task |
| claim `WHERE status='pending' AND next_attempt_at <= NOW()` | duplicate messages running the command twice |
| `lease_id` condition on result/retry updates | a stale worker overwriting the new owner |
| result `WHERE completed_at IS NULL` | duplicate result messages |
| `idempotency_keys (user_id, key)` | duplicate API task creation |
| `scheduled_events.dedupe_key` | duplicate timers |

The result is: **at least one delivery, at most one effective execution per slot,
and at most one terminal result per execution.**

## Quorum queue TTL constants

These are part of the declaration and immutable after creation. Changing them
requires draining and recreating the queue.

| Queue | TTL | Delivery limit |
| --- | --- | --- |
| `scheduler.tasks` | none | 20 |
| `scheduler.due` | 1 h | 10 |
| `scheduler.results` | 7 d | 20 |
| `scheduler.tasks.dlq` | 14 d | none |

The values are declared in three places:

- `api-gateway/src/queue.ts`
- `coordinator/internal/queue/topology.py`
- `worker/rabbit_topology.py`

`tests/topology/expected-topology.json` is the shared definition: a pytest
(`tests/topology/`) checks the coordinator and worker declarations against it and a
vitest (`api-gateway/tests/topology.test.ts`) checks the API's, in both classic and
quorum mode. Change all three and the JSON together.

## Code references

- `worker/main.py` — claim, heartbeat, execute, retry, DLQ.
- `coordinator/internal/queue/due_consumer.py` — slot creation.
- `coordinator/internal/queue/result_consumer.py` — lease-guarded result apply.
- `coordinator/internal/queue/reaper.py` — stale execution recovery.
- `coordinator/internal/queue/topology.py`, `worker/rabbit_topology.py`,
  `api-gateway/src/queue.ts` — declarations.
