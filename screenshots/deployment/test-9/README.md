# AWS HA Lab Evidence — Redis Cluster, Instance Termination, Real Delivery, Soak, PITR (2026-12-13/14)

> Account IDs and the operator's IP address were redacted on 2026-12-14
> (`REDACTED-ACCOUNT-A`/`-B`, `REDACTED-OPERATOR-IP`). Every other value is as captured.

Live evidence from the three-node AWS HA lab, captured on **2026-12-13 and
2026-12-14** during the current hardening pass. Test-9 closes the four test-8
caveats: Redis Cluster is measured in AWS, a whole EC2 instance is terminated
(not only containers), notification delivery reaches the real PagerDuty Events
API and an external HTTPS receiver, and a 15-minute soak runs with a mid-run
Redis Cluster failover.

> **Test-9 spans three cluster generations.** The first cluster (test-9a) ran
> the Redis Cluster failover, instance-termination drill, and delivery harness.
> The instances were then rebuilt (test-9b) for the soak. A rebuilt database
> cannot replay another cluster's WAL, so test-9c reset the data volumes and
> started on a fresh prefix after fixing that defect. All final health, PITR,
> and alert-state evidence comes from test-9c. The test-8 report remains the
> container-level AZ-loss measurement; do not mix numbers across runs.

> **This is AWS evidence from account `REDACTED-ACCOUNT-A`, not a benchmark or an
> availability guarantee.** The lab is three one-time Spot instances in one
> region, with a self-signed certificate and no managed load balancer. The
> instance-termination drill approximates an AZ loss; it is not a real
> availability-zone control-plane event.

---

## What test-9 validated

| Feature | What changed | Proof |
|---|---|---|
| Redis Cluster | `REDIS_MODE=cluster` selects ioredis `Cluster`; one master and one cross-AZ replica per node on `:7001`/`:7002`; exporter scrapes `:7001` | 6 nodes / 3 masters / 16384 slots; standalone failover **12 s**; second failover during the soak **9 s**; API stayed healthy |
| Whole-instance failure | New `node-termination.sh` terminates a one-time Spot instance; `az-loss.sh` remains the container-level drill | PostgreSQL **33 s**, API **38 s**, RabbitMQ **42 s**, Redis slot-owner **46 s**; 2/3 quorum survived |
| Real notification delivery | `tests/alert-delivery/` sends critical to the PagerDuty Events API v2 and warning/info to Slack-compatible/default receivers, including the resolved lifecycle | PagerDuty **HTTP 202**; external HTTPS receiver captured the Slack-format warning and the default info firing/resolved payloads |
| Longer load soak | `tests/load/soak.js` at 10 VUs for 15 minutes with a mid-run cluster failover | **22,186** HTTP requests, **0.00 %** failed, **20,167** tasks submitted, p95 **47.8 ms**, p99 **64.3 ms** |
| PITR after rebuild | Fresh `wal-test9c` prefix, new base backup, marker task created after the backup, `pg_switch_wal()`, restore into an isolated volume | Restore promoted in **7 s**; marker task present after replay; 13 public tables; `pg_is_in_recovery=false` |
| Mode-aware Redis alert | `RedisMasterHasNoReplicas` now reads `redis_instance_info` and requires ≥1 replica for a cluster master, 2 for a Sentinel master | 4 promtool unit tests; live rule present and **inactive** on the healthy cluster |
| Rebuild guard | `deploy.sh` refuses `RESET_DATA=1` without an explicit `WALG_S3_PREFIX`, and an explicit prefix wins over the Terraform output | Phase-C deploy wrote `wal-test9c` to every node; final echo reports the real prefix |
| Static WAL-G | Published assets need glibc 2.31+; the Patroni image is RHEL 8.10 / glibc 2.28 | Pinned static `CGO_ENABLED=0` build, SHA-256 verified, `wal-g` runs in the container |
| TLS and scoped access | Inherited from test-8 and rechecked after the final rebuild | 3/3 HTTPS `/ready` and `/health` = 200; 35/35 targets; assumed `scheduler-ha-deployer` role |

---

## Environment

