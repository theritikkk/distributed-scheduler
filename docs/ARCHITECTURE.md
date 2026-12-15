# Architecture and Design Decisions

This document explains the core design choices in the distributed scheduler — why things are built the way they are, what trade-offs were made, and how the pieces fit together. Written for engineers and interviewers reviewing the project.

The diagrams for everything below — system map, request path, coordinator loops, outbox
routing, queues, worker, failure paths, state machines and the HA lab — are in
[assets/diagrams](assets/diagrams/README.md).

---

## System Overview

The scheduler is split into independent services. The default demo runs them on a single EC2 instance via Docker Compose; the separate `deploy/ha-lab/` topology spreads the data plane across three availability zones (see [HA.md](HA.md)). The service list below is the default Compose stack:

| Service | Language | Role |
|---------|----------|------|
| `api-gateway` | Node.js / TypeScript | Auth + task CRUD REST API |
| `coordinator` | Python | Finds due tasks, dispatches to workers, consumes results |
| `worker-1` … `worker-10` | Python | Execute commands and report status |
| `postgres` | PostgreSQL 15 | Source of truth for tasks, executions, workers |
| `rabbitmq` | RabbitMQ 3 | Message broker between coordinator and workers |
| `redis` | Redis 7 | Shared rate-limit buckets plus optional Phase 7 read/quota caches (never authoritative) |
| `prometheus` | Prometheus | Scrapes metrics from all services |
| `grafana` | Grafana | Dashboards + Loki log queries |
| `loki` | Grafana Loki | Log aggregation (7-day retention) |
| `promtail` | Grafana Promtail | Collects container logs via Docker socket |
| `alertmanager` | Prometheus Alertmanager | Alert routing |
| `rabbitmq-exporter` | kbudde/rabbitmq-exporter | Exposes RabbitMQ queue metrics to Prometheus |

The HA lab replaces the single PostgreSQL/RabbitMQ/Redis instances with Patroni + etcd
PostgreSQL 16.6 (sync standby and async replica), a three-node RabbitMQ cluster with
quorum queues, Redis master/replica + three Sentinels (or optional six-node Cluster),
per-node PgBouncer (`:6432`), per-node HAProxy, and nginx TLS `:8443` on every node with
HTTP health/redirect on `:8081`. API replicas and workers are stateless; all correctness
state still lives in PostgreSQL. The validated results are in [HA.md](HA.md) and the
[test-7 evidence](../screenshots/deployment/test-7/README.md).

---

## Scheduling Design: DB Timers + Reconciliation

### Why not just poll the raw task table every few seconds?

Scanning `tasks` for due work is simple but burns database capacity continuously and ties latency to the poll interval. The scheduler instead keeps a compact, indexed timer table and only publishes rows that are actually due.

### Primary path: PostgreSQL scheduled events

When a task is created or rescheduled, the API computes two times: `next_execution_time` (the durable base cron slot or requested one-time time) and `dispatch_at` (the base time plus an optional stable per-task jitter offset). It commits the task state and a small `task.scheduled` outbox row in one PostgreSQL transaction.

The outbox relay converts that event into `scheduled_events` (`kind=wakeup`, `available_at=dispatch_at`) in the same transaction that marks the outbox row published. A dedicated poller selects due timers with `FOR UPDATE SKIP LOCKED`, publishes to `scheduler.due` with confirms and `mandatory=True`, and marks them published. A crash after publish but before commit can duplicate a wakeup; the dispatch path is idempotent.

The coordinator consumes `scheduler.due`, locks the task row (`SELECT FOR UPDATE`), compares `dispatch_at` with the database clock, inserts exactly one `pending` `task_executions` row per `(task_id, scheduled_for)`, and commits a `task.dispatch` outbox row carrying the full work payload in the same transaction. The relay publishes it to `scheduler.tasks`.

