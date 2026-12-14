"""The API, coordinator and worker each declare the RabbitMQ topology.

Quorum queue arguments are fixed when a queue is first declared, and a service
that declares the same queue with different arguments fails with
PRECONDITION_FAILED. This test records what the coordinator and the worker
declare, in both modes, and compares it with ``expected-topology.json``. The
API runs the same comparison in ``api-gateway/tests/topology.test.ts``, so all
three copies are checked against one file.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXPECTED = json.loads((Path(__file__).with_name("expected-topology.json")).read_text())

MODULES = {
    "coordinator": ROOT / "coordinator" / "internal" / "queue" / "topology.py",
    "worker": ROOT / "worker" / "rabbit_topology.py",
}


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"topology_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RecordingChannel:
    def __init__(self) -> None:
        self.exchanges: dict[str, dict] = {}
        self.queues: dict[str, dict] = {}
        self.bindings: list[list[str]] = []

    def exchange_declare(self, exchange: str, exchange_type: str, durable: bool) -> None:
        self.exchanges[exchange] = {"type": exchange_type, "durable": durable}

    def queue_declare(self, queue: str, durable: bool, arguments: dict | None = None) -> None:
        self.queues[queue] = {"durable": durable, "arguments": dict(arguments or {})}

    def queue_bind(self, queue: str, exchange: str, routing_key: str) -> None:
        self.bindings.append([queue, exchange, routing_key])

    def snapshot(self) -> dict:
        return {
            "exchanges": self.exchanges,
            "queues": self.queues,
            "bindings": sorted(self.bindings),
        }


@pytest.mark.parametrize("service", sorted(MODULES))
@pytest.mark.parametrize("queue_type", ["classic", "quorum"])
def test_declared_topology_matches_the_shared_definition(service: str, queue_type: str) -> None:
    module = _load(service, MODULES[service])
    channel = RecordingChannel()

    module.declare_scheduler_topology(channel, queue_type)

    expected = EXPECTED[queue_type]
    actual = channel.snapshot()
    assert actual["exchanges"] == expected["exchanges"]
    assert actual["queues"] == expected["queues"]
    assert actual["bindings"] == sorted(expected["bindings"])


@pytest.mark.parametrize("service", sorted(MODULES))
def test_queue_name_constants_match(service: str) -> None:
    module = _load(service, MODULES[service])
    assert {
        name: getattr(module, name) for name in EXPECTED["names"]
    } == EXPECTED["names"]


def test_api_constants_match() -> None:
    """Cheap textual check; the API test compares the full declarations."""
    source = (ROOT / "api-gateway" / "src" / "queue.ts").read_text()
    for name, value in EXPECTED["names"].items():
        assert f"const {name} = '{value}';" in source, name
