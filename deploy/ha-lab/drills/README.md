# HA-lab production drills

These scripts run against the live three-node AWS lab through SSM. They close
the gap between the local harnesses (Redis Cluster, PITR, quorum partition) and
the drills that were actually measured in AWS. Each run writes a timestamped log
to `deploy/ha-lab/drills/results/`.

> **Current evidence status (2026-12-13/14):** the live `ap-south-1` lab ran the
> container-level drills in test-8 (PITR **7 s**, Sentinel **10 s**, **23 s** quorum
> minority window with zero accepted-message loss, AZ-loss PostgreSQL **17 s** /
> API **20 s** / RabbitMQ **24 s**, rejoin **47 s**). Test-9 then switched the lab to
> Redis Cluster (6 nodes, 3 masters, 3 cross-AZ replicas), measured a cluster master
> failover in **12 s**, terminated a whole EC2 instance (PostgreSQL **33 s**, API
> **38 s**, RabbitMQ **42 s**, Redis slot-owner **46 s**, with 2/3 quorum surviving),
> ran a 15-minute soak with a mid-run cluster failover (**22,186** requests,
> **0.00 %** failed, p95 **47.8 ms**, p99 **64.3 ms**, failover **9 s**), and
> revalidated PITR after the rebuild on a fresh prefix (promoted in **7 s**, marker
> row recovered). Reports:
> [`test-8`](../../../screenshots/deployment/test-8/README.md) and
> [`test-9`](../../../screenshots/deployment/test-9/README.md).

## Prerequisites

- The lab is deployed and `terraform -chdir=deploy/ha-lab output` is populated.
- AWS credentials can call SSM `SendCommand` on the three instances and read the
  lab's S3 backup bucket. Use the scoped deployer role described in
  [docs/runbooks/aws-access.md](../../../docs/runbooks/aws-access.md).
- `aws`, `terraform`, `python3`, and `curl` are installed locally.
- The operator's public IP is in `allowed_cidr` so the HTTPS readiness checks can
  reach `:8443`.
- `iptables` is present on the nodes (Amazon Linux 2023 includes it).

Run the preflight first:

```bash
make aws-preflight
# or
./scripts/aws-preflight.sh
```

## Drills

### Redis failover

```bash
REDIS_MODE=sentinel ./deploy/ha-lab/drills/redis-failover.sh
REDIS_MODE=cluster  ./deploy/ha-lab/drills/redis-failover.sh
```

Sentinel mode kills the current master, waits for a replica promotion, checks
`SENTINEL CKQUORUM`, restarts the old master, and verifies it rejoins as a
replica. Cluster mode identifies the failed master and its cross-node replica,
kills the master, waits for that specific replica to be promoted, then verifies
all six nodes return with `cluster_state:ok`, 16384 assigned slots, and the old
master rejoined as a replica. Both modes report RTO and verify the API through
node1's TLS entry point.

Cluster mode is no longer local-only: the 2026-12-13 live run measured **12 s**
to promote the cross-AZ replica, and a second run during the 15-minute soak
promoted in **9 s**. The API uses Redis only for rate limiting/caches; it did not
return 5xx during the slot-owner loss.

### Quorum partition

```bash
./deploy/ha-lab/drills/quorum-partition.sh
```

The script creates a dedicated quorum queue (`scheduler.drill.quorum`), publishes
a canary, isolates node3, publishes with a 2/3 majority, isolates node2 so node1
has no majority, attempts a minority publish, heals the partitions, and verifies
the accepted canaries are still present exactly once. Application queues are
never consumed. A cleanup trap removes the iptables rules even if an assertion
fails.

### AZ loss

```bash
./deploy/ha-lab/drills/az-loss.sh
TARGET_NODE=node2 ./deploy/ha-lab/drills/az-loss.sh
TARGET_NODE=node1 ./deploy/ha-lab/drills/az-loss.sh
```

Stops every container on one node, then measures PostgreSQL write RTO through
the surviving HAProxy, API readiness RTO on the surviving TLS endpoints, and the
RabbitMQ quorum transition to 2/3. It restarts the node and verifies all three
HTTPS endpoints and all three brokers return. A trap restarts the target if the
drill is interrupted.

`LOSS_MODE=instance` is available for persistent Spot or On-Demand instances.
The default lab uses **one-time Spot** instances, which the EC2 API cannot stop;
use the termination drill instead for a real instance loss.

### Instance termination

```bash
TARGET_NODE=node3 ./deploy/ha-lab/drills/node-termination.sh
```

Terminates one EC2 instance with `TerminateInstances` and measures the surviving
two-node cluster: PostgreSQL write RTO, API readiness, RabbitMQ quorum, and Redis
Cluster slot-owner recovery. The root EBS volume is deleted by Terraform, so the
node must be rebuilt before another three-node assertion. The 2026-12-13 run
terminated node3 and measured PostgreSQL **33 s**, API **38 s**, RabbitMQ **42 s**,
and Redis **46 s**, with 2/3 quorum surviving; the lab was then rebuilt with
`terraform apply` and `deploy.sh`.

### PITR restore

```bash
./deploy/ha-lab/drills/pitr-restore.sh
TARGET_TIME=2026-12-11T12:00:00Z ./deploy/ha-lab/drills/pitr-restore.sh
```

Restores the latest WAL-G base backup into a separate Docker volume on node1,
replays WAL to the optional target time, waits for promotion, and measures the
time to a queryable database. The live cluster is untouched. The result is
printed and stored at `/var/lib/scheduler/pitr-restore-result.json` on node1.
Use `KEEP=1 ./deploy/ha-lab/drills/pitr-restore.sh` if you want to inspect
the restored instance on port 55432.

## Evidence hygiene

- Keep the generated `results/*.log` files with the run date and the commit SHA
  used for the deployment.
- The 2026-12-13 test-9 run is the current AWS measurement for Redis Cluster,
  instance termination, notification delivery, and the soak: 6 Redis nodes /
  3 masters, 12 s cluster failover (9 s during the soak), instance-termination
  RTOs of 33/38/42/46 s, real PagerDuty HTTP 202 delivery, and an external
  Slack/webhook receiver. The 15-minute 10-VU soak logged **22,186** requests,
  **0.00 %** failed, **20,167** tasks, p95 **47.8 ms**, p99 **64.3 ms**.
- PITR was revalidated on 2026-12-14 after the test-9 rebuild with a fresh
  `wal-test9c` prefix: promoted in **7 s** and recovered a marker task created
  after the base backup. The report and raw logs are in
  [`screenshots/deployment/test-9/`](../../../screenshots/deployment/test-9/README.md).
- The 2026-12-12 test-8 run remains the container-level AZ-loss and PITR
  measurement; the 2026-11-12 test-7 evidence remains the historical
  54-rule / 29-target run. Do not mix counts across runs.
- Do not claim a real human page or a Slack workspace message: the lab has no
  PagerDuty service integration or Slack workspace. Test-9 proves the real
  PagerDuty Events API path (HTTP 202) and delivery to an external
  Slack-compatible webhook receiver.
- After the drills, confirm the lab is healthy again before running a load test:

```bash
curl -kfsS "https://<node1-public-ip>:8443/ready"
```
