"""Engine submission consults the live node pool before creating cluster objects."""

import pytest

from app.control.launch.base import LaunchDeferred, WaitingFor
from tests import test_k8s_driver as k8s
from tests import test_llmservice_driver as llmsvc

POOL = "compute.rise.io/pool=system-whole-card"
GPU = "nvidia.com/gpu"


def node(name, cards, resource=GPU):
    return {
        "metadata": {"name": name, "labels": {"kubernetes.io/hostname": name}},
        "status": {"conditions": [{"type": "Ready", "status": "True"}],
                   "allocatable": {resource: str(cards)}},
    }


@pytest.mark.parametrize("kind", ["deployment", "custom"])
def test_no_objects_until_one_matching_node_fits(kind):
    driver = k8s._driver(k8s._clone(k8s_workload_kind=kind, k8s_node_selector="pool=default"))
    api = driver.api
    spec = k8s._spec()
    spec.machine.node_selector = POOL
    api.nodes = [node("a", 4), node("b", 4)]
    pods = [{"spec": {"nodeName": name, "containers": [
        {"resources": {"requests": {GPU: 2}}}
    ]}} for name in ("a", "b")]
    api.list_cluster_pods = lambda: pods
    original_list = api.list

    def list_resources(resource, label_selector=""):
        if resource == "nodes":
            assert label_selector == POOL
        return original_list(resource, label_selector)

    api.list = list_resources
    with pytest.raises(LaunchDeferred, match="at most 2 free on one node") as exc:
        driver.launch_nodes(spec)
    assert exc.value.waiting_for == WaitingFor.CARDS
    assert not api.applied
    pods.pop()
    driver.launch_nodes(spec)
    assert api.applied
    # Worker restart after apply: the existing engine can occupy those cards.
    api.nodes.clear()
    driver.launch_nodes(spec)


def test_llmservice_checks_composed_pool_and_request_before_port_and_files():
    resource = "huawei.com/Ascend910B4-1"
    driver, api = llmsvc._driver(
        k8s_site_values='{"nodeSelector":{"compute.rise.io/pool":"system-whole-card"}}',
        k8s_gpu_request_resource=resource, k8s_service_nodeport=31080, k8s_endpoint="nodeport",
    )
    api.nodes = [node("a", 1, resource), node("b", 8, resource)]
    api.list_cluster_pods = lambda: []
    spec = llmsvc._spec(allowed_nodes=["a", "c"], files={"test.txt": "value"})
    with pytest.raises(LaunchDeferred) as exc:
        driver.launch_nodes(spec)
    assert POOL in str(exc.value) and f"need 2 x {resource}" in str(exc.value)
    assert not api.applied
    api.nodes[0] = node("a", 2, resource)
    driver.launch_nodes(spec)
    assert any(obj["kind"] == "LLMService" for obj in api.applied)


def test_unknown_pod_occupancy_keeps_namespace_scoped_install_working():
    driver = k8s._driver(k8s._clone(k8s_node_selector=POOL))
    driver.api.nodes = [node("a", 4)]
    # This transport has no implementation of the cluster-wide pod read.
    driver.launch_nodes(k8s._spec())
    assert driver.api.applied


def test_hami_whole_cards_must_be_free_in_the_named_pool_on_one_node():
    from app.control.launch.k8s_api import HAMI_DEVICES

    pool = "hami-4pd-wrb9j"
    resource = "huawei.com/Ascend910B4-1"
    driver, api = llmsvc._driver(
        k8s_gpu_request_resource=resource,
        k8s_node_selector="node.kubernetes.io/npu.chip.name=910B4-1",
        k8s_pod_labels=f"compute.rise.io/pool={pool}",
        k8s_pod_annotations=f"hami.io/resource-pool={pool},hami.io/compute-mode=whole",
        k8s_scheduler_name="hami-scheduler",
    )
    spec = llmsvc._spec(engine_args={"tp": 8})
    api.nodes = [node("a", 16, resource), node("b", 8, resource)]

    def device(host, owner):
        return {"spec": {"identity": {"nodeName": host}, "poolRef": {"name": owner}},
                "status": {"healthy": True, "discovered": True}}

    devices = ([device("a", pool) for _ in range(8)] +
               [device("b", pool) for _ in range(4)] +
               [device("a", "other-pool") for _ in range(8)])
    devices[0]["status"]["allocations"] = [{"state": "Reserved"}]
    original_list = api.list
    api.list = lambda kind, label_selector="": (
        devices if kind == HAMI_DEVICES else original_list(kind, label_selector)
    )
    with pytest.raises(LaunchDeferred, match=f"HAMi pool {pool}.*at most 7 free"):
        driver.launch_nodes(spec)
    assert not api.applied
    devices[0]["status"]["allocations"] = []
    driver.launch_nodes(spec)
    assert [obj["kind"] for obj in api.applied] == ["LLMService"]


def test_supervisor_keeps_run_pending_then_submits_after_capacity_returns():
    from sqlalchemy import select

    from app.db.models import Machine, Run, RunStatus
    from tests.test_queue_tickets import _campaign, _supervisor

    supervisor, factory = _supervisor()
    driver = k8s._driver(k8s._clone(k8s_workload_kind="deployment"))
    supervisor.driver.launch = driver.launch
    driver.api.nodes = [node("a", 8)]
    pods = [{"spec": {"nodeName": "a", "containers": [{"resources": {"limits": {GPU: 8}}}]}}]
    driver.api.list_cluster_pods = lambda: pods
    with factory() as session:
        session.get(Machine, 1).node_selector = POOL
        _campaign(session, 2, "gpu-01")
        session.commit()
    supervisor.tick()
    with factory() as session:
        run = session.scalars(select(Run).where(Run.campaign_id == 2)).one()
        assert run.status == RunStatus.PENDING and run.waiting_for == WaitingFor.CARDS
        assert POOL in run.waiting_reason and "need 2" in run.waiting_reason
        run_id = run.id
    assert not driver.api.applied
    pods.clear()
    supervisor.tick()
    with factory() as session:
        run = session.get(Run, run_id)
        assert run.status == RunStatus.LAUNCHING and run.waiting_reason == ""
    assert [obj["kind"] for obj in driver.api.applied] == ["Deployment", "Service"]
