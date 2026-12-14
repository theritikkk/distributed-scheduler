# 06 — PostgreSQL, pooling, and PITR

## Schema map

```mermaid
erDiagram
    USERS ||--o{ TASKS : owns
    TASKS ||--o{ TASK_EXECUTIONS : runs
    TASK_EXECUTIONS ||--o{ TASK_EXECUTION_ATTEMPTS : records
    TASKS ||--o{ OUTBOX : emits
    TASKS ||--o{ SCHEDULED_EVENTS : timers
    USERS ||--o{ IDEMPOTENCY_KEYS : scopes
    USERS ||--o| TENANT_QUOTAS : quota
    WORKERS }o..o{ TASK_EXECUTIONS : claims
    TASK_EXECUTIONS ||--o{ TASK_EXECUTION_ARCHIVE : archives
    TASK_EXECUTIONS ||--o{ TASK_EXECUTION_ATTEMPTS_ARCHIVE : archives
    OUTBOX ||--o{ OUTBOX_ARCHIVE : archives

    USERS {
        uuid id PK
        text email UK
        text password_hash
        timestamptz created_at
    }
    TASKS {
        uuid id PK
        uuid user_id FK
        text task_name
        jsonb command_payload
        text schedule_type
        text cron_expression
        timestamptz next_execution_time
        timestamptz dispatch_at
        int jitter_seconds
        text jitter_policy
        text status
    }
    TASK_EXECUTIONS {
        uuid id PK
        uuid task_id FK
        timestamptz scheduled_for
        uuid lease_id
        timestamptz lease_expires_at
        int attempt
        text status
    }
    TASK_EXECUTION_ATTEMPTS {
        uuid id PK
        uuid execution_id FK
        int attempt
        text worker_id
        text status
    }
    OUTBOX {
        bigint id PK
        uuid aggregate_id
        text event_type
        jsonb payload
        text status
        int attempts
        timestamptz available_at
    }
    SCHEDULED_EVENTS {
        bigint id PK
        uuid aggregate_id
        text kind
        text destination
        text dedupe_key UK
        jsonb payload
        jsonb headers
        text status
        timestamptz available_at
    }
    IDEMPOTENCY_KEYS {
        uuid id PK
        uuid user_id FK
        text key
        text request_hash
        text state
        jsonb response_body
    }
    WORKERS {
        uuid id PK
        text worker_id UK
        text status
        timestamptz last_heartbeat
    }
    TENANT_QUOTAS {
        uuid user_id PK
        numeric weight
        int tasks_per_min
        int burst
        boolean enabled
    }
    TASK_EXECUTION_ARCHIVE {
        uuid id PK
        text status
        timestamptz archived_at
    }
    TASK_EXECUTION_ATTEMPTS_ARCHIVE {
        uuid id PK
        uuid execution_id
        timestamptz archived_at
    }
    OUTBOX_ARCHIVE {
        bigint id PK
        text status
        timestamptz archived_at
    }
```

The `tenant_quotas`, `scheduled_events.headers`, and archive tables are the Phase 7
additions; the archive tables hold only terminal rows copied by the bounded archive
job (see [09](09-cache-quotas-tracing-archival.md)).

The outbox and timer tables are polymorphic; their `aggregate_id` is not a
foreign key so they can represent task or execution events. The unique indexes
are the real contract:

```sql
CREATE UNIQUE INDEX uq_task_executions_slot
  ON task_executions(task_id, scheduled_for);

CREATE UNIQUE INDEX uq_task_executions_active
  ON task_executions(task_id) WHERE status IN ('pending', 'running');

CREATE UNIQUE INDEX uq_scheduled_events_dedupe
  ON scheduled_events(dedupe_key);
```

## Transaction boundaries

| Operation | Transaction |
| --- | --- |
| API create | idempotency claim + task insert + outbox insert + idempotency complete |
| Due dispatch | task row lock + execution insert + task status + outbox `task.dispatch` |
| Worker claim | execution update + attempt row |
| Worker result | execution update + outbox `task.result` |
| Worker retry | execution pending + attempt close + outbox `task.retry` |
| Result apply | execution completion + task update + next recurring outbox |
| Outbox relay | select pending + materialize/publish + mark published |
| Reaper | select stale + execution/task update + optional outbox |

A publish is never the only durable record of a state change. Either the outbox
row or the timer row commits with the database change.

## Connection path

```mermaid
flowchart LR
    API[API replicas] --> PB[PgBouncer<br/>host.docker.internal:6432]
    COORD[Coordinator] --> PB
    WORK[Workers] --> PB
    PB -->|transaction pooling| HP[HAProxy<br/>127.0.0.1:5433]
    HP -->|/primary health check| P1[(Patroni primary :5432)]
    HP -.->|not used for writes| P2[(replica)]
    MIG[Migrations] -->|direct| HP
```

- Application services connect to the **local** PgBouncer on
  `host.docker.internal:6432`.
- PgBouncer opens server connections to the local HAProxy primary listener
  (`127.0.0.1:5433`).
- HAProxy uses Patroni's `/primary` endpoint, so the pool follows a leader change
  without a DNS update.
- Migrations use HAProxy `:5433` directly, not the transaction pooler.

### Why transaction pooling is safe here

