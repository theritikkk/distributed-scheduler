"""Build worker/seccomp-namespaces.json from Docker's default seccomp profile.

Docker's default profile allows the namespace and mount system calls only to
containers with CAP_SYS_ADMIN, so bubblewrap cannot isolate task commands
inside a worker container. This profile is the default plus one rule that
allows exactly the calls bubblewrap needs. The kernel still checks each call:
an unprivileged process may only mount inside a user namespace it created, and
the worker containers drop every capability.

Usage (the source is moby/profiles seccomp/default.json):
    python scripts/build_worker_seccomp.py default.json worker/seccomp-namespaces.json
"""

from __future__ import annotations

import json
import sys

BWRAP_SYSCALLS = ["clone", "unshare", "mount", "umount2", "pivot_root", "sethostname"]


def build(default: dict) -> dict:
    profile = json.loads(json.dumps(default))
    profile["syscalls"].append(
        {
            "names": BWRAP_SYSCALLS,
            "action": "SCMP_ACT_ALLOW",
            "comment": "bubblewrap: per-command namespaces (COMMAND_ISOLATION)",
        }
    )
    return profile


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8") as handle:
        profile = build(json.load(handle))
    with open(argv[2], "w", encoding="utf-8") as handle:
        json.dump(profile, handle, indent=2)
        handle.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
