# 07 — failure and recovery

![Failure paths](../assets/diagrams/09-failure-paths.svg)

## Failure matrix

The application is designed around **PostgreSQL as the authority**, at-least-once
delivery, and idempotent state transitions. The table separates what has been
actually exercised from what is a design expectation.

| Failed component | Blast radius | What survives | Automatic recovery | Evidence |
| --- | --- | --- | --- | --- |
| PostgreSQL primary | Writes fail until Patroni promotes the sync standby | All committed tasks, executions, outbox, timers | Patroni + HAProxy `/primary`; PgBouncer reconnects | Live lab: v1.6.0 720/720, RPO 0, leader in 1 s, 5.28 s max pause (2026-11-12); v1.4.0 ~2.8 s |
| Synchronous standby | No RPO change; primary continues | Everything | Replica rebuild / `pg_rewind` | Design; not separately drilled |
| etcd majority | Patroni cannot fail over or change DCS state | Running PostgreSQL keeps serving | Restore quorum | Design; not drilled |
| RabbitMQ node | Quorum leader re-election; brief publish/consume errors | Confirmed quorum messages (majority intact) | Queue leader election + client reconnect | Live lab: v1.6.0 200-message backlog retained, 2 s election; v1.4.0 301-message backlog |
| RabbitMQ majority | Producers/consumers cannot reach quorum | PostgreSQL outbox/timer rows | Resume when quorum returns | Local partition harness: minority pause, then drain. Live lab 2026-12-12: 2/3 writable, 1/3 unavailable for 23 s, 0 accepted messages lost |
| Redis standalone / Sentinel master | Rate-limit decisions fail briefly | Task state (Redis is not authoritative) | Sentinel promotion or local fallback bucket | Live lab: v1.6.0 0 5xx, Sentinel 5.95 s, proxy 6.96 s; v1.4.0 59 fallback requests; 2026-12-12 Sentinel failover 10 s |
| Redis Cluster master | Slots on that master unavailable briefly | Task state | Replica promotion, `MOVED`/`ASK` handling | Local six-node harness with `CLUSTER FAILOVER FORCE`. Live lab 2026-12-13: replica promoted in 12 s (9 s during the soak), API stayed healthy |
| PgBouncer | New DB connections fail on that node | Other nodes' poolers and the direct HAProxy path | Health check restart; connection retry | Local harness; live AWS traffic during the 2026-11-12 drills |
| HAProxy | That node's API/DB/RabbitMQ entry point fails | Other nodes | Client/nginx retries another node | Live AWS drill: node3 HAProxy loss, nginx retried; 3 client failures in 720 |
| API replica | In-flight requests fail | Durable task + idempotency rows | nginx/HAProxy rotates to another replica | Live AWS drill: 717/720 accepted, all accepted completed (2026-11-12) |
| nginx (one node) | That node's TLS entry point fails | The other two nodes' nginx `:8443` endpoints and all per-node HAProxy listeners | Client retry; optional Route53 health checks remove the node | Per-node TLS harness; live lab 2026-12-12: 3/3 HTTPS endpoints restored after the container-level node loss (API ready in 20 s); 2026-12-13 instance termination: API ready in 38 s on the surviving nodes |
| Worker | The unacked message is redelivered, but the next worker sees the execution still `running` and acks without running it | Execution row, lease, attempt history | Lease expiry (60 s) + reaper (every 15 s) re-dispatches the same execution; duplicate claim prevented | Unit/integration tests; live load test |
| Coordinator | Timers/results pause | Outbox and timer rows | Another coordinator or restart drains them | Backpressure and relay tests |
| Host / AZ | One third of the data plane | Quorum/majority on the remaining two nodes | Patroni/etcd/RabbitMQ majority | Measured 2026-12-12 (all containers stopped on one node): PostgreSQL 17 s, API 20 s, RabbitMQ 24 s, rejoin 47 s. Measured 2026-12-13 (whole instance terminated): PostgreSQL 33 s, API 38 s, RabbitMQ 42 s, Redis slot owner 46 s. Spot lab is not production |

