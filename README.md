# Distributed Task Scheduler

A fault-tolerant, distributed cron-as-a-service that schedules one-time and recurring tasks and executes them across multiple worker nodes. Built with a microservices architecture, message queues, and production-oriented reliability patterns.

[![CI](https://github.com/theritikkk/distributed-scheduler/actions/workflows/ci.yml/badge.svg)](https://github.com/theritikkk/distributed-scheduler/actions/workflows/ci.yml)

---

## Table of Contents

- [Architecture](#architecture)
- [Components](#components)
- [Data Flow](#data-flow)
- [Database Schema](#database-schema)
- [Quick Start](#quick-start)
- [Environment Variables](#environment-variables)
- [API Reference](#api-reference)
- [Local Development](#local-development)
- [Monitoring Stack](#monitoring-stack)
- [Runbooks and HA](#runbooks-and-ha)
- [Deployment on AWS](#deployment-on-aws)
- [Benchmark](#benchmark)
- [Live Evidence](#live-evidence)
- [Project Structure](#project-structure)
- [License](#license)

---

## Architecture

![System map](docs/assets/diagrams/01-system-map.svg)

*System map of the default Compose stack; the magenta line is one task's path. Twelve more
diagrams — gateway pipeline, create-task transaction, coordinator loops, outbox routing,
queues, one run end to end, worker, failure paths, state machines, duplicate guards,
backpressure and the HA lab — are in [docs/assets/diagrams](docs/assets/diagrams/README.md).
The earlier v1.6.0 overview ([architecture.png](docs/assets/architecture.png)) and the
[Phase 7 scaling plane](docs/assets/phase7-scaling.png) are kept as historical images.*

```
                    ┌─────────────────────────────────────────────────────────┐
                    │                  API Gateway (Node.js/TS)               │
                    │  REST CRUD · JWT Auth · Rate Limit · Input Validation   │
                    └───────────────────────────┬─────────────────────────────┘
                                                │ task + outbox (one transaction)
                    ┌───────────────────────────▼──────────────────────────-─┐
                    │                      PostgreSQL                        │
                    │  users · tasks · task_executions · attempts · keys     │
                    │  outbox · scheduled_events                             │
                    └───────┬───────────────────────────────────┬───────────-┘
                            │                                   │
          ┌─────────────────▼──────────────-──┐    ┌────────────▼────────────────┐
          │       Coordinator (Python)        │    │          RabbitMQ           │
          │  · Outbox → DB timers → due       │───▶│  scheduler.due              │
          │  · Dispatch work to workers       │    │  scheduler.tasks            │
          │  · Lease-guarded results          │◀───│  scheduler.results          │
          │  · Slow reconciliation (120s)     │    │  scheduler.tasks.dlq (DLQ)  │
          │  · Reaper + worker heartbeats     │    │  (TTL queues: rollback only)│
          └────────────────────────────────-──┘    └────────────┬────────────────┘
                                                   │ consume
                    ┌──────────────────────────────▼───────────────────────────┐
                    │           worker-1 … worker-10 (Python)                  │
                    │  · Register + heartbeat in DB                            │
                    │  · Atomic claim + execution lease + attempt history      │
                    │  · Durable retry via outbox → scheduled_events           │
                    │  · Lease-guarded result → outbox → scheduler.results     │
                    └──────────────────────────────────────────────────────────┘
```

The API also talks to Redis for optional shared rate-limit buckets and Phase 7 read/quota caches, and to an OTLP collector when tracing is enabled. Neither is authoritative: PostgreSQL still owns tasks, execution slots, leases, idempotency, the outbox, and timers.

### Key Design Decisions

**DB-backed timers over broker TTL** — when a task is created, the API commits the task and a `task.scheduled` outbox event in one transaction. The relay materializes it into `scheduled_events`, and a poller publishes due rows to `scheduler.due`. Timers survive broker restarts in PostgreSQL, are inspectable, and work with quorum queues. The classic TTL queues remain only for the `OUTBOX_ENABLED=false` rollback.

**Base schedule separate from dispatch time** — `next_execution_time` is the durable, user-visible cron slot (or the requested one-time time). `dispatch_at` is the actual wakeup time and may include a stable per-task offset. `(task_id, scheduled_for)` uniquely identifies one execution slot, so duplicate wakeups cannot insert a second execution.

**Stable, opt-in jitter** — recurring tasks default to `jitter_seconds = 0`, preserving exact cron behavior. Clients can opt into a bounded stable offset; one-time tasks remain exact unless they explicitly request jitter. Offsets are applied only when the master switch `SCHEDULER_JITTER_ENABLED=true`; it defaults to `false`, in which case the requested `jitter_seconds` is stored but `dispatch_at` equals the base time. Turning it off is also the rollback.

**Slow reconciliation as a safety net** — a background poller (default every 120s, randomized by ±20%) scans PostgreSQL for any `scheduled` tasks with `dispatch_at <= NOW()`, catching anything missed due to broker restarts, timer-poller lag, or rollback edge cases.

**Durable API idempotency** — `POST /tasks` accepts an optional `Idempotency-Key`. The key, canonical request hash, and stored response are committed in the same PostgreSQL transaction as the task row. Replaying the same key/body returns the original response without creating another task; reusing the key with a different body returns `409`. Expired keys are removed by the coordinator.

**Leases and attempt history** — the coordinator creates executions as `pending`; a worker atomically claims one, obtains a lease, and heartbeats while the command runs. Results must match the current `lease_id`, so a stale worker cannot overwrite a newer attempt. Every claim is recorded in `task_execution_attempts`, and the reaper recovers expired leases or lost dispatches by re-publishing the same execution for another attempt.

**Idempotent result handling** — result updates require the matching execution lease and only apply when `completed_at IS NULL`, so duplicate deliveries and stale results do not double-advance task state. Delivery is at-least-once; command side effects themselves are not guaranteed exactly-once.

**Task controls beyond the schedule** — tasks can be paused (pending wakeups cancelled, an in-flight run finishes, the result leaves the task paused), resumed (the next run is planned from now) and run once on demand. A `dependent` task has no schedule of its own: the result consumer checks, in the same transaction that records an upstream success, whether every task it depends on has succeeded since its last trigger, and schedules it then. Cron schedules can follow a task's IANA time zone, and a per-task missed-run policy decides what an outage costs.

**Jittered retry backoff with DLQ** — failed tasks set `next_attempt_at` and commit a `task.retry` outbox event with an exponential ceiling (base 5s, max 5min) plus full jitter. The relay materializes it into `scheduled_events`; the poller republishes the stored worker message when due. `RETRY_JITTER_MODE=full|equal|none` controls the spread. After the initial attempt plus `TASK_MAX_RETRIES` retries, the message routes to `scheduler.tasks.dlq` for inspection.

**Layered overload protection** — the API can enforce global, login, and per-user token buckets in Redis with a smaller local fallback and a circuit breaker. Admission control rejects task creation with 503/429 when the DB pool or task queue is saturated. The coordinator samples queue depth and DB utilization with hysteresis and can pause due/result/outbox/reconciliation consumers in `enforce` mode while keeping heartbeats alive. Both features default to off/observe and are one env change away from rollback.

**Opt-in Phase 7 accelerators** — PostgreSQL remains authoritative; every feature below is default-off and fails open. Short-TTL Redis caches serve task reads and execution pages (update/delete invalidate the task key and bump a per-task generation), and completed `Idempotency-Key` responses are cached with their request hash while the durable `idempotency_keys` row stays authoritative. Weighted `tenant_quotas` rows multiply a tenant's base task rate and burst, but only for admission; broker dispatch stays FIFO. The ingress bucket is split across `GLOBAL_INGRESS_SHARDS` Redis keys (default 16), with the total burst divided across them; the client-IP hash only picks the shard, so all clients share one total budget and a single client gets at most `1/shards` of it ([internals/04](docs/internals/04-rate-limiting.md)). W3C `traceparent` headers ride the outbox and `scheduled_events` into the coordinator and worker, so one trace spans API → timer delay → execution → result. Terminal execution/attempt/outbox history is copied to archive tables in bounded transactions; pending/running work and pending timers are never selected. Archival is used instead of time-partitioning `task_executions` because the unique `(task_id, scheduled_for)` and active-execution indexes cannot be preserved unchanged under a new partition key.

---

## Components

| Component | Tech | Role |
|-----------|------|------|
| **API Gateway** | Node.js, Express, TypeScript | REST API for task CRUD and auth. JWT authentication, optional layered Redis rate limiting, input validation. Exposes `/metrics` for Prometheus. |
| **Coordinator** | Python | Runs the outbox relay and DB-timer poller, consumes `scheduler.due`, creates `task_executions`, and dispatches to `scheduler.tasks`. Consumes `scheduler.results` and applies lease-guarded updates. Runs slow reconciliation, the execution reaper, and worker heartbeat checking in background threads. Exposes metrics on `:9090`. |
| **Worker** | Python | 10 named replicas (`worker-1` … `worker-10`). Each registers in DB, sends heartbeats, claims executions with leases, heartbeats long-running commands, retries with backoff, and exposes independent metrics on its own port. |
| **RabbitMQ** | RabbitMQ 3 | Durable queues and persistent messages. Decouples API/coordinator from workers. `RABBITMQ_QUEUE_TYPE=quorum` enables quorum queues on a multi-node cluster. |
| **PostgreSQL** | PostgreSQL 15 | Source of truth for users, tasks, executions, worker registry, outbox, tenant quotas, and DB-backed timers. |
| **Redis** | Redis / Redis Cluster | Optional shared rate-limit buckets plus short-lived Phase 7 read/quota caches. Never authoritative for task state. |
| **Prometheus** | Prometheus | Scrapes all 10 worker replicas independently, plus API gateway, coordinator, and RabbitMQ every 15s. The HA lab adds Patroni, HAProxy, PgBouncer, Redis, nginx, and node-exporter scrape jobs. |
| **Grafana** | Grafana | Pre-provisioned Prometheus and Loki datasources. Ships with the Distributed Scheduler v2 dashboard. |
| **Loki** | Grafana Loki | Log aggregation backend. Receives logs from all containers via Promtail. 7-day retention. |
| **Promtail** | Grafana Promtail | Docker socket discovery — tails every container's stdout/stderr and ships to Loki. |
| **Alertmanager** | Prometheus Alertmanager | Routes critical alerts to PagerDuty and warnings to Slack. Credentials come from environment variables; see the alerting section below. |

---

## Data Flow

1. **Task creation**: Client → API (JWT) → server computes `next_execution_time` (cron) and `dispatch_at` (base, plus the stable offset when jitter is enabled) → writes the task and a `task.scheduled` outbox row in one PostgreSQL transaction.
2. **Timer materialization**: The outbox relay converts the event into a `scheduled_events` row (`kind=wakeup`, `available_at=dispatch_at`) in the same transaction that marks the outbox row published. No per-message TTL is used.
3. **Due publish**: The scheduled-event poller publishes due rows to `scheduler.due` with publisher confirms and marks them published. A crash can duplicate a wakeup; the dispatch path is idempotent.
4. **Dispatch**: Coordinator consumes `scheduler.due` → locks task row → checks `dispatch_at` against database `NOW()` → inserts one `pending` `task_executions` row per `(task_id, scheduled_for)` → commits a `task.dispatch` outbox row in the same transaction; the relay publishes it to `scheduler.tasks`.
5. **Execution**: Worker consumes `scheduler.tasks` → atomically claims the pending execution with a lease and attempt row → heartbeats the lease → runs the command (split into arguments, no shell) → on success writes a lease-guarded result outbox event → on failure schedules a DB-backed retry (or final failure/DLQ after max retries).
6. **Result**: Coordinator consumes `scheduler.results` → applies the result only if the lease still matches → closes the attempt → for recurring tasks advances from `scheduled_for` (skipping missed slots) → updates `next_execution_time` and `dispatch_at` plus the next outbox event.
7. **Recovery**: The coordinator reaper runs every 15s, re-publishes stale pending executions, and returns expired running leases to `pending` (or fails them after max attempts) without creating a second execution. Reconciliation is the final safety net for missed wakeups.

---

## Database Schema

```sql
users            -- id (UUID), email, password_hash, created_at
tasks            -- id, user_id, task_name, command_payload (JSONB),
                 -- schedule_type (one-time|recurring|dependent), cron_expression,
                 -- next_execution_time, dispatch_at, jitter_seconds, jitter_policy,
                 -- timezone, misfire_policy, misfire_catch_up_limit, last_triggered_at,
                 -- status (pending|scheduled|running|completed|failed|cancelled|
                 --         paused|waiting), created_at, updated_at
task_dependencies -- task_id, depends_on_task_id (dependent tasks; no cycles)
task_executions  -- id, task_id, worker_id, scheduled_for, started_at, completed_at,
                 -- status, output, error_message, lease_id, lease_expires_at,
                 -- next_attempt_at, attempt, created_at
task_execution_attempts -- id, execution_id, attempt, worker_id, started_at,
                        -- finished_at, status, error_message
idempotency_keys -- id, user_id, key, request_hash, state, response_status,
                 -- response_body, resource_id, created_at, updated_at, expires_at
workers          -- id, worker_id, worker_address, status, last_heartbeat
outbox           -- id, aggregate_type/id, event_type, payload, headers, status,
                 -- attempts, available_at, published_at, last_error
scheduled_events -- id, aggregate_id, kind (wakeup|retry), destination, dedupe_key,
                 -- payload, headers, status, attempts, available_at, published_at,
                 -- cancelled_at, last_error
tenant_quotas    -- user_id, weight, tasks_per_min, burst, enabled, timestamps
task_execution_archive / task_execution_attempts_archive / outbox_archive
                 -- terminal history copied by the bounded archive job
```

Indexes: `tasks(dispatch_at) WHERE status IN ('pending','scheduled')`, `tasks(next_execution_time)`, `tasks(user_id, status)`, `task_executions(task_id)`, `task_executions(started_at)`, unique `task_executions(task_id, scheduled_for)`, unique `task_executions(task_id) WHERE status IN ('pending','running')`, `task_executions(next_attempt_at) WHERE status = 'pending'`, `task_execution_attempts(execution_id, attempt)`, `idempotency_keys(expires_at)`, `workers(last_heartbeat)`, `outbox(status, available_at, id) WHERE status = 'pending'`, `outbox(aggregate_type, aggregate_id, id)`, `outbox(published_at) WHERE status = 'published'`, unique `scheduled_events(dedupe_key)`, `scheduled_events(available_at, id) WHERE status = 'pending'`, `scheduled_events(aggregate_type, aggregate_id, status)`, `scheduled_events(published_at) WHERE status IN ('published','cancelled')`, `tenant_quotas(enabled) WHERE enabled`, `task_executions(COALESCE(completed_at, created_at)) WHERE status IN ('completed','failed','timeout','cancelled')`, `outbox(published_at) WHERE status = 'published'`, `outbox(created_at) WHERE status = 'failed'`, and archive lookup indexes on task/execution/outbox identity plus `archived_at`.

### Database migrations

`database/init.sql` remains the bootstrap for a fresh database. Existing databases are adopted once and then upgraded with the versioned runner.

Under Docker Compose this happens on every `docker compose up`: a one-shot `migrate` service runs `scripts/migrate.py bootstrap` after PostgreSQL is healthy, and the API, coordinator and workers start only once it has exited successfully. Set `MIGRATE_TARGET=0004` (in the shell or `.env`) to stop at a version during a staged rollout, and see what it did with `docker compose logs migrate`. Outside Compose, or for the other commands:

```bash
# Fresh database: create the bootstrap schema, record the baseline, apply pending changes
make migrate

# Existing database: adopt the current schema once, then apply pending changes
make migrate-baseline
make migrate-up

# Inspect or create migrations
make migrate-status
make migrate-create NAME=add_outbox
```

The default `DATABASE_URL` is a local development URL; override it for other environments. Migration files live in `database/migrations/` and are tracked in `schema_migrations` with checksums. Add `-- migrate:no-transaction` near the top of a migration when it must run outside a transaction, such as `CREATE INDEX CONCURRENTLY`; keep that migration to one SQL statement.

Phase 1 uses a staged expand/backfill/contract rollout. To stop before the contract migration:

```bash
# 1. Add nullable columns, indexes, and the unique slot index
make migrate MIGRATE_TARGET=0004

# 2. Deploy the Phase 1 API/coordinator, then apply constraints/NOT NULL
make migrate
```

The backfill migration fails loudly if existing execution rows contain duplicate `(task_id, scheduled_for)` values; review and clean those rows before retrying. Roll back code first, then run `make migrate-rollback` one migration at a time.

Phase 2 uses the same expand/backfill/constraint pattern:

```bash
# 1. Add idempotency, lease, and attempt structures and backfill legacy attempts
make migrate MIGRATE_TARGET=0007

# 2. Deploy the Phase 2 API/coordinator/worker. The reaper must exist before
#    the one-active-execution unique index is enforced.
make migrate

# 3. To roll back code without losing history, disable idempotency enforcement
#    if necessary and leave additive tables/columns in place.
IDEMPOTENCY_ENFORCE=false
```

Migration `0007` fails with an actionable error if a task has multiple pending/running
executions. Resolve those rows before applying `0008_active_execution_unique`. The
`0006` and `0007` down migrations are intentionally no-ops so execution/idempotency
history is not destroyed; `0008` only drops the active unique index.

Phase 3 adds the transactional outbox with `0009_outbox`. It is additive and safe to apply
while the Phase 2 services are running:

```bash
make migrate
# Deploy the Phase 3 API/coordinator/worker together. The coordinator starts the relay.
# Rollback: set OUTBOX_ENABLED=false in every service; keep the outbox table and rows.
```

Do not delete pending outbox rows during a rollback. The relay can be disabled
independently with `OUTBOX_ENABLED=false`; direct publisher-confirm delivery resumes.

Phase 6 adds DB-backed timers with `0010_scheduled_events`. Apply it before deploying
the Phase 6 coordinator. The poller drains `scheduled_events` and the outbox relay stops
publishing scheduled/retry events to the TTL queues:

```bash
make migrate
# Deploy API, coordinator, and workers together.
# Rollback: SCHEDULED_EVENTS_ENABLED=false and OUTBOX_ENABLED=false together.
# Keep the scheduled_events table and let reconciliation/reaper recover delayed work.
```

Quorum queue mode is opt-in with `RABBITMQ_QUEUE_TYPE=quorum`. It requires
`OUTBOX_ENABLED=true` and `SCHEDULED_EVENTS_ENABLED=true`, and all services must use the
same value. Drain and delete the old `scheduler.delay` and `scheduler.retry_delay`
queues before converting, otherwise those classic TTL queues remain a single-node
dependency. It is validated in the three-node lab; see [docs/HA.md](docs/HA.md). Quorum
membership is fixed at declaration, so verify `list_queues ... members` after bringing
up a cluster incrementally (the lab deploy script enforces this).

Phase 7 adds three additive migrations; they can be applied before the new images, and
every behavior change is behind a default-off flag:

```bash
make migrate                      # ... 0014 timezone, 0015 misfire policy, 0016 paused, 0017 dependencies
# Deploy the Phase 7 API/coordinator/worker with all Phase 7 flags off.
# Enable cache -> idempotency cache -> tenant quotas (observe first) -> tracing.
# Run the archive dry-run before ARCHIVE_ENABLED=true:
make archive-data ARCHIVE_DRY_RUN=1
```

Rollback is flag-first: `CACHE_ENABLED=false`, `IDEMPOTENCY_CACHE_ENABLED=false`,
`TENANT_QUOTAS_ENABLED=false`, `OTEL_ENABLED=false`, `ARCHIVE_ENABLED=false`. Schema
rollback is not required. Dropping `0012` destroys archived history; export it first.
See the [Phase 7 runbook](docs/runbooks/phase7-scaling.md).

---

## Quick Start

### Prerequisites

- Docker and Docker Compose
- Node.js 20+ (for local API development only)
- Python 3.10+ (for local coordinator/worker development only)

### 1. Clone and configure

```bash
git clone https://github.com/theritikkk/distributed-scheduler.git
cd distributed-scheduler
scripts/new-env.sh
```

This copies `.env.example` to `.env` with random database, broker and Grafana passwords, `JWT_SECRET` and `HTTP_TASK_SIGNING_SECRET`. To fill `.env` by hand instead, replace every `your_...` placeholder (`openssl rand -hex 32` for each secret); the API and workers refuse to start with the placeholders.

### 2. Start everything

```bash
docker compose up -d --build
```

### 3. Verify

```bash
docker compose ps                        # all containers should show Up
curl http://localhost:3000/health        # {"status":"ok","service":"api-gateway","version":"dev"}
make compose-smoke                       # one command task and one rejected task end to end
```

`make compose-smoke` also checks that the workers run as uid 10001 and that commands cannot read the worker's secrets. CI runs the same test on every push with `--expect-isolation`, which also requires per-command namespaces ([command isolation runbook](docs/runbooks/command-isolation.md)).

### Service endpoints

| Service | URL |
|---------|-----|
| API Gateway | `http://localhost:3000` |
| Grafana | `http://localhost:3001` |
| Prometheus | `http://localhost:9091` |
| RabbitMQ Management | `http://localhost:15672` |

### 4. Register, login, and create tasks

```bash
# Register
curl -s -X POST http://localhost:3000/api/v1/auth/register \
  -H "Content-Type: application/json" \
  -d '{"email":"you@example.com","password":"Passw0rd!23"}' | jq
# Passwords need 8+ characters with a digit, a lowercase and an uppercase letter,
# and one of ! @ $ % & *

# Login — capture token
TOKEN=$(curl -s -X POST http://localhost:3000/api/v1/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email":"you@example.com","password":"Passw0rd!23"}' | jq -r '.token')

# One-time task
curl -s -X POST http://localhost:3000/api/v1/tasks \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "task_name": "Say hello",
    "command_payload": {"command": "echo hello"},
    "schedule_type": "one-time",
    "next_execution_time": "2026-06-01T10:00:00Z"
  }' | jq

# Recurring task (every minute), with a stable 10s jitter window
# next_execution_time is computed from the cron expression by the API.
# The offset is applied only when SCHEDULER_JITTER_ENABLED=true (default false).
curl -s -X POST http://localhost:3000/api/v1/tasks \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "task_name": "Recurring ping",
    "command_payload": {"command": "echo ping"},
    "schedule_type": "recurring",
    "cron_expression": "* * * * *",
    "jitter_seconds": 10,
    "jitter_policy": "stable"
  }' | jq

# List tasks
curl -s http://localhost:3000/api/v1/tasks \
  -H "Authorization: Bearer $TOKEN" | jq

# Execution history
curl -s "http://localhost:3000/api/v1/tasks/<TASK_ID>/executions" \
  -H "Authorization: Bearer $TOKEN" | jq
```

---

## Environment Variables

Copy `.env.example` to `.env`. Change every password and `JWT_SECRET` before deploying.

| Variable | Description |
|----------|-------------|
| `POSTGRES_USER` | PostgreSQL user |
| `POSTGRES_PASSWORD` | PostgreSQL password |
| `POSTGRES_DB` | PostgreSQL database name |
| `DATABASE_URL` | Full PostgreSQL connection string |
| `RABBITMQ_DEFAULT_USER` | RabbitMQ user |
| `RABBITMQ_DEFAULT_PASS` | RabbitMQ password |
| `RABBITMQ_URL` | Full RabbitMQ connection string |
| `JWT_SECRET` | Secret for signing JWT tokens (min 32 chars) |
| `APP_ENV` / `NODE_ENV` | Runtime environment. Production requires explicit URLs and a non-default JWT secret. |
| `PORT` | API gateway listen port (default `3000`) |
| `CORS_ORIGIN` | Allowed CORS origin (default `*`) |
| `TRUST_PROXY` | Express trust-proxy setting (`false`, `true`, or hop count) |
| `DB_POOL_MAX` | API gateway PostgreSQL pool size (default `20`) |
| `DB_IDLE_TIMEOUT_MS` | API gateway idle connection timeout (default `30000`) |
| `DB_CONNECTION_TIMEOUT_MS` | API gateway connection timeout (default `2000`) |
| `RATE_LIMIT_ENABLED` | Enable Redis-backed layered rate limiting (default `false`) |
| `RATE_LIMIT_MODE` | `observe` (headers/metrics only) or `enforce` (`429` on limit) (default `observe`) |
| `REDIS_URL` | Redis URL used by the shared rate limiter (for example `redis://redis:6379/0`) |
| `REDIS_CLUSTER_NODES` | Comma-separated Redis Cluster seed list; when set, `REDIS_URL` is ignored |
| `RATE_LIMIT_REDIS_TIMEOUT_MS` / `LOCAL_FALLBACK_RPS` | Redis call timeout before the local bucket answers, and the per-replica fallback rate (defaults `50`/`20`) |
| `RATE_LIMIT_FAILURE_THRESHOLD` / `RATE_LIMIT_FAILURE_WINDOW_MS` / `RATE_LIMIT_OPEN_MS` | Circuit breaker: Redis failures within the window before it opens, and how long it stays open (defaults `5`/`10000`/`30000`) |
| `GLOBAL_INGRESS_RPS` / `GLOBAL_INGRESS_BURST` | Total API ingress budget across all clients (defaults `2000`/`4000`), divided evenly across the shards |
| `RATE_LIMIT_LOGIN_PER_MIN` / `RATE_LIMIT_LOGIN_BURST` | Login limit before bcrypt (defaults `5`/`2`) |
| `RATE_LIMIT_USER_TASKS_PER_MIN` / `RATE_LIMIT_USER_TASKS_BURST` | Per-user task creation budget (defaults `60`/`10`) |
| `GLOBAL_INGRESS_SHARDS` | Redis keys the global ingress bucket is split across; `1` disables sharding (default `16`) |
| `CACHE_ENABLED` / `CACHE_TTL_SEC` | Short-TTL task/execution read cache (default off, `15`s) |
| `CACHE_REDIS_TIMEOUT_MS` | Fail-open timeout per cache operation (default `50`) |
| `IDEMPOTENCY_CACHE_ENABLED` / `IDEMPOTENCY_CACHE_TTL_SEC` | Cache completed idempotent responses; PostgreSQL stays authoritative (default off, `900`s) |
| `TENANT_QUOTAS_ENABLED` | Replace the static per-user task limiter with weighted tenant quotas (default `false`) |
| `TENANT_QUOTA_CACHE_TTL_SEC` | Tenant-quota cache TTL (default `30`) |
| `TENANT_DEFAULT_WEIGHT` / `TENANT_DEFAULT_TASKS_PER_MIN` / `TENANT_DEFAULT_BURST` | Defaults when a tenant has no enabled row (defaults `1`/`60`/`10`; never unlimited) |
| `OTEL_ENABLED` / `OTEL_SAMPLER_ARG` | W3C tracing across API/coordinator/worker (default off, root ratio `0.1`) |
| `OTEL_SERVICE_NAME` / `OTEL_EXPORTER_OTLP_ENDPOINT` | Service identity and OTLP/HTTP endpoint (defaults per service, `http://localhost:4318/v1/traces`) |
| `ARCHIVE_ENABLED` | Coordinator bounded archival of terminal history (default `false`) |
| `ARCHIVE_RETENTION_DAYS` / `ARCHIVE_BATCH_SIZE` | Terminal-row retention and rows per batch (defaults `30`/`500`) |
| `ARCHIVE_INTERVAL_SEC` / `ARCHIVE_MAX_BATCHES` / `ARCHIVE_SLEEP_MS` | Archive cycle cadence and bounded work (defaults `3600`/`20`/`50`) |
| `ADMISSION_ENABLED` | Reject new task creation when DB/queue pressure is high (default `false`) |
| `DB_POOL_HIGH_WATERMARK` / `DB_POOL_MAX_WAITERS` | Admission thresholds for DB pool pressure |
| `QUEUE_BACKLOG_HIGH` / `QUEUE_BACKLOG_LOW` | Task queue depth admission thresholds |
| `BACKPRESSURE_MODE` | Coordinator `observe` or `enforce` mode (default `observe`) |
| `BACKPRESSURE_TASKS_HIGH` / `BACKPRESSURE_TASKS_LOW` | Task queue pause/resume watermarks (defaults `5000`/`1000`) |
| `BACKPRESSURE_RESULTS_HIGH` / `BACKPRESSURE_RESULTS_LOW` | Result queue pause/resume watermarks (defaults `2000`/`500`) |
| `BACKPRESSURE_DUE_HIGH` | `scheduler.due` depth above which reconciliation stops nudging (default `10000`) |
| `BACKPRESSURE_POLL_SEC` / `BACKPRESSURE_HIGH_CONSECUTIVE` / `BACKPRESSURE_LOW_CONSECUTIVE` | Sampling interval and the consecutive high/low samples needed to pause/resume (defaults `1.0`/`2`/`3`) |
| `BACKPRESSURE_STALE_PAUSE_SEC` | Seconds without a fresh signal before the state becomes `unknown` (default `15`) |
| `DB_POOL_MAX` / `DB_POOL_RESUME_WATERMARK` | Shared DB gate limit and coordinator resume watermark |
| `DISPATCH_RATE_PER_SEC` / `DISPATCH_BURST` | Local coordinator dispatch token bucket (defaults `200`/`20`) |
| `RECONCILE_BATCH` / `RECONCILE_PACE_SEC` | Reconciliation batch size and pacing |
| `OUTBOX_ENABLED` | Commit events transactionally and let the relay publish them (default `true`; `false` is the direct-confirm rollback) |
| `OUTBOX_POLL_INTERVAL_SEC` / `OUTBOX_BATCH_SIZE` / `OUTBOX_MAX_ATTEMPTS` | Relay poll interval, rows per pass, and attempts before a row is marked `failed` (defaults `1`/`100`/`10`) |
| `DB_STATEMENT_TIMEOUT_MS` / `DB_LOCK_TIMEOUT_MS` | Coordinator per-session statement and lock timeouts (defaults `5000`/`2000`) |
| `SCHEDULED_EVENTS_ENABLED` | Materialize wakeups/retries in PostgreSQL instead of TTL queues (default `true`) |
| `SCHEDULED_EVENT_POLL_INTERVAL_SEC` / `SCHEDULED_EVENT_BATCH_SIZE` | Due-timer poll interval and batch size |
| `SCHEDULED_EVENT_MAX_ATTEMPTS` / `SCHEDULED_EVENT_BACKOFF_*` | Due-timer publish retry policy |
| `RABBITMQ_QUEUE_TYPE` | `classic` (local default) or `quorum`; quorum requires outbox and DB timers |
| `LOG_REQUESTS` | Enable HTTP request logging (default `true`, disabled in tests) |
| `DB_CONNECT_TIMEOUT_SEC` | Coordinator/worker database connection timeout (default `5`) |
| `RABBITMQ_METRICS_POLL_SEC` | Coordinator RabbitMQ metric poll interval (default `15`) |
| `COMMAND_TIMEOUT_SEC` | Worker command timeout (default `300`) |
| `MAX_OUTPUT_BYTES` | Maximum captured stdout+stderr returned by a worker (default `1048576`) |
| `COMMAND_ALLOWLIST` | Comma-separated executables tasks may run, matched exactly against the first argument (`echo` does not allow `/tmp/x/echo`). Empty (default) allows any. The worker enforces it; set the same value on the API to reject at submission |
| `COMMAND_ENV_PASSTHROUGH` | Worker environment variables copied into task commands (comma-separated). Commands get no other worker variables; default none |
| `COMMAND_CPU_SEC` | CPU-time limit per command (default `COMMAND_TIMEOUT_SEC`; `0` = off) |
| `COMMAND_MAX_FILE_MB` | Largest file a command may write (default `64`; `0` = off) |
| `COMMAND_MEMORY_MB` / `COMMAND_MAX_PROCESSES` | Address-space and process limits per command (default `0` = off; runtimes such as the JVM or Node reserve large address spaces, and the process limit counts every process of the worker's user). Limits are applied with `prlimit` (about 1 ms per command) |
| `COMMAND_ISOLATION` | `auto` (default): run each command in its own namespaces with bubblewrap, falling back with a warning where the host does not allow it; `namespaces`: refuse to start without them; `off`. See the [command isolation runbook](docs/runbooks/command-isolation.md) |
| `COMMAND_NETWORK` | `none` (default): isolated commands have no network; `host`: they share the worker's |
| `HTTP_TASKS_ENABLED` | Allow `{"http": ...}` task payloads (code default `false`; `.env.example` and the HA lab deploy set `true`; the API and workers read the same `.env`) |
| `HTTP_TASK_ALLOWED_HOSTS` | Hosts HTTP tasks may call: exact names or `*.example.com` (subdomains only). Empty allows any public host |
| `HTTP_TASK_ALLOW_PRIVATE` | Let HTTP tasks reach loopback, private and link-local addresses (default `false`; for local testing only) |
| `HTTP_TASK_SIGNING_SECRET` | HMAC key for `X-Scheduler-Signature`; required (32+ characters, not the `.env.example` placeholder) when HTTP tasks are enabled with `APP_ENV=production`. The HA lab deploy generates one |
| `WORKER_CONCURRENCY` | Consumer threads per worker process, `1`–`8` (default `1`) |
| `HEARTBEAT_INTERVAL_SEC` | Worker registration heartbeat interval (default `20`) |
| `EXECUTION_LEASE_SEC` | Worker execution lease duration (default `60`) |
| `LEASE_HEARTBEAT_SEC` | Lease extension interval; must be less than the lease (default `20`) |
| `IDEMPOTENCY_ENFORCE` | Enforce durable `Idempotency-Key` replay (default `true`) |
| `REAPER_ENABLED` | Enable the coordinator stale-execution reaper (default `true`) |
| `REAPER_INTERVAL_SEC` | Reaper scan interval in seconds (default `15`) |
| `PENDING_RETRY_GRACE_SEC` | Grace after a pending dispatch/retry becomes due before re-publishing (default `300`) |
| `IDEMPOTENCY_CLEANUP_INTERVAL_SEC` | Expired idempotency key cleanup interval (default `3600`) |
| `GF_SECURITY_ADMIN_USER` | Grafana admin username |
| `GF_SECURITY_ADMIN_PASSWORD` | Grafana admin password |
| `TASK_MAX_RETRIES` | Worker retries before routing to DLQ (default `3`) |
| `RETRY_JITTER_MODE` | Worker retry spread: `full`, `equal`, or `none` (default `full`) |
| `SCHEDULER_RECONCILE_INTERVAL_SEC` | Coordinator reconciliation interval in seconds (default `120`) |
| `RECONCILE_INTERVAL_JITTER_RATIO` | Reconciliation interval jitter, `0.0`–`0.5` (default `0.2`) |
| `SCHEDULER_JITTER_ENABLED` | Master switch for dispatch jitter; while `false` (default) `dispatch_at` equals the base time |
| `DEFAULT_RECURRING_JITTER_SEC` | Default recurring jitter when client omits it (default `0`) |
| `MAX_JITTER_SEC` | Maximum accepted API jitter, schema permits up to `3600` (default `300`) |
| `COORDINATOR_ID` | Optional coordinator metric identity; defaults to `hostname:pid` |

The complete list, with every default, is in [`.env.example`](.env.example).

---

## API Reference

All task endpoints require `Authorization: Bearer <token>`. Full spec: [docs/openapi.yaml](docs/openapi.yaml).

### Auth

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/api/v1/auth/register` | Register a new user |
| `POST` | `/api/v1/auth/login` | Login and receive a JWT |

### Tasks

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/v1/tasks` | List tasks (`?page=1&limit=20`) |
| `POST` | `/api/v1/tasks` | Create a task |
| `GET` | `/api/v1/tasks/:id` | Get a single task |
| `PUT` | `/api/v1/tasks/:id` | Update a task; `"status": "cancelled"` cancels it and its pending timers |
| `DELETE` | `/api/v1/tasks/:id` | Delete a task with its executions and attempts; also writes `task.cancelled`, so its pending timer is cancelled. `409` while other tasks depend on it |
| `POST` | `/api/v1/tasks/:id/pause` | Stop new runs; an execution in progress finishes. Cancels pending wakeups |
| `POST` | `/api/v1/tasks/:id/resume` | Plan the next run from now (slots missed while paused are skipped) |
| `POST` | `/api/v1/tasks/:id/run` | Run once now, outside the schedule (`202`); a recurring task then continues with its next cron slot |
| `GET` | `/api/v1/tasks/:id/executions` | Execution history |
| `GET` | `/api/v1/tasks/:id/executions/:executionId/attempts` | Per-attempt worker history |

`POST /api/v1/tasks` accepts an optional `Idempotency-Key` header (1–255 characters).
Repeating the same key and request body returns the stored `201` response with
`Idempotent-Replayed: true`; reusing the key with a different body returns `409`.

`command_payload` holds exactly one of three forms. Commands run **without a shell**, so pipes, redirects, globs and `$VAR` expansion are never interpreted:

```json
{ "command": "echo hello world" }
{ "argv": ["printf", "%s\n", "an argument with spaces"] }
{ "http": { "url": "https://example.com/hook", "method": "POST", "json": { "k": "v" }, "timeout_sec": 30 } }
```

- `command` is split on whitespace (quotes are not parsed); use `argv` when an argument contains spaces. With `COMMAND_ALLOWLIST` set, the first argument must be on the list.
- A command never sees the worker's environment. It gets `PATH`, `HOME`, `LANG`, the variables named in `COMMAND_ENV_PASSTHROUGH`, and `SCHEDULER_TASK_ID`, `SCHEDULER_EXECUTION_ID`, `SCHEDULER_ATTEMPT` and `SCHEDULER_SCHEDULED_FOR`. The execution id is the same on every delivery of one run, so a command can use it to skip work it already did. CPU time, file size and, optionally, memory and process count are limited per command (`COMMAND_*` settings).
- `http` (off unless `HTTP_TASKS_ENABLED=true`) sends one request per attempt with `Idempotency-Key` set to the execution id and, when `HTTP_TASK_SIGNING_SECRET` is set, `X-Scheduler-Signature: t=<unix>,v1=<hex>`: HMAC-SHA256 of `"<t>.<METHOD>.<url>." + body`. 2xx completes the task; 408, 425, 429, 5xx, timeouts and connection errors retry; other 4xx and 3xx (redirects are not followed) fail at once. Workers refuse hosts that resolve to loopback, private, link-local (including 169.254.169.254) or other non-public addresses unless `HTTP_TASK_ALLOW_PRIVATE=true`, and connect to the address they checked. `headers` may not set `Host`, `Content-Length`, `Idempotency-Key`, `User-Agent` or `X-Scheduler-*`; bodies are limited to 8 KiB.
- A payload that can never succeed (malformed, not allowed, an HTTP 4xx) fails at once without retries and is dead-lettered with reason `command_rejected` or `http_rejected`.

Scheduling fields on create and update:

| Field | Applies to | Meaning |
| --- | --- | --- |
| `schedule_type` | all | `one-time`, `recurring` or `dependent` |
| `next_execution_time` | `one-time` | ISO 8601 time to run |
| `cron_expression` | `recurring` | Standard 5-field cron; required for `recurring`, omitted otherwise |
| `timezone` | `recurring` | IANA name (default `UTC`, stored canonically: `Asia/Kolkata` → `Asia/Calcutta`). Cron fields match that zone's wall clock. A time skipped by a spring-forward change runs that much later (02:30 → 03:30); a repeated time runs once, at its first occurrence, so sub-hourly schedules pause for the repeated hour |
| `misfire_policy` | `recurring` | What happens to slots missed by an outage or a long run: `skip` (default), `run_once` (run the latest missed slot now) or `catch_up` (run missed slots oldest first, at most `misfire_catch_up_limit`, 1–100, default 10). The slot already due when an outage began always runs |
| `depends_on` | `dependent` | 1–20 ids of the caller's other tasks. The task waits (`waiting`) and runs once every one of them has completed successfully since its last trigger. Failed runs never trigger; a dependent that is already queued, running, paused or cancelled is not queued twice. Cycles and self-dependencies are refused |

---

## Local Development

```bash
# Start just the infrastructure
docker compose up -d postgres rabbitmq

# API Gateway
cd api-gateway && npm install && npm run dev

# Coordinator
cd coordinator && pip install -r requirements.txt && python main.py

# Worker
cd worker && pip install -r requirements.txt && WORKER_ID=worker-dev python main.py
```

### Tests

Service tests run from each service directory because both coordinator and worker
use a top-level `main.py`; the root pytest suite covers migrations only.

```bash
# API unit tests, plus PostgreSQL integration tests when TEST_DATABASE_URL is set
cd api-gateway && TEST_DATABASE_URL=postgresql:///scheduler_test npm run test:coverage

# Coordinator and worker
cd coordinator && TEST_DATABASE_URL=postgresql:///scheduler_test python -m pytest tests
cd worker && python -m pytest tests

# Migration runner and soak verifier
TEST_DATABASE_URL=postgresql:///scheduler_test python -m pytest tests/migrations tests/load

# Queue declarations: API, coordinator and worker against one shared definition
python -m pytest tests/topology
```

CI runs the same suites with Postgres and RabbitMQ service containers. The concurrent
task-submission harness is documented in `tests/concurrency/README.md`; the soak and its
completion check (`tests/load/verify_soak.py`) in `tests/load/README.md`; and the queue
topology check in `tests/topology/README.md`.

`tests/scenarios/` runs the real processes together on one machine for behaviour the
suites cannot show: two coordinators racing, a slow or missing database, a result
backlog, three API replicas sharing one Redis budget, load at 1× and 2×, and nginx edge
limits. Results and the two bugs they found are in
[tests/scenarios/README.md](tests/scenarios/README.md).

---

## Monitoring Stack

The full observability stack starts automatically with `docker compose up`.

```
All container logs (stdout/stderr)
         │
         ▼
   Promtail — Docker socket discovery, labels: service, container, stream
         │
         ▼
   Loki :3100 — 7-day retention
         │
         ▼
   Grafana :3001 ◀──── Prometheus :9091
```

### Prometheus scrape targets

| Job | Target | Metrics |
|-----|--------|---------|
| `api-gateway` | `api-gateway:3000/metrics` | HTTP rates, latency |
| `coordinator` | `coordinator:9090/metrics` | Dispatch, reconciliation, results, stale-lease rejections, lease reaping, idempotency cleanup, jitter, schedule lag, slot conflicts, queue depth, backpressure state, consumer reconnects |
| `worker` | `worker-1:9100` … `worker-10:9100` | Task completions, acks, duration, retry backoff, lease heartbeat failures, DLQ |
| `rabbitmq` | `rabbitmq-exporter:9419` | Queue depths, message rates |

### Alert rules (`monitoring/prometheus/alerts.yml`)

The file defines **60 rules**. The table below highlights the core application and
Phase 7 rules; the remaining rules cover outbox/timer backlog and failures, RabbitMQ
memory/disk alarms, partitions and worker consumer presence, plus the HA-only set
gated by `topology="ha"` (Patroni, HAProxy, PgBouncer, Redis, nginx, node-exporter).
The table-view numbers in the historical test-7 evidence remain 54 rules / 29 targets
because they describe that run, not the current tree.

| Alert | Severity | Fires when |
|-------|----------|-----------|
| `ServiceTargetDown` | critical | A Prometheus scrape target is down for 2 min |
| `TaskQueueBacklogHigh` | critical | `scheduler.tasks` depth > 1000 for 5 min |
| `DLQMessagesPresent` | critical | Any message in DLQ for 1 min |
| `WorkerConsumerDown` | critical | Zero workers connected for 2 min |
| `RabbitMQQueueConsumersMissing` | critical | `scheduler.tasks` has zero broker consumers for 5 min; the due/result pull loops use the heartbeat alert instead |
| `WorkerAckRateZero` | warning | Workers connected and tasks queued, but no acks over 5 min (held 3 min) |
| `HighTaskRetryRate` | warning | Retry rate > 0.5/s for 10 min |
| `DLQGrowthRate` | warning | New DLQ messages over 10 min (held 5 min) |
| `TaskScheduleLagHigh` | warning | p95 schedule lag > 10 min for 10 min |
| `TaskSlotConflicts` | warning | Any unique-slot conflict over 10 min |
| `ExecutionLeaseReapRateHigh` | warning | More than 5 lease recoveries in 15 min |
| `StaleLeaseResultsRejected` | warning | Any result rejected for a stale lease over 10 min |
| `TaskNextRunDriftHigh` | warning | p95 recurring cadence drift > 60s for 10 min |
| `RateLimitFallbackActive` | warning | Redis rate limiting falls back locally for 5 min |
| `RateLimitCircuitOpen` | warning | The rate-limit Redis circuit is open for 1 min |
| `AdmissionRejectionsHigh` | warning | Sustained 429/503 admission rejections for 5 min |
| `DbPoolSaturation` | critical | DB utilization > 85% for 5 min |
| `CoordinatorBackpressurePaused` | warning | Coordinator paused for 10 min |
| `CoordinatorBackpressureUnknown` | critical | Backpressure signals stale for 5 min |
| `CoordinatorConsumerReconnects` | warning | More than 3 consumer reconnects in 10 min |
| `CoordinatorConsumerLoopStalled` | critical | A due/result `basic_get()` pull loop has not iterated for over 60 s (held 2 min) |
| `DueQueueBacklogHigh` | warning | `scheduler.due` depth > 500 for 5 min |
| `CacheErrorRateHigh` | warning | Cache errors > 0.1/s for 10 min; the API fails open to PostgreSQL |
| `CacheHitRatioLow` | warning | Hit ratio < 20% with meaningful traffic for 15 min |
| `TenantQuotaLookupErrors` | warning | Quota lookups are failing and defaults/local values are serving |
| `TenantQuotaDenialsHigh` | warning | `tenant:tasks` denials > 1/s for 10 min |
| `GlobalIngressShardsMissing` | warning | The global ingress shard gauge is below 1 |
| `TraceExportErrors` | warning | OTLP span exports are failing; requests continue |
| `ArchiveErrors` | warning | At least one archive cycle failed in the last hour |
| `ArchiveLagHigh` | warning | Oldest live terminal row is older than 90 days |
| `PitrBackupFailing` | critical | The current primary's last WAL-G base backup attempt failed |
| `PitrBackupNeverSucceeded` | critical | No base backup has succeeded after 2 hours |
| `PitrBackupStale` | critical | The newest successful base backup is older than 36 hours |
| `WALArchiveStalled` | critical | The primary has not archived a WAL segment for 15 min, or has never archived one |
| `WALArchiveFailures` | warning | `archive_command` failures increased in the last 15 min |

Alertmanager renders its config from the environment at container start
(`monitoring/alertmanager/entrypoint.sh`); Alertmanager itself does not expand
environment variables. Set these before starting the monitoring profile:

```bash
PAGERDUTY_ROUTING_KEY=...   # Events API v2 integration key
SLACK_WEBHOOK_URL=...       # incoming webhook
SLACK_CHANNEL=#alerts
ALERTMANAGER_DEFAULT_WEBHOOK=http://127.0.0.1:9099/alerts
```

Critical alerts route to PagerDuty, warnings route to Slack, everything else falls
back to the default webhook, and a critical alert inhibits its warning twin.
Validate routing without sending a page:

```bash
make alertmanager-test
make alert-test   # promtool unit tests for the consumer/PITR expressions
```

### Grafana dashboard

The **Distributed Scheduler v2** dashboard loads automatically. Open Grafana → Dashboards → Distributed Scheduler v2.

Panels: Active Workers · Queue Depth · DLQ Depth · RabbitMQ Connections · Worker Success Rate · Worker Utilization per replica · Task Throughput · Task Lifecycle · Coordinator Results · Task Latency p95 · Dispatch Rate · Reconciliation Nudges · All Queue Sizes · Workers Marked Offline · Backpressure State · Rate Limit Fallback · Rate Limit Denials · DB Gate Waiters · Coordinator Reconnects · Phase 7 Cache Hit Ratio · Cache Hits vs Misses · Cache Errors · Tenant Quota Denials · Tenant Quota Lookup Errors · Global Ingress Shards · Tracing Enabled · Archive Rows/Errors · Archive Oldest Row Age · Archive Cycle Duration/Failures.

### Runbooks and HA

| Document | Use it for |
|----------|------------|
| [Rate limiting runbook](docs/runbooks/rate-limiting.md) | Enable/rollback limits, Redis outage/fallback, login limits, admission |
| [Phase 7 scaling runbook](docs/runbooks/phase7-scaling.md) | Enable/rollback cache, tenant quotas, sharded ingress, tracing, and archival |
| [Backpressure runbook](docs/runbooks/backpressure.md) | Diagnose coordinator pauses, queue/DB saturation, reconnect loops |
| [Failover runbook](docs/runbooks/failover.md) | PostgreSQL/broker/Redis drills, quorum membership, PITR validation, invariant checks |
| [Command isolation runbook](docs/runbooks/command-isolation.md) | What task commands can reach, checking namespaces are on, host requirements |
| [HA design](docs/HA.md) | Topology, validated drill results, RPO/RTO, checklists |
| [HA lab](deploy/ha-lab/README.md) | Three-node AWS lab: provision, deploy, destroy |
| [System evolution](docs/evolution/README.md) | Versioned record of what changed, with preserved earlier results |
| [Internals](docs/internals/README.md) | Diagrams of the request path, timers, queues, rate limiting, pooling, failure recovery, and load balancing |

The default Compose stack is intentionally single-node. A self-managed three-node lab
(`deploy/ha-lab/`) provisions etcd + Patroni PostgreSQL 16.6, a 3-node RabbitMQ cluster
with quorum queues, Redis Sentinel (master/replica with three Sentinels) or a six-node
Redis Cluster, per-node HAProxy, per-node PgBouncer, and nginx TLS on every node. The v1.6.0 code was re-validated there on 2026-11-12: PostgreSQL
primary loss completed 720/720 tasks with RPO 0 and a 1 s promotion, RabbitMQ
queue-leader loss retained a 200-message backlog and completed it exactly once, Redis
master loss produced 0 5xx with a 6.96 s proxy follow, and an API/HAProxy node drill
accepted 717/720 requests with all accepted tasks completed. PgBouncer, nginx, quorum
leader loss, and HA observability were all exercised in that AWS run. The earlier v1.4.0
baseline (PostgreSQL RPO 0 in ~2.8 s, 301-message RabbitMQ backlog, Redis local fallback)
is preserved separately in [docs/HA.md](docs/HA.md).

It is still a lab, not production: Spot instances and a self-managed entry point
instead of a managed load balancer. The current tree adds nginx TLS `:8443` on every
node (HTTP `:8081` is health/redirect only), optional Route53 multivalue DNS, an
S3-backed WAL-G PITR bucket with lifecycle and backup/archive alerts, PagerDuty/Slack
Alertmanager routing, and a scoped AWS deployer role. These controls were measured on
the live lab on 2026-12-12: PITR restored and promoted in 7 s, per-node TLS served 3/3
endpoints, Redis Sentinel failed over in 10 s, a quorum network partition lost zero
accepted messages with a 23 s minority window, and full node/AZ loss recovered
PostgreSQL in 17 s, the API in 20 s, and RabbitMQ in 24 s; the report and raw logs are
in [test-8 evidence](screenshots/deployment/test-8/README.md). The 2026-12-13/14 test-9
run then measured Redis Cluster in AWS (12 s master failover, 9 s under load), a
whole-instance termination (PostgreSQL 33 s, API 38 s, RabbitMQ 42 s, Redis slot owner
46 s), real PagerDuty/webhook delivery, the 15-minute soak above, and PITR again after a
rebuild (7 s, marker row recovered); see
[test-9 evidence](screenshots/deployment/test-9/README.md). The lab and its buckets were
destroyed on 2026-12-14. These runs and the 2026-12-14 audit fixes are recorded in the
[v1.7.0 record](docs/evolution/v1.7.0-aws-hardening-and-audit-fixes.md); the task features
and local scenario measurements that followed are in the
[v1.8.0 record](docs/evolution/v1.8.0-task-controls-and-scenarios.md), and per-command isolation
and the Compose smoke test in the
[v1.9.0 record](docs/evolution/v1.9.0-command-isolation-and-operations.md). v1.6.0 also added default-off
Phase 7 accelerators — read/idempotency caches, weighted tenant quotas, sharded ingress,
W3C tracing, and bounded archival — validated locally against disposable PostgreSQL and
the repository suites; they stayed off during the AWS re-validation. See the
[v1.6.0 record](docs/evolution/v1.6.0-optional-scaling.md), the
[Phase 7 internals](docs/internals/09-cache-quotas-tracing-archival.md), and the
[test-7 evidence](screenshots/deployment/test-7/README.md).

### Querying logs in Grafana → Explore → Loki

```logql
{service="coordinator"}                          # all coordinator logs
{service="worker"} |= "ERROR"                    # worker errors
{service=~"coordinator|worker"} |= "<task-uuid>" # trace a specific task
{service="api-gateway"} |~ "5[0-9]{2}"          # API 5xx errors
```

---

## Deployment on AWS

The current demo deployment is a **single-node, credit-based free-tier**
stack: one EC2 instance (`m7i-flex.large`, Amazon Linux 2023, `ap-south-1`)
created by Terraform and managed over SSM. PostgreSQL, RabbitMQ, Redis, the
coordinator, and all ten workers share that host. This is **not** HA.

The separate [`deploy/ha-lab/`](deploy/ha-lab/README.md) stack provisions a
three-node, cross-AZ HA lab and is where the Phase 6 failover drills ran. It is
also credit-based (Spot instances) and not a production deployment. See
[docs/HA.md](docs/HA.md) for the topology and measured results.

### Provision

Requirements: Terraform 1.5+, AWS CLI v2, and credentials with EC2, IAM,
S3, and SSM permissions. Keep credentials in the environment, never in the
repository.

```bash
cd deploy/free-tier
terraform init
terraform apply -var="allowed_cidr=$(curl -s https://checkip.amazonaws.com)/32"
```

The stack creates an encrypted root volume, an IAM instance profile with
`AmazonSSMManagedInstanceCore`, an encrypted S3 artifact bucket, and a
security group that exposes only ports `3000`, `3001`, `9091`, and `15672`
to `allowed_cidr`. There is no SSH ingress and no public database or broker
port. See [deploy/free-tier/README.md](deploy/free-tier/README.md).

### Deploy the working tree

```bash
cd deploy/free-tier
export INSTANCE_ID="$(terraform output -raw instance_id)"
export BUCKET="$(terraform output -raw artifact_bucket)"
export PUBLIC_IP="$(terraform output -raw public_ip)"
./deploy.sh
```

The script generates a fresh production `.env`, uploads the bundle to the
encrypted bucket, builds and starts the stack over SSM, waits for
`/health`, and deletes the bundle. It does not commit or print secrets.

### Verify

```bash
curl "http://$PUBLIC_IP:3000/health"
curl "http://$PUBLIC_IP:3000/health/ready"
```

Grafana, Prometheus, and the RabbitMQ management UI use the same IP with
ports `3001`, `9091`, and `15672`. The API is HTTP only; put a TLS
terminator in front of it before exposing it beyond a demo.

### Cost and teardown

The AWS Free plan is credit-based. `m7i-flex.large` is free-tier eligible
but still consumes the plan credits (the account showed about `$94.66`
remaining when this stack was deployed). Check the balance with:

```bash
aws freetier get-account-plan-state --region us-east-1
```

Destroy the demo when it is no longer needed:

```bash
cd deploy/free-tier
terraform destroy -var="allowed_cidr=$(curl -s https://checkip.amazonaws.com)/32"
```

Use a scoped deployment role rather than an admin user for automation, and
rotate any credentials used during setup.

---

## Project Structure

```
distributed-scheduler/
├── api-gateway/               # Node.js/TypeScript REST API
├── coordinator/               # Python coordinator service
├── worker/                    # Python worker (runs as worker-1 … worker-10)
├── database/
│   ├── init.sql               # Bootstrap schema and indexes
│   └── migrations/            # Versioned schema changes
├── scripts/                   # Migration and bootstrap tooling
├── monitoring/
│   ├── prometheus.yml         # Scrape config
│   ├── prometheus/alerts.yml  # 60 alert rules
│   ├── grafana/
│   │   ├── provisioning/      # Datasources + dashboard provider
│   │   └── dashboards/        # scheduler-overview.json
│   ├── loki/loki-config.yml
│   ├── promtail/promtail-config.yml
│   └── alertmanager/alertmanager.yml
├── docs/                      # Architecture, API spec, runbooks, HA guide,
│                              # versioned evolution, internals, and SVG diagrams
├── deploy/free-tier/          # Terraform + SSM single-node EC2 demo
├── deploy/ha-lab/             # Three-node cross-AZ HA lab (Terraform + Compose)
├── screenshots/deployment/    # Evidence: test-6 local E2E, test-7…9 AWS HA drills
├── docker-compose.yml
├── Makefile
└── .env.example
```

---

## Benchmark

See [Benchmark.md](Benchmark.md) for the load-test commands, the Phase 0 API submission baseline (~740 req/s, p95 84.5 ms, p99 163.2 ms with the legacy rate limit raised), a 1,362-task single-worker full-stack baseline, and the Phase 6 HA lab results (7,586 submissions at 126 req/s, p95 69.6 ms, 8,040 tasks executed exactly once).

The v1.6.0 local E2E burst in [Live Evidence](#live-evidence) completed **300/300** tasks (0 failures) at **163.1 req/s** submission, with a **17.4 s** drain after a shared due time across ten workers.

The 2026-11-12 AWS HA re-validation is a failover-correctness run, not a throughput benchmark: 720/720 tasks through a PostgreSQL primary loss and 200/200 through a RabbitMQ queue-leader loss, both exactly once. Details: [Benchmark.md](Benchmark.md#v160-aws-ha-re-validation-2026-11-12).

The 2026-12-13 test-9 soak ran 10 VUs for 15 minutes through the HA lab with a Redis Cluster failover two minutes in: **22,186** HTTP requests, **0.00 %** failed, **20,167** tasks submitted, p95 **47.8 ms**, p99 **64.3 ms**. It is a soak smoke test, not a capacity figure: [Benchmark.md](Benchmark.md#test-9-ha-soak-2026-12-13).

---

## Live Evidence

Captured on 2026-11-11 from the running local Docker Compose E2E stack on macOS. The AWS HA lab was not running for this capture (it was later re-provisioned for the separate 2026-11-12 test-7 drills), so these are **local evidence captures, not an AWS deployment or cloud benchmark**. The full write-up, environment, and reproduction commands are in [`screenshots/deployment/test-6/`](screenshots/deployment/test-6/README.md).

**300 one-time tasks, one shared due time, 10 worker replicas** — 300/300 completed, 0 failures, 163.1 req/s submission, submit p95 354 ms, drained 17.4 s after the due time. The broker spread work within 29–32 tasks per worker.

[![300-task burst benchmark](screenshots/deployment/test-6/benchmark.png)](screenshots/deployment/test-6/benchmark.png)

<table>
<tr>
<td width="33%" align="center"><a href="screenshots/deployment/test-6/api.png"><img src="screenshots/deployment/test-6/api.png" width="100%" alt="API Gateway health and task lifecycle"></a><br><sub><b>API Gateway</b> — health probes and a scheduled → completed task</sub></td>
<td width="33%" align="center"><a href="screenshots/deployment/test-6/postgres-task.png"><img src="screenshots/deployment/test-6/postgres-task.png" width="100%" alt="PostgreSQL task, execution, and outbox rows"></a><br><sub><b>PostgreSQL</b> — authoritative task, execution, and outbox rows</sub></td>
<td width="33%" align="center"><a href="screenshots/deployment/test-6/coordinator.png"><img src="screenshots/deployment/test-6/coordinator.png" width="100%" alt="Coordinator timer and dispatch logs"></a><br><sub><b>Coordinator</b> — timer materialization, due dispatch, result</sub></td>
</tr>
<tr>
<td width="33%" align="center"><a href="screenshots/deployment/test-6/worker.png"><img src="screenshots/deployment/test-6/worker.png" width="100%" alt="Worker claim, lease, and completion logs"></a><br><sub><b>Worker</b> — claim, lease, execute, complete, ack</sub></td>
<td width="33%" align="center"><a href="screenshots/deployment/test-6/rabbitmq-overview.png"><img src="screenshots/deployment/test-6/rabbitmq-overview.png" width="100%" alt="RabbitMQ overview with drained queues"></a><br><sub><b>RabbitMQ</b> — 10 consumers, 6 queues, zero backlog</sub></td>
<td width="33%" align="center"><a href="screenshots/deployment/test-6/prometheus-targets.png"><img src="screenshots/deployment/test-6/prometheus-targets.png" width="100%" alt="Prometheus targets all up"></a><br><sub><b>Prometheus</b> — 14/14 scrape targets UP</sub></td>
</tr>
</table>

[![Grafana dashboard](screenshots/deployment/test-6/grafana-dashboard.png)](screenshots/deployment/test-6/grafana-dashboard.png)

*Grafana during a separate 40-task burst: 10 active workers, 100% success, zero queue/DLQ depth. The optional Phase 7 panels are provisioned but were not enabled for this evidence run; see the [Phase 7 runbook](docs/runbooks/phase7-scaling.md).*

The Phase 7 schema evidence — `tenant_quotas`, the three archive tables, and `scheduled_events.headers` — is in [`postgres-schema.png`](screenshots/deployment/test-6/postgres-schema.png).

**Separate AWS HA evidence (2026-11-12).** A freshly provisioned three-node
`ap-south-1` lab ran four live failover drills against v1.6.0: PostgreSQL primary
loss (720/720, 1 s promotion, RPO 0), RabbitMQ queue-leader loss with a 200-message
backlog (200/200 exactly once), Redis master loss with rate limiting enforced (0 5xx,
Sentinel promotion in 5.95 s), and API/HAProxy node failure through nginx (717/720
accepted, all accepted completed). Screenshots, raw logs, and caveats are in
[`screenshots/deployment/test-7/`](screenshots/deployment/test-7/README.md). This is
**AWS evidence**, kept separate from the local test-6 captures above; the lab was
destroyed after capture.

---

## Current limitations

These are known gaps, not hidden guarantees:

- DB-backed timers are the default path, so classic TTL queues are only used for the `OUTBOX_ENABLED=false` rollback. If you keep `OUTBOX_ENABLED=false`, per-message TTL still expires at the queue head and reconciliation every 120s is the recovery bound.
- Quorum queue mode is implemented and validated in the three-node AWS lab, but the Compose stack remains single-node/classic. Quorum membership is fixed at queue declaration; `deploy/ha-lab/deploy.sh` adds missing members, and the [runbook](docs/runbooks/failover.md#quorum-queue-membership) shows the manual check.
- Jitter spreads load but is not admission control. API admission and coordinator backpressure are available but default to disabled/observe; turn them on only after load testing.
- Missed recurring slots are skipped by default; `misfire_policy` can run the latest one (`run_once`) or catch up a bounded number (`catch_up`). After a very long outage the planner looks back over a bounded window rather than every missed slot.
- Dependent tasks trigger only on success, and triggers coalesce: an upstream success while the dependent is already queued or running does not queue a second run. A join only counts executions still in `task_executions`; archived history does not count.
- Delivery is at-least-once. Execution records are deduplicated by `executionId` and lease-guarded, but command side effects are not exactly-once (commands and HTTP receivers get the execution id to deduplicate themselves). A command can run twice if its lease expires while it is still running (for example after 60 s without a successful lease heartbeat).
- State changes, outbox rows, and scheduled-event rows are committed transactionally. Reconciliation and the reaper remain direct publisher-confirm operations; if one is lost, the next reconciliation or reaper cycle recovers it.
- The outbox relay is a single logical consumer by default. It uses per-aggregate advisory locks so multiple relay instances do not process the same aggregate concurrently, and it pauses when task/result queue depth is high in enforce mode.
- The reaper must remain enabled for stale-dispatch and lease recovery. Disabling it leaves crashed executions stuck until manual intervention.
- Redis-backed rate limiting is opt-in (`RATE_LIMIT_ENABLED=false` by default). When disabled, the API relies on edge/network controls; when enabled in `observe` mode it records decisions without rejecting. Use `enforce` for a distributed budget.
- Phase 7 caches, tenant quotas, tracing, and archival are opt-in and validated locally. The cache can serve a task representation up to `CACHE_TTL_SEC` old; execution pages are invalidated by generation, and task update/delete invalidates the task key. Quotas change admission only, not FIFO broker dispatch. Tracing drops spans if the OTLP collector is unavailable. Archival moves only terminal rows; it is not live-table partitioning, and no production S3 lifecycle policy is included.
- The Phase 7 default tenant quota applies to every user without an enabled `tenant_quotas` row. Enabling `TENANT_QUOTAS_ENABLED` without reviewing those defaults can deny low-volume users earlier than expected; use `RATE_LIMIT_MODE=observe` first.
- The coordinator DB gate bounds concurrent connections but is not a long-lived `psycopg_pool`; workers do use `psycopg2.pool.ThreadedConnectionPool`.
- The free-tier EC2 demo and Docker Compose both run a single PostgreSQL and RabbitMQ instance. The HA lab is real but not production-grade: Spot instances and a self-managed nginx/DNS entry point instead of a managed load balancer. Per-node nginx TLS `:8443`, S3-backed WAL-G PITR, a scoped AWS deployer role, and PagerDuty/Slack routing are implemented in the current tree. PostgreSQL/PgBouncer failover, RabbitMQ queue-leader loss, Redis Sentinel failover, and nginx/API-node failure were measured in AWS on 2026-11-12 ([test-7 evidence](screenshots/deployment/test-7/README.md)); PITR restore, a quorum network partition, per-node TLS, Redis Sentinel and container-level AZ loss on 2026-12-12 ([test-8](screenshots/deployment/test-8/README.md)); Redis Cluster, a whole-instance termination, real alert delivery, a 15-minute soak and PITR after a rebuild on 2026-12-13/14 ([test-9](screenshots/deployment/test-9/README.md)). Not measured: a real AZ outage, a multi-hour soak, and the Phase 7 features in AWS. See [the failover runbook](docs/runbooks/failover.md#drill-log) and [the AWS access runbook](docs/runbooks/aws-access.md).
- Commands run without a shell, as an unprivileged user, with a minimal environment, per-command CPU and file-size limits, and (where the host allows user namespaces) their own namespaces with a read-only filesystem and no network. They still run from the worker image and share its CPU and memory beyond the rlimits; there is no per-command cgroup. Under Docker the command sees the container's `/proc` read-only. With `COMMAND_ISOLATION=auto` a host that forbids namespaces silently loses that layer apart from a start-up warning and a metric. `COMMAND_ALLOWLIST` is empty by default; set it in production. See the [command isolation runbook](docs/runbooks/command-isolation.md).
- HTTP tasks resolve the host once and connect to the checked address, so DNS rebinding cannot reach a private address; redirects are not followed and `Retry-After` is not honoured (retries use the normal backoff).
- `database/init.sql` is the baseline schema; future schema changes must use `database/migrations/`.

---

## License

[MIT](LICENSE)
