# Local scenario measurements

Scripts that start the real processes (API, coordinators, workers, and nginx
for one scenario) on one machine and measure behaviour the unit and
integration tests cannot: several processes racing, a slow or missing
database, queue backlogs, and sustained load. They close the unchecked test
items in the [implementation plan](../../docs/design/04-implementation-plan.md).

These are **local measurements on one 2-vCPU machine** (PostgreSQL 16,
RabbitMQ 3.12, Redis 7, nginx 1.24, all on the same host). They show
behaviour, not production capacity, and they are not AWS results.

## Running

```bash
# PostgreSQL, RabbitMQ and Redis must be running; the database is wiped per scenario.
export SCENARIO_DATABASE_URL=postgresql://scheduler:scheduler_secret@localhost:5432/scenarios
export RABBITMQ_URL=amqp://scheduler:scheduler_secret@localhost:5672
export REDIS_URL=redis://localhost:6379          # shared_rate_limit.py only
(cd api-gateway && npm run build)
cd tests/scenarios
python two_coordinators.py                        # each script writes results/<name>.json
```

`nginx_edge_limit.py` needs `nginx` and `openssl`; `capacity.py` needs `k6`.
Process logs go to `results/logs/` (not committed).

On GitHub: **Actions → Scenarios → Run workflow** runs any subset on a
GitHub-hosted runner (4 vCPUs for a public repository, 2 for a private one)
with PostgreSQL 16, RabbitMQ 3.12 and Redis 7 as service containers. The run
summary shows the machine and each result, and the JSON files and process logs
are uploaded as an artifact. Copy a result into `results/` only with a note of
where it came from; the table below is from the 2-vCPU machine.

## Results (2026-12-14)

| Scenario | Script | Result |
| --- | --- | --- |
| New task features end to end | `features_e2e.py` | `printenv` saw no worker secrets; an HTTP task got 503, retried with the same `Idempotency-Key`, then completed; `Asia/Kolkata` stored as `Asia/Calcutta`, first run 09:00 IST; pause cancelled the timer, run-now ran once and the cron schedule continued; `extract`+`fetch` → `load` → `report` each ran once, in order |
| Two coordinators | `two_coordinators.py` | 400 tasks: 400 executions, split 205/195 between the coordinators. 200 tasks with 600 extra wakeups injected at their due time: 200 executions. 200 more with coordinator-1 stopped mid-run: all done 13 s after the stop. 0 duplicate executions in 800 tasks |
| DB pool saturation | `db_pool_saturation.py` | `DB_POOL_MAX=4`: an 80-request burst got 43 × 201 and 37 × 503 (`Retry-After: 1`); the next 10 single requests were all admitted. **Bug found:** before commit `05447df` the API counted idle connections as busy, so those 10 requests were all rejected (`results/db_pool_saturation.before-fix.json`) |
| Slow database | `slow_database.py` | +30 ms per packet on the coordinator's database link: the coordinator paused 3 times (pool at 100 %), the 120 tasks took 99 s instead of 14 s, and every task ran exactly once with 0 consumer reconnects. Database gone for 15 s with 120 wakeups pushed meanwhile: the wakeups stayed queued (not acked), 5 transient errors, and all 120 ran exactly once after it returned |
| Result backlog | `result_backlog.py` | 3,000 queued results, 40 due tasks, enforce mode: dispatch paused, results drained in 16 s, dispatch resumed at 18 s, 40/40 ran once. **Bug found:** before commit `5045db9` the result consumer paused too, so the backlog never drained and 0/40 ran in 2 minutes (`results/result_backlog.before-fix.json`) |
| Three API replicas, one Redis limit | `shared_rate_limit.py` | Burst 10 per user, 60 requests round-robin over 3 replicas in 0.17 s: 10 allowed in total (4/3/3), not 30. With Redis unreachable each replica fell back to its local bucket: 2 allowed |
| 2× load | `capacity.py` | 20 tasks/s and 40 tasks/s for 60 s: 0 HTTP errors, API p95 20 ms and 19 ms, API and coordinator DB pools at most 5 % and 10 % used, `scheduler.due` and `scheduler.tasks` never above 50 messages, 0 duplicates. At 40/s the four worker slots executed about 25 tasks/s, so work waited in PostgreSQL timers and the p95 submit-to-finish time rose from 4.8 s to 42 s; add worker slots for that rate |
| nginx edge limit | `nginx_edge_limit.py` | `limit_req 50r/s burst=100`: 300 concurrent GETs from one address in 0.63 s got 131 × 200 and 169 × 429 from nginx; the APIs saw exactly 131; `/health` stayed 200; the next request 2.5 s later was 200 |

## What the scenarios do not show

- Production capacity: everything shares two vCPUs, and tasks run `true`.
- AWS behaviour: the HA drills are in
  [test-8](../../screenshots/deployment/test-8/README.md) and
  [test-9](../../screenshots/deployment/test-9/README.md).
- The cost of per-command limits and namespaces: these runs used the v1.8.0
  Python shim (about 15 ms per command). Since v1.9.0 `prlimit` and bubblewrap
  together take about 5 ms, so tiny-task throughput here is if anything low.