**AWS validation status:** the v1.6.0 code was re-validated on a fresh three-node
lab on 2026-11-12. That run exercised PostgreSQL primary loss, RabbitMQ
queue-leader loss, Redis Sentinel failover with enforce-mode limiting, and
API/HAProxy node failure through nginx, with PgBouncer on the application path
and 29/29 Prometheus targets up. The 2026-12-12 hardening run then measured
per-node TLS, S3-backed WAL-G PITR (7 s restore), a quorum network partition
(23 s minority window, zero accepted messages lost), Redis Sentinel failover
(10 s), and full AZ loss (PostgreSQL 17 s, API 20 s, RabbitMQ 24 s, 47 s node
rejoin), with 60 rules and 35/35 targets. The 2026-12-13/14 test-9 run measured Redis
Cluster failover (12 s; 9 s under load), a whole-instance termination, real
PagerDuty/webhook delivery, a 15-minute soak (22,186 requests, 0.00 % failed), and
PITR again after a rebuild (7 s). A real AZ outage, a multi-hour soak and Phase 7 in
AWS remain unmeasured. See the
[test-8 evidence](../../screenshots/deployment/test-8/README.md), the
[test-9 evidence](../../screenshots/deployment/test-9/README.md), and the
[drill README](../../deploy/ha-lab/drills/README.md).

## PostgreSQL failover

```mermaid
sequenceDiagram
    autonumber
    participant API as API / coordinator / worker
    participant PB as PgBouncer
    participant HP as HAProxy :5433
    participant P1 as Primary
    participant P2 as Sync standby
    participant DCS as etcd / Patroni

    P1--xAPI: primary stops
    DCS->>DCS: leader lease expires
    DCS->>P2: promote
    P2-->>DCS: leader
    HP->>P2: GET /primary succeeds
    Note over HP: old primary marked down,<br/>new primary in rotation
    API->>PB: next transaction
    PB->>HP: new server connection
    HP->>P2: route to new primary
    P2-->>API: transaction succeeds
    API->>API: outbox relay / timer poller drain backlog
```

What the application guarantees during this window:

1. **No ack before commit.** A due/result message is acknowledged only after its
   database transaction commits. A failed commit means redelivery, not loss.
2. **One effect per slot.** `(task_id, scheduled_for)` is unique, and the active
   execution index prevents two live executions for one task.
3. **Leases fence stale workers.** A worker that lost its lease cannot overwrite
   the result of the new owner.
4. **The outbox bridges the gap.** If PostgreSQL was unavailable when a result
   arrived, the result message remains unacked and is retried.

PgBouncer adds one behavior to understand: server connections are broken by the
failover. The pooler discards them, reconnects through HAProxy, and re-authenticates
with SCRAM. Client transactions in flight fail and must be retried by the caller;
the application's transaction boundaries already make that safe. Advisory locks
must be transaction-scoped (`pg_try_advisory_xact_lock`), never session-scoped.

## RabbitMQ node loss and partitions

```mermaid
sequenceDiagram
    autonumber
    participant P as Producer
    participant L as Queue leader (node1)
    participant F1 as Follower (node2)
    participant F2 as Follower (node3)
    participant C as Consumer

    P->>L: publish (confirm)
    L->>F1: replicate
    L->>F2: replicate
    L-->>P: publisher confirm
    L--xP: node1 fails
    F1->>F2: Raft election
    F1-->>C: leader for the queue
    C->>F1: redeliver unacked messages
    Note over C: claim SQL rejects duplicates;<br/>each execution runs once
```

- **Quorum queues require a majority.** With three nodes, one failure keeps the
  queue available; two failures stop it. `pause_minority` makes the broker stop
  serving rather than risk split-brain.
- **Queue membership is fixed at declaration.** `deploy.sh` adds missing members
  after startup. Verify with `rabbitmqctl list_queues name type leader members`.
- **The partition harness** (`tests/rabbitmq-quorum/`) covers single-broker loss,
  minority pause, and recovery: 160 messages were consumed exactly once.
- **Delayed work lives in PostgreSQL**, not per-message TTL, so a broker outage
  cannot expire a future task. The outbox relay and timer poller resume when the
  broker returns.

## Redis loss

### Sentinel topology

```mermaid
sequenceDiagram
    autonumber
    participant API as API replica
    participant PR as Sentinel proxy :6380
    participant M as Redis master
    participant S as Sentinel quorum
    participant R as Replica

    API->>PR: EVALSHA token bucket
    M--xAPI: master fails
    S->>S: suspect + quorum vote
    S->>R: promote
    PR->>R: follow new master
    API->>PR: retry
    alt Redis still unavailable
        API->>API: circuit opens, local bucket
        API-->>API: allow/deny locally, no 5xx
    end
```

- Bucket state is **ephemeral by design**. A failover resets counters; task state is
  unaffected.
- The circuit breaker opens after repeated failures and probes half-open after a
  cooldown. A Redis denial (`allowed=0`) does **not** count as a failure.
- The local fallback bucket is per replica and deliberately conservative. It is a
  safety valve, not an exact global limit.

### Redis Cluster

