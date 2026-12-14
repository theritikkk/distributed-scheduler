# AWS HA Lab Evidence — TLS, PITR, Scoped Access, Four Drills (2026-12-12)

> Account IDs and the operator's IP address were redacted on 2026-12-14
> (`REDACTED-ACCOUNT-A`/`-B`, `REDACTED-OPERATOR-IP`). Every other value is as captured.

Live evidence from the three-node AWS HA lab, captured on **2026-12-12** during
the 2026-12 hardening pass (committed in `884eafd`): per-node nginx TLS, S3-backed WAL-G
PITR, scoped AWS access, Alertmanager routing, and four production drills against
the real cluster.

> **Historical run.** Test-8 remains the container-level AZ-loss and first PITR
> measurement. Test-9 (2026-12-13/14) later covered Redis Cluster, a real EC2
> instance termination, real notification delivery, a 15-minute soak, and a PITR
> restore on a fresh prefix after rebuild. See
> [`../test-9/README.md`](../test-9/README.md).

> **This is AWS evidence from account `REDACTED-ACCOUNT-A`, not the account used for
> test-7 (`REDACTED-ACCOUNT-B`).** Every number and log line in this folder comes from
> the live `ap-south-1` lab. It is a single validation run, not a benchmark or an
> availability guarantee. The lab was still running when this evidence was
> captured; nothing was destroyed then. It was destroyed on 2026-12-14, after test-9.

---

## Feature set validated in this pass

| Feature | What changed | Proof |
|---|---|---|
| TLS entry point on every node | nginx terminates TLS on `:8443`; HTTP `:8081` serves health and redirect only; HAProxy `:8080` stays VPC-only | 3/3 `/ready` and `/health` = 200; 3/3 HTTP requests = 301 to HTTPS; one SAN certificate on all nodes |
| S3-backed PITR | WAL-G v3.0.10 base backups every 6 hours, continuous WAL archiving, 2-minute textfile metrics, versioned/encrypted/lifecycle S3 bucket | Base backup `base_00000003000000000000002E`; 86 S3 objects / 14.7 MB; restore promoted in **7 s** |
| Primary-scoped PITR alerts | Backup metrics and `is_primary` are exported per node; `PitrBackup*`/`WALArchive*` rules only judge the current primary | node1 `is_primary=1`, `last_attempt_success=1`; `WAL archive failures=0` |
| Consumer heartbeat alerts | Rules for missing consumers, zero ack rate, stalled coordinator loops, and reconnects | 60 alert rules total: 27 critical / 33 warning |
| Alertmanager routing | critical → PagerDuty, warning → Slack, everything else → default webhook; critical inhibits warning for the same alert | Deployed `amtool config routes test` returns `pagerduty` / `slack` / `default`; live warning appears under receiver `slack`; test-9 added real API/receiver delivery |
| Scoped AWS access | `scheduler-ha-deployer` assumed role, scoped policy, read-only preflight, no static keys on instances | Caller ARN is `assumed-role/scheduler-ha-deployer/...`; preflight 0 errors / 0 warnings |
| Redis Sentinel failover | Sentinel-aware proxy follows the elected master | Master loss detected and node3 promoted in **10 s**; old master rejoined |
| RabbitMQ quorum partition | Quorum queues stay writable at 2/3 and become unavailable at 1/3 | 2/3 routed a canary; 1/3 reported the queue unavailable; **23 s** minority window; both majority canaries present exactly once after heal |
| Full node/AZ loss | All containers on one node stopped, then restarted | DB **17 s**, API **20 s**, RabbitMQ **24 s**, node rejoin **47 s**; 3/3 endpoints and brokers restored |
| Static WAL-G build | The published WAL-G asset needs glibc 2.34; the Patroni image is RHEL 8.10 / glibc 2.28 | 79.9 MB static binary in S3, `wal-g --version` works inside the container, compression switched to `lz4` |
| Alertmanager startup fix | Alertmanager has no `--config.expand-env` flag and never expands env vars in YAML | New `entrypoint.sh` renders the template at start; deployed config checks `SUCCESS` and the container is healthy |

---

## Environment

