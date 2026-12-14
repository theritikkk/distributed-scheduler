# 08 — load balancing and TLS

## Two tiers, different jobs

```mermaid
flowchart TB
    Client[Client / k6] --> EDGE["DNS or managed LB<br/>optional stable name"]
    EDGE --> N1["nginx node1<br/>:8443 TLS / :8081 health"]
    EDGE --> N2["nginx node2<br/>:8443 TLS / :8081 health"]
    EDGE --> N3["nginx node3<br/>:8443 TLS / :8081 health"]
    N1 --> H1["HAProxy node1 :8080"]
    N2 --> H2["HAProxy node2 :8080"]
    N3 --> H3["HAProxy node3 :8080"]
    H1 --> A1[API node1 :3000]
    H2 --> A2[API node2 :3000]
    H3 --> A3[API node3 :3000]
    H1 --> PG["PostgreSQL :5433<br/>Patroni /primary"]
    H2 --> PG
    H3 --> PG
    H1 --> MQ["RabbitMQ :5673"]
    H2 --> MQ
    H3 --> MQ
```

| Tier | Listens | Balances | Health model |
| --- | --- | --- | --- |
| nginx (every node) | `:8443` TLS, `:8081` HTTP | the three per-node HAProxy API listeners | Passive (`max_fails`, `fail_timeout`) + `proxy_next_upstream`; local `/health`; proxied `/ready` |
| HAProxy | `:8080` per node, VPC-only | all three API replicas | Active `GET /health` every 2 s |
| HAProxy | `:5433` per node | Patroni primary only | Active `GET /primary` on Patroni `:8008` |
| HAProxy | `:5434` per node | Patroni replicas | Active `GET /replica` |
| HAProxy | `:5673` per node | the three RabbitMQ AMQP nodes | TCP check |
| PgBouncer | `:6432` per node | its local HAProxy primary listener | `pg_isready` health check |

The lab uses software load balancing because it does not provision an NLB. HAProxy does
the per-node backend health checking; nginx decides which **node** receives the request
and terminates TLS locally.

## Why two tiers

- **nginx gives a stable, encrypted client entry point.** Clients use `:8443` and do not
  need to know node IPs.
- **HAProxy already knows backend health.** It checks Patroni's role endpoints and each
  local API, so a request that reaches a node's HAProxy is routed only to a healthy API
  replica and a writable primary.
- **The layers fail independently.** A dead API replica is removed by HAProxy; a dead
  node is removed by nginx. Because nginx runs on every node, losing one node no longer
  removes the only TLS endpoint.

## nginx configuration

Template: `deploy/ha-lab/ha/nginx.conf.tmpl`, rendered by `deploy.sh` into
`runtime/nginx.conf` and started on every node under the `lb` profile.

```nginx
upstream scheduler_api {
    least_conn;
    server __NODE1_IP__:8080 max_fails=2 fail_timeout=10s;
    server __NODE2_IP__:8080 max_fails=2 fail_timeout=10s;
    server __NODE3_IP__:8080 max_fails=2 fail_timeout=10s;
    keepalive 64;
}

server {
    listen 8443 ssl;
    http2 on;
    ssl_certificate     /etc/nginx/tls/tls.crt;
    ssl_certificate_key /etc/nginx/tls/tls.key;

    location = /health { return 200 "ok\n"; }       # nginx liveness
    location = /ready  { proxy_pass http://scheduler_api/health/ready; }
    location /         {
        proxy_pass http://scheduler_api;
        proxy_http_version 1.1;
        proxy_set_header Connection $connection_upgrade;
        proxy_set_header Upgrade $http_upgrade;
        proxy_next_upstream error timeout http_502 http_503 http_504;
        proxy_next_upstream_tries 2;
        proxy_next_upstream_timeout 10s;
    }
}

server {
    listen 8081;
    location = /health { return 200 "ok\n"; }
    location = /nginx_status { stub_status; allow 127.0.0.1; deny all; }
    location / { return 301 https://$host:8443$request_uri; }
}
```

Key decisions:

- **`least_conn`** — API requests have uneven latency; least-connections avoids
  piling work onto a replica that is already slow.
- **Keepalive to upstreams** — `Connection ""` plus `keepalive 64` avoids a new TCP
  handshake per request.
- **`proxy_next_upstream`** — a connection failure, timeout, or 502/503/504 from one
  node is retried on another node. Two tries bound the added latency. Non-idempotent
  POSTs should carry an `Idempotency-Key` because a retry can reach another API.
- **`/health` is local** — it answers even when every API is down, so it is a
  liveness probe. **`/ready` is proxied** to `/health/ready`, so DNS or a managed LB can
  use it as a readiness check.
- **TLS 1.2/1.3 only** with HSTS and modern ciphers. The lab generates a self-signed
  certificate with every node IP and the optional DNS name in the SAN list; supply
  `TLS_CERT_FILE`/`TLS_KEY_FILE` for a real chain.
- **Stub status is loopback-only** for `nginx-prometheus-exporter` on `:9113`.