```
Task created / rescheduled
     │
     ▼
outbox (task.scheduled) ── relay ──▶ scheduled_events (kind=wakeup)
                                         │
                                         │ available_at <= NOW()
                                         ▼
                                  scheduled-event poller
                                         │ confirmed publish
                                         ▼
                                   scheduler.due
                                         │
                                         ▼
Coordinator → SELECT ... FOR UPDATE
     │          → ON CONFLICT DO NOTHING (slot + one active execution)
     │          → publish to scheduler.tasks
     ▼
Worker claims execution (lease + attempt) → executes
     │
     ├─ success/final failure → lease-guarded result outbox event
     ├─ retry → DB pending + next_attempt_at + retry outbox event
     └─ crash → reaper requeues same execution after lease expiry
     ▼
Coordinator applies result if lease matches; recurring next slot advances
             (in the task's time zone, under its missed-run policy) and any
             dependent task whose dependencies have all succeeded is scheduled
             in the same transaction
```

### Time zones, missed runs, and task controls

- **Time zones.** A recurring task's cron fields match the wall clock of its IANA
  `timezone`. The API (first run) and the coordinator (every later run) use the same
  rule, Python's fold=0: a skipped wall time keeps the earlier offset (02:30 → 03:30),
  and a repeated one runs once, at its first occurrence. Shared DST cases in
  `tests/scheduling/cron-timezone-cases.json` keep the two implementations in step.
- **Missed runs.** When a run finishes, the coordinator plans the next slot from that
  run's slot. If slots have passed meanwhile, `misfire_policy` decides: `skip` the
  next future slot, `run_once` the latest missed slot, or `catch_up` the missed slots in
  order, at most `misfire_catch_up_limit`. Each catch-up run keeps its own
  `(task_id, scheduled_for)` identity.
- **Pause, resume, run now.** Pause sets `paused` and writes `task.paused`; the relay
  cancels pending wakeups but not the retry timer of a run in progress, and the result
  consumer and reaper leave a paused task paused. Resume plans from now. Run now moves
  the next-run slot to the database's `NOW()`; the run's result then plans the
  following cron slot, so the regular schedule continues.
- **Dependent tasks.** A `dependent` task waits (`waiting`) with no timer. In the
  transaction that marks an upstream execution `completed`, the result consumer locks
  each dependent and schedules it when every dependency has a completed execution newer
  than the dependent's last trigger. Locks follow dependency edges and cycles are
  refused at the API, so concurrent results cannot deadlock.

### Safety net: slow reconciliation

Brokers restart, consumers disconnect, and a poller can fall behind. A background poller in the coordinator (default every 120s, `SCHEDULER_RECONCILE_INTERVAL_SEC`) also scans PostgreSQL for `scheduled` tasks already due and nudges them to `scheduler.due`. This is intentionally infrequent — it is a recovery mechanism, not the primary path. The reaper separately recovers pending retries after `PENDING_RETRY_GRACE_SEC`.

### Trade-offs

| | DB-backed timers | Classic per-message TTL | Raw task polling |
|---|---|---|---|
| Source of truth | PostgreSQL, inspectable | Broker queue contents | PostgreSQL |
| Broker HA | Compatible with quorum queues | TTL queues cannot be quorum | Compatible |
| Extra DB work | One indexed poller query per interval | None | Repeated scans of the task table |
| Latency | Bounded by poll interval (default 1s) | Near-zero for the head message | Tied to scan interval |
| Recovery | Re-poll / reconciliation / reaper | Reconciliation (head-of-line TTL can delay) | Next scan |

The classic TTL queues remain available only for the `OUTBOX_ENABLED=false` rollback. `RABBITMQ_QUEUE_TYPE=quorum` is rejected unless both the outbox and DB timers are enabled.

---

## Why RabbitMQ?

Using a queue between coordinator and workers instead of direct calls gives:

