"""Queued, placed, or hopeless — the three answers a cluster can give.

A k8s machine is a slice of a cluster the platform does not own: leasing one
buys the right to ASK the scheduler for cards, never a guarantee of them. So
"the pod has not been placed" is a normal, indefinite state (production is
using the GPUs) and must not be confused with either "the pod is running" or
"the pod can never run".
"""

from app.control.launch.base import MachineInfo
from app.control.launch.k8s import K8sDriver
from tests.test_k8s_driver import FakeK8sApi, _clone, _spec


def _driver(**over):
    settings = _clone(k8s_workload_kind="deployment", **over)
    api = FakeK8sApi(settings)
    driver = K8sDriver(api=api, settings=settings)
    # These tests exercise placement after a successful initial submission.
    api.nodes = [_node(8)]
    api.nodes[0]["status"]["conditions"] = [{"type": "Ready", "status": "True"}]
    api.list_cluster_pods = lambda: []
    handle, _ = driver.launch(_spec(machine=MachineInfo(
        name="pool-a", host="h", gpu_count=8, driver="k8s",
        node_selector="nvidia.com/gpu.product=NVIDIA-A100-SXM4-80GB",
    )))
    return driver, api, handle


def _node(gpus: int):
    return {
        "metadata": {"name": "gpu-a100-1"},
        "status": {"allocatable": {"nvidia.com/gpu": str(gpus)}},
    }


def _unschedulable_pod(gpus_wanted: int, node_selector: dict | None = None,
                       affinity: list | None = None):
    spec: dict = {"containers": [
        {"resources": {"limits": {"nvidia.com/gpu": str(gpus_wanted)}}}
    ]}
    if node_selector:
        spec["nodeSelector"] = node_selector
    if affinity:
        spec["affinity"] = {"nodeAffinity": {
            "requiredDuringSchedulingIgnoredDuringExecution": {
                "nodeSelectorTerms": [{"matchExpressions": affinity}]}}}
    return {
        "metadata": {"name": "autotune-run-7-abc"},
        "spec": spec,
        "status": {"conditions": [
            {"type": "PodScheduled", "status": "False", "reason": "Unschedulable",
             "message": "0/40 nodes available: insufficient nvidia.com/gpu"},
        ]},
    }


# -- placement(): does this run hold hardware yet? ----------------------------


def test_a_run_with_no_pod_yet_is_queued():
    driver, api, handle = _driver()
    assert driver.placement(handle) == "queued"


def test_an_unbound_pod_is_queued():
    driver, api, handle = _driver()
    api.pods = [_unschedulable_pod(4)]  # no spec.nodeName
    assert driver.placement(handle) == "queued"


def test_a_bound_pod_is_placed_even_while_it_pulls():
    """nodeName is the binding: the cluster has committed these cards to us, so
    the run owns hardware even before a container starts. Withdrawing it would
    throw away real work."""
    driver, api, handle = _driver()
    api.pods = [{"metadata": {"name": "p"}, "spec": {"nodeName": "gpu-a100-1"}, "status": {}}]
    assert driver.placement(handle) == "placed"


def test_an_unreadable_cluster_is_unknown_not_queued():
    """Callers withdraw queued runs. A failed read must never look like an idle
    one, or a transport hiccup would kill live work."""
    driver, api, handle = _driver()

    def _boom(resource, label_selector=""):
        raise RuntimeError("apiserver unreachable")

    api.list = _boom
    assert driver.placement(handle) == "unknown"


# -- the verdict: waiting vs. hopeless ----------------------------------------


def test_a_busy_cluster_is_transient():
    """Nodes exist and are big enough — they are simply full. This is the
    normal state of a cluster shared with production, and waiting is the whole
    answer."""
    driver, api, handle = _driver()
    api.nodes = [_node(8)]
    api.pods = [_unschedulable_pod(4)]
    assert driver.failure_reason(handle) == (
        "unschedulable", "0/40 nodes available: insufficient nvidia.com/gpu"
    )


def test_a_selector_matching_no_node_is_hopeless():
    """A typo'd node selector would otherwise wait politely until the lease
    expired, with nothing to show for the night."""
    driver, api, handle = _driver()
    api.nodes = []
    api.pods = [_unschedulable_pod(4)]
    failure_class, message = driver.failure_reason(handle)
    assert failure_class == "unplaceable"
    assert "no cluster node matches" in message