| Resource | Value |
|---|---|
| AWS account / region | `REDACTED-ACCOUNT-A` / `ap-south-1` |
| Availability zones | `ap-south-1a`, `ap-south-1b`, `ap-south-1c` |
| Compute | 3 × Spot `m7i-flex.large` (2 vCPU, 8 GiB), Amazon Linux 2023 |
| Terraform resources | 28 (instances, EBS, security groups, IAM role/profile, artifact + PITR buckets, encryption/versioning/lifecycle) |
| Deployment | Docker Compose over AWS SSM Run Command |
| PostgreSQL | Patroni 4.0.4 / PostgreSQL 16.6 + etcd 3.5.15, leader + sync standby + replica, PgBouncer `:6432` |
| RabbitMQ | `rabbitmq:3.13-management-alpine`, three-node cluster, four quorum queues × three members |
| Redis | 7-alpine, master + two replicas + three Sentinels, sentinel-aware proxy `:6380` |
| API | 3 replicas behind per-node HAProxy `:8080`; nginx TLS `:8443` on every node |
| Workers | 9 workers × 2 slots = 18 `scheduler.tasks` consumers |
| Observability | Prometheus 2.55.1, Alertmanager 0.27.0, Grafana, 60 rules, 35 scrape targets |
| Operator access | `allowed_cidr = REDACTED-OPERATOR-IP/32` at capture |
| PITR bucket | `s3://scheduler-ha-lab-pitr-00b76fd6/wal` |

### Nodes

| Node | Instance | Private IP | Public IP | AZ | Role after drills |
|---|---|---|---|---|---|
| node1 | `i-02bf83ac32d92cc4a` | `172.31.32.222` | `13.126.200.233` | `ap-south-1a` | Patroni leader, Redis master, nginx TLS entry point |
| node2 | `i-08361bf1effcaa74b` | `172.31.2.16` | `15.252.136.53` | `ap-south-1b` | Patroni sync standby, Redis replica |
| node3 | `i-0917aea7b1190b16f` | `172.31.31.226` | `13.235.58.88` | `ap-south-1c` | Patroni replica, Redis replica; AZ-loss target and rejoined node |

Public endpoints used during capture: HTTPS API `https://<node-ip>:8443`,
Prometheus `http://13.126.200.233:9091`, Alertmanager
`http://13.126.200.233:9093`, Grafana `http://13.126.200.233:3001`.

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
        +-------- Redis + 3 Sentinels -------+
                  (sentinel proxy :6380)
