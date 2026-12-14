# High Availability and Failover Design

This guide describes the HA topology, the validated three-node lab, and the remaining
production work. The default `docker-compose.yml` remains a single-node
development/demo deployment: it has one PostgreSQL instance, one RabbitMQ node, and one
Redis instance. Do not claim HA for that topology.

**Current status (2026-12-13):** the hardening pass in this tree was validated on a
live three-node AWS lab across `ap-south-1a/b/c`. Test-8 measured per-node nginx TLS,
S3-backed WAL-G PITR (7 s), Redis Sentinel failover (10 s), a RabbitMQ quorum
partition (23 s minority window, 0 accepted messages lost), and container-level
node/AZ loss (PostgreSQL 17 s, API 20 s, RabbitMQ 24 s, rejoin 47 s). Test-9 then
switched the lab to Redis Cluster (six nodes, three masters, three cross-AZ replicas),
measured a **12 s** cluster master failover, terminated a whole EC2 instance
(PostgreSQL **33 s**, API **38 s**, RabbitMQ **42 s**, Redis slot-owner **46 s**, with
2/3 quorum surviving), rebuilt the lab, revalidated PITR on a fresh prefix (7 s, marker
row recovered from archived WAL), and ran a 15-minute 10-VU soak with a mid-run cluster
failover (**22,186** requests, **0.00 %** failed, p95 **47.8 ms**, p99 **64.3 ms**,
failover **9 s**). Notification delivery reached the real PagerDuty Events API
(HTTP 202) and an external HTTPS receiver, including the resolved lifecycle.
Prometheus reported 60 alert rules and 35/35 targets up. Reports and raw logs are in
[`test-8`](../screenshots/deployment/test-8/README.md) and
[`test-9`](../screenshots/deployment/test-9/README.md). The lab was rebuilt after the
termination drill, captured, and then destroyed with `terraform destroy`. It used the
scoped `scheduler-ha-deployer` role; the no-MFA lab deviation is documented in the
[AWS access runbook](runbooks/aws-access.md).

**Validated baseline (2026-11-12):** the v1.6.0 code was re-validated on a freshly
provisioned three-node AWS lab across `ap-south-1a/b/c`. Four live drills passed:
PostgreSQL primary loss (720/720 tasks, 1 s promotion, RPO 0), RabbitMQ queue-leader
loss with a 200-message backlog (200/200 exactly once, 2 s election), Redis master
loss with enforce-mode rate limiting (0 5xx, Sentinel promotion in 5.95 s), and
API/HAProxy node failure through nginx (717/720 accepted, all accepted tasks
completed). The lab was **destroyed after capture**; it is not currently running. The
full AWS evidence package is
[`screenshots/deployment/test-7/`](../screenshots/deployment/test-7/README.md).

**Validated baseline (2026-11-06):** Phase 6 was deployed to 3 Spot `m7i-flex.large`
nodes across `ap-south-1a/b/c` with etcd + Patroni PostgreSQL 16.6 (synchronous
standby), a 3-node RabbitMQ cluster with quorum queues, Redis master/replica + 3
Sentinels + sentinel proxy, and per-node HAProxy. PostgreSQL RPO was 0 with a ~3 second
promotion, and losing the RabbitMQ queue leader retained every queued message. Test-9
also ran a six-node Redis Cluster (3 masters / 3 cross-AZ replicas). The 2026-11-06
results below are kept as the historical v1.4.0 baseline; the 2026-11-12 results are a
separate v1.6.0 run, the 2026-12-12 results are the test-8 hardening pass, and the
2026-12-13 results are test-9. None of the four runs should be mixed.

This is a **lab**, not a production deployment: it uses Spot instances, self-managed
Patroni/etcd, and a software load-balancer path instead of a managed NLB. The default
`docker-compose.yml` and the free-tier EC2 demo remain single-node and are **not** HA.