def test_asking_for_more_cards_than_any_node_has_is_hopeless():
    """tp=8 against a pool of 4-card nodes never schedules, however long we
    wait — and the message carries the arithmetic that proves it."""
    driver, api, handle = _driver()
    api.nodes = [_node(4), _node(4)]
    api.pods = [_unschedulable_pod(8)]
    failure_class, message = driver.failure_reason(handle)
    assert failure_class == "unplaceable"
    assert "8 x nvidia.com/gpu" in message and "has 4" in message


def test_a_pool_label_that_moved_is_named_with_what_the_node_carries():
    """A resource-pool change relabels the nodes; a pod still asking for the old
    pool matches nothing. It reads as "waiting for cards" unless the label is
    named, and a reader then spends the evening looking at a busy cluster.

    Seen for real: a device scheduler's pools were rearranged, the node a job
    was pinned to moved into a new pool, and its pod went on asking for the old
    one. The pinned node then failed the pool requirement while every other
    node failed the hostname pin, so nothing could ever match — and the run sat
    under "waiting for cards" until its lease drained it."""
    driver, api, handle = _driver()
    node = _node(8)
    node["metadata"]["labels"] = {"scheduling.example.com/pool": "pool-b"}
    api.nodes = [node]
    api.pods = [_unschedulable_pod(4, node_selector={
        "scheduling.example.com/pool": "pool-a"})]

    failure_class, message = driver.failure_reason(handle)

    # Transient: a label can come back, and failing a run needs proof.
    assert failure_class == "no_matching_node"
    assert "scheduling.example.com/pool=pool-a" in message
    assert "gpu-a100-1 has pool-b" in message


def test_a_required_affinity_is_checked_too_not_only_the_nodeselector():
    """The pool ask usually arrives as an injected node affinity rather than a
    nodeSelector, so both are read."""
    driver, api, handle = _driver()
    node = _node(8)
    node["metadata"]["labels"] = {"scheduling.example.com/pool": "pool-b"}
    api.nodes = [node]
    api.pods = [_unschedulable_pod(4, affinity=[
        {"key": "scheduling.example.com/pool", "operator": "In", "values": ["pool-a"]}])]

    failure_class, message = driver.failure_reason(handle)
    assert failure_class == "no_matching_node"
    assert "scheduling.example.com/pool=pool-a" in message


def test_a_label_the_node_does_carry_leaves_the_verdict_on_the_cards():
    """The requirement is met, so nothing is accused: the pod is simply queued
    behind a full node, and that is still a plain card wait."""
    driver, api, handle = _driver()
    node = _node(8)
    node["metadata"]["labels"] = {"scheduling.example.com/pool": "pool-a"}
    api.nodes = [node]
    api.pods = [_unschedulable_pod(4, node_selector={
        "scheduling.example.com/pool": "pool-a"})]

    assert driver.failure_reason(handle) == (
        "unschedulable", "0/40 nodes available: insufficient nvidia.com/gpu"
    )


def test_a_hostname_pin_is_left_to_the_node_check():
    """The hostname key is the one requirement answered against node NAMES, so
    the label check must not also accuse it — a pod pinned to the node it is
    running on would otherwise be reported as asking for the impossible."""
    driver, api, handle = _driver()
    api.nodes = [_node(8)]  # named gpu-a100-1, carrying no labels at all
    api.pods = [_unschedulable_pod(4, node_selector={
        "kubernetes.io/hostname": "gpu-a100-1"})]

    assert driver.failure_reason(handle) == (
        "unschedulable", "0/40 nodes available: insufficient nvidia.com/gpu"
    )


def test_an_unreadable_node_list_leaves_the_run_waiting():
    """Failing a run needs proof; waiting does not. If we cannot read the nodes
    we cannot prove impossibility, so the run keeps its place in the queue."""
    driver, api, handle = _driver()
    api.pods = [_unschedulable_pod(4)]

    def _pods_only(resource, label_selector=""):
        if resource == "pods":
            return list(api.pods)
        raise RuntimeError("nodes forbidden")

    api.list = _pods_only
    assert driver.failure_reason(handle)[0] == "unschedulable"
