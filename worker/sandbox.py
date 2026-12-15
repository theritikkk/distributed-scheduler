"""Environment, resource limits and namespaces for task commands.

A task command must not see the worker's own environment: it holds
DATABASE_URL, RABBITMQ_URL and, under Docker Compose, everything in .env. The
command gets a small fixed environment, the scheduler's identifiers for the
run, and only the extra variables an operator lists in COMMAND_ENV_PASSTHROUGH.
"""
from __future__ import annotations

import os
import re
import resource
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
LIMITS_SHIM = Path(__file__).resolve().with_name("limits_exec.py")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Variables the scheduler sets itself; passthrough cannot override them.
RESERVED_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "SCHEDULER_TASK_ID",
        "SCHEDULER_EXECUTION_ID",
        "SCHEDULER_ATTEMPT",
        "SCHEDULER_SCHEDULED_FOR",
    }
)


@dataclass(frozen=True)
class TaskContext:
    """Identifiers of the run, exported to the command as SCHEDULER_* variables."""

    task_id: str = ""
    execution_id: str = ""
    attempt: int = 0
    scheduled_for: str = ""


@dataclass(frozen=True)
class CommandLimits:
    """Per-command resource limits; 0 leaves a limit unchanged."""

    cpu_sec: int = 0
    memory_mb: int = 0
    max_processes: int = 0
    max_file_mb: int = 0

    def any(self) -> bool:
        return any(
            value > 0
            for value in (
                self.cpu_sec,
                self.memory_mb,
                self.max_processes,
                self.max_file_mb,
            )
        )