The validation lab was destroyed after the v1.4.0 drills and again after the
2026-11-12 re-validation to stop charges. A new lab was provisioned for the 2026-12-12
test-8 run, then rebuilt for the 2026-12-13 test-9 run after the instance-termination
drill. It was running while the evidence was captured and was destroyed, together with
its artifact and PITR buckets, on 2026-12-14. Redeploy it with
[`deploy/ha-lab/`](../deploy/ha-lab/README.md) to rerun the procedures; the measured
results in the 2026-11-06 section are from the v1.4.0 run, the 2026-11-12 section is
the v1.6.0 run, the 2026-12-12 rows are the test-8 hardening pass, and the 2026-12-13
rows are test-9. The v1.5.0 additions were first validated locally; PgBouncer, nginx,
quorum queue-leader loss, and HA observability were then exercised in the 2026-11-12
AWS run. Test-8 measured PITR restore, a quorum network partition, per-node TLS, Redis
Sentinel failover, and container-level AZ loss; test-9 measured Redis Cluster, instance
termination, real notification delivery, and a soak. See
[evolution/v1.5.0](evolution/v1.5.0-data-plane-hardening.md), the harnesses under
`tests/`, and [`deploy/ha-lab/drills/`](../deploy/ha-lab/drills/README.md).

For operational drills and recovery steps, see
[failover runbook](runbooks/failover.md).

![HA lab topology: three nodes across ap-south-1a/b/c](assets/diagrams/13-ha-lab.svg)

## Targets

| Component | Target | RPO | RTO |
|-----------|--------|-----|-----|
| PostgreSQL | Managed Multi-AZ with PITR, or Patroni + synchronous standby + PgBouncer | 0 with sync standby; seconds with async | Minutes |
| RabbitMQ | 3-node cluster across AZs with quorum queues and a stable endpoint (HAProxy or LB) | 0 for confirmed, replicated messages | Minutes |
| Redis | Managed Redis with automatic failover, Sentinel, or Redis Cluster | Ephemeral; loss is acceptable | Seconds to minutes |
| API / coordinator / workers | Multiple replicas behind HAProxy plus nginx or a managed load balancer | None (stateless) | Seconds |

## Validated lab results (2026-12-12, hardening pass)

A live three-node Spot lab was provisioned across `ap-south-1a/b/c` and deployed with
per-node nginx TLS, S3-backed WAL-G PITR, 60 alert rules, and the scoped
`scheduler-ha-deployer` role. The four drills were run against the live cluster; the
full report, screenshots, and raw logs are in
[`screenshots/deployment/test-8/`](../screenshots/deployment/test-8/README.md).

| Drill / control | Injection | Result | RTO / outcome |
|-----------------|-----------|--------|---------------|
| PITR restore | Restored the latest WAL-G base backup and archived WAL into an isolated volume on node1 | 13 public tables, 0 `tasks` rows; live cluster untouched | Promoted and queryable in **7 s**; RPO 0 for archived WAL |
| Redis Sentinel | Killed the current master on node1 | Sentinel promoted node3; proxy followed; old master rejoined; `CKQUORUM` OK | **10 s**; rate-limit counters ephemeral |
| Quorum partition | Isolated node3, then node2, from node1 with `iptables` | 2/3 stayed writable; 1/3 lost quorum; both majority canaries present exactly once after heal; minority publish rejected | **23 s** minority window; 0 accepted messages lost |
| Full node/AZ loss | Stopped every container on node3 | 3/3 HTTPS endpoints and 3/3 brokers restored after rejoin | PostgreSQL **17 s**, API **20 s**, RabbitMQ **24 s**, rejoin **47 s**; RPO 0 |
| TLS entry point | HTTPS `/ready` and `/health`, plus HTTP redirect, on every node | 3/3 = 200 and 3/3 = 301 to HTTPS | One SAN certificate on all nodes, valid to 2029-03-16 |
| Alerting and routing | Prometheus targets, 60 rules, Alertmanager | 35/35 targets up; 59 inactive / 1 firing (expected reconnect warning); critical→PagerDuty, warning→Slack | Routing proven with `amtool` and a live warning; no real page sent |

## Validated lab results (2026-12-13/14, test-9)

