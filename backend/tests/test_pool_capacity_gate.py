"""Engine submission consults the live node pool before creating cluster objects."""

import pytest

from app.control.launch.base import LaunchDeferred, WaitingFor
from app.control.launch.k8s_api import K8sForbidden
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


def test_unbound_gpu_pod_blocks_admission_until_it_is_scheduled():
    driver = k8s._driver(k8s._clone(k8s_node_selector=POOL))
    api = driver.api
    api.nodes = [node("a", 4)]
    pods = [{"spec": {"containers": [
        {"resources": {"requests": {GPU: 4}}}
    ]}}]
    api.list_cluster_pods = lambda: pods

    with pytest.raises(LaunchDeferred, match="not yet assigned to a node"):
        driver.launch_nodes(k8s._spec())
    assert not api.applied

    pods[0]["spec"]["nodeName"] = "a"
    with pytest.raises(LaunchDeferred, match="at most 0 free"):
        driver.launch_nodes(k8s._spec())
    assert not api.applied


def test_oversized_unbound_pod_does_not_block_single_card_launch():
    driver = k8s._driver(k8s._clone(k8s_node_selector=POOL))
    driver.api.nodes = [node("a", 8), node("b", 8)]
    driver.api.list_cluster_pods = lambda: [{"spec": {"containers": [
        {"resources": {"requests": {GPU: 16}}}
    ]}}]

    driver.launch_nodes(k8s._spec(engine_args={"tp": 1}, gpu_indices=[0]))
    assert driver.api.applied


def test_namespace_quota_read_failure_defers_submission():
    driver = k8s._driver(k8s._clone(k8s_node_selector=POOL))
    api = driver.api
    api.nodes = [node("a", 8)]
    api.list_cluster_pods = lambda: []
    original_list = api.list

    def list_resources(resource, label_selector=""):
        if resource == "resourcequotas":
            raise RuntimeError("forbidden")
        return original_list(resource, label_selector)

    api.list = list_resources
    with pytest.raises(LaunchDeferred, match="GPU quota is unreadable"):
        driver.launch_nodes(k8s._spec())
    assert not api.applied


def test_namespace_only_launch_rechecks_quota_without_reading_nodes_or_pods():
    driver = k8s._driver(k8s._clone(k8s_node_selector=""))
    key = f"requests.{GPU}"
    status = {"hard": {key: "4"}, "used": {key: "1"}}
    reads = []

    def list_resources(resource, label_selector=""):
        reads.append(resource)
        return [{"status": status}]

    driver.api.list = list_resources
    with pytest.raises(LaunchDeferred, match="quota has 3 free"):
        driver.launch_nodes(k8s._spec())
    assert not driver.api.applied
    status["used"][key] = "0"
    driver.launch_nodes(k8s._spec())
    assert driver.api.applied and reads == ["resourcequotas", "resourcequotas"]


def test_transient_pod_read_error_defers_new_launch_until_recovery():
    driver = k8s._driver(k8s._clone(k8s_node_selector=POOL))
    driver.api.nodes = [node("a", 8)]

    def timeout():
        raise TimeoutError("unavailable")

    driver.api.list_cluster_pods = timeout
    with pytest.raises(LaunchDeferred, match="pod occupancy is unavailable"):
        driver.launch_nodes(k8s._spec())
    assert not driver.api.applied
    driver.api.list_cluster_pods = lambda: []
    driver.launch_nodes(k8s._spec())
    assert driver.api.applied


def test_new_gpu_quota_without_accounted_usage_is_not_an_empty_namespace():
    driver = k8s._driver(k8s._clone(k8s_node_selector=""))
    key = f"requests.{GPU}"
    quota = {"spec": {"hard": {key: "4"}}}
    driver.api.list = lambda kind: [quota]
    spec = k8s._spec()
    for status in ({}, {"hard": {key: "4"}}, {"hard": {key: "4"}, "used": {key: None}}):
        quota["status"] = status
        assert driver.probe_capacity(spec.machine)["gpu_free"] is None
        with pytest.raises(LaunchDeferred, match="GPU quota is unreadable"):
            driver.launch_nodes(spec)
        assert not driver.api.applied
    quota["status"]["used"] = {key: "0"}
    assert driver.probe_capacity(spec.machine)["gpu_free"] == 4
    driver.launch_nodes(spec)
    assert driver.api.applied


