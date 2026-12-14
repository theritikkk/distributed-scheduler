"""nginx edge limits (limit_req / limit_conn) in front of three API replicas.

Renders deploy/ha-lab/ha/nginx.conf.tmpl with the three upstreams pointing at
local API replicas and a throwaway self-signed certificate, starts nginx, and
sends 300 concurrent authenticated GETs from one address. The Redis limits in
the API are off, so every 429 here comes from nginx. Checks that the excess is
stopped at the edge (the APIs never see it) and that /health is exempt.
Needs nginx and openssl on PATH. Writes results/nginx_edge_limit.json.
"""
from __future__ import annotations

import shutil
import ssl
import subprocess
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from harness import ROOT, Stack, metric, register, reset, save

CONTEXT = ssl.create_default_context()
CONTEXT.check_hostname = False
CONTEXT.verify_mode = ssl.CERT_NONE


def get(url: str, token: str | None = None) -> int:
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, context=CONTEXT, timeout=30) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def render(workdir: Path, ports: list[int]) -> Path:
    tls = workdir / "tls"
    tls.mkdir()
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-subj", "/CN=localhost", "-keyout", str(tls / "tls.key"), "-out", str(tls / "tls.crt")],
        check=True, capture_output=True,
    )
    text = (ROOT / "deploy/ha-lab/ha/nginx.conf.tmpl").read_text()
    for n, port in enumerate(ports, start=1):
        text = text.replace(f"__NODE{n}_IP__:8080", f"127.0.0.1:{port}")
    text = (
        text.replace("user nginx;", "")
        .replace("/var/run/nginx.pid", str(workdir / "nginx.pid"))
        .replace("/etc/nginx/tls/", f"{tls}/")
        .replace("access_log /dev/stdout main;", f"access_log {workdir}/access.log main;")
        .replace("error_log /dev/stderr warn;", f"error_log {workdir}/error.log warn;")
        .replace("listen 8081;", "listen 18081;")
        .replace("listen 8443 ssl;", "listen 18443 ssl;")
        # "http2 on;" needs nginx 1.25.1+; older local packages ignore HTTP/2 here.
        .replace("        http2 on;\n", "")
    )
    conf = workdir / "nginx.conf"
    conf.write_text(f"error_log {workdir}/error.log warn;\n" + text)
    return conf


def main() -> None:
    if not shutil.which("nginx"):
        raise SystemExit("nginx is not installed")
    reset()
    ports = [3361, 3362, 3363]
    with Stack("nginx-edge") as stack, tempfile.TemporaryDirectory() as tmp:
        apis = [stack.api(port, IDEMPOTENCY_ENFORCE="false") for port in ports]
        token = register(apis[0])
        workdir = Path(tmp)
        conf = render(workdir, ports)
        subprocess.run(["nginx", "-t", "-c", str(conf), "-p", str(workdir)], check=True,
                       capture_output=True)
        subprocess.run(["nginx", "-c", str(conf), "-p", str(workdir)], check=True)
        try:
            time.sleep(1)
            edge = "https://127.0.0.1:18443"
            def seen() -> float:
                return sum(
                    metric(f"{a}/metrics", "http_requests_total", method="GET", path="/api/v1/tasks/")
                    + metric(f"{a}/metrics", "http_requests_total", method="GET", path="/api/v1/tasks")
                    for a in apis
                )

            before = seen()
            started = time.monotonic()
            with ThreadPoolExecutor(max_workers=40) as pool:
                codes = list(pool.map(lambda _: get(f"{edge}/api/v1/tasks", token), range(300)))
            elapsed = time.monotonic() - started
            after = seen()
            health = [get(f"{edge}/health") for _ in range(50)]
            time.sleep(2.5)
            recovered = get(f"{edge}/api/v1/tasks", token)
        finally:
            subprocess.run(["nginx", "-s", "stop", "-c", str(conf), "-p", str(workdir)],
                           capture_output=True)
            log = workdir / "error.log"
            log_lines = sum(
                1 for line in (log.read_text().splitlines() if log.exists() else [])
                if "limiting requests" in line or "limiting connections" in line
            )
        limited = sum(1 for c in codes if c == 429)
        save("nginx_edge_limit", {
            "settings": "limit_req 50r/s burst=100 nodelay; limit_conn 50 per client address",
            "requests": len(codes),
            "seconds": round(elapsed, 2),
            "status_counts": {str(c): codes.count(c) for c in sorted(set(codes))},
            "rejected_at_edge": limited,
            "requests_seen_by_apis": after - before,
            "health_checks_ok": sum(1 for c in health if c == 200),
            "status_after_2_5s": recovered,
            "limit_log_lines": log_lines,
        })


if __name__ == "__main__":
    main()