Test-9 ran on the same three-node lab after switching Redis to cluster mode. The first
cluster was used for the Redis failover and instance-termination drills, then rebuilt
from Terraform and redeployed for the soak and delivery tests. The report, screenshots,
and raw logs are in
[`screenshots/deployment/test-9/`](../screenshots/deployment/test-9/README.md).

| Drill / control | Injection | Result | RTO / outcome |
|-----------------|-----------|--------|---------------|
| Redis Cluster baseline | Formed six nodes across `:7001`/`:7002`; app configured with `REDIS_CLUSTER_NODES` | `cluster_state:ok`, 16384 slots assigned, 3 masters / 3 replicas; rate-limit metric `source=redis` | 6/6 nodes connected; one master and one replica per node |
| Redis Cluster failover | Killed the master on node1; waited for the cross-AZ replica to be promoted | Replica promoted, old master rejoined as a replica | **12 s** standalone; **9 s** during the soak; API `/ready` stayed healthy; no authoritative state lost |
| Instance termination | `TerminateInstances` on node3; root EBS deleted | 2/3 RabbitMQ, 2/3 API, 2/3 etcd/Patroni survived; Patroni elected node1 leader with node2 sync standby | PostgreSQL **33 s**, API **38 s**, RabbitMQ **42 s**, Redis slot-owner **46 s** |
| Notification delivery | Critical → real PagerDuty Events API v2; warning/info → external HTTPS receiver | PagerDuty HTTP **202**; Slack and default payloads plus resolved lifecycle arrived | Real API/receiver path; no human on-call or Slack workspace |
| Soak | 10 VUs for 15 minutes with a mid-run Redis Cluster failover | **22,186** HTTP requests, **0.00 %** failed, **20,167** tasks submitted, checks 44,372/44,372; p95 **47.8 ms**, p99 **64.3 ms** | Redis Cluster failover during load promoted in **9 s**; cluster healthy after; 0 interrupted iterations |
| PITR restore after rebuild | Fresh `wal-test9c` prefix, base backup, marker task created after the backup, `pg_switch_wal()`, isolated restore | Promoted and queryable in **7 s**; marker row recovered; 13 public tables; `pg_is_in_recovery=false` | Replayed to end of archived WAL; live cluster untouched; all PITR alerts inactive |

## Validated lab results (2026-11-12, v1.6.0 re-validation)

A fresh three-node Spot `m7i-flex.large` lab was provisioned across
`ap-south-1a/b/c` and deployed with the v1.6.0 code, migrations `0011`–`0013`,
per-node PgBouncer, nginx on node1, and the Patroni/HAProxy/PgBouncer/Redis
observability stack. All four drills ran against the live cluster; the full
screenshots, raw logs, and reproduction notes are in
[`screenshots/deployment/test-7/`](../screenshots/deployment/test-7/README.md).

| Drill | Injection | Result | RPO | RTO |
|-------|-----------|--------|-----|-----|
| PostgreSQL primary loss | Stopped Patroni on leader node3 during a 720-task, 4 req/s stream | node2 promoted, node1 stayed sync standby, node3 rejoined as replica; 720/720 completed exactly once, 0 duplicate slots | 0 (sync standby, 0 lag) | 1 s to leader; 5.28 s max client pause |
| RabbitMQ queue-leader loss | 200-message ready backlog, stopped the RabbitMQ app on leader node2 | Leader moved to `rabbit@node1`; all 200 retained and completed exactly once; queues drained to 0/0/0 | 0 confirmed messages lost | 2 s election; backlog drained by `14:21:32Z` |
| Redis master loss | Forced master to node1, enabled `RATE_LIMIT_MODE=enforce`, stopped node1 Redis | Sentinel promoted node3 in 5.95 s, proxy followed in 6.96 s; 0 5xx and 0 network errors; circuit opened then closed; node1 rejoined in 70.39 s | Rate-limit counters are ephemeral; fail-open by design | 6.96 s to proxy follow |
| API + HAProxy node failure | Stopped node2 API and node3 HAProxy while streaming through node1 nginx | 717/720 accepted; all 717 completed exactly once; 3 client failures during the overlapping recovery window | 0 accepted tasks lost | API healthy in 48 s; HAProxy in 57 s |

