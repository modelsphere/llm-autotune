"""Capacity failures block only their own node and only during the current tick."""

import time
from datetime import UTC, datetime, timedelta
from threading import Event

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


def test_unreachable_selector_does_not_use_quota_or_repeat_node_reads_for_admission():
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
    assert reads.count("nodes") == 1 and "resourcequotas" not in reads, reads
    assert reads.count("online") == 2  # inventory and admission, same cluster as the failure
    with factory() as session:
        node = session.get(Node, 1)
        assert node.capacity_issue == "unreachable" and node.gpu_free is None
        assert session.get(Allocation, aid).held_cards == {"online": [0, 1, 2, 3]}


@pytest.mark.parametrize("failed_read", ["nodes", "pods", "resourcequotas"])
def test_quota_cannot_hide_a_failed_read_or_grant_stale_cards(failed_read):
    from tests.test_pool_capacity_gate import node

    sup, factory, aid = _queued()
    key = "requests.nvidia.com/gpu"
    healthy = False

    class Cluster:
        def list(self, resource, label_selector=""):
            if not healthy and resource == failed_read:
                raise TimeoutError("slow cluster")
            if resource == "resourcequotas":
                return [{"status": {"hard": {key: "4"}, "used": {key: "0"}}}]
            return [node("offline", 8)]

        def list_cluster_pods(self):
            if not healthy and failed_read == "pods":
                raise TimeoutError("slow cluster")
            return []

    sup.driver.probe_capacity = _driver(_clone(), Cluster()).probe_capacity
    sup.tick()
    with factory() as session:
        machine = session.get(Node, 1)
        assert machine.gpu_free is None and machine.capacity_issue == "unreachable"
        if failed_read != "nodes":
            assert machine.node_gpu_total == 8
        assert session.get(Allocation, aid).status == "waiting"
    healthy = True
    sup.tick()
    with factory() as session:
        assert session.get(Allocation, aid).status == "held"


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


def test_blocked_inventory_resumes_at_tail_and_never_admits_a_late_result():
    sup, factory, aid = _queued(second=True)
    sup._capacity_deadline = lambda: time.monotonic() + 0.2
    release = Event()
    calls = []
    available = sup.driver.probe_capacity

    def probe(info):
        calls.append(info.name)
        if info.name == "node-1":
            release.wait(10)
            return available(info)
        return {**available(info), "gpu_free": 0}

    sup.driver.probe_capacity = probe
    try:
        sup.tick()
        assert calls == ["node-1", "online"]  # admission still probes the healthy node
        sup.tick()
        # Inventory resumes with online. The pending read is neither repeated nor trusted.
        assert calls == ["node-1", "online", "online", "online"]
        with factory() as session:
            assert session.get(Allocation, aid).status == "waiting"
            assert session.get(Node, 1).gpu_free is None
    finally:
        release.set()
    assert sup._capacity_reads[1].result(timeout=2)["gpu_free"] == 8
    sup.driver.probe_capacity = lambda info: {**available(info), "gpu_free": 0}
    sup.tick()
    with factory() as session:
        assert session.get(Allocation, aid).status == "waiting"
        assert session.get(Node, 1).gpu_free == 0


def test_admission_skips_slow_prefix_and_never_reuses_free_cards_on_deferred_nodes():
    sup, factory, aid = _queued(second=True)
    # Inventory is not due, so these calls are all from admission.
    sup._capacity_checked_at = time.monotonic()
    sup._capacity_deadline = lambda: time.monotonic() + 0.2
    with factory.begin() as session:
        node = session.get(Node, 2)
        node.gpu_free = 8
        session.add(Node(
            pool=node.pool, id=3, name="slow", host="10.0.0.3", gpu_count=8, gpu_free=8,
            node_selector="kubernetes.io/hostname=slow", state=NodeState.AVAILABLE.value,
        ))
        session.get(Allocation, aid).node_ids = [1, 3, 2]

    release = Event()
    calls = []
    available = sup.driver.probe_capacity

    def probe(info):
        calls.append(info.name)
        if info.name != "online":
            release.wait(10)
        return available(info)

    sup.driver.probe_capacity = probe
    try:
        for expected in (["node-1"], ["node-1", "slow"]):
            sup.tick()
            assert calls == expected
            with factory() as session:
                assert session.get(Allocation, aid).status == "waiting"
        sup.tick()
        assert calls == ["node-1", "slow", "online"]
        with factory() as session:
            assert session.get(Allocation, aid).held_cards == {"online": [0, 1, 2, 3]}
    finally:
        release.set()


def test_exclusive_holder_defers_queued_weight_probes_until_release():
    sup, factory, owner = _queued()
    probes = []
    present = False

    def model_presence(info, *, image, model_path):
        probes.append((info.name, image, model_path))
        return [{"present": present}]

    sup.driver.model_presence = model_presence
    with factory.begin() as session:
        row = session.get(Allocation, owner)
        row.cards = 1
        waiter = allocations.request_allocation(
            session, node_ids=[1], cards=1, minutes=30,
            annotations={"model_path": "/weights", "image": "engine"},
        )
    for _ in range(3):
        sup.tick()
    with factory.begin() as session:
        held = session.get(Allocation, owner)
        queued = session.get(Allocation, waiter.id)
        assert held.held_cards == {"node-1": [0]} and queued.status == "waiting"
        assert probes == []
        assert queued.annotations["placement_blockers"] == {"node-1": allocations.EXCLUSIVE}
        allocations.release_allocation(session, held)

    sup.tick()
    assert probes == [("node-1", "engine", "/weights")]
    with factory() as session:
        queued = session.get(Allocation, waiter.id)
        assert queued.status == "waiting" and not queued.held_cards
        assert "not found" in queued.annotations["placement_blockers"]["node-1"]
    present = True
    sup.tick()
    assert len(probes) == 2
    with factory() as session:
        assert session.get(Allocation, waiter.id).held_cards == {"node-1": [0]}


def test_weight_probe_stops_after_first_usable_node():
    sup, factory, aid = _queued(second=True)
    probes = []

    def model_presence(info, **kwargs):
        probes.append(info.name)
        return [{"present": True}]

    sup.driver.model_presence = model_presence
    with factory.begin() as session:
        session.get(Allocation, aid).annotations = {"model_path": "/weights"}
    sup.tick()
    with factory() as session:
        assert session.get(Allocation, aid).held_cards == {"node-1": [0, 1, 2, 3]}
    assert probes == ["node-1"]


def test_dynamic_gang_can_replace_a_member_missing_weights():
    sup, factory = _stack()
    with factory.begin() as session:
        pool = session.get(Node, 1).pool
        for i in (2, 3):
            session.add(Node(
                pool=pool, name=f"node-{i}", host=f"10.0.0.{i}", gpu_count=8,
                state=NodeState.AVAILABLE.value,
            ))
        session.flush()
        row = allocations.request_allocation(
            session, pool_id=pool.id, nodes_count=2, cards=1, minutes=30,
            annotations={"model_path": "/weights"},
        )
    sup.driver.model_presence = lambda info, **kw: [{"present": info.name != "node-1"}]
    sup.tick()
    with factory() as session:
        assert session.get(Allocation, row.id).held_cards == {"node-2": [0], "node-3": [0]}
