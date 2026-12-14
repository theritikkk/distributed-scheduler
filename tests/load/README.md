# Load and soak tests

`soak.js` is the long-running counterpart to `full-stack.example.js`. It submits
one-time tasks and periodically reads the task list, with thresholds for error
rate and latency.

```bash
BASE_URL=https://<node-public-ip>:8443 \
TOKEN=<jwt> \
VUS=10 DURATION=20m OUT_DIR=/tmp/soak RUN_ID=lab-$(date +%Y%m%d%H%M) \
k6 run tests/load/soak.js
```

The lab certificate is self-signed; the script disables TLS verification by
default. Set `INSECURE=0` when testing a trusted endpoint. `SLEEP` defaults to
0.4s and `READ_EVERY` reads every 10th iteration. For a 20-minute run at 10 VUs,
expect roughly 20k-30k submitted tasks; use a disposable user and clean up the
database or use a dedicated soak database if that volume matters.

## Verify that every submitted task ran

The k6 summary only proves the API accepted the tasks. `verify_soak.py` checks the
database afterwards, the way the test-7 drills were checked: every task of the run
completed, each has exactly one completed execution, and there are no duplicate
slots or second live executions. Each run is tagged with `RUN_ID` (default: the
start time, printed in the summary), and task names are `soak-<RUN_ID>-<vu>-<iter>`.

```bash
# after k6 finishes; waits up to 10 minutes for open tasks
DATABASE_URL=postgresql://scheduler:<password>@<host>:5433/distributed_scheduler \
python3 tests/load/verify_soak.py --summary /tmp/soak/soak-summary.json

# or: make soak-verify OUT_DIR=/tmp/soak DATABASE_URL=...
```

It exits 1 and lists the problems if anything is missing, failed, still open after
`--wait`, or duplicated. In the HA lab, run it from a node (HAProxy `:5433` is
VPC-only). Test-9's soak predates this script, so its completion count was not
recorded.

`full-stack.example.js` is the short baseline (10 VUs, 10s by default). Both
scripts require `TOKEN`; register or log in through `/api/v1/auth/register` or
`/api/v1/auth/login` first.