@pytest.mark.parametrize("requested,current", [("2", "8"), ("8", "2")])
def test_quota_change_bounds_the_resource_actually_requested_by_llmservice(requested, current):
    resource = "huawei.com/Ascend910B4-1"
    driver, api = llmsvc._driver(k8s_gpu_request_resource=resource, k8s_node_selector=POOL)
    api.nodes = [node("a", 8)]
    api.nodes[0]["status"]["allocatable"][resource] = "8"
    key = f"requests.{resource}"
    quota = {"spec": {"hard": {key: requested}},
             "status": {"hard": {key: current}, "used": {key: "1"}}}
    original = api.list
    api.list = lambda kind, **kw: [quota] if kind == "resourcequotas" else original(kind, **kw)
    api.list_cluster_pods = lambda: []
    spec = llmsvc._spec()
    probe = driver.probe_capacity(spec.machine)
    assert probe["gpu_count"] == 2 and probe["gpu_free"] == 1
    with pytest.raises(LaunchDeferred, match="quota has 1 free"):
        driver.launch_nodes(spec)
    assert not api.applied


@pytest.mark.parametrize("terms", [
    [{"matchFields": [{"key": "metadata.name", "operator": "In", "values": ["selected"]}]}],
    [
        {"matchExpressions": [
            {"key": "kubernetes.io/hostname", "operator": "In", "values": ["other"]},
        ]},
        {"matchExpressions": [
            {"key": "topology.kubernetes.io/zone", "operator": "In", "values": ["zone-a"]},
        ]},
    ],
])
def test_unbound_pod_affinity_matches_fields_and_or_terms(terms):
    driver = k8s._driver(k8s._clone(k8s_node_selector=POOL))
    api = driver.api
    selected = node("selected", 8)
    selected["metadata"]["labels"]["topology.kubernetes.io/zone"] = "zone-a"
    mismatch = node("mismatch", 8)
    mismatch["metadata"]["labels"]["topology.kubernetes.io/zone"] = "zone-b"
    api.nodes = [selected, mismatch]
    api.list_cluster_pods = lambda: [{"spec": {
        "containers": [{"resources": {"requests": {GPU: 8}}}],
        "affinity": {"nodeAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": {
                "nodeSelectorTerms": terms
            }
        }},
    }}]

    with pytest.raises(LaunchDeferred, match="not yet assigned to a node"):
        driver.launch_nodes(k8s._spec())
    assert not api.applied
    api.nodes = [mismatch]
    driver.launch_nodes(k8s._spec())
    assert api.applied


def test_allowed_nodes_intersect_node_selector_before_capacity_admission():
    driver, api = llmsvc._driver(
        k8s_site_values='{"nodeSelector":{"compute.rise.io/pool":"system-whole-card"}}',
        k8s_gpu_request_resource="huawei.com/Ascend910B4-1",
    )
    eligible = node("a", 8, "huawei.com/Ascend910B4-1")
    eligible["metadata"]["labels"]["compute.rise.io/pool"] = "system-whole-card"
    eligible["metadata"]["labels"]["kubernetes.io/hostname"] = "hostname-a"
    api.nodes = [eligible]
    api.list_cluster_pods = lambda: []

    with pytest.raises(LaunchDeferred, match="no nodes match") as exc:
        driver.launch_nodes(llmsvc._spec(allowed_nodes=["a"]))
    assert exc.value.waiting_for == WaitingFor.PLACEMENT
    assert not api.applied

    driver.launch_nodes(llmsvc._spec(allowed_nodes=["hostname-a"]))
    assert any(obj["kind"] == "LLMService" for obj in api.applied)


@pytest.mark.parametrize("missing", ["nodes", "pods"])
def test_namespace_quota_still_gates_when_cluster_visibility_is_limited(missing):
    driver = k8s._driver(k8s._clone(k8s_node_selector=POOL))
    api = driver.api
    api.nodes = [node("a", 8)]
    original_list = api.list
    key = f"requests.{GPU}"
    status = {"hard": {key: "4"}, "used": {key: "4"}}

    def list_resources(resource, label_selector=""):
        if resource == missing or (resource == "resourcequotas" and status is None):
            raise K8sForbidden("forbidden")
        if resource == "resourcequotas":
            return [{"status": status}]
        return original_list(resource, label_selector)

    api.list = list_resources
    api.list_cluster_pods = lambda: list_resources("pods")
    with pytest.raises(LaunchDeferred, match="quota has 0 free") as exc:
        driver.launch_nodes(k8s._spec())
    assert exc.value.waiting_for == WaitingFor.CARDS
    assert not api.applied

    status = None
    with pytest.raises(LaunchDeferred, match="quota is unreadable"):
        driver.launch_nodes(k8s._spec())
    assert not api.applied

    status = {"hard": {key: "4"}, "used": {key: "0"}}
    driver.launch_nodes(k8s._spec())
    assert api.applied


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
    # Kubernetes allocatable says eight cards; HAMi inventory is the gate.
    api.nodes = [node("a", 8, resource), node("b", 8, resource)]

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
    api.nodes[0] = node("a", 7, resource)
    with pytest.raises(LaunchDeferred, match=f"HAMi pool {pool}.*at most 7 free"):
        driver.launch_nodes(spec)
    assert not api.applied
    api.nodes[0] = node("a", 8, resource)
    driver.launch_nodes(spec)
    assert [obj["kind"] for obj in api.applied] == ["LLMService"]


