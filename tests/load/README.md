# Load and soak tests

`soak.js` is the long-running counterpart to `full-stack.example.js`. It submits
one-time tasks and periodically reads the task list, with thresholds for error
rate and latency.

```bash
BASE_URL=https://<node-public-ip>:8443 \
TOKEN=<jwt> \
VUS=10 DURATION=20m OUT_DIR=/tmp/soak \
k6 run tests/load/soak.js
```

The lab certificate is self-signed; the script disables TLS verification by
default. Set `INSECURE=0` when testing a trusted endpoint. `SLEEP` defaults to
0.4s and `READ_EVERY` reads every 10th iteration. For a 20-minute run at 10 VUs,
expect roughly 20k-30k submitted tasks; use a disposable user and clean up the
database or use a dedicated soak database if that volume matters.

`full-stack.example.js` is the short baseline (10 VUs, 10s by default). Both
scripts require `TOKEN`; register or log in through `/api/v1/auth/register` or
`/api/v1/auth/login` first.
