# Command isolation runbook

Task commands run on the worker, as the worker's user. Since v1.9.0 each one
also runs in its own Linux namespaces (bubblewrap), with no network by default.
This runbook covers what that protects, how to check it is on, and what to do
when a host does not allow it.

## What a command gets

| Layer | Setting | Effect |
|---|---|---|
| Environment | always | `PATH`, `HOME`, `LANG`, the run's `SCHEDULER_*` identifiers, and names in `COMMAND_ENV_PASSTHROUGH`. No database or broker URLs, no `.env` secrets. |
| Worker process | always (Linux) | The worker marks itself non-dumpable, so a command running as the same user cannot read the worker's `/proc/<pid>/environ` or memory, or attach to it. Before v1.9.0 it could. |
| User | worker image | uid 10001, no capabilities (`cap_drop: ALL`), `no-new-privileges`. |
| Limits | `COMMAND_CPU_SEC`, `COMMAND_MAX_FILE_MB`, `COMMAND_MEMORY_MB`, `COMMAND_MAX_PROCESSES` | Applied with `prlimit`; a Python shim where `prlimit` is missing (macOS). |
| Namespaces | `COMMAND_ISOLATION` (default `auto`) | Own user, PID, IPC, UTS and cgroup namespaces; the filesystem read-only; a private `/tmp` and `/dev`; it cannot see or signal other commands or the worker. |
| Network | `COMMAND_NETWORK` (default `none`) | `none`: no interfaces but loopback, so no database, broker, Redis, other services or cloud metadata endpoint. `host`: the worker's network. |

`COMMAND_ISOLATION`:

- `auto` checks once at start-up and, if namespaces are not available, runs
  commands without them and logs a warning.
- `namespaces` refuses to start instead. The HA lab uses this.
- `off` never uses them.

## Check that it is on

The worker logs one line at start-up:

```text
task commands run in their own namespaces (network=none, bwrap /usr/bin/bwrap, container /proc read-only)
```

or, with `auto` on a host that does not allow it:

```text
task commands run WITHOUT namespace isolation: bwrap probe failed: ...
```

The metric says the same thing:

```promql
scheduler_worker_command_isolation{mode="namespaces"}
```

To see it from a task, run this one (it needs `COMMAND_ALLOWLIST` empty or containing `sh`):

```bash
curl -s -X POST http://localhost:3000/api/v1/tasks \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"task_name": "isolation check", "schedule_type": "one-time",
       "next_execution_time": "'"$(date -u +%Y-%m-%dT%H:%M:%SZ)"'",
       "command_payload": {"argv": ["sh", "-c", "hostname; cat /proc/1/environ; touch /app/x; getent hosts postgres; exit 0"]}}'
```

Then read its output from `GET /api/v1/tasks/<id>/executions`.

With isolation the output shows hostname `task`, `Permission denied` for the
environ file, `Read-only file system` for `/app/x`, and no address for
`postgres`.

## Why `/proc` is the container's

Docker hides some `/proc` entries in every container. The kernel then refuses a
fresh `/proc` mount inside a user namespace, so under Docker the worker falls
back to showing the container's `/proc` read-only. The command can list the
worker's processes and their command lines, but cannot read their environment or
memory (different user namespace) or signal them (different PID namespace).
Outside Docker, or with `--security-opt systempaths=unconfined`, the command gets
a `/proc` with only its own processes. `systempaths=unconfined` is not used by
default because it also unhides those entries for the whole container.

## What the worker containers need

Docker's default seccomp profile lets only containers with `CAP_SYS_ADMIN`
create namespaces or mount. The Compose files give workers
`worker/seccomp-namespaces.json` instead: Docker's default profile plus one rule
for `clone`, `unshare`, `mount`, `umount2`, `pivot_root` and `sethostname`.
`scripts/build_worker_seccomp.py` builds it from
[moby/profiles](https://github.com/moby/profiles) `seccomp/default.json`
(commit `9ee3204`, 2026-11-10). The kernel still checks each call: an
unprivileged process can mount only inside a user namespace it created.

The trade-off: unprivileged user namespaces expose more kernel code to the
command, which is why Docker blocks them by default. Browsers' and Flatpak's
sandboxes make the same choice. To refuse it, set `COMMAND_ISOLATION=off` and
delete the `seccomp=` line from the worker's `security_opt`.

| Host | What to do |
|---|---|
| Linux with Docker, no AppArmor (Amazon Linux 2023, Fedora) | Nothing more. |
| Debian or Ubuntu with AppArmor | The Compose files set `apparmor=unconfined` for workers, since `docker-default` forbids mounts. |
| Ubuntu 23.10 and later | Also `sudo sysctl kernel.apparmor_restrict_unprivileged_userns=0` (persist it in `/etc/sysctl.d/`); otherwise the probe fails and `auto` falls back. |
| `user.max_user_namespaces=0` (some RHEL-family images) | `sudo sysctl user.max_user_namespaces=15000`. The HA lab deploy does this on each node. |
| Docker Desktop | Works on macOS (verified on Apple silicon); Windows not tested. Check the start-up log. |
| Kubernetes | Not covered here. Give the worker pod an equivalent seccomp profile, or run with `COMMAND_ISOLATION=off`. |

## Verified

- Docker 29.10 on Linux 6.18 (2026-12-15), uid 10001, `cap_drop: ALL`,
  `no-new-privileges`, using the worker's `sandbox.py` in a minimal image:
  - Docker's default profile: the probe fails ("No permissions to create new
    namespace") and commands run without namespaces; the non-dumpable worker
    still refuses `cat /proc/1/environ`. Without that change (v1.8.0) the same
    command printed the worker's whole environment.
  - `worker/seccomp-namespaces.json`: the probe succeeds with the container's
    `/proc` read-only; commands get hostname `task`, cannot read the worker's
    environment, and a CPU or file-size limit is reported as such (exit 152
    and 153 from bubblewrap).
- Docker Desktop on an Apple-silicon MacBook Air (2026-12-15), the real
  images from `docker compose up --build`: the worker logged
  `task commands run in their own namespaces (network=none, bwrap /usr/bin/bwrap, container /proc read-only)`
  and `make compose-smoke` passed (uid 10001, no worker secrets in the command's
  environment, worker environment unreadable, missing executable rejected on
  attempt 1).
- `worker/tests/test_isolation.py` and `test_sandbox.py` run the namespace,
  network, `/tmp`, read-only and `/proc` checks wherever bwrap works, including
  the CI worker job.
- Not run: the HA lab on Amazon Linux 2023 and an Ubuntu host with AppArmor.

## Cost

Measured on one 2-vCPU machine, starting `true`:

| Wrapping | Start time |
|---|---|
| none | about 1 ms |
| `prlimit` limits | about 2 ms |
| limits and namespaces (default) | about 5 ms |
| the v1.8.0 Python shim | about 16 ms |

## Still shared

- The worker image itself, read-only: anything installed in it can run.
- CPU and memory with the worker and other commands, beyond the rlimits
  (no per-command cgroup).
- With `COMMAND_NETWORK=host`, the worker's whole network, including the
  cloud metadata endpoint if the host allows it.
