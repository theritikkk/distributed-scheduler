import dataclasses
import hashlib
import hmac
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import main as worker_main
from errors import HttpRejected
from http_task import (
    HttpRetryable,
    host_allowed,
    is_public_address,
    parse_spec,
    resolve,
    run_http_task,
    signature,
)
from main import execute_task
from sandbox import TaskContext

CONTEXT = TaskContext(task_id="t-1", execution_id="e-1", attempt=1, scheduled_for="s")
SECRET = "x" * 32


class _Handler(BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *_args) -> None:  # keep test output quiet
        pass

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        type(self).seen.append(
            {"method": self.command, "path": self.path, "headers": dict(self.headers), "body": body}
        )
        if self.path.startswith("/status/"):
            code = int(self.path.rsplit("/", 1)[1])
            self.send_response(code)
            if code in (301, 302):
                self.send_header("Location", "https://elsewhere.example/")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"no")
            return
        if self.path == "/slow":
            time.sleep(2)
        payload = b"pong"
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _handle


@pytest.fixture()
def server():
    _Handler.seen = []
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def _run(spec, **overrides):
    options = dict(
        context=CONTEXT,
        timeout_sec=5,
        allowed_hosts=(),
        allow_private=True,
        signing_secret=SECRET,
        max_output_bytes=1024,
    )
    options.update(overrides)
    return run_http_task(spec, **options)


def test_success_sends_signed_request_with_idempotency_key(server) -> None:
    output, error = _run({"url": f"{server}/hook?x=1", "json": {"k": "v"}})

    assert error is None
    assert output == "HTTP 200 OK\npong"
    request = _Handler.seen[-1]
    headers = request["headers"]
    assert request["method"] == "POST"
    assert request["path"] == "/hook?x=1"
    assert request["body"] == b'{"k":"v"}'
    assert headers["Content-Type"] == "application/json"
    assert headers["Idempotency-Key"] == "e-1"
    assert headers["X-Scheduler-Execution-Id"] == "e-1"
    assert headers["X-Scheduler-Task-Id"] == "t-1"
    stamp, sig = headers["X-Scheduler-Signature"].split(",")
    timestamp = int(stamp.removeprefix("t="))
    expected = hmac.new(
        SECRET.encode(),
        f"{timestamp}.POST.{server}/hook?x=1.".encode() + b'{"k":"v"}',
        hashlib.sha256,
    ).hexdigest()
    assert sig == f"v1={expected}"


def test_no_signature_header_without_a_secret(server) -> None:
    _output, error = _run({"url": server, "method": "GET"}, signing_secret="")
    assert error is None
    assert "X-Scheduler-Signature" not in _Handler.seen[-1]["headers"]


@pytest.mark.parametrize("code", [500, 503, 429, 408])
def test_server_errors_and_throttling_are_retryable(server, code) -> None:
    output, error = _run({"url": f"{server}/status/{code}"})
    assert isinstance(error, HttpRetryable)
    assert output.startswith(f"HTTP {code}")


@pytest.mark.parametrize("code", [400, 401, 404, 422])
def test_client_errors_are_not_retried(server, code) -> None:
    _output, error = _run({"url": f"{server}/status/{code}"})
    assert isinstance(error, HttpRejected)


def test_redirects_are_not_followed(server) -> None:
    _output, error = _run({"url": f"{server}/status/302"})
    assert isinstance(error, HttpRejected)
    assert "redirects are not followed" in str(error)
    assert len(_Handler.seen) == 1


def test_slow_response_times_out_and_is_retryable(server) -> None:
    started = time.monotonic()
    _output, error = _run({"url": f"{server}/slow", "timeout_sec": 1})
    assert isinstance(error, HttpRetryable)
    assert time.monotonic() - started < 2


def test_connection_refused_is_retryable() -> None:
    _output, error = _run({"url": "http://127.0.0.1:9/"})
    assert isinstance(error, HttpRetryable)


def test_private_addresses_are_refused_by_default(server) -> None:
    _output, error = _run({"url": server}, allow_private=False)
    assert isinstance(error, HttpRejected)
    assert "non-public address" in str(error)
    assert _Handler.seen == []


