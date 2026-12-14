# Queue topology consistency

The API (`api-gateway/src/queue.ts`), the coordinator
(`coordinator/internal/queue/topology.py`) and the worker
(`worker/rabbit_topology.py`) each declare the RabbitMQ exchange, queues and
binding. Quorum queue arguments are fixed when a queue is first declared, and a
service that declares the same queue with different arguments fails with
`PRECONDITION_FAILED`, so the three copies must stay identical.

`expected-topology.json` is the shared definition for both `classic` and
`quorum` mode. Two tests compare each implementation with it:

```bash
# coordinator and worker (and a textual check of the API constants)
python -m pytest tests/topology -q

# API declarations, recorded with a fake channel
cd api-gateway && npx vitest run tests/topology.test.ts
```

To change a TTL or delivery limit, change all three implementations and this
JSON file in the same commit, then drain and recreate the affected queues.