- **Reliability** — durable queues and persistent messages mean tasks survive worker crashes and broker restarts.
- **Decoupling** — coordinator does not know or care which worker runs a task.
- **Scalability** — multiple workers consume in parallel from the same queue; adding a worker requires no code changes.
- **Back-pressure** — the queue absorbs bursts while workers catch up at their own pace.

RabbitMQ specifically was chosen for its mature AMQP support, dead-letter exchange (DLX) mechanism (used for DLQ routing, and for TTL scheduling only in the `OUTBOX_ENABLED=false` rollback), and excellent management UI for debugging.

### Queue topology

| Queue | Purpose |
|-------|---------|
| `scheduler.due` | Due wakeups from the DB timer poller (or reconciliation). |
| `scheduler.tasks` | Full task payloads consumed by workers. |
| `scheduler.results` | Worker results consumed by coordinator to update DB. |
| `scheduler.tasks.dlq` | Poison messages after `TASK_MAX_RETRIES` exhausted. |
| `scheduler.delay` | **Rollback only** (`OUTBOX_ENABLED=false`): per-message TTL wakeups. Not declared in quorum mode. |
| `scheduler.retry_delay` | **Rollback only**: per-message TTL retries. Not declared in quorum mode. |

---

## Retry Chain and DLQ

On failure, the worker updates the same execution to `pending`, clears the lease, sets `next_attempt_at = NOW() + backoff`, closes the current attempt row, and inserts a `task.retry` outbox row in the same transaction. The relay materializes it as a `scheduled_events` row (`kind=retry`, `available_at=retryAt`). The timer poller publishes the stored worker message to `scheduler.tasks` when due; no per-message TTL is involved. If a duplicate task message arrives before `next_attempt_at`, the worker acks it because the retry is already durable in PostgreSQL.

After the initial attempt plus `TASK_MAX_RETRIES` (default 3) failures, the worker commits `task.dead_letter` and `task.result` outbox rows in one transaction before acking. The relay routes the former to `scheduler.tasks.dlq` via `scheduler.dlx` and the latter to `scheduler.results`. The durable attempt count in PostgreSQL is authoritative. This prevents infinite retry loops and isolates poison messages for inspection.

```
scheduler.tasks
      │
      ▼ failure
execution pending + next_attempt_at + task.retry outbox
      │
      ▼ relay
scheduled_events (kind=retry)
      │
      │ poller at available_at
      ▼
scheduler.tasks  (retry attempt)
      │
      │ retries exhausted
      ▼
scheduler.tasks.dlq  +  failed result → coordinator → DB
```

The direct `scheduler.retry_delay` TTL path is used only when `OUTBOX_ENABLED=false`.

---

## Idempotency and Leases

At-least-once delivery means the same message can be delivered more than once (after broker restart, nack, etc.). The system handles this at several layers:

**API idempotency**: `POST /tasks` accepts an optional `Idempotency-Key`. The API canonicalizes the request body (sorted object keys), hashes it with SHA-256, and atomically claims `(user_id, key)` in `idempotency_keys` inside the same transaction as the task insert and stored response. A concurrent replay blocks on the unique key, then returns the stored `201` response without creating another task. A different body with the same key returns `409`. The coordinator deletes expired keys.

**Dispatch**: the coordinator inserts an execution with `ON CONFLICT DO NOTHING`, backed by unique `uq_task_executions_slot` on `(task_id, scheduled_for)` and `uq_task_executions_active` on `task_id` for `pending`/`running`. Duplicate wakeups cannot create a second execution or a second active attempt.

**Worker claim**: the worker atomically changes `pending → running` only when the retry deadline has passed, sets `worker_id`, a fresh `lease_id`, `lease_expires_at`, and increments `attempt`. It inserts a `task_execution_attempts` row in the same transaction. A duplicate delivery finds the execution already running/completed and acks without executing.

**Lease heartbeat and result guard**: a heartbeat thread extends `lease_expires_at` every 20s while the command runs. Results include `executionId`, `leaseId`, `workerId`, and `attempt`; the coordinator applies them only with the matching `lease_id`, `status = 'running'`, and `completed_at IS NULL`. A stale worker cannot overwrite a newer attempt.