| Resource | Value |
|---|---|
| AWS account / region | `REDACTED-ACCOUNT-A` / `ap-south-1` |
| Availability zones | `ap-south-1a`, `ap-south-1b`, `ap-south-1c` |
| Compute | 3 × Spot `m7i-flex.large` (2 vCPU, 8 GiB), Amazon Linux 2023 |
| Deployment | Docker Compose over AWS SSM Run Command |
| PostgreSQL | Patroni 4.0.4 / PostgreSQL 16.6 + etcd 3.5.15; leader + sync standby + replica; PgBouncer `:6432` |
| RabbitMQ | `rabbitmq:3.13-management-alpine`; 3-node cluster, four quorum queues × three members, 18 `scheduler.tasks` consumers |
| Redis | 7-alpine; six-node Cluster, three masters and three cross-AZ replicas; exporter on `:7001` |
| API | 3 replicas behind per-node HAProxy `:8080`; nginx TLS `:8443` on every node |
| Observability | Prometheus 2.55.1, Alertmanager 0.27.0, Grafana, 60 rules (27 critical / 33 warning), 35 scrape targets |
| PITR bucket | `s3://scheduler-ha-lab-pitr-00b76fd6`; final prefix `wal-test9c` |
| Operator access | `allowed_cidr = REDACTED-OPERATOR-IP/32` at capture; `scheduler-ha` assumed role |

### Test-9a nodes (first cluster; termination target)

| Node | Instance | Private IP | Public IP | AZ | Role |
|---|---|---|---|---|---|
| node1 | `i-02bf83ac32d92cc4a` | `172.31.32.222` | `13.126.200.233` | `ap-south-1a` | Patroni leader after termination, Redis master |
| node2 | `i-08361bf1effcaa74b` | `172.31.2.16` | `15.252.136.53` | `ap-south-1b` | Patroni sync standby, Redis master |
| node3 | `i-0917aea7b1190b16f` | `172.31.31.226` | `13.235.58.88` | `ap-south-1c` | Terminated; root EBS deleted; rebuilt with Terraform |

### Test-9b/9c nodes (current; final evidence)

| Node | Instance | Private IP | Public IP | AZ | Role (test-9c) |
|---|---|---|---|---|---|
| node1 | `i-0af9099f3eaf4efa4` | `172.31.34.1` | `13.206.123.254` | `ap-south-1a` | Patroni leader, Redis master, TLS entry point |
| node2 | `i-05426ac0ca1f6cdf1` | `172.31.1.7` | `3.109.59.76` | `ap-south-1b` | Patroni replica, Redis master |
| node3 | `i-05886f5f641ea9318` | `172.31.25.67` | `13.202.139.182` | `ap-south-1c` | Patroni sync standby, Redis master |

All three current nodes also run one Redis Cluster replica on `:7002`.
PostgreSQL cluster system identifier at test-9c: `7719157674108436550`.

Public endpoints used for evidence: HTTPS API `https://<node-ip>:8443`,
Prometheus `http://13.206.123.254:9091`, Alertmanager
`http://13.206.123.254:9093`, Grafana `http://13.206.123.254:3001`.

### Topology

```text
                       operator
                          |
              nginx TLS :8443 on every node
                          |
        +-----------------+------------------+
        |                 |                  |
   HAProxy :8080     HAProxy :8080      HAProxy :8080
     node1             node2              node3
        |                 |                  |
   API :3000         API :3000          API :3000
   PgBouncer         PgBouncer          PgBouncer
        |                 |                  |
        +-------- Patroni PostgreSQL 16.6 ---+
        |         (etcd, sync standby)       |
        +-------- RabbitMQ quorum queues ----+
        |         (3 members per queue)      |
        +-------- Redis Cluster --------------+
                  :7001 master + :7002 replica
                  per node, 3 masters total
```

---

## Final baseline (test-9c, 2026-12-14)

The phase-C redeploy reset the data volumes and started on
`WALG_S3_PREFIX=s3://scheduler-ha-lab-pitr-00b76fd6/wal-test9c`. Post-deploy
checks from `evidence-text/final-health.txt`:

| Check | Result |
|---|---|
| Patroni | node1 leader, node3 sync standby, node2 replica; zero lag; `synchronous_mode: true` |
| RabbitMQ | 3/3 running nodes, zero partitions, zero alarms; 4/4 quorum queues with three members; 18 task consumers |
| Redis Cluster | `cluster_state:ok`, 16384/16384 slots, 6 known nodes, 3 masters |
| Prometheus targets | **35/35 up** |
| Alert rules | **60** (27 critical / 33 warning); **0 pending, 0 firing** |
| Alertmanager | **0 active alerts**; clean UI captured |
| HTTPS entry points | 3/3 `/ready` = 200 and 3/3 `/health` = 200 via the final round-trip |
| Primary PITR metrics | node1 `is_primary=1`, `last_attempt_success=1`, archive failures 0, last WAL age 11 s |
| WAL-G | base backup `base_000000010000000000000005` (2026-12-14T13:56:40Z); timer active |

![Prometheus alerts clean](screenshots/prometheus-alerts-clean.jpg)

![Alertmanager clean](screenshots/alertmanager-clean.jpg)

---

## Measured results

| # | Drill | Injection | Measured outcome | Data outcome |
|---|---|---|---|---|
| 1 | Redis Cluster failover | Killed the master on node1 (`172.31.32.222:7001`) | Cross-AZ replica promoted in **12 s**; six nodes and 16384 slots after rejoin; API `/ready` healthy | Rate-limit buckets are ephemeral; Redis is not authoritative |
| 2 | Instance termination | `TerminateInstances` on node3 (`i-0917aea7b1190b16f`), root EBS deleted | PostgreSQL write **33 s**; API readiness **38 s**; RabbitMQ **42 s**; Redis slot-owner **46 s** | 2/3 RabbitMQ, 2/3 API, 2/3 etcd/Patroni survived; Patroni elected node1 leader with node2 sync standby |
| 3 | Notification delivery | Critical to the real PagerDuty Events API v2; warning/info to external HTTPS receivers | PagerDuty **HTTP 202**; Slack-format warning and default info firing/resolved delivered | Real outbound API and receiver path; no human on-call or Slack workspace |
| 4 | 15-minute soak | 10 VUs submit/list tasks; kill a Redis Cluster master at minute 2 | **22,186** HTTP requests; **20,167** tasks; **0.00 %** failed; p95 **47.8 ms**, p99 **64.3 ms**; failover **9 s** | Cluster healthy after rejoin; no 5xx from the failover |
| 5 | PITR restore | Restore latest base backup + archived WAL into an isolated volume on node1 | Promoted in **7 s**; marker task present; 13 public tables; `pg_is_in_recovery=false` | Replayed to end of archived WAL; live cluster untouched |

The test-8 container-level AZ drill (DB **17 s**, API **20 s**, RabbitMQ **24 s**,
rejoin **47 s**) remains the faster data-plane path because the instance and
volume stay up. Test-9's instance termination is the stronger failure and the
slower recovery.

---

## Drill 1 — Redis Cluster failover (test-9a)

**Injection:** kill the Redis Cluster master container on node1; wait for the
replica on another AZ to be promoted; restart the old master and verify it
rejoins as a replica.

**Result:** promotion in **12 s**, `cluster_state:ok`, 16384 slots assigned,
six nodes after rejoin. The API `/ready` through node1 TLS stayed healthy. A
second failover was injected during the soak on the rebuilt cluster and promoted
in **9 s** (see Drill 4).

Raw logs:
[`evidence-text/drill-redis-cluster-failover.log`](evidence-text/drill-redis-cluster-failover.log),
[`evidence-text/soak/redis-failover-during-soak.log`](evidence-text/soak/redis-failover-during-soak.log)

### Redis alert false positive fixed

The previous `RedisMasterHasNoReplicas` rule assumed the Sentinel topology and
required two connected replicas. A Redis Cluster master with the intended one
replica therefore alerted continuously. The rule now joins
`redis_instance_info{role="master",redis_mode=...}` and applies the topology
threshold: **≥1 replica for cluster**, **2 for Sentinel**. The exporter still
scrapes only `:7001`, so replica-side zeroes do not enter the aggregate.

`make alert-test` covers four cases: cluster master with zero replicas (fires),
healthy cluster master (no alert), Sentinel with two replicas (no alert), and
Sentinel with one replica (fires). On test-9c the rule is present and inactive,
and Alertmanager has no active alerts.

---

## Drill 2 — Whole-instance termination (test-9a)

**Injection:** `aws ec2 terminate-instances` on node3. The first attempt used
the container-level `az-loss.sh` with `MODE=instance`; it failed with
`UnsupportedOperation` because a one-time Spot request cannot be stopped. The
new `node-termination.sh` terminates the instance instead.