The same single-key Lua script works because no command touches more than one key.
ioredis discovers the slot map from the seed list and follows `MOVED`/`ASK`; reads
stay on masters so token accounting is authoritative. The local harness ran three
masters and three replicas and forced a failover with `CLUSTER FAILOVER FORCE`.
During a slot migration, requests can see `TRYAGAIN`/`CLUSTERDOWN`; the limiter
treats those as Redis errors and uses the fallback path rather than failing the
request.

## Worker and coordinator crashes

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> running: claim (lease 60 s)
    running --> running: heartbeat (20 s)
    running --> pending: worker dies, lease expires
    pending --> running: redelivery / reaper
    running --> completed: result within lease
    running --> failed: max attempts
```

- A worker crash leaves a `running` execution with an expiring lease. The reaper
  requeues it; the claim update is conditional on `status='pending'` and
  `lease_id`/`lease_expires_at`, so a duplicate message is an idempotent skip.
- A coordinator crash stops the outbox relay, timer poller, result consumer, and
  reaper. All of that state is in PostgreSQL; another coordinator or a restart
  resumes from the pending rows.
- The reaper must stay enabled. Without it, a crashed execution can remain
  `running` until an operator intervenes.

## Load-balancer failure

```mermaid
flowchart LR
    C[Client] --> D[Optional Route53 / managed LB]
    D --> N1[nginx node1 :8443 TLS]
    D --> N2[nginx node2 :8443 TLS]
    D --> N3[nginx node3 :8443 TLS]
    N1 --> H1[HAProxy node1 :8080]
    N2 --> H2[HAProxy node2 :8080]
    N3 --> H3[HAProxy node3 :8080]
    H1 --> A1[API node1]
    H2 --> A2[API node2]
    H3 --> A3[API node3]
    H1 -.->|health check fails| N1
```

- nginx removes a failed upstream after `max_fails=2` within `fail_timeout=10s`
  and retries the next node via `proxy_next_upstream`.
- HAProxy independently health-checks each API `/health` and Patroni's `/primary`
  for PostgreSQL, so a node with a dead API or an old primary is not selected.
- Each node terminates TLS on `:8443` and serves only health/redirect on `:8081`;
  HAProxy `:8080` is VPC-only, so there is no public plaintext API path.
- Losing one node removes that node's TLS endpoint, but the other two keep serving.
  Optional Route53 multivalue health checks remove the failed node from DNS. A managed
  NLB/ALB remains the production default. See
  [08 — load balancing](08-load-balancing.md).
- **Live drill (2026-11-12):** node2 API and node3 HAProxy were stopped while
  traffic streamed through node1's then node1-only nginx. 717/720 requests were
  accepted and all 717 completed exactly once; the three failures were one 15 s
  client timeout and two 502s while nginx raced its passive health check. This is
  the measured recovery window for that topology, not a zero-failure guarantee.

## PITR (point-in-time recovery)

PITR is not automatic failover; it is recovery from logical damage (bad migration,
accidental delete) by restoring a base backup and replaying WAL to a chosen time.

```mermaid
flowchart TD
    Incident[Bad write detected] --> Freeze[Stop writers / record target UTC]
    Freeze --> Restore[Restore latest base backup]
    Restore --> Replay[Replay archived WAL to target]
    Replay --> Promote[Promote recovered instance]
    Promote --> Verify[Check invariants and row counts]
    Verify --> Cutover[Repoint HAProxy / Patroni]
```

The deterministic local drill (`tests/pitr/`) restored the same base backup to two
target times: target 1 returned 20 rows, target 2 returned 30 rows, and rows 31–40
(after both targets) were absent. Both instances promoted. The current lab also
deploys WAL-G to S3 and a base-backup timer; `deploy/ha-lab/drills/pitr-restore.sh`
restores into a separate volume and measures time-to-queryable: 7 s on 2026-12-12 and
7 s again after the 2026-12-14 rebuild, which also recovered a marker row from archived
WAL. The procedure and design are in
[06 — PostgreSQL, pooling, PITR](06-postgres-pooling-pitr.md#pitr) and the
[restore runbook](../runbooks/failover.md#pitr-restore-validation-and-production-procedure).

## Recovery order

1. **PostgreSQL** — confirm a single primary and that PgBouncer/HAProxy see it.
2. **RabbitMQ** — confirm majority, quorum leaders, and three queue members.
3. **Redis** — confirm a master (or cluster slots covered) and that the API's
   limiter is on Redis rather than fallback.
4. **Coordinator and workers** — let the outbox relay, timer poller, and reaper
   drain the backlog.
5. **nginx/HAProxy** — confirm all API upstreams healthy.
6. **Verify invariants** — duplicate slots, duplicate active executions, pending
   outbox/timers, and DLQ depth.

Nothing in this order deletes pending outbox or timer rows. Those rows are the
recovery record.