**Reaper**: every 15s the coordinator recovers executions whose lease expired or whose pending dispatch was never claimed. It closes the failed attempt, returns the same execution to `pending`, and republishes it. After `max_attempts` it marks the execution and task failed. Pending retries with a future `next_attempt_at` are not reaped. Recurring rescheduling remains guarded by `status <> 'cancelled'`, so a late result cannot undo cancellation.

The execution-history API exposes the attempt rows, and `task_executions.worker_id`/`attempt` identify the current owner. State changes that produce work are committed with an outbox row, so a crash between the database commit and RabbitMQ publish cannot strand a task. The reaper remains the recovery path for expired leases and lost control-plane wakeups.

---

## Transactional Outbox

PostgreSQL is the source of truth. Every state change that has a downstream RabbitMQ event writes an `outbox` row in the same transaction:

| Producer | Event | Destination |
|----------|-------|-------------|
| API create/update | `task.scheduled` | `scheduled_events` (wakeup) → poller → `scheduler.due` |
| API update to `status: cancelled` | `task.cancelled` | cancels pending `scheduled_events`; due consumer also skips the task |
| Due consumer | `task.dispatch` | `scheduler.tasks` |
| Coordinator result consumer | `task.scheduled` | `scheduled_events` (wakeup) → poller → `scheduler.due` |
| Reaper | `task.dispatch` | `scheduler.tasks` |
| Worker retry | `task.retry` | `scheduled_events` (retry) → poller → `scheduler.tasks` |
| Worker final result | `task.result` | `scheduler.results` |
| Worker max-retry failure | `task.dead_letter` | `scheduler.dlx` → `scheduler.tasks.dlq` |

The coordinator runs one relay by default. It selects `pending` rows with `FOR UPDATE SKIP LOCKED`, claims each aggregate with `pg_try_advisory_xact_lock`, publishes with publisher confirms and `mandatory=True`, and marks the row published only after confirmation. A crash after publish but before the status commit duplicates the event; consumers are idempotent. Publish failures use full-jitter exponential backoff and eventually move to `failed` for alerting; broker connection failures leave rows pending without burning attempts. Published rows are deleted after seven days by default.

Scheduled and retry events are materialized into `scheduled_events` inside the relay transaction instead of being published as TTL messages. The timer poller uses the same confirm and `mandatory=True` contract. If an early duplicate wakeup arrives, the due consumer leaves the authoritative DB timer in place. Reconciliation remains a direct publisher-confirm operation and is the final safety net.

Set `OUTBOX_ENABLED=false` in all services to roll back to direct publisher-confirm delivery. The table and pending rows are retained; do not delete unpublished rows during a rollback. Also set `SCHEDULED_EVENTS_ENABLED=false`; the timer table is retained and reconciliation/reaper recover affected tasks.

---

## Optional Phase 7 Accelerators

PostgreSQL remains authoritative; the Phase 7 features are default-off and fail open:

- **Read cache** — short-TTL Redis cache for task reads and paginated execution history.
  Updates/deletes invalidate the task key and bump a per-task generation, so execution
  pages become unreachable without a key scan.
- **Idempotency-response cache** — caches completed `Idempotency-Key` responses with the
  canonical request hash. The durable `idempotency_keys` row is still written in the task
  transaction; a cache miss falls back to PostgreSQL.
- **Weighted tenant quotas** — `tenant_quotas` rows scale a tenant's admission rate and
  burst (`base × weight`). Missing/disabled rows use configured defaults, never unlimited
  access. Quotas affect admission only; the broker remains FIFO.
- **Sharded global ingress limiter** — the global token bucket is split across
  `GLOBAL_INGRESS_SHARDS` Redis keys (default 16) and routed by a hash of the client key
  (the client hash only picks the shard; every shard is one shared key, so the total stays
  at `GLOBAL_INGRESS_RPS`; see [internals/04](internals/04-rate-limiting.md)),
  reducing a single hot key/slot.
