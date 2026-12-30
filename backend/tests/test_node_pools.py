"""A k8s machine can be a pool of nodes: a GPU type rather than one hostname.

The cluster decides where each pod goes and whether it waits; the platform
only budgets how many cards a session uses at once, refuses what no node could
ever hold, and says plainly when a run is waiting for cards rather than
starting. These pin that division of labour.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.control.launch.base import DeploymentState, MachineInfo
from app.control.launch.k8s_api import K8sForbidden
from app.db.models import (
    Cluster,
    Event,
    Node,
    Policy,
    Pool,
    Run,
    RunStatus,
)
from app.hardware import is_node_pool
from tests.resources import resource_pool
from tests.test_k8s_driver import FakeK8sApi, _clone, _driver
from tests.test_lease_api import client  # noqa: F401
from tests.test_supervisor import FakeDriver, PassEvaluator, make_supervisor

POOL = "nvidia.com/gpu.product=NVIDIA-H800"


# -- what a pool is -------------------------------------------------------------


def test_a_pool_is_a_k8s_machine_not_pinned_to_one_host():
    assert is_node_pool(MachineInfo(name="p", host="", driver="k8s", node_selector=POOL))
    assert is_node_pool(MachineInfo(name="p", host="", driver="k8s", node_selector=""))
    assert not is_node_pool(MachineInfo(
        name="n", host="", driver="k8s",
        node_selector=f"kubernetes.io/hostname=gpu-b,{POOL}",
    ))
    assert not is_node_pool(MachineInfo(name="b", host="10.0.0.1", driver="ssh_docker"))


# -- free cards, read from the cluster --------------------------------------------


def _node(name: str, gpus: int, *, ready: bool = True, cordoned: bool = False) -> dict:
    return {
        "metadata": {"name": name, "labels": {"nvidia.com/gpu.product": "NVIDIA-H800"}},
        "spec": {"unschedulable": True} if cordoned else {},
        "status": {
            "allocatable": {"nvidia.com/gpu": str(gpus)},
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
    }


def _pod(node: str, gpus: int) -> dict:
    return {"spec": {"nodeName": node, "containers": [
        {"resources": {"limits": {"nvidia.com/gpu": str(gpus)}}}]}}


class _ClusterApi(FakeK8sApi):
    cluster_pods: list[dict] | None = None

    def list_cluster_pods(self):
        if self.cluster_pods is None:
            raise K8sForbidden("forbidden")
        return list(self.cluster_pods)


def test_the_probe_counts_free_cards_on_nodes_that_take_pods():
    settings = _clone(k8s_api_mode="kubectl")
    api = _ClusterApi(settings)
    api.nodes = [_node("gpu-a", 8), _node("gpu-b", 8), _node("gpu-c", 7, cordoned=True)]
    # Other teams' pods, in any namespace: 8 on gpu-a, 3 on gpu-b.
    api.cluster_pods = [_pod("gpu-a", 8), _pod("gpu-b", 2), _pod("gpu-b", 1)]
    probe = _driver(settings, api).probe_capacity(
        MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)
    )
    assert probe["gpu_count"] == 16  # the nodes that take pods; cordoned gpu-c is not capacity
    assert probe["gpu_free"] == 5    # 0 on gpu-a, 5 on gpu-b, none on the cordoned gpu-c
    assert probe["node_gpu_max"] == 8
    assert probe["node_count"] == 3
    assert probe["gpu_types"] == ["H800"]

    # Without a cluster-wide read of pods, free is unknown, not zero.
    api.cluster_pods = None
    probe = _driver(settings, api).probe_capacity(
        MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)
    )
    assert probe["gpu_free"] is None
    assert any("free cards are unknown" in w for w in probe["warnings"])


def test_terminating_pod_still_holds_its_peak_init_and_sidecar_request():
    api = _ClusterApi(_clone())
    api.nodes = [_node("gpu-a", 8)]
    pod = _pod("gpu-a", 1)
    pod["metadata"] = {"deletionTimestamp": "2026-12-30T00:00:00Z"}
    pod["spec"]["initContainers"] = [
        {"restartPolicy": "Always", "resources": {"requests": {"nvidia.com/gpu": 2}}},
        {"resources": {"requests": {"nvidia.com/gpu": 4}}},
    ]
    api.cluster_pods = [pod]
    probe = _driver(api.settings, api).probe_capacity(
        MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)
    )
    assert probe["nodes"][0]["gpu_used"] == 6 and probe["gpu_free"] == 2


def test_a_node_cordoned_for_us_counts_when_our_pods_tolerate_the_cordon():
    """An admin cordons GPU nodes to keep everything else off them, for this
    platform to use. With the cordon's toleration on the cluster, our pods
    schedule there, so the node's cards are free cards, not none."""
    settings = _clone(k8s_api_mode="kubectl",
                      k8s_tolerations="node.kubernetes.io/unschedulable:NoSchedule")
    api = _ClusterApi(settings)
    api.nodes = [_node("gpu-a", 8, cordoned=True), _node("gpu-b", 8, cordoned=True)]
    api.cluster_pods = [_pod("gpu-b", 2)]
    probe = _driver(settings, api).probe_capacity(
        MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)
    )
    assert probe["gpu_free"] == 14 and probe["node_gpu_max"] == 8

    without = _clone(k8s_api_mode="kubectl")
    api = _ClusterApi(without)
    api.nodes = [_node("gpu-a", 8, cordoned=True)]
    api.cluster_pods = []
    probe = _driver(without, api).probe_capacity(
        MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)
    )
    assert probe["gpu_free"] == 0, "a cordon we do not tolerate keeps our pods off"
    # ...and says why, rather than leaving a bare 0.
    assert any("gpu-a is cordoned" in w and "node.kubernetes.io/unschedulable:NoSchedule" in w
               for w in probe["warnings"])