def test_hami_inventory_still_gates_when_pod_listing_is_forbidden():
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
    api.nodes = [node("a", 8, resource)]

    def device():
        return {"spec": {"identity": {"nodeName": "a"}, "poolRef": {"name": pool}},
                "status": {"healthy": True, "discovered": True}}

    devices = [device() for _ in range(7)]
    original_list = api.list
    api.list = lambda kind, label_selector="": (
        devices if kind == HAMI_DEVICES else original_list(kind, label_selector)
    )
    def forbidden():
        raise PermissionError("forbidden")

    api.list_cluster_pods = forbidden
    with pytest.raises(LaunchDeferred, match=f"HAMi pool {pool}.*at most 7 free"):
        driver.launch_nodes(llmsvc._spec(engine_args={"tp": 8}))
    assert not api.applied


@pytest.mark.parametrize("pool_key", ["annotation", "label", "legacy_annotation"])
def test_only_unbound_pods_in_a_possible_hami_pool_block_admission(pool_key):
    from app.control.launch.k8s_api import HAMI_DEVICES

    driver, api = llmsvc._driver(
        k8s_pod_annotations="hami.io/compute-mode=whole,hami.io/resource-pool=target",
    )
    api.nodes = [node("a", 2)]
    device = {"spec": {"identity": {"nodeName": "a"}, "poolRef": {"name": "target"}},
              "status": {"healthy": True, "discovered": True}}
    original_list = api.list
    api.list = lambda kind, label_selector="": (
        [device, device] if kind == HAMI_DEVICES else original_list(kind, label_selector)
    )
    section, key = {
        "annotation": ("annotations", "hami.io/resource-pool"),
        "label": ("labels", "compute.rise.io/pool"),
        "legacy_annotation": ("annotations", "compute.rise.io/pool"),
    }[pool_key]
    metadata = {section: {key: "target"}}
    api.list_cluster_pods = lambda: [{
        "metadata": metadata,
        "spec": {"containers": [{"resources": {"requests": {GPU: 2}}}]},
    }]
    with pytest.raises(LaunchDeferred, match="not yet assigned"):
        driver.launch_nodes(llmsvc._spec())
    metadata[section].clear()
    with pytest.raises(LaunchDeferred, match="not yet assigned"):
        driver.launch_nodes(llmsvc._spec())
    assert not api.applied

    metadata[section][key] = "other-pool"
    driver.launch_nodes(llmsvc._spec())
    assert [obj["kind"] for obj in api.applied] == ["LLMService"]


def test_pd_requires_room_for_each_gpu_pod():
    driver, api = llmsvc._driver(k8s_node_selector=POOL)
    api.nodes = [node("a", 8), node("b", 2), node("c", 2)]
    api.list_cluster_pods = lambda: []
    spec = llmsvc._spec(recipe={"values": {
        "image": {"repository": "lmsysorg/sglang", "tag": "v0.5.20"},
        "model": {"name": "qwen"},
        "pd": {"enabled": True,
               "prefill": {"gpus": 8, "extraArgs": ["--tp-size=8"]},
               "decode": {"gpus": 4, "extraArgs": ["--tp-size=4"]}},
    }})
    with pytest.raises(LaunchDeferred, match="at most 8 free on one node"):
        driver.launch_nodes(spec)
    assert not api.applied

    api.nodes = [node("a", 8), node("b", 4)]
    driver.launch_nodes(spec)
    assert [obj["kind"] for obj in api.applied] == ["LLMService"]


def test_hami_pool_waits_until_its_inventory_is_readable_and_has_free_cards():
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
    api.nodes = [node("a", 8, resource)]
    original_list = api.list
    devices = []
    api.list = lambda kind, label_selector="": (
        devices if kind == HAMI_DEVICES else original_list(kind, label_selector)
    )
    spec = llmsvc._spec(engine_args={"tp": 8})
    with pytest.raises(LaunchDeferred, match="at most 0 free"):
        driver.launch_nodes(spec)
    devices.append({"spec": {"poolRef": {"name": "other-pool"}}})
    with pytest.raises(LaunchDeferred, match="at most 0 free"):
        driver.launch_nodes(spec)
    assert not api.applied

    def unreadable_inventory(kind, label_selector=""):
        if kind == HAMI_DEVICES:
            raise PermissionError("forbidden")
        return original_list(kind, label_selector)

    api.list = unreadable_inventory
    with pytest.raises(LaunchDeferred, match="GPUDevice inventory is unavailable"):
        driver.launch_nodes(spec)
    assert not api.applied

    devices.extend({"spec": {"identity": {"nodeName": "a"}, "poolRef": {"name": pool}},
                    "status": {"healthy": True, "discovered": True}} for _ in range(8))
    api.list = lambda kind, label_selector="": (
        devices if kind == HAMI_DEVICES else original_list(kind, label_selector)
    )
    driver.launch_nodes(spec)

    assert [obj["kind"] for obj in api.applied] == ["LLMService"]