- **W3C tracing** — `traceparent` rides the outbox and `scheduled_events` into the
  coordinator and worker, so one trace spans API → timer delay → execution → result.
- **Archival** — terminal executions/attempts and published/failed outbox rows are copied
  to archive tables in bounded transactions. Live-table partitioning is deliberately not
  used because the unique slot and active-execution indexes cannot be preserved unchanged
  under a time partition key.

The design and failure behavior are detailed in
[internals/09](internals/09-cache-quotas-tracing-archival.md); the enablement order and
rollback are in the [Phase 7 runbook](runbooks/phase7-scaling.md).

## Worker Design: Named Replicas

The ten workers (`worker-1` … `worker-10`) are declared as separate named services in `docker-compose.yml` rather than using `deploy.replicas`. This was a deliberate choice for observability:

- Each worker has a unique `WORKER_ID` environment variable and a unique host port (`9101`–`9110`).
- Prometheus can scrape each worker independently at its own target, giving per-worker metrics in Grafana.
- With `deploy.replicas`, all replicas share a single DNS name and Prometheus would only reach one of them round-robin.

Each worker registers its base ID in the `workers` table on startup and sends a heartbeat every 20 seconds. The coordinator marks workers `offline` if their heartbeat is stale by more than 2 minutes. Worker registration heartbeats are separate from execution leases: a worker can be healthy but still lose a specific execution lease if its command outlives the lease heartbeat.

Each worker process runs up to eight consumer slots (`WORKER_CONCURRENCY`, default 1). A slot owns its own RabbitMQ confirm connection, channel, and `prefetch_count=1`, and uses the slot identity `${WORKER_ID}-${slot}` in claims, results, and metrics. DB access uses a bounded `psycopg2.pool.ThreadedConnectionPool`; command output is capped by `MAX_OUTPUT_BYTES`. A SIGTERM stops consumers through Pika's thread-safe callback API so in-flight callbacks can finish or be redelivered.

---

## Observability Design

### Metrics

The default Compose stack scrapes four job groups:

- `api-gateway:3000/metrics` — HTTP rates/latency, rate-limit decisions, fallback/circuit state, admission rejections, and DB pool utilization/waiters
- `coordinator:9090/metrics` — dispatch rates, reconciliation nudges, results applied, stale-lease rejections, executions reaped, idempotency keys cleaned, workers marked offline, applied jitter, schedule lag, dispatch delay, recurring drift, slot conflicts, queue depth, backpressure state, and consumer reconnects
- `worker-1:9100` … `worker-10:9100` — per-worker task starts, completions, acks, duration histogram, retry backoff, lease heartbeat failures/losses, DLQ count
- `rabbitmq-exporter:9419` — queue depths and message rates per queue

The worker metrics use a `worker_id` label so Grafana can break down utilization per replica. `monitoring/prometheus.ha.yml` adds Patroni (`:8008`), HAProxy (`:8404`), PgBouncer (`:9127`), Redis (`:9121`), nginx (`:9113`), and node-exporter (`:9100`) jobs. The 2026-11-12 AWS run reported 29/29 targets; the current tree adds the nginx and node-exporter jobs (11 HA jobs in total), and the 2026-12-12 and 2026-12-13/14 runs reported 35/35 targets up. The historical 29/29 count is not rewritten.

### Logs

Promtail uses Docker socket discovery to collect logs from every container automatically — no per-service config. Each log line is tagged with `service`, `container`, and `stream` labels and shipped to Loki. Grafana's Explore tab supports LogQL queries for debugging and correlating metrics with logs.

### Alerts