# -- sessions on a pool -------------------------------------------------------------


async def _make_pool(
    http, driver, *, node_gpu_max: int = 8, gpus_in_container: bool = False
) -> None:
    driver.name = "k8s"  # the supervisor hands k8s machines to this fake
    async with http.db() as session:
        # Delegated-only, as the API registers a policy by default.
        (await session.get(Policy, 1)).gpus_in_container = gpus_in_container
        machine = await session.get(Node, 1)
        machine.pool.cluster.driver = "k8s"
        machine.node_selector = POOL
        machine.gpu_count = 24
        machine.node_count = 3
        machine.node_gpu_max = node_gpu_max
        await session.commit()


# -- waiting is the cluster's answer, read early ------------------------------------


class _QueuedDriver(FakeDriver):
    """A pod the cluster has not placed: pulling, with the scheduler's reason."""

    def __init__(self, reason):
        super().__init__()
        self.reason = reason
        self.placed = False

    def state(self, handle):
        if handle.container_name in self._gone:
            return DeploymentState.GONE
        return DeploymentState.READY if self.placed else DeploymentState.STARTING

    def startup_status(self, handle):
        return {"phase": "pulling", "running_since": None}

    def failure_reason(self, handle):
        return None if self.placed else self.reason


def _age_run(factory, minutes: float) -> None:
    with factory() as session:
        run = session.scalars(select(Run)).first()
        run.started_at = datetime.now(UTC) - timedelta(minutes=minutes)
        session.commit()


def test_a_run_waiting_for_cards_says_so_at_once_and_never_times_out():
    supervisor, factory = make_supervisor(bench=PassEvaluator(polls_until_done=50))
    supervisor.driver = _QueuedDriver(
        ("unschedulable", "0/9 nodes are available: 3 Insufficient nvidia.com/gpu")
    )
    supervisor.tick()  # launched
    _age_run(factory, 1)
    supervisor.tick()
    with factory() as session:
        run = session.scalars(select(Run)).first()
        assert run.waiting_since is not None  # a minute in, not 45
        assert run.status == RunStatus.WAITING_READY.value

    # Hours later it is still waiting, not failed: the cluster is just full.
    _age_run(factory, 600)
    supervisor.tick()
    with factory() as session:
        run = session.scalars(select(Run)).first()
        assert run.status == RunStatus.WAITING_READY.value

    # Cards free up: the run starts now, and its clocks with it.
    supervisor.driver.placed = True
    supervisor.tick()
    with factory() as session:
        run = session.scalars(select(Run)).first()
        assert run.waiting_since is None
        started = run.started_at.replace(tzinfo=UTC)
        assert datetime.now(UTC) - started < timedelta(minutes=1)
        assert session.scalars(select(Event).where(Event.kind == "run_placed")).first()


