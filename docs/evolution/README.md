# System evolution

This directory is a versioned record of how the scheduler changed. The version
numbers are **documentation track labels**, not git tags. Earlier documents and
test results are kept; each version adds a layer instead of replacing history.

```mermaid
flowchart LR
    v100["v1.0.0<br/>single-node baseline"] --> v110["v1.1.0<br/>jitter + dispatch_at"]
    v110 --> v120["v1.2.0<br/>distributed rate limiting"]
    v120 --> v130["v1.3.0<br/>backpressure + admission"]
    v130 --> v140["v1.4.0<br/>HA lab validation"]
    v140 --> v150["v1.5.0<br/>data-plane hardening"]
    v150 --> v160["v1.6.0<br/>optional scaling<br/>(current)"]
```

| Version | Theme | Status | Evidence |
| --- | --- | --- | --- |
| [v1.0.0](v1.0.0-single-node.md) | Single-node Compose/EC2 demo | validated | [DEMO.md](../DEMO.md), [ARCHITECTURE.md](../ARCHITECTURE.md) |
| [v1.1.0](v1.1.0-jitter-dispatch.md) | Stable jitter, `dispatch_at`, execution identity | validated | [design/01](../design/01-jitter-and-dispatch-time.md) |
| [v1.2.0](v1.2.0-rate-limiting.md) | Token bucket, Redis fallback, circuit breaker | validated | [design/02](../design/02-rate-limiting-and-redis-fallback.md) |
| [v1.3.0](v1.3.0-backpressure.md) | Coordinator backpressure, admission control | validated | [design/03](../design/03-coordinator-backpressure.md) |
| [v1.4.0](v1.4.0-ha-lab.md) | Patroni/etcd, RabbitMQ quorum, Redis Sentinel, HAProxy | validated in AWS lab | [HA.md](../HA.md), [failover runbook](../runbooks/failover.md) |
| [v1.5.0](v1.5.0-data-plane-hardening.md) | Redis Cluster, quorum hardening, PgBouncer, PITR, nginx LB, HA observability | PgBouncer/nginx/quorum leader loss/observability re-run in AWS 2026-11-12; PITR and quorum partition measured 2026-12-12; Redis Cluster measured 2026-12-13 | this directory, [internals](../internals/) |
| [v1.6.0](v1.6.0-optional-scaling.md) | Opt-in read/idempotency caches, weighted tenant quotas, sharded ingress, W3C tracing, bounded archival | Phase 7 locally validated; the v1.6.0 code was re-validated in AWS 2026-11-12 with Phase 7 off | [Phase 7 internals](../internals/09-cache-quotas-tracing-archival.md), [runbook](../runbooks/phase7-scaling.md), [test-7](../../screenshots/deployment/test-7/README.md) |

## How to read the versions

- **v1.0.0–v1.3.0** describe the application-level correctness work: scheduling
  identity, jitter, rate limiting, and backpressure. Their test evidence remains
  in the original design documents.
- **v1.4.0** is the original three-node HA lab. It proved PostgreSQL RPO 0 with
  a synchronous standby, quorum-queue backlog survival, and Redis Sentinel
  fallback. The lab was deliberately destroyed after the drills; the results are
  preserved in [HA.md](../HA.md) and the [failover runbook](../runbooks/failover.md).
- **v1.5.0** hardens the data plane. The 2026-11-12 AWS re-validation exercised
  PgBouncer, nginx, quorum-queue leader loss, and HA observability; Redis Cluster,
  PITR, and a quorum network partition were locally validated only at that time (PITR
  and the quorum partition were later measured on 2026-12-12; Redis Cluster remains
  local). It adds Redis Cluster compatibility, quorum-only TTL/delivery declarations,
  PgBouncer transaction pooling, a PITR design and local drill, an nginx software load
  balancer, and Patroni/HAProxy/PgBouncer/Redis metrics and alerts.
- **v1.6.0** implements the optional Phase 7 accelerators while keeping
  PostgreSQL authoritative: short-TTL task/execution caches, a completed
  idempotency-response cache, weighted tenant admission quotas, a sharded global
  ingress limiter, W3C tracing through the outbox and timer boundary, and
  bounded archival of terminal history. Every feature is default-off and fails
  open. The v1.6.0 code was re-validated in the AWS HA lab on 2026-11-12 with
  these features off.

**Current hardening pass (2026-12-11 to 2026-12-14, commits `884eafd` and `8e51195`).**
This is not a new version page yet. It adds per-node nginx TLS, S3-backed WAL-G PITR, optional Route53 DNS,
PagerDuty/Slack routing, a scoped AWS deployer role, and AWS drill scripts for PITR,
Redis Cluster, quorum partition, and AZ loss. The PITR restore, quorum partition,
per-node TLS, Redis Sentinel, and container-level AZ loss paths were then measured on the
live AWS lab on 2026-12-12: 7 s PITR promotion, a 23 s quorum minority window with 0
accepted messages lost, 3/3 HTTPS endpoints, a 10 s Sentinel failover, and AZ-loss RTOs
of 17 s (PostgreSQL), 20 s (API), and 24 s (RabbitMQ) with a 47 s node rejoin. The
2026-12-13 test-9 run then measured Redis Cluster (12 s failover), whole-instance
termination (33/38/42/46 s), real PagerDuty/webhook delivery, and a 15-minute soak with a
mid-run failover. PITR was revalidated after the rebuild on 2026-12-14 (7 s, marker row recovered),
and the lab and its buckets were destroyed the same day. Reports:
[`test-8`](../../screenshots/deployment/test-8/README.md) and
[`test-9`](../../screenshots/deployment/test-9/README.md). The v1.5.0/v1.6.0 AWS
measurements above remain historical and must not be mixed with these runs. See
[HA.md](../HA.md), the [drill README](../../deploy/ha-lab/drills/README.md), and the
[AWS access runbook](../runbooks/aws-access.md).

## Version policy

1. Never delete a prior version page or its test results.
2. Add a new page when the architecture or operational contract changes.
3. Record what was **actually run** separately from what is design-only.
4. Keep the current state in [HA.md](../HA.md) and the implementation plan; the
   evolution pages explain how it got there.

## Related documentation

- [Internals](../internals/README.md) — diagrams of functions, data flow, and
  failure handling.
- [HA design](../HA.md) — current topology and validated results.
- [Failover runbook](../runbooks/failover.md) — drills and incident procedure.
- [Implementation plan](../design/04-implementation-plan.md) — phase-by-phase
  delivery plan.