Open-source nginx only has passive health checks. A node is taken out after two
failures within the fail window and retried after `fail_timeout=10s`. That is why the
harness waits 11 seconds before checking recovery.

## Stable endpoint options

1. **Per-node endpoints** — `https://<node-ip>:8443`. No shared name; clients need a
   list or external DNS.
2. **Route53 multivalue** — set `route53_zone_id` and `api_dns_name`. Terraform creates
   an HTTP health check per node on `:8081/health` and multivalue A records with a 30 s
   TTL. Unhealthy nodes drop out of the answer. When enabled, Terraform adds the AWS
   Route53 health-check IP ranges to the edge security group so the checks can reach
   `:8081`; the operator CIDR alone is not sufficient.
3. **Managed NLB/ALB** — terminate TLS with an ACM certificate and target all three
   nginx `:8443` listeners. This is the production default when the account can create
   load balancers.

The edge security group allows `:8081` and `:8443` on every node from `allowed_cidr`.
HAProxy `:8080` and the API `:3000` remain VPC-only, so there is no plaintext client
path.

## Failover sequence

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant N as nginx
    participant H1 as HAProxy node1
    participant H2 as HAProxy node2
    participant A1 as API node1
    participant A2 as API node2

    C->>N: POST /api/v1/tasks (TLS)
    N->>H1: least_conn
    H1->>A1: GET /health fails
    H1->>H1: mark API node1 down
    alt nginx already knows H1 is down
        N->>H2: retry
        H2->>A2: proxy request
        A2-->>C: 201
    else first failure
        H1-->>N: 502/connection error
        N->>H2: proxy_next_upstream retry
        H2->>A2: proxy request
        A2-->>C: 201
    end
```

If an entire node is lost, its nginx endpoint disappears but the other two remain. DNS
health checks remove the lost node; clients using an explicit list should retry. If only
an API process died, HAProxy removes that backend without nginx changing anything.

## What the local harness proves

`tests/nginx-lb/` renders the real template against three `http-echo` backends with a
generated certificate:

1. `:8081/health` returns `200 ok`; other HTTP paths return `301` to `:8443`.
2. `:8443/health` is local; `:8443/ready` is proxied to an API backend.
3. Twelve HTTPS requests reach all three backends.
4. Stopping `backend1` removes it from rotation; traffic lands on backends 2 and 3.
5. Restarting it and waiting 11 seconds returns it to the pool.
6. `nginx -t` accepts the rendered configuration.

The harness does not test WebSocket upgrades or Route53 failover.

## Activation in the lab

`deploy.sh` renders `runtime/nginx.conf` and installs the same certificate on every
node. After the local API health checks pass, it starts nginx and the exporter on all
three nodes:

```bash
docker compose -f docker-compose.ha-data.yml --profile lb up -d nginx nginx-exporter
curl -kfsS https://127.0.0.1:8443/health
curl -kfsS https://127.0.0.1:8443/ready
```

Terraform exposes `8081`/`8443` on every node through the `edge` security group. The
deployment output prints all three HTTPS URLs, the internal `:8080` URLs, and the stable
DNS URL when Route53 is enabled.

## Limitations and production path

1. **No managed load balancer.** Route53 multivalue is a DNS failover mechanism, not a
   connection-draining proxy. A managed NLB/ALB is still the production default.
2. **Certificates are operator-managed.** The lab's self-signed certificate is not a
   production trust chain. Use ACM, Let's Encrypt, or a certificate pipeline.
3. **No active nginx health checks.** The open-source build cannot probe upstreams
   proactively. `nginx-plus`, HAProxy, Envoy, or a managed LB would.
4. **DNS caching.** Route53 TTL is 30 s; clients and resolvers may cache longer. Keep
   client retries enabled.
5. **No cross-node coordination.** Each nginx instance is independent and stateless.

## Verification commands

```bash
# From the repository root, locally (Docker required)
./tests/nginx-lb/run.sh

# In the lab: liveness, readiness, and redirect
curl -kfsS https://<node-ip>:8443/health
curl -kfsS https://<node-ip>:8443/ready
curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' http://<node-ip>:8081/api/v1/tasks

# HAProxy backend state for every service
curl -fsS http://<node-ip>:8404/ | grep -E 'api|pg_primary|rabbitmq'
```

## Code references

- `deploy/ha-lab/ha/nginx.conf.tmpl` — nginx TLS, redirect, readiness, upstream retry.
- `deploy/ha-lab/ha/haproxy.cfg.tmpl` — per-node API/PostgreSQL/RabbitMQ backends.
- `deploy/ha-lab/deploy.sh` — render, certificate install, start, and health-check nginx.
- `deploy/ha-lab/main.tf` — `edge` security group and node ingress.
- `deploy/ha-lab/dns.tf` — optional Route53 multivalue records and health checks.
- `docker-compose.ha-data.yml` — `lb` profile, TLS mount, nginx exporter.
- `tests/nginx-lb/` — local TLS/redirect/distribution/failover harness.
