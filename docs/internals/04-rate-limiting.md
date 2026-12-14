# 04 — rate limiting and Redis fallback

## Request path

Rate limiting is applied per API replica, but the counters are shared in Redis so
the limit is global across replicas.

```mermaid
flowchart TD
    Req["Request to /api/*"] --> Ingress["ingressRateLimit<br/>global:ingress"]
    Ingress --> Route{route}
    Route -->|POST /auth/login| LoginVal[validate body]
    LoginVal --> LoginLimit["loginRateLimit<br/>login"]
    LoginLimit --> LoginHandler[bcrypt compare + sign JWT]
    Route -->|"/tasks/*"| Auth[authenticate JWT]
    Auth --> Create{POST /tasks?}
    Create -->|yes| TaskVal[validate body]
    TaskVal --> TaskLimit["taskCreationRateLimit<br/>user:tasks or tenant:tasks"]
    TaskLimit --> Admission[admissionMiddleware]
    Admission --> Handler[create handler]
    Create -->|no| Other[read, update and delete handlers]
```

The ingress limit is mounted in `app.ts` before the routers, so it runs before
authentication and also covers login and registration. The per-user (or per-tenant)
task limit and admission control run only on task creation, after authentication and
body validation.

| Scope | Key | Default |
| --- | --- | --- |
| `global:ingress` | `rl:global:ingress:shard:<n>` (the client-IP hash picks `n`) | 2,000 rps, burst 4,000 in total, split across 16 shards |
| `login` | `rl:login:<ip-hash>:<email-hash>` | 5/min, burst 2 |
| `user:tasks` | `rl:user:<user-id>:tasks` | 60/min, burst 10 |
| `tenant:tasks` (with `TENANT_QUOTAS_ENABLED=true`) | `rl:tenant:<user-id>:tasks` | tenant row, else 60/min, burst 10 |

Every ingress shard is one shared bucket. The client-IP hash only chooses which shard a
request draws from, so the sum of all shards caps total traffic at 2,000 rps (burst
4,000), and a single client, always on one shard, is capped at about 125 rps (burst 250).
Before the 2026-12-14 fix the client hash was also part of the key, which gave every
client its own budget and no total cap; see
[09](09-cache-quotas-tracing-archival.md#sharded-global-ingress-limiter).

Hashes are the first 32 hex characters of SHA-256. They keep raw IPs and emails
out of Redis keys.

Two layers sit around these buckets:

- **Edge.** The HA lab nginx (`deploy/ha-lab/ha/nginx.conf.tmpl`) applies
  `limit_req` (50 r/s, burst 100, per client address) and `limit_conn` (50) before a
  request reaches any replica; `/health` and `/ready` are exempt. They are loose on
  purpose and only stop a flood from one address, especially when Redis limiting is
  off. Locally, 300 concurrent requests from one address got 131 through and 169 × 429
  from nginx (`tests/scenarios/nginx_edge_limit.py`).
- **Admission.** After the task limit, `admissionMiddleware` answers `503` with
  `Retry-After: 1` when checked-out database connections reach
  `DB_POOL_HIGH_WATERMARK` of `DB_POOL_MAX` or more than `DB_POOL_MAX_WAITERS` requests
  wait. Idle pooled connections do not count; until 2026-12-14 they did, which
  rejected every creation for up to `DB_IDLE_TIMEOUT_MS` after a burst
  (`tests/scenarios/db_pool_saturation.py`).

Three replicas sharing one Redis budget were measured locally: with a per-user burst
of 10, 60 round-robin requests got exactly 10 through, not 30
(`tests/scenarios/shared_rate_limit.py`).

## Token-bucket Lua

The script runs atomically inside Redis:

```lua
now    = TIME()                         -- Redis clock, not the API clock
tokens = HMGET(key, tokens, ts)
tokens = min(burst, tokens + elapsed_s * rate)
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_after_ms = ceil((cost - tokens) / rate * 1000)
end
HSET(key, tokens, now)
PEXPIRE(key, ceil(burst / rate * 1000) + 1000)
return {allowed, floor(tokens), retry_after_ms}
```

Using the Redis clock avoids skew between API replicas. The TTL is one full
refill window plus one second, so idle buckets disappear without changing the
limit.

A denial is a successful Redis call:
- `allowed=0`, `remaining` and `retryAfterMs` are returned,
- observe mode records the denial but forwards the request,
- enforce mode returns `429` with `Retry-After`.

## Redis Cluster

```mermaid
flowchart TB
    API1[API replica 1] --> C1[ioredis Cluster client]
    API2[API replica 2] --> C2[ioredis Cluster client]
    API3[API replica 3] --> C3[ioredis Cluster client]
    C1 --> M1[(master 7001)]
    C1 --> M2[(master 7002)]
    C1 --> M3[(master 7003)]
    M1 --> R1[(replica 7004)]
    M2 --> R2[(replica 7005)]
    M3 --> R3[(replica 7006)]
```

- `REDIS_CLUSTER_NODES` is a comma-separated seed list.
- Seeds only bootstrap discovery; ioredis learns the slot map and follows
  `MOVED`/`ASK`.
- `scaleReads` defaults to `master`, so token accounting stays authoritative even
  if a replica lags.
- The Lua script touches exactly one key. No hash tag is needed.
- With `REDIS_CLUSTER_NODES` set, `REDIS_URL` is ignored and a warning is emitted.

If cluster mode is not configured, the API uses a standalone `Redis` client with
the same `defineCommand` API. This is why the same `RedisTokenBucket` class works
for both topologies.

## Fallback and circuit breaker

```mermaid
stateDiagram-v2
    [*] --> closed
    closed --> closed: Redis success
    closed --> open: failures >= threshold in window
    open --> half_open: cooldown elapsed
    half_open --> closed: probe succeeds
    half_open --> open: probe fails
```

On timeout or connection failure:

1. The circuit breaker records a failure.
2. The request is served by a local token bucket.
3. `scheduler_ratelimit_fallback_active{scope=...}` is set to 1.
4. After the cooldown, one half-open probe goes to Redis.

The fallback bucket is conservative:

```text
fallback_capacity = min(scope_capacity, LOCAL_FALLBACK_RPS)
fallback_refill   = min(scope_refill,  LOCAL_FALLBACK_RPS)
```

It is per API replica, so during a Redis outage the effective global limit can be
up to `replicas × fallback_rps`. That is intentional: the fallback is a safety
valve, not an exact distributed limit. When Redis returns, the breaker closes and
the shared bucket resumes.

## What never happens

- Redis latency does not block a request longer than
  `RATE_LIMIT_REDIS_TIMEOUT_MS`.
- A Redis denial does not open the circuit breaker.
- A Redis outage does not produce 5xx from the limiter; it produces local
  decisions.

## Metrics

- `scheduler_ratelimit_allowed_total{scope,source}`
- `scheduler_ratelimit_denied_total{scope,source,reason}`
- `scheduler_ratelimit_redis_errors_total{reason}`
- `scheduler_ratelimit_fallback_active{scope}`
- `scheduler_ratelimit_circuit_state{state}`
- `scheduler_ratelimit_latency_seconds{scope,source}`
- `scheduler_ratelimit_shards{scope}`

`source="redis"` versus `source="local"` tells you which path served the request.