**Result:**

| Milestone | Measured |
|---|---|
| PostgreSQL writes through the surviving HAProxy | **33 s** |
| Surviving API TLS readiness (node1, node2) | **38 s** |
| RabbitMQ settled at two running nodes | **42 s** |
| Redis Cluster elected a replacement slot owner | **46 s** |
| Surviving quorum | 2/3 RabbitMQ, 2/3 API, 2/3 etcd/Patroni |
| Final Patroni state | node1 leader, node2 sync standby |

Termination deletes the root EBS volume, so node3 was rebuilt with
`terraform apply` and `deploy.sh` before any three-node assertion. The failed
stop attempt is kept as evidence rather than hidden:
[`evidence-text/drill-az-loss-instance-node3.log`](evidence-text/drill-az-loss-instance-node3.log).
The successful drill is
[`evidence-text/drill-node-termination-node3.log`](evidence-text/drill-node-termination-node3.log).

---

## Drill 3 — Real notification delivery

`tests/alert-delivery/run.sh` starts Alertmanager with the production routing
template and fires one critical, one warning, and one info alert. The critical
alert goes to the **real PagerDuty Events API v2**; Slack and default payloads
go to a receiver. The harness also sends a resolved notification and asserts
that a critical alert does not additionally page Slack.

**Result:**

```text
PagerDuty accepted the critical event with HTTP 202
Slack and default payloads reached the sink
sink requests: 4 (/alerts=2, /slack=2)
```

The external receiver run captured the Slack-format warning and the
default-receiver info firing plus resolved lifecycle through an HTTPS endpoint:

[`evidence-text/alert-delivery-external.log`](evidence-text/alert-delivery-external.log),
[`evidence-text/webhooksite-delivery-filtered.json`](evidence-text/webhooksite-delivery-filtered.json)

**Caveat:** the PagerDuty key is a generated Events API key with no service tied
to a human on-call, and there is no Slack workspace. This proves the outbound
request, authentication, payload, and resolved lifecycle; it does not prove a
human page. Set `PAGERDUTY_ROUTING_KEY` and `SLACK_WEBHOOK_URL` to real
integrations to exercise the last mile.

---

## Drill 4 — 15-minute soak with a mid-run failover (test-9b)

**Injection:** `tests/load/soak.js` at 10 VUs for 15 minutes submits one-time
tasks and periodically reads the task list. At minute 2 the harness runs the
Redis Cluster failover drill against the live cluster.

**Result from `soak-summary.json`:**

| Metric | Value |
|---|---|
| HTTP requests | **22,186** |
| Failed HTTP requests | **0.00 %** (threshold `< 1 %`) |
| Tasks submitted / iterations | **20,167** |
| Submit failures | **0.00 %** (threshold `< 1 %`) |
| Task read failures | **0.00 %** |
| Checks | **44,372 / 44,372** passed |
| HTTP p95 / p99 | **47.8 ms** / **64.3 ms** |
| Request max | 314 ms |
| Iteration p95 | 479 ms |
| Virtual users | 10 |

The mid-run Redis Cluster failover promoted in **9 s**. The cluster reported
`cluster_state:ok`, 16384 slots, and six nodes after rejoin, and the run
finished with 0 interrupted iterations. Redis is used for rate limiting and
caches, not authoritative task state, so the API did not return 5xx.

Raw evidence:
[`evidence-text/soak/soak-summary.json`](evidence-text/soak/soak-summary.json),
[`evidence-text/soak/k6.log`](evidence-text/soak/k6.log),
[`evidence-text/soak/run.log`](evidence-text/soak/run.log).

**Caveat:** 15 minutes and one load profile is a soak smoke test, not a
multi-hour endurance result.

---

## Drill 5 — PITR restore after rebuild (test-9c)

The first rebuilt cluster (test-9b) could not recover: `deploy.sh` had reused
the previous cluster's `wal` prefix, so Patroni members tried to replay WAL from
a different PostgreSQL system identifier. All members sat in archive recovery
and the backup timer skipped because no primary was promoted. The observed stall
is in
[`evidence-text/walg-repair-and-patroni-stall.log`](evidence-text/walg-repair-and-patroni-stall.log).

Two fixes were required:

1. The published WAL-G binary needs glibc 2.31+; the Patroni image is RHEL 8.10
   / glibc 2.28. A static `CGO_ENABLED=0` build with pure-Go `lz4` is pinned at
   v3.0.10, SHA-256 verified, and bundled by `deploy.sh`.
2. A rebuilt database needs a fresh WAL prefix. `deploy.sh` now refuses
   `RESET_DATA=1` unless `WALG_S3_PREFIX` is supplied explicitly, and an
   explicit prefix wins over the Terraform `walg_s3_prefix` output (the
   `eval` of Terraform outputs previously overwrote it).

Test-9c started on `s3://scheduler-ha-lab-pitr-00b76fd6/wal-test9c`, created base
backup `base_000000010000000000000005`, then created a marker task **after** the
backup so recovery had to replay archived WAL:

```text
task_name=pitr-marker-20261214T135834Z
task_id=78c6486b-cd68-48c1-ba44-d7199a52d76c
task_status=scheduled
```

`pg_switch_wal()` archived segment `000000010000000000000008`; the restore drill
then replayed the prefix into an isolated volume on node1:

```json
{
  "timestamp": "2026-12-14T13:59:05.720041+00:00",
  "latest_backup": "base_000000010000000000000005",
  "target_time": "end-of-wal",
  "restore_seconds": 7,
  "task_rows": 1,
  "public_tables": 13,
  "status": "promoted"
}
```

The restored instance returned the marker row and `pg_is_in_recovery=false`;
the restore container and volume were then removed. The live cluster was
untouched.

Raw evidence:
[`evidence-text/drill-pitr-restore.log`](evidence-text/drill-pitr-restore.log),
[`evidence-text/pitr-marker-created.txt`](evidence-text/pitr-marker-created.txt),
[`evidence-text/pitr-marker-wal-archive.txt`](evidence-text/pitr-marker-wal-archive.txt),
[`evidence-text/pitr-marker-verified.txt`](evidence-text/pitr-marker-verified.txt).

### PITR alerts resolved

`PitrBackupFailing`, `PitrBackupNeverSucceeded`, `PitrBackupStale`,
`WALArchiveStalled`, and `WALArchiveFailures` are all present and inactive on
test-9c. The primary-scoped metrics show node1 `is_primary=1` with a successful
attempt; replica values are ignored. `final-prometheus-rules.json` records all
60 rules and `final-alertmanager-alerts.json` records zero active alerts.

---

## S3 backup controls

The PITR bucket is versioned, AES256-encrypted, has all four public-access
blocks enabled, and expires old backups after 30 days (noncurrent versions after
7 days, incomplete multipart uploads after 7 days). The test-9c prefix held a
base backup plus 13 WAL segments at capture.

| Control | Evidence |
|---|---|
| Versioning enabled | [`evidence-text/final-s3-versioning.json`](evidence-text/final-s3-versioning.json) |
| AES256 default encryption | [`evidence-text/final-s3-encryption.json`](evidence-text/final-s3-encryption.json) |
| Public access blocked | [`evidence-text/final-s3-public-access-block.json`](evidence-text/final-s3-public-access-block.json) |
| Lifecycle expiration | [`evidence-text/final-s3-lifecycle.json`](evidence-text/final-s3-lifecycle.json) |
| WAL object inventory | [`evidence-text/final-s3-wal-test9c-objects.json`](evidence-text/final-s3-wal-test9c-objects.json) |

---

## Defects found and fixed during test-9

| # | Defect | Effect | Fix | Revalidated |
|---|---|---|---|---|
| 1 | Published WAL-G binary needs glibc 2.31+; Patroni image has glibc 2.28 | Every backup failed | Static `CGO_ENABLED=0` WAL-G v3.0.10, pure-Go `lz4`, SHA-256 pinned, bundled | `wal-g` runs in the container; base backup created |
| 2 | Rebuilt cluster reused the old `wal` prefix | PostgreSQL system-ID mismatch; Patroni stuck in recovery; no primary | Fresh `wal-test9c` prefix; `RESET_DATA=1` requires explicit prefix | PITR promoted in 7 s with marker row |
| 3 | Terraform `eval` overwrote an explicit `WALG_S3_PREFIX` | Phase-C initially wrote `wal` again | Snapshot the requested prefix before `eval`; prefer it over the output | Final `.env` and nodes use `wal-test9c` |
| 4 | `RedisMasterHasNoReplicas` assumed Sentinel | Cluster masters with one replica alerted forever | Mode-aware rule via `redis_instance_info`; four unit tests | Rule inactive; 0 firing alerts |
| 5 | `az-loss.sh` cannot stop a one-time Spot instance | Instance-mode AZ drill failed | Separate `node-termination.sh`; keep the failed log | Termination drill passed |
| 6 | PagerDuty/Slack placeholders could not prove delivery | Routing-only evidence | Real Events API + external receiver harness, including resolved | HTTP 202 and external receipts |