The PostgreSQL and RabbitMQ drills had no client-visible failures. The Redis drill
enforced limits as designed, so its 429 responses are policy decisions rather than
errors. The API/HAProxy drill exposed the expected limitation of node1-only nginx and
passive health checks: 3 requests failed while nginx waited for two upstream failures
before removing a just-stopped backend. The current tree runs nginx on all three nodes
with TLS `:8443` and upstream retries, but the 3-request result above remains the
historical v1.6.0 measurement until the per-node TLS harness is re-run in AWS.

**Operational note (fixed in the 2026-12-11 hardening pass):** the two
`RabbitMQQueueConsumersMissing` alerts for `scheduler.due` and `scheduler.results` were
false positives. The coordinator consumes those queues with `basic_get()` pull loops, so
RabbitMQ reports zero consumers by design; `scheduler.tasks` had 18 push consumers. The
rule is now scoped to `scheduler.tasks`, and `CoordinatorConsumerLoopStalled` watches the
application heartbeat `scheduler_consumer_last_seen_timestamp_seconds` for the pull loops.
Both behaviors have promtool unit tests.

## Validated lab results (2026-11-06, v1.4.0 baseline)

The `deploy/ha-lab/` stack was deployed to three Spot `m7i-flex.large` instances across
`ap-south-1a/b/c` and exercised end to end. Per-node HAProxy exposes the API on `:8080`,
PostgreSQL primary/replica on `:5433`/`:5434`, RabbitMQ on `:5673`, Redis Sentinel proxy
on `:6380`, and HAProxy stats on `:8404`. There was no NLB; the v1.4.0 API was
reached through any node's HAProxy. v1.5.0 adds an nginx `:8081` entry point on node1
(not exercised in that AWS run).

| Drill | Injection | Result | Measured |
|-------|-----------|--------|----------|
| PostgreSQL primary loss | Stopped Patroni on the leader during a 90-task stream | Node1 promoted, node2 became sync standby, HAProxy rerouted writes; 89/89 accepted tasks completed exactly once, no duplicate slots | RPO 0; promotion in ~2.8 s; one client 500 before reconnect |
| RabbitMQ leader loss | Paused all 9 workers, built a 301-message backlog, stopped the queue-leader broker | Quorum leader moved to node3, all 301 messages retained, consumers reconnected; 300/300 tasks completed exactly once | No message loss, no duplicate executions |
| Redis master loss | Stopped the Redis master while enforce-mode limiting was enabled on one API replica | Sentinel promoted node2, the proxy followed, and the API switched to its local bucket for 59 requests before the circuit half-opened and closed | 5 Redis connection errors; fallback latency ~14 ms typical; all 180 requests returned 201 |
| End-to-end load | k6 through node1 HAProxy, 20 VUs for 60 s, 5 s schedule delay | 7,586 submissions at 126 req/s, 0 failures, p95 69.6 ms; 8,040 total tasks (including warm-up) completed exactly once | 0 retries, 0 duplicate slots, outbox fully drained |

