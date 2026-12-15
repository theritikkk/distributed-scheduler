"""HTTP tasks: one signed request per attempt, sent only to a checked address.

Payload::

    {"http": {"url": "https://example.com/hook", "method": "POST",
              "headers": {"X-Team": "ops"}, "json": {"k": "v"}, "timeout_sec": 30}}

The rules here match api-gateway/src/commandPayload.ts; keep the two in sync.

Safety:
- The host is resolved once, every address must be public (unless
  HTTP_TASK_ALLOW_PRIVATE=true), and the connection goes to that checked
  address. A second DNS answer cannot redirect the request (no rebinding), and
  cloud metadata addresses such as 169.254.169.254 are refused.
- Redirects are not followed; a 3xx fails the task.

Outcome:
- 2xx completes the task.
- 408, 425, 429, 5xx, timeouts and connection errors fail the attempt and are
  retried with the normal backoff.
- Other 4xx, 3xx, a blocked host and an invalid spec fail at once
  (``HttpRejected``, dead-letter reason ``http_rejected``).
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import socket
import ssl
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from errors import HttpRejected
from sandbox import TaskContext

USER_AGENT = "distributed-scheduler-worker"
ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
MAX_URL_LENGTH = 2048
MAX_HEADERS = 32
MAX_HEADER_VALUE = 4096
MAX_BODY_BYTES = 8_192
MAX_TIMEOUT_SEC = 300
RETRYABLE_STATUS = frozenset({408, 425, 429})
_TOKEN = set("!#$%&'*+-.^_`|~0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")
_RESERVED_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "idempotency-key",
        "user-agent",
    }
)


class HttpRetryable(Exception):
    """The attempt failed; a later attempt may succeed."""


@dataclass(frozen=True)
class HttpSpec:
    method: str
    url: str
    scheme: str
    host: str
    port: int
    target: str
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    content_type: str | None = None
    timeout_sec: int | None = None


def parse_spec(raw: Any) -> HttpSpec:
    """Validate an ``http`` payload object; raise ``HttpRejected`` if invalid."""
    if not isinstance(raw, dict):
        raise HttpRejected("http must be an object")
    unknown = set(raw) - {"url", "method", "headers", "body", "json", "timeout_sec"}
    if unknown:
        raise HttpRejected(f"unknown http fields: {', '.join(sorted(unknown))}")

    url = raw.get("url")
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        raise HttpRejected(f"http.url must be a string of 1-{MAX_URL_LENGTH} characters")
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        raise HttpRejected("http.url must use http or https")
    if parts.username is not None or parts.password is not None:
        raise HttpRejected("http.url must not contain credentials")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise HttpRejected("http.url must include a host")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise HttpRejected("http.url has an invalid port") from exc
    if parts.fragment:
        raise HttpRejected("http.url must not contain a fragment")
    target = parts.path or "/"
    if parts.query:
        target = f"{target}?{parts.query}"

    method = raw.get("method", "POST")
    if not isinstance(method, str) or method.upper() not in ALLOWED_METHODS:
        raise HttpRejected(f"http.method must be one of {', '.join(sorted(ALLOWED_METHODS))}")
    method = method.upper()

    headers_raw = raw.get("headers", {})
    if not isinstance(headers_raw, dict) or len(headers_raw) > MAX_HEADERS:
        raise HttpRejected(f"http.headers must be an object with at most {MAX_HEADERS} entries")
    headers: dict[str, str] = {}
    for name, value in headers_raw.items():
        if not isinstance(name, str) or not name or any(ch not in _TOKEN for ch in name):
            raise HttpRejected(f"invalid header name: {name!r}")
        lowered = name.lower()
        if lowered in _RESERVED_HEADERS or lowered.startswith("x-scheduler-"):
            raise HttpRejected(f"header {name} is set by the scheduler")
        if (
            not isinstance(value, str)
            or len(value) > MAX_HEADER_VALUE
            or any(ch in value for ch in "\r\n\0")
        ):
            raise HttpRejected(f"invalid value for header {name}")
        headers[name] = value

    if "body" in raw and "json" in raw:
        raise HttpRejected("use either http.body or http.json, not both")
    body = b""
    content_type = None
    if "json" in raw:
        body = json.dumps(raw["json"], separators=(",", ":")).encode("utf-8")
        content_type = "application/json"
    elif "body" in raw:
        if not isinstance(raw["body"], str):
            raise HttpRejected("http.body must be a string")
        body = raw["body"].encode("utf-8")
    if len(body) > MAX_BODY_BYTES:
        raise HttpRejected(f"http body must be at most {MAX_BODY_BYTES} bytes")
    if body and method in ("GET", "DELETE"):
        raise HttpRejected(f"http.method {method} cannot have a body")

    timeout_sec = raw.get("timeout_sec")
    if timeout_sec is not None and (
        isinstance(timeout_sec, bool)
        or not isinstance(timeout_sec, int)
        or not 1 <= timeout_sec <= MAX_TIMEOUT_SEC
    ):
        raise HttpRejected(f"http.timeout_sec must be an integer from 1 to {MAX_TIMEOUT_SEC}")

    return HttpSpec(
        method=method,
        url=url,
        scheme=scheme,
        host=host,
        port=port,
        target=target,
        headers=headers,
        body=body,
        content_type=content_type,
        timeout_sec=timeout_sec,
    )


def host_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    """Empty ``allowed`` allows any host; ``*.example.com`` matches subdomains only."""
    if not allowed:
        return True
    host = host.lower().rstrip(".")
    for entry in allowed:
        if entry.startswith("*."):
            if host.endswith(entry[1:]) and host != entry[2:]:
                return True
        elif host == entry:
            return True
    return False


NAT64_PREFIX = ipaddress.ip_network("64:ff9b::/96")


def is_public_address(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip in NAT64_PREFIX:
            # RFC 6052: a NAT64 gateway would forward to the embedded IPv4
            # address, so 64:ff9b::a9fe:a9fe means 169.254.169.254.
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


def resolve(host: str, port: int, *, allow_private: bool) -> str:
    """Resolve ``host`` and return one checked address to connect to."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise HttpRetryable(f"could not resolve {host}: {exc}") from exc
    addresses = list(dict.fromkeys(info[4][0] for info in infos))
    if not addresses:
        raise HttpRetryable(f"no addresses for {host}")
    if not allow_private:
        blocked = [a for a in addresses if not is_public_address(a)]
        if blocked:
            raise HttpRejected(
                f"{host} resolves to a non-public address ({blocked[0]}); "
                "set HTTP_TASK_ALLOW_PRIVATE=true to allow it"
            )
    return addresses[0]


