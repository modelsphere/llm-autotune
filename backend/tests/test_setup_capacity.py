"""Draft setup and scheduling exercise the same two-card Kubernetes grant."""

import time

import pytest

from app.db.models import Cluster, Node
from tests.test_workspaces import _ticks, _workspace, stack  # noqa: F401


def capacity(factory, supervisor, free, *, quota=3, node_max=4, issue=None):
    with factory() as session:
        cluster = session.get(Cluster, 1)
        cluster.driver = "k8s"
        cluster.workload_kind = "llmservice"
        node = session.get(Node, 1)
        node.gpu_count = quota
        node.node_gpu_max = node_max
        node.gpu_free = free
        node.capacity_issue = issue
        session.commit()
    supervisor._capacity_checked_at = time.monotonic()


async def draft(stack):  # noqa: F811
    http, supervisor, _, configs = stack
    parent = await _workspace(http, configs)
    response = await http.post("/workspaces", json={
        "target": {"id": parent["target"]["id"]},
        "agent": {"kind": "minimal"},
        "search": {"start": {"command": {
            "text": "sglang serve --model-path /models/qwen --tp-size 2", "image": "dummy:v1",
        }}},
        "grant": {"pool": "test", "cards_per_node": 2, "hours": 1},
    })
    assert response.status_code == 201, response.text
    path = "/workspaces/" + response.json()["id"]
    _ticks(supervisor, 1)
    steps = (await http.get(path + "/setup")).json()["steps"]
    assert steps[-1]["step"] == "preflight"
    return path, steps[-1]


@pytest.mark.parametrize("cached", [0, 1])
async def test_busy_k8s_draft_queues_then_waits_for_live_capacity(stack, cached):  # noqa: F811
    http, supervisor, factory, _ = stack
    capacity(factory, supervisor, cached)
    live, calls = 1, []

    def probe(*args, **kwargs):
        calls.append(live)
        return {
            "supported": True, "node_count": 1, "nodes": [{"gpu_count": 4}],
            "gpu_free": live, "gpu_count": 3, "node_gpu_max": 4, "gpu_type": "H100",
        }

    supervisor._driver_for = lambda *_: supervisor.driver
    supervisor.driver.probe_capacity = probe
    supervisor.driver.model_presence = lambda *a, **kw: [{"present": True, "node": "n", "cards": 4}]
    path, step = await draft(stack)
    assert step["status"] == "done", step
    # The explicit pool preflight still reports current availability.
    check = await http.post("/pools/1/preflight", json={"min_cards": 2})
    assert check.status_code == 200 and not check.json()["ok"]
    assert not calls
    confirmed = await http.post(path + "/confirm", json={})
    assert confirmed.status_code == 200, confirmed.text
    _ticks(supervisor, 1)
    assert calls == [1] and (await http.get(path)).json()["status"] == "waiting"
    live = 2
    _ticks(supervisor, 1)
    assert calls == [1, 2] and (await http.get(path)).json()["status"] == "running"


@pytest.mark.parametrize("options", [
    dict(free=0, quota=1), dict(free=1, node_max=1),
    dict(free=None), dict(free=2, issue="unreachable"),
])
async def test_setup_keeps_capacity_and_health_failures(stack, options):  # noqa: F811
    _, supervisor, factory, _ = stack
    capacity(factory, supervisor, **options)
    _, step = await draft(stack)
    assert step["status"] == "failed", step
