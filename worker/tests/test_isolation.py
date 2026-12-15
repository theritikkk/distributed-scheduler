"""Task commands in their own namespaces (bubblewrap). Skipped where bubblewrap
cannot create namespaces (not installed, or user namespaces / mounts denied)."""
import ast
import dataclasses
import os
import socket
import sys

import pytest

import main as worker_main
from main import execute_task
from sandbox import Isolation, TaskContext, bwrap_argv, probe_isolation

PROBE = probe_isolation()
# CI sets REQUIRE_COMMAND_ISOLATION so these fail instead of skipping there.
REQUIRED = os.environ.get("REQUIRE_COMMAND_ISOLATION") == "1"
pytestmark = pytest.mark.skipif(not PROBE.enabled and not REQUIRED, reason=PROBE.detail)
CONTEXT = TaskContext(task_id="t-1", execution_id="e-1", attempt=1, scheduled_for="s")


def _isolated(monkeypatch, network: str = "none") -> None:
    monkeypatch.setattr(
        worker_main,
        "CONFIG",
        dataclasses.replace(
            worker_main.CONFIG, command_isolation="namespaces", command_network=network
        ),
    )


def _python(code: str) -> str:
    import json

    return json.dumps({"argv": [sys.executable, "-I", "-S", "-c", code]})


@pytest.fixture()
def listener():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    yield server.getsockname()[1]
    server.close()


CONNECT = (
    "import socket,sys\n"
    "try:\n"
    "    socket.create_connection(('127.0.0.1', {port}), timeout=2); print('connected')\n"
    "except OSError as e:\n"
    "    print('blocked', type(e).__name__)\n"
)


def test_command_has_no_network_by_default(monkeypatch, listener) -> None:
    _isolated(monkeypatch)
    output, error = execute_task(_python(CONNECT.format(port=listener)), context=CONTEXT)
    assert error is None, output
    assert output.startswith("blocked")


def test_network_host_shares_the_worker_network(monkeypatch, listener) -> None:
    _isolated(monkeypatch, network="host")
    output, error = execute_task(_python(CONNECT.format(port=listener)), context=CONTEXT)
    assert error is None, output
    assert output.strip() == "connected"


def test_command_gets_a_private_empty_tmp(monkeypatch, tmp_path) -> None:
    _isolated(monkeypatch)
    marker = f"/tmp/outside-{os.getpid()}"
    open(marker, "w").close()
    try:
        code = (
            "import os\n"
            f"print(os.path.exists({marker!r}))\n"
            "open('/tmp/inside', 'w').write('x')\n"
            "print(os.listdir('/tmp'))\n"
        )
        output, error = execute_task(_python(code), context=CONTEXT)
    finally:
        os.remove(marker)
    assert error is None, output
    assert output.splitlines() == ["False", "['inside']"]
    assert not os.path.exists("/tmp/inside")


def test_command_cannot_see_worker_processes_or_write_the_filesystem(monkeypatch) -> None:
    _isolated(monkeypatch)
    code = (
        "import os\n"
        "print(sorted(int(p) for p in os.listdir('/proc') if p.isdigit())[:3])\n"
        "try:\n"
        "    open('/usr/local/scheduler-escape', 'w'); print('wrote')\n"
        "except OSError as e:\n"
        "    print('read-only', e.errno)\n"
    )
    output, error = execute_task(_python(code), context=CONTEXT)
    assert error is None, output
    pids, write = output.splitlines()
    if PROBE.proc == "new":
        assert max(ast.literal_eval(pids)) < 10  # only the sandbox processes
    assert write.startswith("read-only")
    assert not os.path.exists("/usr/local/scheduler-escape")


def test_isolated_command_still_gets_only_the_scheduler_environment(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:secret@db/x")
    _isolated(monkeypatch)
    output, error = execute_task('{"command": "printenv"}', context=CONTEXT)
    assert error is None, output
    assert "DATABASE_URL" not in output
    assert "SCHEDULER_EXECUTION_ID=e-1" in output


def _bind_proc_works() -> bool:
    import subprocess

    out = subprocess.run(
        bwrap_argv("none", "bwrap", "bind") + ["true"], capture_output=True, env={"PATH": "/usr/bin:/bin"}
    )
    return out.returncode == 0


def test_shared_proc_still_hides_the_worker(monkeypatch) -> None:
    """Under Docker the command sees the container's /proc (proc="bind"): it may
    list the worker, but cannot read its environment or signal it."""
    if not _bind_proc_works() and not REQUIRED:
        pytest.skip("bwrap cannot bind /proc here")
    monkeypatch.setenv("SCHEDULER_TEST_SECRET", "hunter2")
    monkeypatch.setattr(
        worker_main, "command_isolation", lambda: Isolation(True, "none", "test", "bind")
    )
    pid = os.getpid()
    code = (
        "import os, signal\n"
        "try:\n"
        f"    print('read', b'hunter2' in open('/proc/{pid}/environ', 'rb').read())\n"
        "except OSError as e:\n"
        "    print('denied', e.errno)\n"
        "try:\n"
        f"    os.kill({pid}, 0); print('signalled')\n"
        "except OSError as e:\n"
        "    print('no-such-process', e.errno)\n"
    )
    output, error = execute_task(_python(code), context=CONTEXT)
    assert error is None, output
    environ, signal_line = output.splitlines()
    assert environ.startswith("denied")
    assert signal_line.startswith("no-such-process")