The **60 rules** in `monitoring/prometheus/alerts.yml` cover target health, queue backlog, DLQ growth, worker consumer down, ack rate zero, high retry rate, high schedule lag, duplicate slot conflicts, recurring drift, lease reaping, stale-lease rejection, outbox backlog/lag/failures, DB timer lag/failures/backlog, rate-limit fallback/circuit state, admission rejections, DB saturation, coordinator backpressure pauses/stale signals, consumer reconnects, pull-loop liveness, due-queue backlog, RabbitMQ alarms/partitions, Patroni/HAProxy/PgBouncer/Redis/nginx HA signals, WAL-G backup/WAL archiving health, cache/quotas/tracing/archival health. HA-only selectors require `topology="ha"`, so the single-node stack does not match them.

`RabbitMQQueueConsumersMissing` is intentionally scoped to `scheduler.tasks`: the coordinator drains `scheduler.due` and `scheduler.results` with `basic_get()` pull loops, which RabbitMQ reports as zero consumers by design. `CoordinatorConsumerLoopStalled` uses the application heartbeat `scheduler_consumer_last_seen_timestamp_seconds` instead.

---

## Security Model

- PostgreSQL and RabbitMQ AMQP port (5672) are not exposed to the host — `expose:` rather than `ports:`. Only the RabbitMQ management UI (15672) is optionally accessible.
- Loki (3100) is internal only.
- Client traffic reaches the HA lab through per-node nginx TLS on `:8443`; `:8081` is health/redirect only, and plaintext HAProxy `:8080` is restricted to the VPC. There is no public plaintext API path.
- All secrets are loaded from `.env` via `env_file` — nothing is hardcoded in `docker-compose.yml`.
- Deployments use a scoped, assumed IAM role; EC2 uses an instance profile, not static keys. Alertmanager credentials come from environment variables and are never committed.
- API, coordinator, and worker configuration is validated at startup. Production requires explicit `DATABASE_URL`, `RABBITMQ_URL`, and a non-default `JWT_SECRET` of at least 32 characters.
- JWT authentication on all task endpoints.
- Grafana has login enabled by default (`GF_USERS_ALLOW_SIGN_UP: false`).

---

## Command Execution Trade-offs

Workers run `command_payload` as a subprocess **without a shell**. The payload is either `{"command": "prog a b"}`, split on whitespace, or `{"argv": ["prog", "a b"]}`, passed as given; either way `subprocess.run` gets an argument list, with a timeout (`COMMAND_TIMEOUT_SEC`, default 300 s) and captured output capped at `MAX_OUTPUT_BYTES`. Pipes, redirects, globs and `$VAR` expansion are never interpreted. `COMMAND_ALLOWLIST` lists the executables that may run, matched exactly against the first argument; the worker enforces it and the API rejects disallowed payloads with `400` when it has the same list. A payload that can never run (malformed, or not on the list) fails on the first attempt without retries and is dead-lettered with reason `command_rejected`. This is flexible for demonstration but has implications:

**Pros**: easy to show end-to-end execution with any executable, no pre-registration of task types required, and no shell-injection surface from metacharacters.

**Cons**: with an empty allowlist (the default) any executable on the worker image can run, so untrusted payloads are a risk; set `COMMAND_ALLOWLIST` in production. Allowed executables can still be given any arguments.

**Containment (since v1.8.0)**: a command never inherits the worker's environment, which holds `DATABASE_URL`, `RABBITMQ_URL` and, under Compose, everything in `.env`. It gets `PATH`, `HOME`, `LANG`, the names listed in `COMMAND_ENV_PASSTHROUGH`, and the run's identifiers (`SCHEDULER_TASK_ID`, `SCHEDULER_EXECUTION_ID`, `SCHEDULER_ATTEMPT`, `SCHEDULER_SCHEDULED_FOR`). The worker image runs as an unprivileged user, and `prlimit` applies per-command `RLIMIT_CPU` (`COMMAND_CPU_SEC`, default the timeout), `RLIMIT_FSIZE` (`COMMAND_MAX_FILE_MB`, default 64) and, opt-in, `RLIMIT_AS` and `RLIMIT_NPROC` (`preexec_fn` is not safe in a threaded parent, so the limits are set by a separate program).