def test_supervisor_keeps_run_pending_then_submits_after_capacity_returns():
    from sqlalchemy import select

    from app.db.models import Node, Run, RunStatus
    from tests.test_queue_tickets import _job, _supervisor

    supervisor, factory = _supervisor()
    driver = k8s._driver(k8s._clone(k8s_workload_kind="deployment"))
    supervisor.driver.launch = driver.launch
    driver.api.nodes = [node("a", 8)]
    pods = [{"spec": {"nodeName": "a", "containers": [{"resources": {"limits": {GPU: 8}}}]}}]
    driver.api.list_cluster_pods = lambda: pods
    with factory() as session:
        session.get(Node, 1).node_selector = POOL
        job_id = _job(session, "gpu-01")
        session.commit()
    supervisor.tick()
    with factory() as session:
        run = session.scalars(select(Run).where(Run.job_id == job_id)).one()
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


@pytest.mark.parametrize("transport", ["client", "kubectl"])
def test_missing_hami_inventory_counts_only_pool_nodes_and_unfinished_pods(transport):
    from unittest.mock import Mock

    from kubernetes.client.rest import ApiException

    from app.control.launch.k8s_api import HAMI_DEVICES, ClientApi, KubectlApi

    pool = "hami-4pd-wrb9j"
    resource = "huawei.com/Ascend910B4-1"
    driver, api = llmsvc._driver(
        k8s_gpu_request_resource=resource,
        k8s_pod_annotations=f"hami.io/resource-pool={pool},hami.io/compute-mode=whole",
        k8s_scheduler_name="hami-scheduler",
    )
    spec = llmsvc._spec(engine_args={"tp": 8})
    api.nodes = [node(name, 8, resource) for name in ("a", "b", "c")]
    api.nodes[1]["metadata"]["labels"]["compute.rise.io/pool"] = "other"
    if transport == "client":
        inventory = ClientApi(driver.settings)
        inventory._core = Mock()
        inventory._ApiException = ApiException
        inventory._custom = Mock()
        failure = inventory._custom.list_cluster_custom_object
        failure.side_effect = ApiException(status=403, reason="Forbidden")
    else:
        inventory = KubectlApi(driver.settings)
        inventory._run = Mock(return_value=Mock(returncode=1, stderr="Forbidden"))
    original = api.list
    api.list = lambda kind, label_selector="": (
        inventory.list(kind) if kind == HAMI_DEVICES else original(kind, label_selector)
    )
    api.list_cluster_pods = Mock(return_value=[])
    with pytest.raises(LaunchDeferred, match="GPUDevice inventory is unavailable"):
        driver.launch_nodes(spec)
    if transport == "client":
        failure.side_effect = ApiException(status=404, reason="Not Found")
    else:
        inventory._run.return_value.stderr = (
            'error: the server doesn\'t have a resource type "gpudevices"'
        )
    with pytest.raises(LaunchDeferred, match="no Ready"):
        driver.launch_nodes(spec)
    api.nodes[0]["metadata"]["labels"]["compute.rise.io/pool"] = pool
    api.list_cluster_pods.side_effect = TimeoutError("timeout")
    with pytest.raises(LaunchDeferred, match="pod occupancy is unavailable"):
        driver.launch_nodes(spec)
    api.list_cluster_pods.side_effect = None
    pods = [{"spec": {"nodeName": "a", "containers": [
        {"resources": {"requests": {resource: 1}}}
    ]}}]
    api.list_cluster_pods.return_value = pods
    with pytest.raises(LaunchDeferred, match="at most 7 free"):
        driver.launch_nodes(spec)
    assert not api.applied
    if transport == "client":
        inventory._core.list_pod_for_all_namespaces.side_effect = ApiException(
            status=403, reason="Forbidden",
        )
    else:
        missing = inventory._run.return_value
        denied = Mock(returncode=1, stderr="Error from server (Forbidden): pods is forbidden")
        inventory._run.side_effect = lambda args: denied if args[1] == "pods" else missing
    api.list_cluster_pods = inventory.list_cluster_pods
    api.nodes[0]["status"]["allocatable"][resource] = "7"
    with pytest.raises(LaunchDeferred, match="at most 7 free"):
        driver.launch_nodes(spec)
    api.nodes[0]["status"]["allocatable"][resource] = "8"
    driver.launch_nodes(spec)
    assert [obj["kind"] for obj in api.applied] == ["LLMService"]
