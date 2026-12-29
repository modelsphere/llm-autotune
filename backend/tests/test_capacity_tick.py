"""Capacity failures block only their own node and only during the current tick."""

from datetime import UTC, datetime, timedelta

import pytest

from app.control.orchestrator import allocations
from app.db.models import Allocation, Job, Node, NodeState
from tests.test_jobs import _job, _stack
from tests.test_k8s_driver import _clone, _driver


def _queued(*, second=False):
    sup, factory = _stack()
    with factory.begin() as session:
        node = session.get(Node, 1)
        node.pool.cluster.driver = "k8s"
        node.node_selector = "kubernetes.io/hostname=offline"
        node.gpu_free = 8
        node.capacity_checked_at = datetime.now(UTC) - timedelta(days=1)
        if second:
            session.add(Node(
                pool=node.pool, id=2, name="online", host="10.0.0.2", gpu_count=8,
                node_selector="kubernetes.io/hostname=online", state=NodeState.AVAILABLE.value,
            ))
            session.flush()
        row = allocations.request_allocation(
            session, node_ids=[1, 2] if second else [1], cards=4, minutes=60,
        )
    return sup, factory, row.id


def test_unreachable_selector_does_not_repeat_node_and_quota_reads_for_admission():
    sup, factory, aid = _queued(second=True)
    reads = []

    class Offline:
        def list(self, resource, label_selector=""):
            reads.append(resource)
            raise TimeoutError("simulated dead server")

    offline = _driver(_clone(k8s_api_mode="kubectl"), Offline())
    live = sup.driver.probe_capacity

    def probe(info):
        if info.name == "node-1":
            return offline.probe_capacity(info)
        reads.append("online")
        return live(info)

    sup.driver.probe_capacity = probe
    sup.tick()
    assert reads.count("nodes") == reads.count("resourcequotas") == 1, reads
    assert reads.count("online") == 2  # inventory and admission, same cluster as the failure
    with factory() as session:
        node = session.get(Node, 1)
        assert node.capacity_issue == "unreachable" and node.gpu_free is None
        assert session.get(Allocation, aid).held_cards == {"online": [0, 1, 2, 3]}


@pytest.mark.parametrize("failure", ["timeout", "tls", "unknown_pods"])
def test_failed_capacity_does_not_reuse_stale_free_cards_and_recovers_next_tick(failure):
    sup, factory, aid = _queued()
    calls = []
    available = sup.driver.probe_capacity

    def probe(info):
        calls.append(info.name)
        if len(calls) > 1:
            return available(info)
        if failure == "timeout":
            raise TimeoutError()
        if failure == "tls":
            return {"supported": False, "capacity_issue": "tls"}
        return {**available(info), "gpu_free": None}

    sup.driver.probe_capacity = probe
    sup.tick()
    assert calls == ["node-1"]
    with factory() as session:
        assert session.get(Node, 1).gpu_free is None
        row = session.get(Allocation, aid)
        assert row.status == "waiting" and not row.held_cards
        assert row.annotations["placement_blockers"]["node-1"]
    sup.tick()  # no periodic refresh due, but a fresh admission probe can recover
    assert calls == ["node-1", "node-1"]
    with factory() as session:
        assert session.get(Allocation, aid).status == "held"


def test_inventory_success_cannot_replace_admission_or_authorize_a_later_job():
    sup, factory, aid = _queued()
    jid = _job(factory)
    calls = []
    available = sup.driver.probe_capacity

    def probe(info):
        calls.append(info.name)
        if len(calls) == 2:
            raise TimeoutError("admission failed after successful inventory")
        return available(info)

    sup.driver.probe_capacity = probe
    sup.tick()
    assert calls == ["node-1", "node-1"]
    with factory() as session:
        assert session.get(Node, 1).gpu_free is None
        assert session.get(Allocation, aid).status == "waiting"
        assert session.get(Job, jid).status == "queued"


def test_live_inventory_and_busy_admission_are_both_rechecked_for_later_requests():
    sup, factory, aid = _queued()
    with factory.begin() as session:
        later = allocations.request_allocation(session, node_ids=[1], cards=2, minutes=60)
    free = iter([8, 0, 2])
    reads = []
    available = sup.driver.probe_capacity

    def probe(info):
        reads.append(next(free))
        return {**available(info), "gpu_free": reads[-1]}

    sup.driver.probe_capacity = probe
    sup.tick()
    assert reads == [8, 0, 2]
    with factory() as session:
        assert session.get(Allocation, aid).status == "waiting"
        assert session.get(Allocation, later.id).status == "held"