def command_env(
    context: TaskContext,
    passthrough: tuple[str, ...] = (),
    source: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the complete environment for one task command."""
    values = os.environ if source is None else source
    env = {
        "PATH": DEFAULT_PATH,
        "HOME": "/tmp",
        "LANG": "C.UTF-8",
    }
    for name in passthrough:
        if name in RESERVED_ENV or not ENV_NAME_RE.match(name):
            continue
        if name in values:
            env[name] = values[name]
    env.update(
        {
            "SCHEDULER_TASK_ID": context.task_id,
            "SCHEDULER_EXECUTION_ID": context.execution_id,
            "SCHEDULER_ATTEMPT": str(context.attempt),
            "SCHEDULER_SCHEDULED_FOR": context.scheduled_for,
        }
    )
    return env


@dataclass(frozen=True)
class Isolation:
    """Whether commands run in their own namespaces, and with which network."""

    enabled: bool
    network: str = "none"
    detail: str = ""
    proc: str = "new"


def bwrap_argv(network: str = "none", bwrap: str = "bwrap", proc: str = "new") -> list[str]:
    """bubblewrap prefix: new user, PID, IPC, UTS and cgroup namespaces, a
    read-only view of the container's filesystem, a private /dev and /tmp, and
    no network unless ``network`` is ``host``.

    ``proc="new"`` mounts a /proc that shows only the command's own processes.
    Docker masks parts of the container's /proc, and the kernel then refuses a
    new proc mount inside a user namespace; ``proc="bind"`` shows the
    container's /proc read-only instead. The command can then list the worker's
    processes, but the user-namespace boundary still stops it reading their
    environment or memory, and its own PID namespace stops it signalling them.
    """
    args = [bwrap, "--unshare-all"]
    if network == "host":
        args.append("--share-net")
    proc_args = ["--proc", "/proc"] if proc == "new" else ["--ro-bind", "/proc", "/proc"]
    return args + [
        "--die-with-parent",
        "--new-session",
        "--hostname",
        "task",
        "--ro-bind",
        "/",
        "/",
        *proc_args,
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--chdir",
        "/tmp",
        "--",
    ]


def probe_isolation(network: str = "none", timeout: float = 10.0) -> Isolation:
    """Check that bubblewrap can create namespaces here. It needs unprivileged
    user namespaces and permission to mount inside them; under Docker that
    means the worker's seccomp profile (``worker/seccomp-namespaces.json``)
    and, on AppArmor hosts, ``apparmor=unconfined``. A private /proc is tried
    first, then the container's /proc read-only."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        return Isolation(False, network, "bwrap is not installed")
    failure = ""
    for proc in ("new", "bind"):
        try:
            out = subprocess.run(
                bwrap_argv(network, bwrap, proc) + ["true"],
                capture_output=True,
                text=True,
                timeout=timeout,
                env={"PATH": DEFAULT_PATH},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Isolation(False, network, f"bwrap probe failed: {exc}")
        if out.returncode == 0:
            shown = "private /proc" if proc == "new" else "container /proc read-only"
            return Isolation(True, network, f"bwrap {bwrap}, {shown}", proc)
        message = (out.stderr or out.stdout or "").strip()[:300]
        failure = failure or f"bwrap probe failed: {message or out.returncode}"
    return Isolation(False, network, failure)


PR_SET_DUMPABLE = 4


def protect_worker_process() -> bool:
    """Make the worker non-dumpable (Linux).

    Commands run as the worker's own user, and a process may read another
    process's /proc/<pid>/environ and memory, or ptrace it, when both have
    the same uid. Without this a command could read the database and broker
    URLs from the worker even though they are kept out of its environment.
    Non-dumpable processes need CAP_SYS_PTRACE for that. The flag is reset when
    a child execs, so commands themselves are unaffected.
    """
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def _pair(soft: int, hard: int, kind: int) -> str:
    """``soft:hard`` capped at the current hard limit, which only root may raise."""
    current_hard = resource.getrlimit(kind)[1]
    if current_hard != resource.RLIM_INFINITY:
        hard = min(hard, current_hard)
    return f"{min(soft, hard)}:{hard}"


def prlimit_argv(limits: CommandLimits, prlimit: str | None = None) -> list[str] | None:
    """``prlimit`` (util-linux, C) prefix for the limits, or None if unavailable."""
    prlimit = prlimit or shutil.which("prlimit")
    if prlimit is None:
        return None
    options = []
    if limits.cpu_sec > 0:
        # SIGXCPU at the soft limit; SIGKILL one second later.
        options.append(
            f"--cpu={_pair(limits.cpu_sec, limits.cpu_sec + 1, resource.RLIMIT_CPU)}"
        )
    if limits.memory_mb > 0:
        size = limits.memory_mb * 1024 * 1024
        options.append(f"--as={_pair(size, size, resource.RLIMIT_AS)}")
    if limits.max_processes > 0 and hasattr(resource, "RLIMIT_NPROC"):
        count = limits.max_processes
        options.append(f"--nproc={_pair(count, count, resource.RLIMIT_NPROC)}")
    if limits.max_file_mb > 0:
        size = limits.max_file_mb * 1024 * 1024
        options.append(f"--fsize={_pair(size, size, resource.RLIMIT_FSIZE)}")
    return [prlimit, *options, "--"]


def wrap_argv(
    argv: list[str],
    limits: CommandLimits,
    isolation: Isolation | None = None,
    *,
    prlimit: str | None = None,
) -> list[str]:
    """Prefix ``argv`` with the resource limits and, if enabled, bubblewrap.

    Limits come first so they also bind bubblewrap and everything it starts.
    ``prlimit`` costs about 1 ms; without it (macOS) a Python shim applies the
    same limits at about 15 ms. The worker's subprocess call restores default
    SIGPIPE/SIGXFSZ handling for the child either way.
    """
    prefix: list[str] = []
    if limits.any():
        prefix = prlimit_argv(limits, prlimit) or [
            sys.executable,
            "-I",
            "-S",
            str(LIMITS_SHIM),
            str(limits.cpu_sec),
            str(limits.memory_mb),
            str(limits.max_processes),
            str(limits.max_file_mb),
            "--",
        ]
    if isolation is not None and isolation.enabled:
        prefix += bwrap_argv(
            isolation.network, shutil.which("bwrap") or "bwrap", isolation.proc
        )
    return prefix + list(argv)


def resolve_executable(name: str, path: str = DEFAULT_PATH) -> str | None:
    """Where ``name`` would be found with the command's PATH, or None."""
    if "/" in name:
        return name if os.path.isfile(name) and os.access(name, os.X_OK) else None
    return shutil.which(name, path=path)


_SIGNAL_REASONS = {
    getattr(signal, "SIGXCPU", None): "CPU time limit exceeded (COMMAND_CPU_SEC)",
    getattr(signal, "SIGXFSZ", None): "file size limit exceeded (COMMAND_MAX_FILE_MB)",
    signal.SIGKILL: "killed (SIGKILL; a hard CPU or memory limit, or the OOM killer)",
}


def describe_exit(returncode: int, isolated: bool = False) -> str:
    """Human-readable failure reason for a non-zero return code.

    bubblewrap reports a command killed by signal N as exit code 128 + N, so
    with ``isolated`` those codes are described as the signal.
    """
    if isolated and 128 < returncode < 128 + 65:
        signum = returncode - 128
        reason = _SIGNAL_REASONS.get(signum)
        try:
            name = signal.Signals(signum).name
        except ValueError:
            name = f"signal {signum}"
        return f"{reason or 'terminated by ' + name} (exit code {returncode})"
    if returncode < 0:
        reason = _SIGNAL_REASONS.get(-returncode)
        if reason:
            return reason
        try:
            return f"terminated by {signal.Signals(-returncode).name}"
        except ValueError:
            return f"terminated by signal {-returncode}"
    return f"exit code {returncode}"


def parse_env_names(raw: str | None) -> tuple[str, ...]:
    """Parse a comma-separated list of environment variable names."""
    if not raw:
        return ()
    names = tuple(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))
    for name in names:
        if not ENV_NAME_RE.match(name):
            raise ValueError(f"not a valid environment variable name: {name!r}")
        if name in RESERVED_ENV:
            raise ValueError(f"{name} is set by the scheduler and cannot be passed through")
    return names