```

---

## Deployment baseline

The Terraform apply created three Spot instances in three AZs, the encrypted
artifact and PITR buckets, and the instance profile. `deploy.sh` installed
Docker, rendered the Patroni/HAProxy/Redis/RabbitMQ/PgBouncer/nginx configs,
formed the RabbitMQ cluster, ran migrations, started the app, and installed the
WAL-G timers.

Post-deploy checks:

| Check | Result |
|---|---|
| nginx HTTPS `/ready` and `/health` | 3/3 nodes = 200 |
| HTTP `:8081` behavior | 3/3 nodes = 301 to the HTTPS URL |
| Prometheus scrape targets | **35/35 up** |
| Alert rules | **60** (27 critical, 33 warning) |
| RabbitMQ quorum queues | 4/4 with three members each |
| `scheduler.tasks` consumers | **18** (9 workers × 2 slots); pull loops on `due`/`results` report 0 by design |
| Patroni | leader + sync standby + replica, zero lag |
| Redis | master + two online replicas |
| Preflight | 0 errors, 0 warnings |

![Drill summary](screenshots/drill-summary.png)

---

## Benchmark: measured recovery

| # | Drill | Injection | Measured RTO / outcome | Data outcome |
|---|---|---|---|---|
| 1 | PITR restore | Restore latest base backup + archived WAL into an isolated volume on node1 | Promoted in **7 s**; 13 public tables; `tasks` = 0 rows | Replayed to end of archived WAL; RPO 0 for committed WAL |
| 2 | Redis Sentinel failover | Kill the current Redis master on node1 | Sentinel promoted node3 in **10 s**; proxy followed; old master rejoined; `CKQUORUM` OK | No durable Redis state; cache/coordination only |
| 3 | RabbitMQ quorum partition | Isolate node3 from node1/node2, then isolate node2 from node1 | **23 s** measured minority window; 2/3 stayed available; 1/3 lost quorum | 0 accepted messages lost; both majority canaries present exactly once; minority publish rejected |
| 4 | AZ / node loss | Stop every container on node3 | DB writes **17 s**; API readiness **20 s**; RabbitMQ 2/3 **24 s**; node rejoin **47 s** | 3/3 HTTPS endpoints and 3/3 brokers restored; sync standby RPO 0 |

The alerting pipeline stayed live through the drills. One warning,
`CoordinatorConsumerReconnects`, was firing at capture time; it is the expected
consequence of the quorum partition and AZ drill and routed to the `slack`
receiver. It resolved after its evaluation window (Alertmanager reported 0 active
alerts on the follow-up check).

---

## Drill 1 — PITR restore

**Injection:** restore the latest WAL-G base backup into a separate Docker volume
on node1, replay WAL to the end of the archive, promote, and query it. The live
cluster was untouched.

**Result:**

```json
{
  "timestamp": "2026-12-12T08:59:21.475065+00:00",
  "latest_backup": "base_00000003000000000000002E",
  "target_time": "end-of-wal",
  "restore_seconds": 7,
  "task_rows": 0,
  "public_tables": 13,
  "status": "promoted"
}
```

The backup bucket held **86 objects / 14,677,617 bytes** at capture, including
the base backup and continuous WAL. Bucket versioning, AES256 encryption, and
the lifecycle policy are captured as JSON in `evidence-text/`.

![PITR and S3 proof](screenshots/pitr-s3.png)

Raw log: [`evidence-text/drill-pitr-restore.log`](evidence-text/drill-pitr-restore.log)

---

## Drill 2 — Redis Sentinel failover

**Injection:** kill the Redis master at `172.31.32.222:6379` (node1).

**Result:** Sentinel promoted `172.31.31.226:6379` (node3) in **10 s**. The
old master restarted and rejoined as a replica. `SENTINEL CKQUORUM` reported
three usable Sentinels, and the API stayed healthy through node1's TLS entry
point. Post-drill Redis is master node1 with two online replicas.

Raw log: [`evidence-text/drill-redis-failover.log`](evidence-text/drill-redis-failover.log)

---

## Drill 3 — RabbitMQ quorum partition

**Injection:** the drill creates `scheduler.drill.quorum`, publishes a canary,
blocks node3 from node1/node2, publishes again with a 2/3 majority, blocks node2
from node1 so node1 has no majority, attempts a minority publish, then heals all
iptables rules and consumes the queue.

**Result:** the two-node majority routed a canary; node1 at 1/3 reported the
queue unavailable and the management listener stopped accepting publishes. The
measured minority window was **23 s**. After healing, all three brokers returned,
the queue reported `running`, and both majority canaries were present exactly
once. The minority publish was rejected. A cleanup trap removes the iptables
rules even on failure.

Raw log: [`evidence-text/drill-quorum-partition.log`](evidence-text/drill-quorum-partition.log)

---

## Drill 4 — AZ / node loss

**Injection:** stop every container on node3 (Patroni/etcd, RabbitMQ, Redis,
nginx, exporters, app, monitoring). The instance and EBS volume stay up, so this
isolates the data/application-plane failure; a true AZ loss would also remove the
instance.

**Result:**

| Milestone | Measured |
|---|---|
| PostgreSQL writes through the surviving HAProxy | **17 s** |
| API readiness on both surviving TLS endpoints | **20 s** |
| RabbitMQ settled at two running nodes | **24 s** |
| Node3 rejoined (TLS ready again) | **47 s** |
| Final state | 3/3 RabbitMQ nodes, 3/3 HTTPS endpoints |

Raw log: [`evidence-text/drill-az-loss.log`](evidence-text/drill-az-loss.log)

---

## Post-drill data plane

Patroni is node1 leader / node2 sync standby / node3 replica, all streaming with
zero lag. All four quorum queues have three members. Redis is master on node1
with both replicas online.

![Data-plane state](screenshots/data-plane-state.png)

---

## Alerting and routing

Prometheus reports **35/35 targets up** and **60 alert rules**. The live page
below shows 59 inactive, 0 pending, and 1 firing (`CoordinatorConsumerReconnects`,
a warning produced by the partition/AZ drills). Alertmanager groups that alert
under receiver **`slack`**, which is the routing proof end to end.

![Prometheus alerts](screenshots/prometheus-alerts.png)

![Alertmanager routing](screenshots/alertmanager-alerts.png)

Deployed routing tree, checked with `amtool` inside the running container:

```text
.
└── default-route  receiver: default
    ├── {severity="critical"}  receiver: pagerduty
    └── {severity="warning"}  receiver: slack
