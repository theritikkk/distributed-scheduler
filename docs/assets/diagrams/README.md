# Architecture diagrams

Thirteen diagrams of how the scheduler is arranged and how one task moves through it.
They are plain SVG files, drawn from the code at commit `8e51195`, and follow your system
light/dark setting. The same encoding is used in every diagram:

- **magenta line**: the task's own path
- **dark line**: a direct call, read or write
- **dashed brown line**: a background loop or timer
- **blue box**: a PostgreSQL table; **pink pill**: a RabbitMQ queue

The written mechanics behind each one are in [internals](../../internals/README.md).

## How it is arranged

### System map

The default Docker Compose stack and who reads, writes or publishes what.

![System map](01-system-map.svg)

### API gateway

Middleware order for login and task creation, where each early exit returns, and how
every limit falls back to a local bucket when Redis fails.

![API gateway pipeline](02-api-gateway.svg)

### Coordinator loops

Every loop in the coordinator process with what it reads, what it writes and how often it
runs. The bracket marks the loops the backpressure gate can pause.

![Coordinator loops](04-coordinator-loops.svg)

### RabbitMQ queues

Producers, consumers and the quorum arguments of each queue.

![Queue topology](06-queue-topology.svg)

### Worker

The slots inside one worker process and the claim → lease → run → outcome flow for one
message.

![Worker internals](08-worker.svg)

### HA lab

The three-node layout across `ap-south-1a/b/c` used for test-7, test-8 and test-9.
Roles move on failover; this is one possible state.

![HA lab topology](13-ha-lab.svg)

## How a request is processed

### Creating a task

`POST /api/v1/tasks` ends in one PostgreSQL transaction; RabbitMQ is not called.

![Create-task sequence](03-create-task.svg)

### Outbox routing

Which writer produces each outbox event, and where the relay sends it.

![Outbox routing](05-outbox-routing.svg)

### One run, end to end

One execution slot from timer row to applied result and the next scheduled run.

![End-to-end run](07-end-to-end-run.svg)

### Failure paths

A failing command, a worker that dies mid-run, and a lost wakeup.

![Failure paths](09-failure-paths.svg)

### State machines

`tasks.status` and `task_executions.status`.

![State machines](10-state-machines.svg)

### Duplicate guards

Where each kind of repeat is absorbed.

![Duplicate guards](11-duplicate-guards.svg)

### Backpressure

What the coordinator samples and which loops pause.

![Backpressure](12-backpressure.svg)
