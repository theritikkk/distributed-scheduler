# Three-node HA lab

This directory provisions and deploys the self-managed Phase 6 HA lab described in
[docs/HA.md](../../docs/HA.md). It is a **validation lab**, not production:

- Three Spot `m7i-flex.large` instances, one per AZ (`ap-south-1a/b/c` by default).
- etcd + Patroni PostgreSQL 16.6: leader, synchronous standby, async replica.
- RabbitMQ 3-node cluster with four quorum queues, each with three members.
- Redis Sentinel (master/replica plus three Sentinels and a sentinel-aware proxy on
  `:6380`) or Redis Cluster (three masters and three cross-AZ replicas on `:7001`/`:7002`,
  selected with `REDIS_MODE=cluster`).
- Per-node PgBouncer in transaction-pooling mode (`:6432`).
- Per-node HAProxy for PostgreSQL, RabbitMQ, and the API.
- nginx on every node: TLS `:8443` as the client entry point, HTTP `:8081` for health
  and HTTPS redirect; optional Route53 multivalue DNS with per-node health checks.
- WAL-G PITR into a versioned, encrypted, lifecycle-managed S3 bucket.
- Application services with three API replicas and nine workers.
- Prometheus + Grafana on node1, scraping the application, RabbitMQ, Patroni, HAProxy,
  PgBouncer, Redis, nginx, and node-exporter.

There is **no managed NLB**: the account this was built in does not support creating
load balancers. Use `https://<node-ip>:8443` on any node, or the optional Route53
multivalue name. `:8081` is health/redirect only, and each node's HAProxy `:8080` is
restricted to the VPC so clients cannot bypass TLS. See
[docs/internals/08](../../docs/internals/08-load-balancing.md).

## Prerequisites

- Terraform 1.5+ and AWS CLI v2 with EC2, IAM, S3, and SSM permissions.
- `rsync`, `openssl`, `python3`, `tar`, and `base64`.
- The default VPC with at least three subnets in distinct AZs.
- A Spot vCPU quota large enough for three `m7i-flex.large` instances (6 vCPUs).
- Your public IP for `allowed_cidr` (API/monitoring ports are not world-open).

```bash
export PATH=/usr/local/bin:/opt/homebrew/bin:$PATH
export AWS_REGION=ap-south-1
```

## Provision

```bash
cd deploy/ha-lab
terraform init
terraform apply -var="allowed_cidr=$(curl -s https://checkip.amazonaws.com)/32"
```

This creates the instances, security groups, IAM instance profile with SSM, and an
encrypted S3 artifact bucket. It does **not** install Docker or deploy the application.

## Deploy

From the repository root:

```bash
./deploy/ha-lab/deploy.sh
```

The script:

1. Reads Terraform outputs and bundles the working tree (excluding `.env`).
2. Generates or reuses `deploy/ha-lab/.env`, uploads the bundle to S3, and runs the
   deployment over SSM Run Command.
3. Installs Docker, formats/mounts the data volume, writes the Patroni/HAProxy/Redis/
   RabbitMQ/PgBouncer/nginx templates, installs WAL-G, and starts the data plane,
   including PgBouncer and the exporters.
4. Forms the RabbitMQ cluster, waits for three nodes, applies migrations through
   HAProxy `:5433`, and starts the app services.
5. Adds any missing quorum-queue members, waits for API health on every node, renders
   nginx with TLS on every node, and installs the `scheduler-wal-g-backup.timer` plus
   the two-minute `scheduler-wal-g-metrics.timer`.

**Do not delete `deploy/ha-lab/.env` while the cluster exists.** It contains the Patroni
and RabbitMQ credentials baked into the data volumes. Reusing it makes reruns safe;
regenerating it can lock you out of the existing PostgreSQL data directory and break
the RabbitMQ cookie. The file is git-ignored by convention; keep it out of commits.

Reruns are intended to be idempotent, but prefer `deploy.sh` over ad-hoc `docker compose`
commands on the nodes. If a run fails midway, fix the cause and rerun; do not recreate
the data volumes unless you intend to lose the lab data.

### Static WAL-G requirement

The Patroni image is RHEL 8.10 (glibc 2.28) and the published WAL-G release assets
require glibc 2.31+, so `deploy.sh` bundles a static `CGO_ENABLED=0` build. It fetches
the pinned binary from the artifact bucket (`wal-g/v3.0.10/...`) on the operator
machine and verifies its SHA-256 before every deploy. Build and upload it with:

```bash
./deploy/ha-lab/ha/build-walg.sh
```

A dynamic release binary makes `archive_command` fail with `GLIBC_2.29 not found`;
the PITR alerts (`PitrBackupFailing`, `WALArchiveStalled`, `WALArchiveFailures`) will
fire. Re-run `deploy.sh` after rebuilding the static binary.

### Rebuilding a cluster

When the instances are replaced or the Docker volumes are intentionally wiped, the
database gets a new PostgreSQL system identifier. Do **not** point it at a WAL prefix
that contains another cluster's history: recovery replays the old WAL, rejects it with
a system-ID mismatch, and every member can end up stuck in recovery.