- The application does not use session-scoped state or session advisory locks.
- `pg_try_advisory_xact_lock` is released at commit/rollback and works through
  the pooler.
- `server_reset_query = DISCARD ALL` with
  `server_reset_query_always = 1` clears `SET`, temp tables, prepared
  statements, and session state after every transaction.
- psycopg2 does not use server-side prepared statements by default, so the extra
  round trip does not break the drivers.
- The Node `pg` pool uses unnamed statements.

If a future driver enables server-side prepared statements, either disable this
reset policy and prove no session state is used, or enable PgBouncer prepared
statement tracking with `max_prepared_statements`.

### Pool sizing (lab)

| Setting | Value |
| --- | --- |
| `pool_mode` | `transaction` |
| `max_client_conn` | 1000 |
| `default_pool_size` | 40 |
| `min_pool_size` | 5 |
| `reserve_pool_size` | 10 |
| `max_db_connections` | 80 |
| `server_reset_query` | `DISCARD ALL` |
| `server_reset_query_always` | 1 |

One pooler runs per node, so the primary sees at most
`3 × max_db_connections` server connections if every node saturates.

## PITR

### Deployed lab design

```mermaid
flowchart LR
    PG[(Patroni primary)] -->|archive_command / WAL-G| S3[(Versioned, encrypted S3<br/>WAL + base backups)]
    PG -->|6-hour base backup| S3
    S3 -->|restore base + replay WAL| NEW[Separate restore volume]
    NEW -->|promote| HP[Validation psql / cutover]
```

The lab now deploys this path:

- Terraform creates a dedicated S3 bucket with public access blocked, AES256 default
  encryption, versioning, and lifecycle expiration/noncurrent-version cleanup, plus an
  instance-role policy that only reads/writes that bucket.
- WAL-G v3.0.10 is mounted into the Patroni container and configured with
  `WALG_S3_PREFIX`.
- Patroni sets `archive_mode=on`, `archive_command='wal-g wal-push %p'`,
  `archive_timeout=60`, and `restore_command='wal-g wal-fetch %f %p'`.
- A systemd timer on every node runs `scheduler-wal-g-backup` every six hours. Only the
  current Patroni primary takes a base backup, then applies
  `wal-g delete retain FULL 7`.
- The job writes `scheduler_pitr_*` and `scheduler_wal_archive_*` textfile metrics for
  node-exporter. A second timer, `scheduler-wal-g-metrics.timer`, refreshes those metrics
  every two minutes without taking a backup, so the backup-age and WAL-stall alerts are
  evaluated against fresh values. Prometheus alerts on failed/stale backups and stalled
  WAL archiving.
- `deploy/ha-lab/drills/pitr-restore.sh` restores into a separate volume and measures
  time-to-queryable; the live cluster is untouched.

**RPO / RTO:** with a synchronous standby, primary-loss RPO is 0. PITR RPO is
bounded by the last archived WAL segment plus `archive_timeout`; RTO is the base
restore plus WAL replay plus promotion. Record both in the incident checklist. The
S3/WAL-G restore was measured in AWS: 7 s from restore start to a promoted, queryable
instance on 2026-12-12 (test-8) and 7 s again on 2026-12-14 after a rebuild (test-9),
when it also recovered a marker row written after the base backup.

### Local drill

`tests/pitr/` remains a deterministic harness that does not depend on AWS. It uses a
disposable PostgreSQL 16 primary with:

```conf
wal_level = replica
archive_mode = on
archive_command = 'test ! -f /backup/archive/%f && cp %p /backup/archive/%f'
archive_timeout = 1
```

The drill:

1. Creates 10 baseline rows, then takes a `pg_basebackup` (`-Fp -Xs`).
2. Inserts rows 11–20, records a target time, and forces a WAL switch.
3. Inserts rows 21–30, records a second target time, and forces a WAL switch.
4. Inserts rows 31–40 after both targets.
5. Restores the base backup twice with `recovery_target_time`,
   `recovery_target_action=promote`, and `restore_command` from the archive.
6. Asserts target 1 has 20 rows, target 2 has 30 rows, and neither contains rows
   above its target.

Result: both restores promoted and stopped at the requested time; the
post-target batch was absent. See
[tests/pitr/README.md](../../tests/pitr/README.md).

### Operational checks

- `pg_stat_archiver.last_archived_wal` is advancing.
- No `last_failed_wal` younger than the last success.
- `scheduler_wal_archive_last_archived_age_seconds` is below the 15-minute
  `WALArchiveStalled` threshold.
- `scheduler_pitr_last_success_timestamp_seconds` is within 36 hours, and
  `scheduler_pitr_last_attempt_success` is 1.
- `PitrBackupFailing`, `PitrBackupNeverSucceeded`, `PitrBackupStale`,
  `WALArchiveStalled`, and `WALArchiveFailures` are all clear.
- A restore drill (`deploy/ha-lab/drills/pitr-restore.sh`) has run in the last quarter.
- The restore target is recorded in UTC before the incident.

## PostgreSQL is authoritative

If RabbitMQ loses a message, the outbox/timer rows still describe the intended
work. If a worker dies, the execution row and lease remain. If Redis is lost,
only rate-limit state is lost. This is why recovery starts with the database, not
the broker.