def signature(secret: str, timestamp: int, method: str, url: str, body: bytes) -> str:
    """HMAC-SHA256 over ``"{timestamp}.{method}.{url}." + body``, hex-encoded."""
    message = f"{timestamp}.{method}.{url}.".encode("utf-8") + body
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._address = address

    def connect(self) -> None:
        self.sock = socket.create_connection((self._address, self.port), self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str, timeout: float):
        context = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=context)
        self._address = address
        self._tls = context

    def connect(self) -> None:
        sock = socket.create_connection((self._address, self.port), self.timeout)
        self.sock = self._tls.wrap_socket(sock, server_hostname=self.host)


def build_headers(
    spec: HttpSpec, context: TaskContext, signing_secret: str, now: int
) -> dict[str, str]:
    headers = dict(spec.headers)
    if spec.content_type and not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = spec.content_type
    headers.update(
        {
            "User-Agent": USER_AGENT,
            "Idempotency-Key": context.execution_id,
            "X-Scheduler-Task-Id": context.task_id,
            "X-Scheduler-Execution-Id": context.execution_id,
            "X-Scheduler-Attempt": str(context.attempt),
            "X-Scheduler-Scheduled-For": context.scheduled_for,
        }
    )
    if signing_secret:
        sig = signature(signing_secret, now, spec.method, spec.url, spec.body)
        headers["X-Scheduler-Signature"] = f"t={now},v1={sig}"
    return headers


def run_http_task(
    raw_spec: Any,
    *,
    context: TaskContext,
    timeout_sec: int,
    allowed_hosts: tuple[str, ...],
    allow_private: bool,
    signing_secret: str,
    max_output_bytes: int,
) -> tuple[str, Exception | None]:
    """Send one request; return ``(output, error)`` like a command run."""
    try:
        spec = parse_spec(raw_spec)
        if not host_allowed(spec.host, allowed_hosts):
            raise HttpRejected(f"host {spec.host} is not in HTTP_TASK_ALLOWED_HOSTS")
        address = resolve(spec.host, spec.port, allow_private=allow_private)
    except (HttpRejected, HttpRetryable) as exc:
        return "", exc

    budget = float(min(timeout_sec, spec.timeout_sec or timeout_sec))
    deadline = time.monotonic() + budget
    conn_cls = _PinnedHTTPSConnection if spec.scheme == "https" else _PinnedHTTPConnection
    conn = conn_cls(spec.host, spec.port, address, budget)
    try:
        conn.request(
            spec.method,
            spec.target,
            body=spec.body if spec.body else None,
            headers=build_headers(spec, context, signing_secret, int(time.time())),
        )
        response = conn.getresponse()
        chunks: list[bytes] = []
        size = 0
        while size <= max_output_bytes:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("response body read timed out")
            if conn.sock is not None:
                conn.sock.settimeout(remaining)
            chunk = response.read(min(65_536, max_output_bytes + 1 - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        text = b"".join(chunks).decode("utf-8", errors="replace")
        output = f"HTTP {response.status} {response.reason}\n{text}"
    except ssl.SSLCertVerificationError as exc:
        return "", HttpRejected(f"TLS certificate check failed for {spec.host}: {exc}")
    except (OSError, http.client.HTTPException) as exc:
        return "", HttpRetryable(f"{spec.method} {spec.url} failed: {exc}")
    finally:
        conn.close()

    status = response.status
    if 200 <= status < 300:
        return output, None
    if 300 <= status < 400:
        location = response.getheader("Location") or "?"
        return output, HttpRejected(f"HTTP {status}: redirects are not followed ({location})")
    if status in RETRYABLE_STATUS or status >= 500:
        return output, HttpRetryable(f"HTTP {status}")
    return output, HttpRejected(f"HTTP {status}")