```bash
RESET_DATA=1 REDIS_MODE=cluster \
  WALG_S3_PREFIX="s3://<backup-bucket>/wal-$(date -u +%Y%m%dT%H%M%SZ)" \
  ./deploy/ha-lab/deploy.sh
```

`RESET_DATA=1` removes the etcd/Patroni/RabbitMQ/Redis volumes on every node before
the new deploy. Keep the old prefix for historical evidence; start the new cluster on
an empty prefix. The deploy refuses `RESET_DATA=1` without an explicit
`WALG_S3_PREFIX`, and an explicit value takes precedence over the Terraform
`walg_s3_prefix` output.

## Access

Terraform outputs the addresses:

```bash
terraform output
terraform output -json api_urls
terraform output -json ssm_commands
```

| Endpoint | Where | Notes |
|----------|-------|-------|
| API (load balanced, TLS) | `https://<node-ip>:8443` | nginx on every node; balances across the three HAProxy `:8080` listeners |
| API (HTTP) | `http://<node-ip>:8081` | health and HTTPS redirect only; no plaintext API path |
| API (per node, internal) | `http://<node-ip>:8080` | VPC-only HAProxy; rotates across API replicas |
| Stable DNS | `terraform output -raw api_dns_url` | Optional Route53 multivalue records with health checks |
| HAProxy stats | `http://<node-ip>:8404/` | Backend health for PostgreSQL/RabbitMQ/API; `/metrics` for Prometheus |
| Patroni | `http://<node-private-ip>:8008/cluster` | Reachable inside the VPC/SSM |
| PostgreSQL primary / replica | `<node-ip>:5433` / `:5434` | HAProxy, Patroni health-checked |
| PgBouncer | `<node-ip>:6432` | Local transaction pooler for app services |
| RabbitMQ AMQP / management | `<node-ip>:5673` / node1 `:15672` | Management only on node1 |
| Redis Sentinel proxy | `<node-ip>:6380` | Follows the elected master (Sentinel mode) |
| Redis Cluster | `<node-private-ip>:7001` / `:7002` | One master and one replica per node (cluster mode) |
| Prometheus / Grafana | node1 `:9091` / `:3001` | Grafana admin password in `.env` |
| PITR backup bucket | `terraform output -raw backup_bucket` | WAL-G prefix defaults to `s3://<bucket>/wal`; override with `WALG_S3_PREFIX` |

SSM session:

```bash
aws ssm start-session --target <instance-id> --region ap-south-1
```

## Validate

Run the drills in [docs/runbooks/failover.md](../../docs/runbooks/failover.md). The
minimum checks after a deploy:

```bash
# Patroni: one leader, one sync standby, one replica
curl -s http://<node-private-ip>:8008/cluster | jq .

# Quorum queues: every queue must list three members
docker compose -f docker-compose.ha-data.yml exec -T rabbitmq \
  rabbitmqctl list_queues name type leader members

# Redis Sentinel: master plus two replicas
docker run --rm --network host redis:7-alpine \
  redis-cli -h 127.0.0.1 -p 6380 info replication

# Redis Cluster: six nodes, three masters, 16384 assigned slots
docker compose -f docker-compose.ha-data.yml --profile redis-cluster \
  exec -T redis-cluster-1 redis-cli -p 7001 cluster info
docker compose -f docker-compose.ha-data.yml --profile redis-cluster \
  exec -T redis-cluster-1 redis-cli -p 7001 cluster nodes

# API health through each node's HAProxy (run from inside the VPC)
for ip in <node1-private-ip> <node2-private-ip> <node3-private-ip>; do
  curl -fsS "http://$ip:8080/health/ready"; echo
done

# nginx on every node: TLS readiness, local health, and HTTP redirect
for ip in <node1-ip> <node2-ip> <node3-ip>; do
  curl -kfsS "https://$ip:8443/health"; echo
  curl -kfsS "https://$ip:8443/ready"; echo
  curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' "http://$ip:8081/api/v1/tasks"
done

# WAL-G backup timer, metric refresh, and last base backup
systemctl list-timers 'scheduler-wal-g-*'
sudo cat /var/lib/scheduler/pitr-last-success

# PgBouncer on each node (transaction pooler)
for ip in <node1-ip> <node2-ip> <node3-ip>; do
  PGPASSWORD='<postgres-password>' psql \
    "host=$ip port=6432 user=scheduler dbname=distributed_scheduler" -c 'SELECT 1'
done

# Prometheus targets: expect all up
curl -fsS http://<node1-ip>:9091/api/v1/targets | jq \
  '[.data.activeTargets[] | select(.health != "up")] | length'
```