The drill log with exact dates and follow-ups is in
[failover.md](runbooks/failover.md#drill-log).

## Hardening status (current tree)

The 2026-12-12 test-8 run exercised PITR restore, a quorum network partition, per-node
TLS, Redis Sentinel failover, container-level AZ loss, and the scoped deployer role.
The 2026-12-13/14 test-9 run then exercised Redis Cluster, a whole-instance termination,
real notification delivery, a 15-minute soak with a mid-run cluster failover, and a PITR
restore on a fresh prefix after rebuild.

| Area | Change | Evidence | Live AWS rerun |
|------|--------|----------|----------------|
| Redis Cluster | `REDIS_CLUSTER_NODES` selects ioredis `Cluster`; same single-key Lua token bucket. Cross-node replica placement in `setup-redis-cluster.sh`; `REDIS_MODE=cluster` switches the lab. | Six-node local harness, including `CLUSTER FAILOVER FORCE`; `drills/redis-failover.sh` | Yes (2026-12-13): 6 nodes / 3 masters / 16384 slots; 12 s standalone failover and 9 s during the soak |
| Quorum queues | Quorum-only `x-message-ttl` / `x-delivery-limit`; broker alarms and `pause_minority` | 160/160 messages exactly once across local partition/recovery; `drills/quorum-partition.sh` | Yes (2026-12-12): 2/3 writable, 1/3 unavailable, 23 s minority window, 0 accepted messages lost |
| PgBouncer | Transaction pooling per node on `:6432`, SCRAM, `DISCARD ALL`, exporter `:9127` | SCRAM, reuse, advisory locks, session reset, exporter | Yes — all app traffic during the 2026-11-12 drills |
| PITR | WAL-G v3.0.10 pushed to versioned/encrypted S3, lifecycle retention, 6-hour base-backup timer plus 2-minute metric refresh, WAL archive timeout 60 s, backup-age/archive alerts, `drills/pitr-restore.sh` | Local pg_basebackup/WAL replay drill; `tests/pitr/` | Yes (2026-12-12): S3 base backup + WAL replayed, promoted and queryable in 7 s; revalidated 2026-12-14 after rebuild with a fresh prefix and a marker row recovered from archived WAL |
| Load balancer | nginx on every node with TLS `:8443`, HTTP health/redirect `:8081`, `/ready`, stub-status exporter; optional Route53 multivalue DNS with health checks; HAProxy `:8080` VPC-only | `tests/nginx-lb` TLS/redirect/failover harness; `nginx -t` in CI-style static checks | Yes (2026-12-12): 3/3 HTTPS endpoints, 3/3 HTTP redirects |
| Observability | Patroni/HAProxy/PgBouncer/Redis/nginx/node-exporter jobs; 60 alert rules; consumer heartbeat | Metric names, promtool unit tests, local exporter checks | 2026-12-12: 35/35 targets, 60 rules; 2026-11-12: 29/29 targets, 54 rules (historical) |
| Pager routing | Critical→PagerDuty, warning→Slack, other→default webhook, startup-rendered config, inhibition | `tests/alertmanager/run.sh` | Yes (2026-12-13): real PagerDuty Events API returned HTTP 202; external HTTPS receiver got the Slack/default payloads and resolved lifecycle. No human on-call or Slack workspace. |
| AWS access | Scoped deployer policy, preflight, instance profile for nodes | `scripts/aws-preflight.sh`, `deploy/ha-lab/deployer-policy.json` | Yes (2026-12-12): assumed `scheduler-ha-deployer`, preflight 0 errors / 0 warnings |

The detailed version record is [evolution/v1.5.0](evolution/v1.5.0-data-plane-hardening.md)
and the mechanics are in [internals](internals/README.md).

The remaining production gaps are scope, not missing code: the lab uses one-time Spot
instances and a self-managed entry point instead of a managed load balancer, and a full
AZ outage is approximated by terminating one instance rather than losing an AZ. Route53
multivalue DNS is optional and only helps when a public hosted zone is configured. The
PagerDuty Events API and an external webhook receiver were exercised, but no PagerDuty
service tied to a human or Slack workspace was available. The soak was 15 minutes, not
a multi-hour or capacity guarantee.

## PostgreSQL

Preferred order:

1. Managed PostgreSQL (RDS/Aurora/Cloud SQL) with Multi-AZ, automated backups, PITR,
   and a read replica.
2. Self-managed Patroni + etcd/Consul with a synchronous standby, a witness, and
   PgBouncer in transaction-pooling mode.

Checklist:

- [x] Provision a primary and synchronous standby in the lab (`deploy/ha-lab/`).
      S3-backed PITR is deployed with WAL-G: Terraform creates a versioned, encrypted,
      lifecycle-managed bucket and scoped instance-role policy; Patroni ships WAL with
      `archive_command`, and a systemd timer takes a base backup every 6 hours. A
      two-minute metrics timer keeps the backup-age and WAL-archive alerts current. The
      restore path is exercised by `deploy/ha-lab/drills/pitr-restore.sh`; in AWS it
      promoted a restored instance in 7 s on 2026-12-12 and again after the rebuild on
      2026-12-14.
- [x] Put PgBouncer in front of the primary. The lab runs one transaction-pooling
      PgBouncer per node on `:6432`; services connect through the local pooler and
      migrations stay direct on HAProxy `:5433`. Exercised in the 2026-11-12 AWS
      re-validation.
- [x] Use `pg_advisory_xact_lock` for outbox aggregate ordering. Do **not** use
      session-scoped advisory locks behind transaction pooling.
- [x] Configure `max_connections`, `statement_timeout`, `lock_timeout`, and
      `idle_in_transaction_session_timeout`. The lab Patroni template sets
      `max_connections=200`, `statement_timeout=5s`, `lock_timeout=2s`, and
      `idle_in_transaction_session_timeout=60s`.
- [x] Route writes to the primary. Every service uses HAProxy `:5433`, whose backend is
      Patroni's `/primary` health check. `:5434` exposes replicas for read-only checks.
- [x] Run migrations against the primary. `deploy.sh` applies them through HAProxy
      `:5433` before starting the application services.
- [x] Monitor replication lag, failover events, connection saturation, disk, and PITR
      restore readiness. `prometheus.ha.yml` scrapes Patroni `:8008`, HAProxy `:8404`,
      PgBouncer `:9127`, Redis `:9121`, nginx `:9113`, and node-exporter `:9100`; HA
      alert rules cover these signals plus backup age/attempt failures and WAL archiving.
- [x] Run a restore drill and record the result in the failover runbook. The local
      two-target PITR drill passed, and the S3/WAL-G restore was measured in AWS: 7 s to
      a promoted, queryable instance on 2026-12-12, and 7 s again on 2026-12-14, when the
      restore also recovered a marker row written after the base backup. The quarterly production drill remains an
      operational commitment, not something the repository can prove.

The scheduler writes task state, outbox rows, and materialized timer rows in one
PostgreSQL transaction, uses execution-slot uniqueness and one-active-execution
constraints, and reconnects after DB errors. A failover therefore must preserve committed
rows; the outbox relay, timer poller, and reconciliation recover work after reconnect.

## RabbitMQ

### Quorum-queue prerequisite: solved in code

RabbitMQ quorum queues do not support per-message TTL. The scheduler now has a
DB-backed timer path:

1. The outbox relay materializes `task.scheduled` / `task.retry` rows into
   `scheduled_events` (migration `0010`).
2. The scheduled-event poller publishes due rows to `scheduler.due` or
   `scheduler.tasks` with publisher confirms and `mandatory=True`.
3. `RABBITMQ_QUEUE_TYPE=quorum` declares the non-TTL queues as quorum and deliberately
   does **not** declare `scheduler.delay` / `scheduler.retry_delay`.

The code path is implemented and tested, and the three-node broker is provisioned in
`deploy/ha-lab/` with all four queues replicated across the cluster.

### Enabling quorum mode

Do this in a maintenance window after the DB timer path has run cleanly:

```bash
# 1. Apply migration 0010 and deploy SCHEDULED_EVENTS_ENABLED=true,
#    OUTBOX_ENABLED=true to every service.
make migrate

# 2. Wait until scheduled_events has no overdue backlog and RabbitMQ shows the
#    classic delay/retry queues empty.
#    Then delete the old TTL queues (or recreate the cluster without them).
rabbitmqctl delete_queue scheduler.delay
rabbitmqctl delete_queue scheduler.retry_delay

# 3. Redeclare with quorum queues. All API/coordinator/worker replicas must use
#    the same value; mixed classic/quorum declarations fail with a queue-type
#    mismatch.
RABBITMQ_QUEUE_TYPE=quorum
```

`RABBITMQ_QUEUE_TYPE=quorum` is rejected unless `OUTBOX_ENABLED=true` and
`SCHEDULED_EVENTS_ENABLED=true`; the worker and API additionally reject
`OUTBOX_ENABLED=false` in quorum mode. This prevents an accidental fallback to TTL
queues that do not exist.

### Broker checklist

- [x] 3-node cluster across availability zones (lab: `ap-south-1a/b/c`).
- [x] Replace the TTL delay queues with DB-backed scheduled events.
- [x] Implement quorum declaration for `scheduler.tasks`, `scheduler.due`,
      `scheduler.results`, and `scheduler.tasks.dlq`.
- [x] Provision the 3-node cluster and enable `RABBITMQ_QUEUE_TYPE=quorum`.
- [x] Keep publisher confirms and manual consumer acks.
- [x] Configure queue-length and DLQ alerts.
- [x] Configure broker disk/memory alarms for the managed cluster. The lab mounts
      `rabbitmq.conf.tmpl` with resource alarms, `pause_minority`, and consumer-timeout
      protection; Prometheus also alerts on RabbitMQ alarms and partitions.
- [x] Use a stable load balancer or connection endpoint; clients reconnect with jitter.
      The lab runs nginx on every node: HTTP `:8081` serves health and redirects, HTTPS
      `:8443` terminates TLS and balances across the three per-node HAProxy `:8080`
      listeners (VPC-only). Set
      `route53_zone_id`/`api_dns_name` for a multivalue DNS endpoint with per-node health
      checks, or use an external NLB/ALB. There is no managed NLB in the lab.
- [x] Test loss of one node: messages survive, consumers reconnect, and no duplicate
      executions are produced (Drill 2: 301 messages retained, 300/300 exactly once).
- [x] Test a network partition: quorum queues require a majority; document the pause.
      The local harness isolated one and then two brokers: the majority kept serving,
      the minority paused, and 160/160 messages were consumed exactly once after
      recovery. The 2026-12-12 AWS drill kept 2/3 brokers writable, left the 1/3
      minority unavailable for 23 s, and lost zero accepted messages.
- [x] Set intentional queue/message TTLs; do not let retry or due queues grow forever.
      Quorum declarations set `scheduler.due` 1 h / 10 deliveries,
      `scheduler.results` 7 d / 20, `scheduler.tasks` no TTL / 20, and the DLQ 14 d.

**Important:** quorum membership is fixed when a queue is first declared. If the
application declared the queues before all three brokers joined the cluster, the queues
remain single-member even after the cluster is healthy. `deploy/ha-lab/deploy.sh` adds
missing members after startup; verify with `rabbitmqctl list_queues name type leader
members` and read the [runbook](runbooks/failover.md#quorum-queue-membership).

## Redis

Redis is an accelerator for rate limiting, never the source of truth for tasks,
executions, or idempotency.

- [x] Use managed Redis with automatic failover, Sentinel, or Redis Cluster. The lab
      supports Sentinel (one master, two replicas, three Sentinels, proxy `:6380`) and
      Redis Cluster (`REDIS_MODE=cluster`, one master and one replica per node on
      `:7001`/`:7002`).
- [x] Persistence is optional; document that rate-limit state may reset. The lab disables
      RDB/AOF, so bucket state resets on failover by design.
- [x] The token-bucket Lua script uses a single key per request, so it is compatible
      with cluster mode; the client and script are tested against a six-node local
      cluster and the live AWS cluster. Test-9 measured a **12 s** master failover
      standalone and **9 s** during the soak, and verified 16384 slots and six
      connected nodes afterward.
- [x] Keep `RATE_LIMIT_MODE=observe` until Redis failover has been exercised in staging.
      Drill 3 exercised failover with enforce mode on one replica; the lab default
      remains disabled/observe. Test-9 ran observe mode through a cluster failover
      under load; use enforce only after calibrating the local fallback for the target
      tenant count.
- [x] Redis loss must route traffic to the local fallback and bounded 429s, never to an
      unbounded database write burst. Drill 3: 59 requests used the local bucket, no 5xx;
      test-9's cluster failover did not produce API 5xx.

## Outbox, timers, and failover

- The outbox and `scheduled_events` tables are authoritative and stay in PostgreSQL.
- Pending rows survive a broker outage or coordinator restart.
- The relay uses confirms, `mandatory=True`, per-aggregate advisory locks, and terminal
  `failed` status after bounded retries. It materializes wakeups/retries into
  `scheduled_events` in the same transaction that marks the outbox row published.
- The timer poller uses `FOR UPDATE SKIP LOCKED`, confirms, `mandatory=True`, and
  bounded backoff. Multiple coordinators can run it safely.
- After a broker or DB failover, the relay and timer poller reconnect and drain pending
  rows. Do not delete pending or failed rows during recovery.
- A duplicate timer publish is safe: dispatch is guarded by `(task_id, scheduled_for)`
  and one-active-execution constraints; worker claims are lease-guarded.
- Alert on `scheduler_scheduled_events_lag_seconds`, pending depth, and failed timers.

## Load balancers and replicas

- API replicas are stateless; use a load balancer with health checks. The lab has no
  managed NLB. nginx runs on all three nodes: `:8443` terminates TLS and balances (least
  connections, one retry on the next upstream) across the three per-node HAProxy `:8080`
  listeners, and each HAProxy health-checks and balances across the API replicas. `:8081` is health plus
  HTTPS redirect. The edge security group exposes only `:8081`/`:8443` on every node;
  HAProxy `:8080` is restricted to the VPC. Optional Route53 multivalue records provide
  a stable name with health checks. See [internals/08](internals/08-load-balancing.md).
- Coordinator is a singleton-ish control plane but is safe to run with more than one
  instance because execution slots, leases, and outbox advisory locks are in PostgreSQL.
- Workers scale horizontally; each `WORKER_CONCURRENCY` slot uses its own connection,
  channel, and prefetch of one.
- Prometheus must scrape each replica. The Compose file assigns stable worker metric
  ports for that reason.

## Acceptance criteria

- A primary failover does not lose committed tasks or duplicate executions. **Met** in
  both AWS runs: 89/89 accepted tasks completed exactly once in v1.4.0 (RPO 0,
  promotion ~2.8 s) and 720/720 in v1.6.0 (RPO 0, promotion 1 s, 5.28 s max pause).
- A broker node loss does not lose confirmed messages. **Met** in both AWS runs: a
  301-message backlog retained in v1.4.0, and a 200-message backlog retained with
  exactly-once completion in v1.6.0.
- The outbox drains after recovery. **Met**: pending/failed outbox rows returned to 0
  after every drill and the load test, including the 2026-11-12 run.
- Backpressure and rate limiting enter observable, bounded degraded modes. **Met**:
  Redis failover produced local-fallback limits with bounded latency and no 5xx in the
  v1.4.0 run, the 2026-11-12 enforce-mode drill, and the 2026-12-13 Redis Cluster soak.
- Alerts and runbooks are current. **Implemented**: Patroni, HAProxy, PgBouncer, Redis,
  nginx, and node-exporter scrape jobs plus HA alert rules are added and HA-gated by
  `topology="ha"`; the current tree has 60 rules. The 2026-12-12 run reported 35/35
  targets up; the 2026-11-12 run remains the historical 29/29-target, 54-rule
  measurement. The pull-consumer false positive is fixed, and Alertmanager routing is
  proven with `amtool`, a live warning, the real PagerDuty Events API (HTTP 202), and an
  external HTTPS receiver. A PagerDuty service tied to a human on-call and a Slack
  workspace remain operational drills.
- RTO/RPO are measured, not assumed. **Met for eleven AWS drill measurements**: PostgreSQL,
  RabbitMQ queue-leader loss, Redis Sentinel, and API/HAProxy on 2026-11-12; PITR
  restore, quorum network partition, Redis Sentinel, and container-level AZ loss on
  2026-12-12; Redis Cluster failover and whole-instance termination on 2026-12-13;
  and PITR restore after rebuild on 2026-12-14.

**Not production-grade yet:** Spot instances, a self-managed entry point instead of a
managed load balancer, and the scope limits above (a 15-minute soak, one instance
terminated instead of a real AZ outage). The S3 backup bucket, WAL-G archive path,
per-node TLS, scoped deployer policy, and pager routing are implemented and were
exercised on 2026-12-12/13; treat the lab as evidence that the application behaves
correctly under failover, not as a production sign-off.