@pytest.mark.parametrize(
    "address, public",
    [
        ("8.8.8.8", True),
        ("2606:4700:4700::1111", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.16.0.1", False),
        ("192.168.1.1", False),
        ("169.254.169.254", False),
        ("100.64.0.1", False),
        ("::1", False),
        ("fd00::1", False),
        ("::ffff:127.0.0.1", False),
        ("64:ff9b::a9fe:a9fe", False),
        ("64:ff9b::808:808", True),
        ("2002:a9fe:a9fe::1", False),
        ("224.0.0.1", False),
        ("0.0.0.0", False),
    ],
)
def test_is_public_address(address, public) -> None:
    assert is_public_address(address) is public


def test_resolve_refuses_metadata_address() -> None:
    with pytest.raises(HttpRejected):
        resolve("169.254.169.254", 80, allow_private=False)


def test_unresolvable_host_is_retryable() -> None:
    with pytest.raises(HttpRetryable):
        resolve("no-such-host.invalid", 80, allow_private=False)


@pytest.mark.parametrize(
    "host, allowed, ok",
    [
        ("api.example.com", (), True),
        ("api.example.com", ("api.example.com",), True),
        ("API.Example.com.", ("api.example.com",), True),
        ("evil.com", ("api.example.com",), False),
        ("a.example.com", ("*.example.com",), True),
        ("example.com", ("*.example.com",), False),
        ("badexample.com", ("*.example.com",), False),
    ],
)
def test_host_allowed(host, allowed, ok) -> None:
    assert host_allowed(host, allowed) is ok


def test_host_allowlist_is_enforced(server) -> None:
    _output, error = _run({"url": server}, allowed_hosts=("api.example.com",))
    assert isinstance(error, HttpRejected)
    assert "HTTP_TASK_ALLOWED_HOSTS" in str(error)


@pytest.mark.parametrize(
    "spec, message",
    [
        ("nope", "must be an object"),
        ({}, "http.url"),
        ({"url": "ftp://x/"}, "http or https"),
        ({"url": "https://user:pw@x/"}, "credentials"),
        ({"url": "https://x/#frag"}, "fragment"),
        ({"url": "https://x/", "method": "TRACE"}, "http.method"),
        ({"url": "https://x/", "headers": {"Host": "y"}}, "set by the scheduler"),
        ({"url": "https://x/", "headers": {"X-Scheduler-Attempt": "9"}}, "set by the scheduler"),
        ({"url": "https://x/", "headers": {"Bad Name": "v"}}, "invalid header name"),
        ({"url": "https://x/", "headers": {"X": "a\r\nb"}}, "invalid value"),
        ({"url": "https://x/", "body": "a", "json": {}}, "not both"),
        ({"url": "https://x/", "method": "GET", "body": "a"}, "cannot have a body"),
        ({"url": "https://x/", "body": "a" * 9_000}, "at most"),
        ({"url": "https://x/", "timeout_sec": 0}, "timeout_sec"),
        ({"url": "https://x/", "timeout_sec": True}, "timeout_sec"),
        ({"url": "https://x/", "extra": 1}, "unknown http fields"),
    ],
)
def test_parse_spec_rejects_invalid_specs(spec, message) -> None:
    with pytest.raises(HttpRejected, match=message):
        parse_spec(spec)


def test_parse_spec_defaults_to_post_and_root_path() -> None:
    spec = parse_spec({"url": "https://Example.com"})
    assert (spec.method, spec.host, spec.port, spec.target) == ("POST", "example.com", 443, "/")


def test_signature_matches_documented_format() -> None:
    assert signature("k", 1, "POST", "https://x/", b"{}") == hmac.new(
        b"k", b"1.POST.https://x/.{}", hashlib.sha256
    ).hexdigest()


def test_execute_task_refuses_http_when_disabled() -> None:
    _output, error = execute_task(json.dumps({"http": {"url": "https://x/"}}))
    assert isinstance(error, HttpRejected)
    assert "HTTP_TASKS_ENABLED" in str(error)


def test_execute_task_runs_http_when_enabled(monkeypatch, server) -> None:
    monkeypatch.setattr(
        worker_main,
        "CONFIG",
        dataclasses.replace(
            worker_main.CONFIG, http_tasks_enabled=True, http_allow_private=True
        ),
    )
    output, error = execute_task(
        json.dumps({"http": {"url": server, "method": "PUT", "body": "hi"}}),
        context=CONTEXT,
    )
    assert error is None
    assert output == "HTTP 200 OK\npong"
    assert _Handler.seen[-1]["method"] == "PUT"


def test_payload_with_two_forms_is_rejected() -> None:
    _output, error = execute_task(
        json.dumps({"command": "echo", "http": {"url": "https://x/"}})
    )
    assert error is not None
    assert "only one of" in str(error)