def test_a_run_no_node_could_hold_fails_at_once():
    supervisor, factory = make_supervisor()
    supervisor.driver = _QueuedDriver(
        ("unplaceable", "pod asks for 16 x nvidia.com/gpu but the largest node has 8")
    )
    supervisor.tick()
    _age_run(factory, 1)
    supervisor.tick()
    with factory() as session:
        run = session.scalars(select(Run)).first()
        assert run.status == RunStatus.FAILED.value
        assert run.failure_class == "unplaceable"
        assert "largest node has 8" in run.error


# -- a pool is one card type --------------------------------------------------------


async def test_a_pool_spanning_two_card_types_cannot_be_leased(client, monkeypatch):  # noqa: F811
    import app.api.v1.nodes as launch

    class _Mixed:
        def probe_capacity(self, machine):
            return {"supported": True, "node_count": 2, "gpu_count": 16, "gpu_type": "",
                    "gpu_types": ["A100", "H800"], "node_gpu_max": 8, "gpu_free": 4,
                    "warnings": []}

    monkeypatch.setattr(launch, "get_driver", lambda name, **kw: _Mixed())
    async with client.db() as session:
        session.add(
            Node(
                pool=resource_pool("H800", driver="k8s", name="gpus"),
                name="gpus",
                host="",
                node_selector="nvidia.com/gpu.present=true",
                gpu_count=16,
            )
        )
        await session.commit()
    response = await client.post("/api/v1/nodes/gpus/lease")
    assert response.status_code == 409
    assert "different GPU types (A100, H800)" in response.json()["error"]["message"]

    # One type: leased, with what the cluster said recorded on the machine.
    async with client.db() as session:
        machine = (await session.execute(select(Node))).scalars().one()
        machine.node_selector = POOL
        await session.commit()
    _Mixed.probe_capacity = lambda self, machine: {
        "supported": True, "node_count": 2, "gpu_count": 16, "gpu_type": "H800",
        "gpu_types": ["H800"], "node_gpu_max": 8, "gpu_free": 5, "warnings": []}
    assert (await client.post("/api/v1/nodes/gpus/lease")).status_code == 200
    async with client.db() as session:
        machine = (await session.execute(select(Node))).scalars().one()
    assert (machine.node_count, machine.node_gpu_max, machine.gpu_free) == (2, 8, 5)


class _NoNodesApi(FakeK8sApi):
    quotas: list[dict] = []

    def list(self, resource, label_selector=""):
        if resource == "nodes":
            raise K8sForbidden("nodes is forbidden")
        if resource == "resourcequotas":
            return list(self.quotas)
        return super().list(resource, label_selector)


def test_without_node_access_the_namespace_quota_is_the_capacity():
    from app.hardware import record_capacity

    settings = _clone(k8s_api_mode="kubectl")
    api = _NoNodesApi(settings)
    api.quotas = [{"status": {"hard": {"requests.nvidia.com/gpu": "16", "pods": "50"},
                              "used": {"requests.nvidia.com/gpu": "6"}}}]
    machine = MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)
    probe = _driver(settings, api).probe_capacity(machine)
    assert probe["gpu_count"] == 16 and probe["gpu_free"] == 10
    # Node sizes are unknown: the node-fit check lets every pod through.
    assert probe["node_gpu_max"] == 0
    assert any("namespace's GPU quota" in w for w in probe["warnings"])
    row = Node(pool=resource_pool(driver="k8s", name='pool'), name="pool", host="",  gpu_count=0)
    assert record_capacity(row, probe) and row.gpu_count == 16

    # No quota either: nothing to go by, and the row is left alone.
    api.quotas = []
    probe = _driver(settings, api).probe_capacity(machine)
    assert probe["gpu_count"] == 0 and not record_capacity(row, probe)
    assert row.gpu_count == 16


