# Project Overview

This document explains what the distributed scheduler does, how the pieces fit together, and the tech stack — in plain terms.

---

## What problem does it solve?

You want to run scheduled tasks ("every hour", "once at 3pm") in a reliable, distributed way:

- Multiple workers run tasks in parallel so you can scale.
- If a worker dies, tasks are not lost: the execution row stays in PostgreSQL and is handed to another worker once its lease expires.
- You create, list, update, and delete tasks via a REST API and see execution history.

It's cron + a message queue + an API: **cron-as-a-service**, distributed and fault-tolerant.

---

## Architecture

```
  Client
    │
    ▼
┌──────────────────────────-───────────────┐
│  API Gateway (Node.js / TypeScript)      │
│  JWT auth · CRUD · rate limiting         │
└──────────────┬─────────-─────────────────┘
               │
       ┌───────┴────────┐
       ▼                ▼
  PostgreSQL         RabbitMQ
  users              scheduler.due
  tasks              scheduler.tasks
  task_executions    scheduler.results
  workers            scheduler.tasks.dlq
  outbox             (TTL delay queues are
  scheduled_events    rollback-only)
       │
       └───────┬───────
               ▼
┌──────────────────────────────────────────┐
│  Coordinator (Python)                    │
│  · Outbox → DB timers → due queue        │
│  · Dispatch tasks to workers             │
│  · Consume results → update DB           │
│  · Slow reconciliation every 120s        │
│  · Timer poller + worker heartbeat check │
└──────────────┬───────────────────────────┘
               │
       ┌───────┼───────┐
       ▼       ▼       ▼
  worker-1  worker-2  worker-3  …  worker-10
  (Python — each runs independently,
   exposes its own metrics endpoint)
```

This diagram is the default single-node Compose/free-tier demo. A separate
three-node lab (`deploy/ha-lab/`) runs three API replicas and nine workers behind
per-node HAProxy plus nginx TLS, with Patroni PostgreSQL, quorum queues, Redis
Sentinel or Redis Cluster, and PgBouncer across three availability zones. It is a validation lab,
not a production deployment; see [HA.md](HA.md).

---

## Tech Stack

| Component | Technology |
|-----------|------------|
| API Gateway | Node.js, Express, TypeScript |
| Coordinator | Python 3.12 |
| Workers | Python 3.12 (10 named replicas) |
| Database | PostgreSQL 15 |
| Message broker | RabbitMQ 3 |
| Metrics | Prometheus + Grafana |
| Log aggregation | Loki + Promtail |
| Alerting | Alertmanager (60 rules, PagerDuty/Slack env-driven routing) |
| Deployment | Docker Compose on AWS EC2; separate three-node HA lab |
| HA lab data plane | Patroni/etcd PostgreSQL 16.6, RabbitMQ quorum queues, Redis Sentinel or Cluster, PgBouncer, HAProxy/nginx, WAL-G to S3 |
| Optional accelerators | Redis read/idempotency caches, tenant quotas, sharded ingress, OTLP tracing, bounded archival |

---

## What each component does

### API Gateway

- REST API for auth (register, login with JWT) and task management (CRUD, execution history, pause/resume/run-now). Tasks can be one-time, recurring (cron in an IANA time zone, with a missed-run policy) or dependent (run when every task they depend on has succeeded); the payload is a command or an HTTP request.
- Validates input and applies JWT auth on all task endpoints.
- Supports layered Redis token buckets (global ingress, login, per-user task creation) with a bounded local fallback and opt-in admission control. Defaults are off/observe. The global bucket can be sharded across `GLOBAL_INGRESS_SHARDS` keys.
- Supports opt-in short-TTL task/execution caches, a completed idempotency-response cache, and weighted `tenant_quotas` admission. PostgreSQL remains authoritative; all Phase 7 caches fail open. W3C trace headers are written into the outbox and RabbitMQ messages when `OTEL_ENABLED=true`.
- Writes task state and its outbox event in one transaction; the coordinator relay materializes the timer and publishes it when due. `OUTBOX_ENABLED=false` restores direct confirmed TTL publishing.
- Exposes `/metrics` for Prometheus.

### Coordinator

Eight responsibilities running in parallel threads:

1. **Outbox relay** — publishes committed outbox rows with confirms and per-aggregate advisory locks. Schedule/retry events are materialized into `scheduled_events` in the same transaction that marks the outbox row published.
2. **Timer poller** — selects due `scheduled_events` with `FOR UPDATE SKIP LOCKED`, publishes them to `scheduler.due` or `scheduler.tasks` with confirms and `mandatory=True`, and retries failures with backoff. Multiple coordinators can run it safely.
3. **Due consumer** — consumes `scheduler.due`. For each: locks the task row, checks `dispatch_at` against database `NOW()`, inserts exactly one `pending` `task_executions` record per `(task_id, scheduled_for)`, and commits a `task.dispatch` outbox row with the full payload in the same transaction; the relay publishes it to `scheduler.tasks`.
4. **Result consumer** — consumes `scheduler.results`. Applies the result only when the message's `leaseId` matches the execution's current lease and the execution is still running. For recurring tasks, advances the base slot from `scheduled_for` in the task's time zone (missed slots handled by the task's `misfire_policy`), computes the next `dispatch_at` (adding the stable offset only when `SCHEDULER_JITTER_ENABLED=true`), and reschedules. Cancelled and paused tasks are not rescheduled. In the same transaction it schedules any dependent task whose dependencies have now all succeeded.
5. **Reconciliation poller** — every 120s (with ±20% jitter) scans PostgreSQL for any `scheduled` tasks with `dispatch_at <= NOW()` and nudges them to `scheduler.due`. Recovery mechanism for missed timers.
6. **Execution reaper** — every 15s recovers pending dispatches that were never claimed and running executions whose lease expired. It re-publishes the same execution for another attempt or fails it after max attempts, and deletes expired idempotency keys.
7. **Heartbeat checker** — marks workers `offline` in DB if `last_heartbeat` is stale by more than 2 minutes.
8. **Archivist** — when `ARCHIVE_ENABLED=true`, copies old terminal executions/attempts and published/failed outbox rows to archive tables in bounded transactions. Pending/running work and pending timers are never selected.

### Workers (worker-1 … worker-10)

- On startup: registers the base worker ID in the `workers` table.
- Runs `WORKER_CONCURRENCY` slots (cap 8), each with its own connection, confirm channel, and prefetch of one. Slot IDs are `${WORKER_ID}-${slot}`.
- Background thread: sends the registration heartbeat to DB every 20 seconds.
- Each slot consumes from `scheduler.tasks`, atomically claims the pending execution with a lease and attempt row, starts a lease-heartbeat thread, runs the command without a shell as an unprivileged user, with a minimal environment and per-command resource limits (`command` split on whitespace, or `argv` as given; `COMMAND_ALLOWLIST` can restrict the executable) or sends the task's signed HTTP request, and commits a lease-guarded `task.result` outbox row that the relay publishes to `scheduler.results`.
- Uses a bounded `psycopg2.pool.ThreadedConnectionPool`; command output is capped by `MAX_OUTPUT_BYTES`.
- On failure: updates the execution to `pending` with `next_attempt_at`, closes the attempt row, and commits a `task.retry` outbox event with an exponential ceiling plus jitter (`RETRY_JITTER_MODE`, default `full`). The timer poller republishes it when due. After the initial attempt plus `TASK_MAX_RETRIES` retries, it commits `task.dead_letter` and a failed `task.result`; the relay routes the first to `scheduler.tasks.dlq`.
- Each worker exposes its own Prometheus metrics endpoint (ports 9101–9110) so Grafana can show per-replica utilization.

### RabbitMQ

All queues are durable with persistent messages — tasks survive broker and worker restarts. Task/execution state, the outbox, and DB-backed timers live in PostgreSQL; the broker is a delivery mechanism, not the source of truth. With a multi-node broker, `RABBITMQ_QUEUE_TYPE=quorum` declares quorum queues for the non-TTL queues.

| Queue | Purpose |
|-------|---------|
| `scheduler.due` | Due wakeups from the DB timer poller. |
| `scheduler.tasks` | Full payloads consumed by workers. |
| `scheduler.results` | Worker results consumed by coordinator. |
| `scheduler.tasks.dlq` | Poison messages after max retries. |
| `scheduler.delay` | Rollback only (`OUTBOX_ENABLED=false`): TTL wakeups. |
| `scheduler.retry_delay` | Rollback only: TTL retries. |

### Monitoring stack

- **Prometheus** scrapes API gateway, coordinator, all 10 workers, and rabbitmq-exporter every 15s.
- **Grafana** has two pre-provisioned datasources (Prometheus and Loki) and the Distributed Scheduler v2 dashboard auto-loads on startup.
- **Promtail** uses Docker socket discovery to collect logs from every container automatically and ships them to Loki with `service`, `container`, and `stream` labels.
- **Alertmanager** receives fired alerts from Prometheus. Critical alerts route to PagerDuty and warnings to Slack; credentials are expanded from the environment at startup.
- The ruleset defines **60 rules**; HA-only rules use `topology="ha"` and cover Patroni, HAProxy, PgBouncer, Redis, nginx, and node-exporter. Other rules cover RabbitMQ alarms/partitions, pull-loop liveness, WAL-G backup/WAL archiving, and Phase 7 cache/quota/tracing/archival health.

---

## Task lifecycle (full example)