```

`severity=critical` → `pagerduty`, `severity=warning` → `slack`,
`severity=info` → `default`. The PagerDuty key and Slack webhook in this lab are
placeholders, so **no real page or Slack message was delivered**; the routing and
receiver selection are what was validated.

![Prometheus rules and targets](screenshots/prometheus-rules.png)

### Grafana

The live Grafana dashboard (admin login required) showed **18** active worker
consumers, **0** messages in `scheduler.tasks`, **0** in the DLQ, and **30** RabbitMQ
connections at capture. Rate-based panels show `No data` because the application was
idle after the drills.

![Grafana system health](screenshots/grafana-system-health.png)

### PITR metrics are primary-scoped

Each node exports its own last backup state. Replicas can hold a stale value from
when they were primary, so the alert rules require
`scheduler_pitr_is_primary == 1`. At capture node1 was primary and reported
`last_attempt_success=1` with a real last-success timestamp; node2 and node3
exported stale or zero values from earlier periods and are ignored by the
primary-scoped rules.

![PITR metric](screenshots/prometheus-pitr-metric.png)

---

## Scoped AWS access and TLS

The deploy and drills ran as
`arn:aws:sts::REDACTED-ACCOUNT-A:assumed-role/scheduler-ha-deployer/...`, not as the
admin user. The preflight passed with **0 errors, 0 warnings**:

```text
OK  the caller is using an assumed role
OK  deploy/ha-lab/.env is not tracked
OK  no AWS access key pattern in tracked files
OK  no aws_secret_access_key assignment in tracked files
Preflight passed: 0 errors, 0 warning(s).
```

One lab-only deviation is documented in
[`docs/runbooks/aws-access.md`](../../../docs/runbooks/aws-access.md): this
account has no MFA device, so the deployer role trusts the operator user without
the `aws:MultiFactorAuthPresent` condition. Restore that condition before using
the pattern anywhere real.

TLS is a single self-signed certificate (`CN=scheduler-ha-lab`) with all three
public IPs, private IPs, and `scheduler-ha-lab` in its SAN list, valid to
2029-03-16. Every node serves the same certificate; HTTP requests redirect to
HTTPS.

![Scoped access and TLS](screenshots/security-access.png)

---

## Two deployment defects found and fixed during this run

These are part of the evidence, not hidden retries:

### 1. WAL-G binary incompatible with the Patroni image

The published WAL-G Linux asset is linked against glibc 2.34, but the Patroni
image is RHEL 8.10 with glibc 2.28, so every backup failed with
`GLIBC_2.29/2.34 not found`. Fix: build WAL-G v3.0.10 statically and switch
compression from `brotli` (cgo-only) to `lz4` (pure Go):

```bash
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 \
  go build -tags 'disable_grpc_modules grpcnotrace' -o wal-g ./main/pg
```

The 79.9 MB static binary is in the artifact bucket at
`wal-g/v3.0.10/wal-g-pg-linux-amd64-static`; `wal-g --version` runs inside the
container, and the first base backup succeeded at 08:45 UTC.

### 2. Alertmanager crash loop

The monitoring container used `--config.expand-env`, which Alertmanager does not
support (`unknown long flag`), and Alertmanager never expands environment
variables in YAML. It was restarting every few seconds. Fix: a small entrypoint
renders the template from the environment at container start and execs
Alertmanager with `/tmp/alertmanager.yml`. The deployed config now passes
`amtool check-config`, the container is healthy, and `:9093` is reachable.

---

## Evidence index

### Raw logs

| File | Contents |
|---|---|
| `evidence-text/drill-pitr-restore.log` | Full PITR drill output |
| `evidence-text/drill-redis-failover.log` | Full Redis Sentinel drill output |
| `evidence-text/drill-quorum-partition.log` | Full quorum partition output, including minority window |
| `evidence-text/drill-az-loss.log` | Full AZ-loss output with all four RTOs |
| `evidence-text/preflight.txt` | Scoped-role preflight, 0 errors / 0 warnings |
| `evidence-text/identity.json` | Assumed-role ARN and account |
| `evidence-text/terraform-outputs.json` | Node IDs, IPs, AZs, buckets, HTTPS URLs |
| `evidence-text/aws-instances.json` | EC2 instance type, AZ, IPs, launch time |
| `evidence-text/pitr-result.json` | Restore result JSON |
| `evidence-text/pitr-metrics.prom` | Primary PITR textfile metrics |
| `evidence-text/s3-wal-objects.txt` | Full S3 WAL/base-backup listing |
| `evidence-text/s3-wal-summary.txt` | Object count and total bytes |
| `evidence-text/s3-versioning.json` | Bucket versioning |
| `evidence-text/s3-encryption.json` | Bucket encryption |
| `evidence-text/s3-lifecycle.json` | Bucket lifecycle policy |
| `evidence-text/s3-walg-artifacts.txt` | Static WAL-G binary in the artifact bucket |
| `evidence-text/patroni-cluster.json` | Post-drill Patroni membership |
| `evidence-text/rabbitmq-queues.txt` | Four quorum queues × three members, consumers, and depth |
| `evidence-text/redis-replication.txt` | Redis master + two online replicas |
| `evidence-text/prometheus-targets.json` | Raw `/api/v1/targets` response |
| `evidence-text/prometheus-targets-summary.txt` | 35/35 up and job list |
| `evidence-text/prometheus-rules.json` | Raw alert rules |
| `evidence-text/prometheus-rules-summary.txt` | 60 rules, severity split, names |
| `evidence-text/prometheus-active-alerts.json` | Active alerts at capture |
| `evidence-text/prometheus-key-metrics.txt` | PITR, WAL, `up`, and firing-alert queries |
| `evidence-text/alertmanager-status.json` | Alertmanager cluster status |
| `evidence-text/alertmanager-alerts.json` | Alertmanager active alerts |
| `evidence-text/alertmanager-config-and-routing.txt` | `check-config`, routing tree, `amtool` route tests, logs |
| `evidence-text/tls-certificates.txt` | Subject, issuer, validity, SANs for all nodes |
| `evidence-text/https-readiness.txt` | `/ready`, `/health`, and HTTP redirect per node |
| `evidence-text/docker-services.txt` | Data/app/monitoring container status on all three nodes |
| `evidence-text/haproxy-stats.csv` | HAProxy backend health |

### Screenshots

| File | Shows |
|---|---|
| `screenshots/drill-summary.png` | Four-drill benchmark table |
| `screenshots/data-plane-state.png` | Patroni, RabbitMQ, Redis post-drill state |
| `screenshots/pitr-s3.png` | Restore result, primary PITR metrics, S3 inventory |
| `screenshots/security-access.png` | Assumed role, preflight, TLS cert, HTTPS readiness |
| `screenshots/prometheus-alerts.png` | 59 inactive / 0 pending / 1 firing |
| `screenshots/alertmanager-alerts.png` | Firing warning grouped under receiver `slack` |
| `screenshots/prometheus-targets.png` | Live targets page, all groups UP |
| `screenshots/prometheus-pitr-metric.png` | Live PITR metric by node |
| `screenshots/prometheus-rules.png` | 60 rules, severity split, 35/35 targets |
| `screenshots/grafana-system-health.png` | Live Grafana system health: 18 workers, 0 queue/DLQ, 30 connections |
| `screenshots/grafana-dashboard.png` | Full Grafana dashboard (rate panels show `No data` while idle) |

The `rendered/` folder contains the HTML sources for the derived screenshots; each page
is generated from the captured files in `evidence-text/` or the measured drill results.

---

## Reproduce

```bash
# Scoped credentials and read-only preflight
export AWS_PROFILE=scheduler-ha
aws sts get-caller-identity
./scripts/aws-preflight.sh