class _QuotaApi(FakeK8sApi):
    quotas: list[dict] = []

    def list(self, resource, label_selector=""):
        if resource == "resourcequotas":
            return list(self.quotas)
        return super().list(resource, label_selector)


def test_the_namespace_quota_caps_a_pool_bigger_than_it():
    settings = _clone(k8s_api_mode="kubectl")
    api = _QuotaApi(settings)
    api.nodes = [_node("gpu-a", 8), _node("gpu-b", 8)]
    api.quotas = [{"status": {"hard": {"requests.nvidia.com/gpu": "12"},
                              "used": {"requests.nvidia.com/gpu": "10"}}}]
    probe = _driver(settings, api).probe_capacity(
        MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)
    )
    assert probe["gpu_count"] == 12 and probe["gpu_free"] == 2
    assert probe["node_gpu_max"] == 8 and probe["node_count"] == 2
    assert any("quota (12 of 16" in w for w in probe["warnings"])


@pytest.mark.parametrize("hard,used", [(8, 8), (12, 11), (2, 3)])
def test_quota_usage_on_other_nodes_limits_the_selected_pool(hard, used):
    settings = _clone(k8s_api_mode="kubectl")
    api = _QuotaApi(settings)
    api.nodes = [_node("gpu-a", 8)]
    api.list_cluster_pods = lambda: [_pod("gpu-b", used)]
    key = "requests.nvidia.com/gpu"
    api.quotas = [{"status": {"hard": {key: hard}, "used": {key: used}}}]
    driver = _driver(settings, api)
    probe = driver.probe_capacity(
        MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)
    )
    assert probe["gpu_free"] == max(0, hard - used)
    assert probe["gpu_count"] == min(8, hard) and probe["nodes"][0]["gpu_free"] == 8
    assert driver._quota_limit() == (hard, used)


def test_denied_pod_read_reports_quota_headroom_separately_and_recovers():
    settings = _clone(k8s_api_mode="kubectl")
    api = _QuotaApi(settings)
    api.nodes = [_node("gpu-a", 8)]
    key = "requests.nvidia.com/gpu"
    api.quotas = [
        {"spec": {"scopes": ["Terminating"]}, "status": {"hard": {key: "0"}}},
        {"status": {"hard": {key: "2"}, "used": {key: "1"}}},
    ]
    driver = _driver(settings, api)
    info = MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)

    def forbidden():
        raise K8sForbidden("forbidden")

    api.list_cluster_pods = forbidden
    probe = driver.probe_capacity(info)
    assert probe["gpu_count"] == 2 and probe["gpu_free"] == 1
    assert probe["nodes"][0]["gpu_free"] is None and probe["quota_free"] == 1
    assert any("quota" in w and "scheduler" in w for w in probe["warnings"])
    api.list_cluster_pods = lambda: [_pod("gpu-a", 8)]
    probe = driver.probe_capacity(info)
    assert probe["gpu_free"] == 0 and probe["quota_free"] == 1


def test_a_machine_with_no_selector_is_the_namespace_quota():
    settings = _clone(k8s_api_mode="kubectl", k8s_node_selector="")
    api = _QuotaApi(settings)
    api.quotas = [{"status": {"hard": {"requests.nvidia.com/gpu": "16"},
                              "used": {"requests.nvidia.com/gpu": "0"}}}]
    probe = _driver(settings, api).probe_capacity(
        MachineInfo(name="ns", host="", driver="k8s", node_selector="")
    )
    assert probe["quota"] and probe["gpu_count"] == 16
    api.quotas = []
    probe = _driver(settings, api).probe_capacity(
        MachineInfo(name="ns", host="", driver="k8s", node_selector="")
    )
    assert probe["gpu_count"] == 0 and "no node selector" in probe["warnings"][0]


