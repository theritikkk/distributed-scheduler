"""Environment and resource limits for task commands.

A task command must not see the worker's own environment: it holds
DATABASE_URL, RABBITMQ_URL and, under Docker Compose, everything in .env. The
command gets a small fixed environment, the scheduler's identifiers for the
run, and only the extra variables an operator lists in COMMAND_ENV_PASSTHROUGH.
"""
from __future__ import annotations

import os
import re
import signal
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


def wrap_argv(argv: list[str], limits: CommandLimits) -> list[str]:
    """Prefix ``argv`` with the limits shim when any limit is configured."""
    if not limits.any():
        return list(argv)
    return [
        sys.executable,
        "-I",
        "-S",
        str(LIMITS_SHIM),
        str(limits.cpu_sec),
        str(limits.memory_mb),
        str(limits.max_processes),
        str(limits.max_file_mb),
        "--",
        *argv,
    ]


_SIGNAL_REASONS = {
    getattr(signal, "SIGXCPU", None): "CPU time limit exceeded (COMMAND_CPU_SEC)",
    getattr(signal, "SIGXFSZ", None): "file size limit exceeded (COMMAND_MAX_FILE_MB)",
    signal.SIGKILL: "killed (SIGKILL; a hard CPU or memory limit, or the OOM killer)",
}


def describe_exit(returncode: int) -> str:
    """Human-readable failure reason for a non-zero return code."""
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
