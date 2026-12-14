# nginx load-balancer and TLS harness

Renders the real HA-lab nginx template and validates it against three disposable
HTTP backends. The backends stand in for the per-node HAProxy API listeners on
`:8080`; nginx listens on `:18081` (HTTP) and `:18443` (HTTPS) to avoid the local
E2E stack.

```bash
./tests/nginx-lb/run.sh
KEEP=1 ./tests/nginx-lb/run.sh
```

## What is asserted

1. **Rendered config is valid.** `nginx -t` accepts the output of
   `deploy/ha-lab/ha/nginx.conf.tmpl` with a generated self-signed certificate.
2. **HTTP surface.** `:8081/health` returns `200 ok` and every other HTTP path
   returns a `301` to the same path on `:8443`.
3. **TLS readiness.** `:8443/health` is served locally, while `:8443/ready` is
   proxied to an API backend and returns its response.
4. **Distribution.** Twelve HTTPS requests reach all three backends
   (least-connections).
5. **Passive failover.** After `backend1` stops, no request reaches it and both
   remaining backends receive traffic. `proxy_next_upstream` retries a failed node.
6. **Recovery.** After `backend1` restarts and `fail_timeout` (10 s) elapses, it
   returns to the upstream pool.

## How it maps to the lab

The template renders `__NODE1_IP__`, `__NODE2_IP__`, and `__NODE3_IP__` as the
three HAProxy addresses. In the lab, `deploy.sh` substitutes the EC2 private IPs,
installs the same certificate on every node, and starts nginx plus
`nginx-prometheus-exporter` under the `lb` compose profile on all three nodes.
DNS or a managed load balancer can target all three `:8443` endpoints.

The harness covers HTTP/2 negotiation only implicitly (the client chooses HTTP/2
when available); it does not test WebSocket upgrades or cross-node DNS failover.
For a production stable endpoint, use Route53 multivalue records with health
checks (`route53_zone_id` / `api_dns_name` Terraform variables) or an NLB/ALB
with an ACM certificate. See [docs/internals/08](../../docs/internals/08-load-balancing.md).

## Requirements

- Docker with a running daemon
- `curl`
- `openssl`
- `sed`/`bash` (standard on macOS/Linux)