async def test_leasing_reads_the_machines_own_cluster(client, monkeypatch):  # noqa: F811
    import app.api.v1.nodes as launch

    asked: list = []

    class _Probe:
        def probe_capacity(self, machine):
            return {"supported": True, "node_count": 1, "gpu_count": 8, "gpu_type": "H800",
                    "gpu_types": ["H800"], "node_gpu_max": 8, "gpu_free": 8, "warnings": []}

    def fake_driver(name, **kw):
        asked.append(kw.get("cluster_id"))
        return _Probe()

    monkeypatch.setattr(launch, "get_driver", fake_driver)
    async with client.db() as session:
        session.add(
            Node(
                pool=Pool(name="test", gpu_type="H800", cluster=Cluster(id=7, name="k8s")),
                name="node",
                host="",
                node_selector="kubernetes.io/hostname=gpu-a",
                gpu_count=8,
            )
        )
        await session.commit()
    assert (await client.post("/api/v1/nodes/node/lease")).status_code == 200
    assert asked == [7]


def test_cordon_inventory_is_display_only_and_recovers_after_toleration():
    from app.hardware import record_capacity

    info = MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)
    row = Node(pool=resource_pool(driver="k8s", name='pool'), name="pool", host="",  gpu_count=8)
    for effect in ("NoExecute", "NoSchedule"):
        settings = _clone(k8s_api_mode="kubectl",
                          k8s_tolerations=f"node.kubernetes.io/unschedulable:{effect}")
        api = _ClusterApi(settings)
        api.nodes = [_node("gpu-a", 8, cordoned=True)]
        api.cluster_pods = []
        assert record_capacity(row, _driver(settings, api).probe_capacity(info))
        assert row.node_gpu_total == 8
        if effect == "NoExecute":
            assert row.capacity_issue == "cordon"
            assert row.gpu_count == row.node_gpu_max == row.gpu_free == 0
        else:
            assert row.capacity_issue is None
            assert row.gpu_count == row.node_gpu_max == row.gpu_free == 8


def test_failed_tls_read_invalidates_free_count_and_recovers():
    from app.hardware import record_capacity

    class BadCertificate(_NoNodesApi):
        def list(self, resource, label_selector=""):
            raise RuntimeError("[SSL: CERTIFICATE_VERIFY_FAILED] private server address")

    settings = _clone(k8s_api_mode="kubectl")
    info = MachineInfo(name="pool", host="", driver="k8s", node_selector=POOL)
    row = Node(
        pool=resource_pool(driver="k8s", name="pool"), name="pool", host="", gpu_count=0, gpu_free=0
    )
    probe = _driver(settings, BadCertificate(settings)).probe_capacity(info)
    assert not record_capacity(row, probe)
    assert row.capacity_issue == "tls" and row.gpu_free is None
    assert row.node_gpu_total is None and row.capacity_checked_at is None
    api = _ClusterApi(settings)
    api.nodes = [_node("gpu-a", 8)]
    api.cluster_pods = [_pod("gpu-a", 2)]
    assert record_capacity(row, _driver(settings, api).probe_capacity(info))
    assert row.capacity_issue is None and row.gpu_free == 6


def test_preflight_dates_the_capacity_reading_it_used_without_reprobing(monkeypatch):
    from app.control import pools

    def unexpected(*args, **kwargs):
        raise AssertionError("capacity preflight must not call a cluster")

    monkeypatch.setattr(pools, "get_driver", unexpected)
    checked = datetime.now(UTC) - timedelta(minutes=1)
    node = Node(
        id=1, pool_id=1, pool=resource_pool(driver="k8s"), name="one",
        state="available", lease_state="active", gpu_count=1, capacity_checked_at=checked,
    )

    def capacity(**kw):
        result = pools.preflight_pool([node], min_cards=1, **kw)
        return next(c for c in result["nodes"][0]["checks"] if c["key"] == "capacity")

    node.gpu_free = 0
    assert capacity()["status"] == "fail"
    assert capacity()["capacity_checked_at"] == checked.isoformat()
    assert capacity()["gpu_free"] == 0
    assert "per_node_limit" not in capacity()
    assert capacity(allow_busy=True)["status"] == "pass"
    assert "capacity_checked_at" not in capacity(allow_busy=True)
    node.gpu_free = 1
    assert capacity()["status"] == "pass"
    assert capacity()["capacity_checked_at"] == checked.isoformat()
    node.gpu_free = None
    assert capacity()["status"] == "fail"
    assert capacity()["capacity_checked_at"] is None
    assert capacity()["gpu_free"] is None
    node.gpu_free = 1
    node.capacity_issue = "unreachable"
    assert capacity()["status"] == "fail"
    assert capacity()["capacity_checked_at"] is None
    assert capacity()["gpu_free"] is None
    node.pool.cluster.driver = "ssh_docker"
    assert "capacity_checked_at" not in capacity()


