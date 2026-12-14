"""Apply resource limits to this process, then replace it with the task command.

The worker starts this file as ``python -I limits_exec.py CPU MEM NPROC FSIZE -- argv...``
instead of using ``preexec_fn``, which is not safe in a threaded parent. Each
limit is a non-negative integer and 0 means "leave unchanged":

    CPU    RLIMIT_CPU in seconds (SIGXCPU at the limit, SIGKILL one second later)
    MEM    RLIMIT_AS in MiB (address space)
    NPROC  RLIMIT_NPROC (processes and threads for the user)
    FSIZE  RLIMIT_FSIZE in MiB (largest file the command may write)

A limit the platform does not support is reported on stderr and skipped, so the
same image works on Linux and on a developer's macOS machine.
"""
from __future__ import annotations

import os
import resource
import signal
import sys

_MIB = 1024 * 1024


def _set(name: str, kind: int, value: int) -> None:
    if value <= 0:
        return
    try:
        _soft, hard = resource.getrlimit(kind)
        new_hard = value if hard == resource.RLIM_INFINITY or value < hard else hard
        resource.setrlimit(kind, (min(value, new_hard), new_hard))
    except (ValueError, OSError) as exc:
        print(f"scheduler: could not set {name} limit: {exc}", file=sys.stderr)


def _set_cpu(seconds: int) -> None:
    if seconds <= 0:
        return
    try:
        _soft, hard = resource.getrlimit(resource.RLIMIT_CPU)
        wanted_hard = seconds + 1
        new_hard = (
            wanted_hard
            if hard == resource.RLIM_INFINITY or wanted_hard < hard
            else hard
        )
        resource.setrlimit(resource.RLIMIT_CPU, (min(seconds, new_hard), new_hard))
    except (ValueError, OSError) as exc:
        print(f"scheduler: could not set cpu limit: {exc}", file=sys.stderr)


def main(args: list[str]) -> int:
    if len(args) < 6 or args[4] != "--":
        print(
            "usage: limits_exec.py CPU_SEC MEMORY_MB MAX_PROCESSES MAX_FILE_MB -- COMMAND...",
            file=sys.stderr,
        )
        return 2
    try:
        cpu_sec, memory_mb, max_processes, max_file_mb = (int(v) for v in args[:4])
    except ValueError:
        print("scheduler: limits must be integers", file=sys.stderr)
        return 2
    argv = args[5:]

    _set_cpu(cpu_sec)
    _set("memory", resource.RLIMIT_AS, memory_mb * _MIB)
    nproc = getattr(resource, "RLIMIT_NPROC", None)
    if nproc is not None:
        _set("process", nproc, max_processes)
    _set("file size", resource.RLIMIT_FSIZE, max_file_mb * _MIB)

    # The interpreter ignores SIGPIPE and SIGXFSZ, and ignored signals survive
    # exec; restore the defaults so the command behaves as it would from a shell
    # (a write past RLIMIT_FSIZE ends it with SIGXFSZ).
    for name in ("SIGPIPE", "SIGXFSZ"):
        number = getattr(signal, name, None)
        if number is not None:
            signal.signal(number, signal.SIG_DFL)

    sys.stdout.flush()
    sys.stderr.flush()
    try:
        os.execvp(argv[0], argv)
    except FileNotFoundError:
        print(f"scheduler: command not found: {argv[0]}", file=sys.stderr)
        return 127
    except PermissionError:
        print(f"scheduler: permission denied: {argv[0]}", file=sys.stderr)
        return 126
    except OSError as exc:
        print(f"scheduler: could not run {argv[0]}: {exc}", file=sys.stderr)
        return 126
    return 0  # pragma: no cover - execvp does not return on success


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