**Isolation (since v1.9.0)**: each command runs under bubblewrap in its own user, PID, IPC, UTS, cgroup and network namespaces, with the filesystem read-only and a private `/tmp`. It cannot see or signal the worker or other commands, and by default has no network, so it cannot reach PostgreSQL, RabbitMQ, Redis or a cloud metadata endpoint. The worker also marks itself non-dumpable, which keeps a same-user command from reading its environment through `/proc` even without namespaces. Workers need a seccomp profile that allows namespaces (`worker/seccomp-namespaces.json`, Docker's default plus six calls); with `COMMAND_ISOLATION=auto` a host that forbids them runs commands without namespaces and logs it. Limits and namespaces together cost about 5 ms per command. A per-command cgroup is not implemented. See the [command isolation runbook](runbooks/command-isolation.md).

**HTTP tasks**: `{"http": {...}}` replaces a command with one signed request per attempt, which is how managed schedulers call user code. The worker resolves the host once, refuses non-public addresses (including cloud metadata at 169.254.169.254) unless `HTTP_TASK_ALLOW_PRIVATE=true`, and connects to the address it checked, so DNS rebinding cannot redirect the request. The execution id goes out as `Idempotency-Key`, so a receiver can drop the duplicate that at-least-once delivery can produce. 2xx completes; 408/425/429/5xx and network errors retry with the normal backoff; other 4xx and 3xx fail at once (`http_rejected`). Off by default (`HTTP_TASKS_ENABLED`).

---

## High Availability (Lab)

The HA lab was built to prove the failure behavior, not to claim production readiness:

| Drill (2026-11-12) | Result | RPO | RTO |
|---|---|---|---|
| PostgreSQL primary loss | 720/720 tasks completed exactly once; node2 promoted, node1 stayed sync standby | 0 | 1 s to leader; 5.28 s max client pause |
| RabbitMQ queue-leader loss | 200-message backlog retained and completed exactly once | 0 confirmed messages lost | 2 s election |
| Redis master loss (enforce mode) | 0 5xx; circuit opened then closed; local fallback served limits | Rate-limit state is ephemeral | Sentinel 5.95 s; proxy 6.96 s |
| API + HAProxy node failure | 717/720 accepted; all accepted tasks completed; 3 client failures during recovery | 0 accepted tasks lost | API 48 s; HAProxy 57 s |

Later runs on the same lab design:

| Drill (2026-12-12 test-8, 2026-12-13/14 test-9) | Result | RPO | RTO |
|---|---|---|---|
| PITR restore (test-8, again after rebuild in test-9) | Base backup + archived WAL replayed into an isolated volume; test-9 recovered a marker row written after the backup | 0 for archived WAL | 7 s to promoted and queryable, both runs |
| RabbitMQ quorum partition (test-8) | 2/3 stayed writable, 1/3 lost quorum; both majority canaries present exactly once after heal | 0 accepted messages lost | 23 s minority window |
| Redis Sentinel master loss (test-8) | Sentinel promoted node3; old master rejoined | Rate-limit state is ephemeral | 10 s |
| Container-level node/AZ loss (test-8) | All containers on node3 stopped; 3/3 endpoints and brokers restored | 0 | PostgreSQL 17 s, API 20 s, RabbitMQ 24 s, rejoin 47 s |
| Redis Cluster master loss (test-9) | Cross-AZ replica promoted; API stayed healthy | Rate-limit state is ephemeral | 12 s; 9 s during the soak |
| Whole-instance termination (test-9) | 2/3 RabbitMQ, API and etcd/Patroni survived; node rebuilt with Terraform | 0 (sync standby) | PostgreSQL 33 s, API 38 s, RabbitMQ 42 s, Redis slot owner 46 s |
| 15-minute soak, 10 VUs, failover at minute 2 (test-9) | 22,186 requests, 0.00 % failed, 20,167 tasks submitted | n/a | p95 47.8 ms, p99 64.3 ms |

The lab uses Spot instances, self-managed Patroni/etcd, and per-node nginx TLS with an
optional Route53 multivalue DNS name, so it is not a production deployment. Test-9 also
proved alert delivery to the real PagerDuty Events API (HTTP 202) and an external HTTPS
receiver. The lab was destroyed on 2026-12-14. See
[HA.md](HA.md), the [failover runbook](runbooks/failover.md), the
[drill README](../deploy/ha-lab/drills/README.md), and the
[test-9 evidence](../screenshots/deployment/test-9/README.md).

## Failure Scenarios

| Failure | What happens |
|---------|-------------|
| PostgreSQL primary loss | Patroni promotes the synchronous standby; PgBouncer drops broken server connections and reconnects through HAProxy's `/primary` backends. Committed tasks, outbox rows, and timers survive. The 2026-11-12 drill completed 720/720 tasks with RPO 0. |
| RabbitMQ node loss | Quorum leader election keeps the queue available while a majority survives. Confirmed messages are replicated; the 2026-11-12 drill retained and drained a 200-message backlog exactly once. |
| Redis loss | The API circuit opens and falls back to a smaller per-replica local bucket; rate-limit state resets. The 2026-11-12 enforce-mode drill produced no 5xx, and the circuit closed after Redis returned. |
| API/HAProxy node loss | HAProxy removes a dead API backend; nginx removes a dead node after `max_fails=2`. In-flight requests can fail during the detection window. The 2026-11-12 drill accepted 717/720 requests and completed all accepted work. |
| Worker crashes mid-execution | Lease stops heartbeating. If RabbitMQ redelivers the unacked message first, the next worker finds the execution still `running` and acks it without running anything. After the 60 s lease expires, the reaper (every 15 s) returns the same execution to `pending` and re-dispatches it for a new attempt; no second execution is created. The stale result, if it later arrives, is rejected by lease mismatch. |
| Broker restart | Durable queues and persistent messages preserve in-flight tasks. Future wakeups/retries are in PostgreSQL `scheduled_events`, so the timer poller and outbox relay redrain them; in quorum mode a single broker loss is tolerated. |
| Coordinator restart | The outbox relay, timer poller, result consumer, and reaper resume from PostgreSQL. Pending timers remain scheduled; nothing depends on coordinator memory. |
| Poison payload | Retried with exponential backoff, then isolated to DLQ after max retries. Coordinator marks execution as `failed`. |
| Worker heartbeat stops | Coordinator marks worker `offline` after 2 minutes. Any execution lease is recovered independently by the reaper. |
| Stale worker result | Result rejected because its `lease_id` no longer matches the active attempt. |

---

## What This Project Demonstrates

- Event-driven distributed orchestration
- Hybrid delay scheduling: PostgreSQL `scheduled_events` timers plus RabbitMQ quorum queues
- Idempotent message processing under at-least-once delivery
- Retry pipelines with exponential backoff and DLQ isolation
- Transactional outbox, leases, and execution-slot uniqueness
- Reconciliation-based self-healing
- Worker lifecycle tracking and heartbeat monitoring
- Per-replica metrics and independent Prometheus scraping
- Full observability stack: metrics, structured logs, alerting (60 rules)
- Multi-AZ HA lab: Patroni/etcd, quorum queues, Redis Sentinel or Cluster, PgBouncer, per-node nginx TLS/HAProxy
- S3-backed WAL-G PITR with lifecycle retention and backup/archive alerts
- Critical→PagerDuty and warning→Slack routing with config tests
- Measured failover behavior (RPO/RTO) under live PostgreSQL, RabbitMQ, Redis, and API-node failures
- Opt-in Phase 7 accelerators that fail open to PostgreSQL: cache, tenant quotas, tracing, archival
- Production-style deployment on AWS EC2 with Docker Compose and SSM