---

## Evidence index

### Raw logs and text

| File | Contents |
|---|---|
| `evidence-text/final-health.txt` | Final Patroni/RabbitMQ/Redis/containers/HTTPS/PITR state |
| `evidence-text/drill-redis-cluster-failover.log` | 12 s cluster failover (test-9a) |
| `evidence-text/soak/redis-failover-during-soak.log` | 9 s failover during the soak (test-9b) |
| `evidence-text/drill-node-termination-node3.log` | Instance termination RTOs and surviving topology |
| `evidence-text/drill-az-loss-instance-node3.log` | Failed Spot stop attempt, retained as evidence |
| `evidence-text/drill-pitr-restore.log` | 7 s PITR restore (test-9c) |
| `evidence-text/pitr-marker-*.txt` | Marker creation, WAL archive, restored-row verification |
| `evidence-text/walg-repair-and-patroni-stall.log` | Broken rebuild and static-WAL-G repair |
| `evidence-text/alert-delivery*.log` | PagerDuty/local/external delivery |
| `evidence-text/webhooksite-*.json` | External receiver payloads and lifecycle |
| `evidence-text/soak/soak-summary.json` | k6 summary and thresholds |
| `evidence-text/final-prometheus-{targets,rules,alerts}.json` | 35/35 targets, 60 rules, 0 active |
| `evidence-text/final-alertmanager-alerts.json` | 0 active Alertmanager alerts |
| `evidence-text/final-prometheus-pitr.txt` | Primary-scoped PITR metrics |
| `evidence-text/final-s3-*.json` | Bucket versioning, encryption, lifecycle, public access, objects |
| `evidence-text/redis-cluster-{baseline,fresh,after-failover}.txt` | Cluster topology before/after |
| `evidence-text/terraform-outputs.json`, `ec2-inventory.json`, `aws-identity.json` | Lab topology and caller identity |

### Screenshots

| File | Contents |
|---|---|
| `screenshots/prometheus-alerts-clean.jpg` | 60 rules, 0 pending, 0 firing |
| `screenshots/alertmanager-clean.jpg` | Alertmanager with no active alert groups |
| `screenshots/alertmanager-pitr-alerts.jpg` | Historical firing PITR alerts from the broken rebuild |
| `screenshots/grafana-soak.jpg` | Grafana during the 15-minute soak |
| `screenshots/prometheus-*.jpg` | HTTP rate, p95 latency, and zero 5xx during the soak |

---

## Caveats

- The lab is three one-time Spot instances. Termination is a real instance loss
  but not a real multi-AZ AWS outage.
- One-time Spot instances cannot be stopped; instance drills must terminate the
  instance and rebuild it. The root EBS volume is deleted on termination.
- The PagerDuty event reached the real Events API with HTTP 202, but no service
  is tied to a human on-call. The Slack path reached an external
  Slack-compatible receiver, not a workspace.
- The soak is 15 minutes at 10 VUs, not a multi-hour endurance run.
- PITR replay is to the end of archived WAL. RPO remains bounded by WAL archive
  latency (`archive_timeout=60s`). With the lab default `backup_force_destroy=true`,
  `terraform destroy` deletes the bucket as well (see the last caveat).
- Redis Cluster state (rate-limit counters) is ephemeral and resets on failover;
  Redis is not authoritative for tasks.
- The Grafana admin password appeared in an earlier operator transcript; rotate
  it or destroy the lab when evidence capture is complete.
- The lab was destroyed with `terraform destroy` on 2026-12-14 after this evidence
  was committed. The artifact and PITR buckets are gone; this repository is the
  only copy. Recreate it with `terraform apply` and `deploy.sh` if needed.