@pytest.mark.parametrize("free", [7, 8])
def test_preflight_reports_the_per_node_limit_when_the_snapshot_spans_hosts(free):
    from app.control import pools

    node = Node(
        id=1, pool_id=1, pool=resource_pool(driver="k8s"), name="group",
        node_selector=POOL, state="available", lease_state="active", gpu_count=8,
        node_gpu_max=4, gpu_free=free, capacity_checked_at=datetime.now(UTC),
    )
    result = pools.preflight_pool([node], min_cards=8)
    assert not result["ok"] and not result["choices"]
    check = next(c for c in result["nodes"][0]["checks"] if c["key"] == "capacity")
    assert check["gpu_free"] == free
    assert check["per_node_limit"] == 4
    assert "has 4 available cards, needs 8" in check["detail"]

    assert pools.preflight_pool([node], min_cards=4)["ok"]
    draft = pools.preflight_pool([node], min_cards=8, allow_busy=True)
    assert not draft["ok"]
    assert all("per_node_limit" not in c for c in draft["nodes"][0]["checks"])


def test_pool_preflight_requires_a_recent_timestamp_only_for_free_cards(monkeypatch):
    from app.control import pools
    from app.hardware import CAPACITY_REFRESH_SECONDS

    current = datetime.now(UTC)
    monkeypatch.setattr(pools, "now", lambda: current)
    node = Node(
        id=1, pool_id=1, pool=resource_pool(driver="k8s"), name="one", state="available",
        lease_state="active", gpu_count=8, gpu_free=8, node_gpu_max=4,
    )
    due = current - timedelta(seconds=CAPACITY_REFRESH_SECONDS)
    for checked in (None, current - timedelta(days=1), due):
        node.capacity_checked_at = checked
        result = pools.preflight_pool([node], min_cards=4)
        assert not result["ok"] and not result["choices"]
        check = next(c for c in result["nodes"][0]["checks"] if c["key"] == "capacity")
        assert check["status"] == "fail" and "refresh" in check["detail"]
        assert check["refresh_required"] and check["gpu_free"] is None
        assert "per_node_limit" not in check
        assert check["capacity_checked_at"] == (checked.isoformat() if checked else None)
        assert pools.preflight_pool([node], min_cards=4, allow_busy=True)["ok"]
    # SQLite stores UTC timestamps without an offset.
    node.capacity_checked_at = due.replace(tzinfo=None) + timedelta(seconds=1)
    assert pools.preflight_pool([node], min_cards=4)["ok"]


@pytest.mark.parametrize("timeout", [True, False])
async def test_failed_manual_probe_invalidates_a_recent_reading(
    client, monkeypatch, timeout,  # noqa: F811
):
    from app.api.v1 import nodes

    async with client.db() as db:
        pool = await db.get(Pool, 1)
        pool.cluster.driver = "k8s"
        db.add(Node(
            id=1, pool=pool, name="one", host="", state="available", lease_state="active",
            gpu_count=8, gpu_free=8, capacity_checked_at=datetime.now(UTC),
        ))
        await db.commit()

    class Driver:
        def probe_capacity(self, machine):
            if timeout:
                raise TimeoutError("probe timed out")
            return {"supported": False, "capacity_issue": "unreachable"}

    monkeypatch.setattr(nodes, "get_driver", lambda *a, **kw: Driver())
    response = await client.post("/api/v1/nodes/1/probe-capacity")
    assert response.status_code == (502 if timeout else 200)
    result = (await client.post("/api/v1/pools/1/preflight", json={"min_cards": 4})).json()
    assert not result["ok"] and not result["choices"]
    check = next(c for c in result["nodes"][0]["checks"] if c["key"] == "capacity")
    assert check["status"] == "fail" and "unreachable" in check["detail"]
    assert check["gpu_free"] is None and check["capacity_checked_at"] is None