# Four drills, in the order used for this capture
REDIS_MODE=sentinel ./deploy/ha-lab/drills/redis-failover.sh
./deploy/ha-lab/drills/quorum-partition.sh
./deploy/ha-lab/drills/pitr-restore.sh
TARGET_NODE=node3 ./deploy/ha-lab/drills/az-loss.sh
```

Each script writes a timestamped log to `deploy/ha-lab/drills/results/`.
The live monitoring URLs are `http://<node1-public-ip>:9091` (Prometheus) and
`http://<node1-public-ip>:9093` (Alertmanager); both are restricted to
`allowed_cidr`.

---

## Caveats

- **Single run (test-8).** These are one-shot measurements, not repeated benchmarks.
  Test-9 later ran a 15-minute, 10-VU soak with a mid-run Redis Cluster failover;
  multi-hour soak behavior is still untested.
- **AZ drill scope (test-8).** It stops containers on one node; it does not terminate
  the EC2 instance or simulate a real AZ outage. Test-9 terminated a one-time Spot
  instance and measured the surviving two-node cluster; a full AZ outage is still
  approximated by instance loss.
- **PagerDuty/Slack were placeholders in test-8.** Routing and receiver selection were
  proven with `amtool` and the live Alertmanager UI; no real page or Slack message was
  sent. Test-9 later proved delivery to the real PagerDuty Events API (HTTP 202) and an
  external HTTPS webhook receiver; no human on-call or Slack workspace was available.
- **One base backup.** Retention and lifecycle aging were configured and
  captured, but not exercised by waiting out the 7-full-backup retention.
- **Self-signed TLS.** The certificate is valid for the lab addresses but is not
  a public trust chain.
- **Stale replica PITR metrics are expected.** Replicas keep the last value they
  exported as primary; the alert rules are scoped to `is_primary=1`.
- **The lab was running at capture.** It was rebuilt for test-9 and then destroyed,
  with its S3 buckets, on 2026-12-14; none of the endpoints above exist any more.
- **One warning was firing at capture** (`CoordinatorConsumerReconnects`) because the
  drills intentionally reconnect consumers; it routed to Slack and resolved after its
  evaluation window (0 active alerts on the follow-up check).
