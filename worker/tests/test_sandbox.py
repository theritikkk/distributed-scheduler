import dataclasses
import os
import subprocess
import sys
from pathlib import Path

import pytest

import main as worker_main
from main import execute_task
from sandbox import (
    CommandLimits,
    Isolation,
    TaskContext,
    command_env,
    describe_exit,
    parse_env_names,
    wrap_argv,
)

CONTEXT = TaskContext(
    task_id="t-1",
    execution_id="e-1",
    attempt=2,
    scheduled_for="2026-12-15T00:00:00Z",
)


def _with_config(monkeypatch, **changes) -> None:
    monkeypatch.setattr(
        worker_main, "CONFIG", dataclasses.replace(worker_main.CONFIG, **changes)
    )


def test_command_cannot_read_the_worker_environment(monkeypatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://scheduler:secret@db/x")
    monkeypatch.setenv("JWT_SECRET", "do-not-leak")

    output, error = execute_task('{"command": "printenv"}', context=CONTEXT)

    assert error is None
    variables = dict(line.split("=", 1) for line in output.splitlines())
    assert "DATABASE_URL" not in variables
    assert "RABBITMQ_URL" not in variables
    assert "JWT_SECRET" not in variables
    assert variables["SCHEDULER_TASK_ID"] == "t-1"
    assert variables["SCHEDULER_EXECUTION_ID"] == "e-1"
    assert variables["SCHEDULER_ATTEMPT"] == "2"
    assert variables["SCHEDULER_SCHEDULED_FOR"] == "2026-12-15T00:00:00Z"
    assert variables["PATH"] == "/usr/local/bin:/usr/bin:/bin"


def test_passthrough_copies_only_listed_variables(monkeypatch) -> None:
    monkeypatch.setenv("TEAM_TOKEN", "abc")
    monkeypatch.setenv("OTHER", "nope")
    _with_config(monkeypatch, command_env_passthrough=("TEAM_TOKEN", "MISSING"))

    output, error = execute_task('{"command": "printenv"}', context=CONTEXT)

    assert error is None
    assert "TEAM_TOKEN=abc" in output
    assert "OTHER=" not in output
    assert "MISSING=" not in output


def test_command_env_never_lets_passthrough_replace_scheduler_values() -> None:
    env = command_env(
        CONTEXT,
        ("PATH", "SCHEDULER_TASK_ID", "bad-name"),
        {"PATH": "/evil", "SCHEDULER_TASK_ID": "forged", "bad-name": "x"},
    )
    assert env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
    assert env["SCHEDULER_TASK_ID"] == "t-1"
    assert "bad-name" not in env


@pytest.mark.parametrize(
    "raw, expected",
    [(None, ()), ("", ()), ("A, B_2 ,A", ("A", "B_2"))],
)
def test_parse_env_names(raw, expected) -> None:
    assert parse_env_names(raw) == expected


@pytest.mark.parametrize("raw", ["1BAD", "has-dash", "PATH", "SCHEDULER_TASK_ID"])
def test_parse_env_names_rejects_invalid_or_reserved(raw) -> None:
    with pytest.raises(ValueError):
        parse_env_names(raw)


def test_wrap_argv_is_a_no_op_without_limits() -> None:
    assert wrap_argv(["echo", "hi"], CommandLimits()) == ["echo", "hi"]


def test_wrap_argv_uses_prlimit() -> None:
    wrapped = wrap_argv(
        ["echo", "hi"], CommandLimits(cpu_sec=5, max_file_mb=1), prlimit="/usr/bin/prlimit"
    )
    assert wrapped == [
        "/usr/bin/prlimit",
        "--cpu=5:6",
        "--fsize=1048576:1048576",
        "--",
        "echo",
        "hi",
    ]


def test_wrap_argv_falls_back_to_the_python_shim(monkeypatch) -> None:
    import sandbox

    monkeypatch.setattr(sandbox.shutil, "which", lambda _name, **_kw: None)
    wrapped = wrap_argv(["echo", "hi"], CommandLimits(cpu_sec=5, max_file_mb=1))
    assert wrapped[:3] == [sys.executable, "-I", "-S"]
    assert wrapped[3].endswith("limits_exec.py")
    assert wrapped[4:] == ["5", "0", "0", "1", "--", "echo", "hi"]


def test_wrap_argv_puts_limits_before_bubblewrap() -> None:
    wrapped = wrap_argv(
        ["echo"],
        CommandLimits(cpu_sec=5),
        Isolation(True, "none"),
        prlimit="/usr/bin/prlimit",
    )
    assert wrapped[:3] == ["/usr/bin/prlimit", "--cpu=5:6", "--"]
    assert wrapped[3].endswith("bwrap")
    assert "--unshare-all" in wrapped and "--share-net" not in wrapped
    assert wrapped[-2:] == ["--", "echo"]


def test_missing_executable_is_rejected_without_running(monkeypatch) -> None:
    from errors import CommandRejected

    output, error = execute_task('{"command": "no-such-program-xyz"}', context=CONTEXT)
    assert output == ""
    assert isinstance(error, CommandRejected)
    assert str(error) == "command not found: no-such-program-xyz"


@pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_FSIZE behavior is checked on Linux")
@pytest.mark.parametrize("isolation", ["off", "auto"])
def test_file_size_limit_stops_a_large_write(monkeypatch, isolation) -> None:
    _with_config(monkeypatch, command_max_file_mb=1, command_isolation=isolation)
    target = f"/tmp/limit-test-{os.getpid()}.bin"
    payload = '{"argv": ["dd", "if=/dev/zero", "of=%s", "bs=1048576", "count=3"]}' % target
    try:
        _output, error = execute_task(payload, context=CONTEXT)
    finally:
        if os.path.exists(target):
            assert os.path.getsize(target) <= 1024 * 1024
            os.remove(target)

    assert error is not None
    assert "file size limit exceeded" in str(error)


@pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_CPU behavior is checked on Linux")
@pytest.mark.parametrize("isolation", ["off", "auto"])
def test_cpu_limit_stops_a_busy_loop(monkeypatch, isolation) -> None:
    _with_config(monkeypatch, command_cpu_sec=1, command_isolation=isolation)
    payload = '{"argv": ["%s", "-c", "while True: pass"]}' % sys.executable

    _output, error = execute_task(payload, timeout_sec=30, context=CONTEXT)

    assert error is not None
    assert "CPU time limit exceeded" in str(error)


def test_limits_are_not_applied_when_all_are_zero(monkeypatch) -> None:
    _with_config(
        monkeypatch,
        command_cpu_sec=0,
        command_memory_mb=0,
        command_max_processes=0,
        command_max_file_mb=0,
    )
    output, error = execute_task('{"command": "printf ok"}', context=CONTEXT)
    assert (output, error) == ("ok", None)


def test_describe_exit() -> None:
    assert describe_exit(3) == "exit code 3"
    assert describe_exit(-9).startswith("killed")
    assert "terminated by SIGTERM" == describe_exit(-15)
    assert describe_exit(152) == "exit code 152"
    assert describe_exit(152, isolated=True).startswith("CPU time limit exceeded")
    assert describe_exit(143, isolated=True) == "terminated by SIGTERM (exit code 143)"


def test_worker_does_not_mutate_its_own_environment() -> None:
    before = dict(os.environ)
    execute_task('{"command": "true"}', context=CONTEXT)
    assert dict(os.environ) == before


def test_bwrap_proc_modes() -> None:
    from sandbox import bwrap_argv

    new = bwrap_argv("none", "bwrap", "new")
    bind = bwrap_argv("none", "bwrap", "bind")
    assert new[new.index("--proc") + 1] == "/proc"
    assert "--proc" not in bind
    i = bind.index("/proc")
    assert bind[i - 1] == "--ro-bind" and bind[i + 1] == "/proc"


def test_wrap_argv_uses_the_probed_proc_mode() -> None:
    argv = wrap_argv(["true"], CommandLimits(), Isolation(True, "none", "", "bind"))
    assert "--proc" not in argv and argv[-1] == "true"


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl is Linux-only")
def test_worker_process_is_unreadable_by_its_commands(tmp_path) -> None:
    """A command runs as the worker's user; without protect_worker_process it
    could read the worker's environment through /proc/<pid>/environ."""
    import shutil
    import tempfile

    work = tempfile.mkdtemp(prefix="dumpable-")
    os.chmod(work, 0o755)
    try:
        shutil.copy(Path(__file__).resolve().parents[1] / "sandbox.py", work)
        script = Path(work) / "probe.py"
        script.write_text(
            "import os, subprocess, sys\n"
            "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
            "import sandbox\n"
            "def read():\n"
            "    r = subprocess.run(['cat', f'/proc/{os.getpid()}/environ'],\n"
            "                       capture_output=True, env={'PATH': '/usr/bin:/bin'})\n"
            "    return b'hunter2' in r.stdout\n"
            "before = read()\n"
            "protected = sandbox.protect_worker_process()\n"
            "print(before, protected, read())\n"
        )
        os.chmod(script, 0o644)
        os.chmod(Path(work) / "sandbox.py", 0o644)
        kwargs = {}
        if os.geteuid() == 0:  # root bypasses the check; run as an ordinary user
            kwargs = {"user": 65534, "group": 65534, "extra_groups": []}
        out = subprocess.run(
            [sys.executable, "-I", str(script)],
            capture_output=True,
            text=True,
            env={"PATH": "/usr/bin:/bin", "SECRET": "hunter2"},
            cwd=work,
            **kwargs,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.split() == ["True", "True", "False"]