1. Client sends `POST /api/v1/tasks` with JWT and an optional `Idempotency-Key`.
2. API canonicalizes the request and atomically writes the idempotency record, task (`status=scheduled`), and outbox wakeup event.
3. The coordinator relay materializes the wakeup into `scheduled_events` at `dispatch_at`. If the broker or coordinator is down, the timer stays in PostgreSQL and is retried.
4. When due, the timer poller publishes to `scheduler.due`; the coordinator locks the task row, inserts one `pending` `task_executions` row per `(task_id, scheduled_for)`, and writes `task.dispatch` to the outbox; the relay publishes it to `scheduler.tasks`.
5. One worker claims the execution (lease + attempt row), starts lease heartbeats, and runs the command.
6. Worker commits a lease-guarded `task.result` outbox row, which the relay publishes to `scheduler.results`; on failure it commits the DB retry state and `task.retry` outbox event first, and the timer poller republishes it when due.
7. Coordinator applies the result only if the lease matches, updates `task_executions` and `tasks`, and closes the attempt. If recurring, it advances the next base slot from `scheduled_for` and reschedules.
8. If the worker dies, the reaper returns the same execution to `pending` after lease expiry. A late stale result is rejected.
9. Client calls `GET /api/v1/tasks/:id/executions` and the attempts endpoint to see the result, including `scheduled_for`, worker, and every attempt.

---

## AWS validation

The latest runs are test-8 (2026-12-12) and test-9 (2026-12-13/14) on the three-node
`ap-south-1` lab. This is **correctness evidence**, not a throughput benchmark:

| Drill | Result |
|-------|--------|
| PITR restore (test-8, and test-9 after a rebuild) | Promoted and queryable in 7 s both times; test-9 recovered a marker row from archived WAL |
| RabbitMQ quorum partition (test-8) | 2/3 writable, 23 s minority window, 0 accepted messages lost |
| Container-level node/AZ loss (test-8) | PostgreSQL 17 s, API 20 s, RabbitMQ 24 s, node rejoin 47 s |
| Redis Cluster master loss (test-9) | 12 s failover (9 s during the soak); no API 5xx |
| Whole-instance termination (test-9) | PostgreSQL 33 s, API 38 s, RabbitMQ 42 s, Redis slot owner 46 s |
| 15-minute soak, 10 VUs (test-9) | 22,186 requests, 0.00 % failed, p95 47.8 ms, p99 64.3 ms |

Both runs reported 60 alert rules and 35/35 Prometheus targets. Test-9 also delivered
alerts to the real PagerDuty Events API (HTTP 202) and an external HTTPS receiver. The
lab was destroyed on 2026-12-14. See
[test-8](../screenshots/deployment/test-8/README.md) and
[test-9](../screenshots/deployment/test-9/README.md).

### Earlier run (2026-11-12, test-7)

A freshly provisioned three-node AWS lab ran the v1.6.0 code through four live
failover drills:

| Drill | Result |
|-------|--------|
| PostgreSQL primary loss | 720/720 tasks completed exactly once; RPO 0; 1 s promotion; 5.28 s max client pause |
| RabbitMQ queue-leader loss | 200/200 backlog completed exactly once; 2 s election; 0 messages lost |
| Redis master loss (enforce mode) | 0 5xx; Sentinel promoted in 5.95 s; proxy followed in 6.96 s; local fallback served limits |
| API + HAProxy node failure | 717/720 accepted; all accepted completed exactly once; 3 failures during recovery |

Also measured in the same run: **29/29 Prometheus targets up**, **54 alert rules**,
migrations through `0013`, PgBouncer on all application traffic, and zero duplicate
execution slots or duplicate active executions. The lab was destroyed after capture.
See [screenshots/deployment/test-7](../screenshots/deployment/test-7/README.md).

---

## Project structure

```
distributed-scheduler/
├── api-gateway/          Node.js/TypeScript REST API
│   └── src/
│       ├── routes/       auth.ts, tasks.ts
│       ├── middleware/   auth, errorHandler, logger
│       ├── queue.ts      RabbitMQ publish helpers
│       ├── db.ts         PostgreSQL pool
│       └── metrics.ts    Prometheus metrics
├── coordinator/          Python coordinator
│   └── internal/
│       ├── queue/        due_consumer, result_consumer,
│       │                 reconciliation, publisher, topology
│       └── registry/     worker heartbeat checker
├── worker/               Python worker
│   ├── main.py           Task consumer + execution logic
│   ├── metrics.py        Prometheus counters and histograms
│   └── rabbit_topology.py Queue/exchange declarations
├── database/
│   ├── init.sql          Bootstrap schema for a fresh database
│   └── migrations/       Versioned schema changes (scripts/migrate.py)
├── scripts/              Migration and database bootstrap tools
├── monitoring/
│   ├── prometheus.yml    Scrape config (all 10 workers listed)
│   ├── prometheus/
│   │   └── alerts.yml    60 alert rules
│   ├── grafana/
│   │   ├── provisioning/ Datasources + dashboard provider
│   │   └── dashboards/   scheduler-overview.json (v2)
│   ├── loki/             loki-config.yml
│   ├── promtail/         promtail-config.yml
│   └── alertmanager/     alertmanager.yml
├── docs/                 Architecture, demo guide, API spec, runbooks,
│                         versioned evolution, and internals diagrams
├── deploy/free-tier/     Terraform + SSM single-node demo
├── deploy/ha-lab/        Three-node cross-AZ HA lab with Patroni, quorum queues,
│                         Redis Sentinel/Cluster, PgBouncer, HAProxy, and nginx
├── docker-compose.yml
└── .env.example
```