The validated v1.4.0 results from 2026-11-06 are in
[docs/HA.md](../../docs/HA.md#validated-lab-results-2026-11-06-v140-baseline) and the
drill log is in [docs/runbooks/failover.md](../../docs/runbooks/failover.md#drill-log).
The v1.5.0 additions were first validated locally. The 2026-11-12 re-validation then
exercised PgBouncer on all application traffic, nginx, quorum queue-leader loss, and
HA observability in AWS; that historical capture is 54 rules and 29 targets. See
[docs/evolution/v1.5.0](../../docs/evolution/v1.5.0-data-plane-hardening.md).

The v1.6.0 re-validation on 2026-11-12 ran four live failover drills against a freshly
provisioned lab and includes screenshots, raw logs, and reproduction notes:
[`screenshots/deployment/test-7/`](../../screenshots/deployment/test-7/README.md).

The current tree adds per-node TLS, S3-backed WAL-G PITR, optional Route53 DNS, pager
routing, scoped AWS access, and the [drill scripts](drills/README.md). The 2026-12-12
test-8 run measured the four container-level drills and the monitoring/TLS paths; its
report, screenshots, and raw logs are in
[`screenshots/deployment/test-8/`](../../screenshots/deployment/test-8/README.md).

The 2026-12-13 test-9 run switched the live lab to Redis Cluster (six nodes, three
masters, cross-AZ replicas), measured a **12 s** cluster master failover, terminated a
whole EC2 instance (PostgreSQL **33 s**, API **38 s**, RabbitMQ **42 s**, Redis
slot-owner **46 s**, with 2/3 quorum surviving), rebuilt the lab, and ran a 15-minute
10-VU soak with a mid-run cluster failover (**22,186** requests, **0.00 %** failed,
p95 **47.8 ms**, p99 **64.3 ms**, failover **9 s**). PITR was revalidated after the
rebuild on 2026-12-14 with a fresh prefix (promoted in **7 s**, marker row recovered).
Notification delivery was proven against
the real PagerDuty Events API (HTTP 202) and an external HTTPS webhook receiver. The
report and raw logs are in
[`screenshots/deployment/test-9/`](../../screenshots/deployment/test-9/README.md).

## Destroy

The lab costs money while it runs (three Spot instances, EBS, and a small S3 bucket).
Stop it when you are done:

```bash
cd deploy/ha-lab
terraform destroy -var="allowed_cidr=$(curl -s https://checkip.amazonaws.com)/32"
```

Destroy removes the instances, volumes, security groups, IAM role, artifact bucket, and
PITR bucket. The PITR bucket defaults to `backup_force_destroy=true` in the lab so
`destroy` cannot leave paid objects behind; set it to `false` for a long-lived
environment. `deploy/ha-lab/.env` is local and is **not** removed; delete it yourself
only if you do not plan to redeploy. Terraform state files in this directory are local
too; keep them out of commits.

## Known limitations

- Spot instances can be reclaimed with two minutes' notice; this is not a production
  availability guarantee.
- The entry point is self-managed. nginx runs on every node, but there is no managed
  NLB/ALB; Route53 multivalue DNS is optional and only helps when a public hosted zone
  is configured. Terraform adds the AWS health-check ranges to `:8081` when DNS is
  enabled. The lab certificate is self-signed, not a production trust chain.
- PITR is deployed with WAL-G/S3, a 6-hour base-backup timer, and a 2-minute metric
  refresh. The restore drill passed on 2026-12-12 (latest base backup replayed and
  promoted in 7 s) and was revalidated on 2026-12-14 after a rebuild with a fresh
  prefix; the restored instance recovered a marker row from archived WAL.
  `terraform destroy` deletes the data volumes and, with the lab default
  `backup_force_destroy=true`, the PITR bucket too; set it to `false` if the backups
  must outlive the lab. The lab and both buckets were destroyed on 2026-12-14.
- HAProxy, Patroni, PgBouncer, Redis, nginx, and node-exporter are scrape targets with
  HA alert rules. Alert delivery was proven to the real PagerDuty Events API (HTTP 202)
  and to an external HTTPS webhook receiver on 2026-12-13. The lab has no PagerDuty
  service tied to a human on-call and no Slack workspace, so those two last-mile
  integrations remain an operator drill.
- Quorum queues and etcd both require a majority and pause writes without one. The
  2026-12-12 AWS partition drill kept 2/3 brokers writable, left the 1/3 minority
  unavailable for 23 s, and lost zero accepted messages.
- Redis Cluster is selectable with `REDIS_MODE=cluster` and was measured in AWS on
  2026-12-13: six nodes, three masters, 16384 slots, and a 12 s master failover
  (9 s during the soak). The default remains Sentinel unless `REDIS_MODE=cluster` is
  set; the 2026-12-12 drill used Sentinel.
- The container-level AZ drill is the fast failure path. The 2026-12-13 instance
  termination drill terminated a one-time Spot instance and measured the surviving
  two-node cluster; a one-time Spot instance cannot be stopped with the EC2 API. The
  root EBS volume is deleted on termination, so the node must be rebuilt. A full AZ
  outage in this single-account lab remains approximated by instance loss, not a real
  regional/AZ control-plane event.
- The scoped deployer policy and preflight are in `deployer-policy.json` and
  `scripts/aws-preflight.sh`. The 2026-12-12 run used the assumed
  `scheduler-ha-deployer` role and passed preflight with 0 errors / 0 warnings. The
  no-MFA lab deviation is documented in
  [docs/runbooks/aws-access.md](../../docs/runbooks/aws-access.md); restore the MFA
  trust condition outside this lab.
