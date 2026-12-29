"""Adding a GPU cluster registers its GPU nodes as machines.

The kubeconfig deploy/gpu-cluster.sh writes names its namespace, so adding a
cluster needs nothing else; the platform then lists the cluster's GPU nodes,
and each one registered becomes a machine pinned to that node by hostname, with
the cards the node reports, not yet leased.
"""

import pytest
from sqlalchemy import select

from app.api import clusters as clusters_api
from app.db.models import Node, Pool
from tests.resources import resource_pool
from tests.test_clusters_api import KUBECONFIG, client  # noqa: F401  (fixture)


def _node(name, gpus=8, product="NVIDIA-H800", ready=True, cordoned=False, hostname=None):
    return {
        "metadata": {"name": name, "labels": {
            "kubernetes.io/hostname": hostname or name,
            **({"nvidia.com/gpu.product": product} if product else {}),
        }},
        "spec": {"unschedulable": True} if cordoned else {},
        "status": {
            "allocatable": {"nvidia.com/gpu": str(gpus)} if gpus else {},
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
        },
    }


@pytest.fixture
def cluster_nodes(monkeypatch):
    nodes = [_node("gpu-node-1"), _node("gpu-node-2", cordoned=True),
             _node("cpu-1", gpus=0, product=None), _node("a100-5", product="NVIDIA-A100-SXM4-80GB")]

    class _Api:
        def list(self, kind, **_):
            assert kind == "nodes"
            return nodes

    monkeypatch.setattr(clusters_api, "get_k8s_api", lambda cluster: _Api())
    return nodes


async def _add(client):  # noqa: F811
    response = await client.post(
        "/api/v1/clusters", json={"name": "test", "kubeconfig": KUBECONFIG}
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_the_namespace_comes_from_the_kubeconfig(client):  # noqa: F811
    assert (await _add(client))["namespace"] == "gpu-test"


async def test_a_kubeconfig_naming_no_namespace_needs_one(client):  # noqa: F811
    bare = KUBECONFIG.replace(", namespace: gpu-test", "")
    response = await client.post("/api/v1/clusters", json={"name": "t", "kubeconfig": bare})
    assert response.status_code == 422
    assert "namespace" in response.json()["error"]["message"]


async def test_only_gpu_nodes_are_listed(client, cluster_nodes):  # noqa: F811
    cluster = await _add(client)
    view = (await client.get(f"/api/v1/clusters/{cluster['id']}/nodes")).json()
    rows = {n["node"]: n for n in view["nodes"]}
    assert set(rows) == {"a100-5", "gpu-node-1", "gpu-node-2"}
    assert rows["gpu-node-1"]["gpu_count"] == 8 and rows["gpu-node-1"]["gpu_type"]
    assert rows["gpu-node-2"]["schedulable"] is False
    assert all(n["registered_node"] is None for n in view["nodes"])


async def test_registering_makes_one_machine_per_node(client, cluster_nodes):  # noqa: F811
    cluster = await _add(client)
    response = await client.post(f"/api/v1/clusters/{cluster['id']}/nodes",
                                 json={"nodes": ["gpu-node-1", "a100-5"]})
    assert response.status_code == 200, response.text
    assert sorted(response.json()["registered"]) == ["a100-5", "gpu-node-1"]
    async with client.factory() as session:
        machine = await session.scalar(select(Node).where(Node.name == "gpu-node-1"))
    assert machine.driver == "k8s" and machine.cluster_id == cluster["id"]
    assert machine.node_selector == "kubernetes.io/hostname=gpu-node-1"
    assert machine.gpu_count == 8 and machine.state == "away"

    again = await client.post(
        f"/api/v1/clusters/{cluster['id']}/nodes", json={"nodes": ["gpu-node-1"]})
    assert again.json()["registered"] == [], "a registered node is not registered twice"
    listed = {n["node"]: n["registered_node"] for n in again.json()["nodes"]}
    assert listed["gpu-node-1"]["name"] == "gpu-node-1" and listed["gpu-node-2"] is None


async def test_a_node_that_left_is_reported(client, cluster_nodes):  # noqa: F811
    cluster = await _add(client)
    await client.post(f"/api/v1/clusters/{cluster['id']}/nodes", json={"nodes": ["gpu-node-1"]})
    cluster_nodes.pop(0)
    view = (await client.get(f"/api/v1/clusters/{cluster['id']}/nodes")).json()
    assert [g["name"] for g in view["gone"]] == ["gpu-node-1"]


async def test_a_taken_name_gets_the_cluster_prefix(client, cluster_nodes):  # noqa: F811
    async with client.factory() as session:
        session.add(Node(pool=resource_pool(), name="gpu-node-1", host="10.0.0.1", gpu_count=8))
        await session.commit()
    cluster = await _add(client)
    response = await client.post(f"/api/v1/clusters/{cluster['id']}/nodes",
                                 json={"nodes": ["gpu-node-1"]})
    assert response.json()["registered"] == ["test-gpu-node-1"]


async def test_a_node_not_in_the_cluster_is_refused(client, cluster_nodes):  # noqa: F811
    cluster = await _add(client)
    response = await client.post(
        f"/api/v1/clusters/{cluster['id']}/nodes", json={"nodes": ["cpu-1"]}
    )
    assert response.status_code == 422


async def test_a_gpu_type_registers_as_one_pool_of_its_nodes(client, cluster_nodes):  # noqa: F811
    cluster = await _add(client)
    view = (await client.get(f"/api/v1/clusters/{cluster['id']}/nodes")).json()
    pools = {p["product"]: p for p in view["pools"]}
    assert set(pools) == {"NVIDIA-H800", "NVIDIA-A100-SXM4-80GB"}
    h800 = pools["NVIDIA-H800"]
    assert sorted(h800["nodes"]) == ["gpu-node-1", "gpu-node-2"]
    # The cordoned node's cards are shown but are not capacity.
    assert (h800["gpu_count"], h800["gpu_total"], h800["nodes_usable"]) == (8, 16, 1)
    assert h800["node_gpu_max"] == 8

    response = await client.post(f"/api/v1/clusters/{cluster['id']}/pools",
                                 json={"products": ["NVIDIA-H800"]})
    assert response.status_code == 200, response.text
    assert response.json()["registered"] == ["test-h800"]
    async with client.factory() as session:
        pool = await session.scalar(select(Pool).where(Pool.name == "test-h800"))
        members = (await session.scalars(select(Node).where(Node.pool_id == pool.id))).all()
    assert pool.node_selector == "nvidia.com/gpu.product=NVIDIA-H800"
    assert {m.name for m in members} == {"gpu-node-1", "gpu-node-2"}
    assert all(m.gpu_count == 8 and m.state == "away" for m in members)
    assert all(m.node_selector == f"kubernetes.io/hostname={m.name}" for m in members)

    # Registered once: listed against its pool, and skipped when asked again.
    view = (await client.get(f"/api/v1/clusters/{cluster['id']}/nodes")).json()
    assert {p["product"]: p["pool"] for p in view["pools"]}["NVIDIA-H800"]["name"] == "test-h800"
    again = await client.post(f"/api/v1/clusters/{cluster['id']}/pools",
                              json={"products": ["NVIDIA-H800"]})
    assert again.json()["registered"] == []

    unknown = await client.post(f"/api/v1/clusters/{cluster['id']}/pools",
                                json={"products": ["NVIDIA-GB200"]})
    assert unknown.status_code == 422


async def test_npu_cluster_round_trips_label_and_registers_nodes_and_pools(
    client, cluster_nodes,  # noqa: F811
):
    label = "node.kubernetes.io/npu.chip.name"
    for node in cluster_nodes[:2]:
        node["metadata"]["labels"] = {label: "910B4-1"}
        node["status"]["allocatable"] = {"huawei.com/npu": "8"}
    response = await client.post("/api/v1/clusters", json={
        "name": "ascend", "kubeconfig": KUBECONFIG,
        "gpu_resource": "huawei.com/npu", "gpu_product_label": label, "runtime_class": "",
    })
    assert response.status_code == 201, response.text
    cluster = response.json()
    assert cluster["gpu_product_label"] == label
    assert cluster["runtime_class"] == ""
    cid = cluster["id"]
    listed = (await client.get(f"/api/v1/clusters/{cid}/nodes")).json()
    npu = next(n for n in listed["nodes"] if n["node"] == "gpu-node-1")
    assert npu["gpu_count"] == 8 and npu["gpu_type"] == "ASCEND-910B4-1"
    probe = (await client.post(f"/api/v1/clusters/{cid}/probe")).json()
    assert "ASCEND-910B4-1" in probe["probe"]["gpu_types"]

    response = await client.post(f"/api/v1/clusters/{cid}/nodes", json={"nodes": ["gpu-node-1"]})
    assert response.status_code == 200, response.text
    async with client.factory() as session:
        machine = await session.scalar(select(Node).where(Node.name == "gpu-node-1"))
        assert machine.gpu_type == "ASCEND-910B4-1" and machine.gpu_count == 8
        # Gone again: a pool over a node registered alone would count it twice.
        await session.execute(Node.__table__.delete().where(Node.name == "gpu-node-1"))
        await session.commit()

    response = await client.post(f"/api/v1/clusters/{cid}/pools", json={"products": ["910B4-1"]})
    assert response.status_code == 200, response.text
    pool = next(p for p in response.json()["pools"] if p["product"] == "910B4-1")
    assert pool["pool"] is not None
    async with client.factory() as session:
        held = await session.get(Pool, pool["pool"]["id"])
        assert held.node_selector == f"{label}=910B4-1"
        assert len((await session.scalars(select(Node).where(Node.pool_id == held.id))).all()) == 2
    assert (pool["gpu_count"], pool["node_gpu_max"]) == (8, 8)
    again = await client.post(f"/api/v1/clusters/{cid}/pools", json={"products": ["910B4-1"]})
    assert again.json()["registered"] == []


async def test_a_node_inside_a_registered_pool_cannot_register_alone(client, cluster_nodes):  # noqa: F811
    cluster = await _add(client)
    await client.post(f"/api/v1/clusters/{cluster['id']}/pools", json={"products": ["NVIDIA-H800"]})
    view = (await client.get(f"/api/v1/clusters/{cluster['id']}/nodes")).json()
    rows = {n["node"]: n for n in view["nodes"]}
    assert rows["gpu-node-1"]["registered_node"]["name"] == "gpu-node-1"
    assert rows["a100-5"]["registered_node"] is None
    response = await client.post(f"/api/v1/clusters/{cluster['id']}/nodes",
                                 json={"nodes": ["gpu-node-1"]})
    assert response.status_code == 200 and response.json()["registered"] == []
    assert len((await client.get("/api/v1/nodes")).json()["items"]) == 2


async def test_a_pool_over_nodes_registered_alone_does_not_double_count(client, cluster_nodes):  # noqa: F811
    cluster = await _add(client)
    base = f"/api/v1/clusters/{cluster['id']}"
    first = (await client.post(base + "/nodes", json={"nodes": ["gpu-node-1"]})).json()
    known = next(n["registered_node"] for n in first["nodes"] if n["node"] == "gpu-node-1")
    response = await client.post(base + "/pools", json={"products": ["NVIDIA-H800"]})
    assert response.status_code == 200, response.text
    assert response.json()["registered_nodes"] == ["gpu-node-2"]
    all_nodes = (await client.get("/api/v1/nodes")).json()["items"]
    assert len(all_nodes) == 2
    assert {n["pool_id"] for n in all_nodes} == {known["pool_id"]}


async def test_two_products_of_one_card_type_get_distinct_pool_names(client, monkeypatch):  # noqa: F811
    nodes = [_node("h-1", product="NVIDIA-H100-80GB-HBM3"), _node("h-2", product="NVIDIA-H100-SXM")]

    class _Api:
        def list(self, kind, **_):
            return nodes

    monkeypatch.setattr(clusters_api, "get_k8s_api", lambda cluster: _Api())
    cluster = await _add(client)
    response = await client.post(f"/api/v1/clusters/{cluster['id']}/pools",
                                 json={"products": ["NVIDIA-H100-80GB-HBM3", "NVIDIA-H100-SXM"]})
    assert response.status_code == 200, response.text
    assert response.json()["registered"] == ["test-h100", "test-nvidia-h100-sxm"]


async def test_without_node_access_the_namespace_quota_is_one_pool(client, monkeypatch):  # noqa: F811
    class _Api:
        def list(self, kind, **_):
            if kind == "nodes":
                raise RuntimeError('nodes is forbidden: User "x" cannot list resource "nodes"')
            if kind == "resourcequotas":
                return [{"status": {"hard": {"requests.nvidia.com/gpu": "16"},
                                    "used": {"requests.nvidia.com/gpu": "4"}}}]
            return []

    monkeypatch.setattr(clusters_api, "get_k8s_api", lambda cluster: _Api())
    monkeypatch.setattr(clusters_api.K8sDriver, "api", property(lambda self: _Api()))
    cluster = await _add(client)
    view = (await client.get(f"/api/v1/clusters/{cluster['id']}/nodes")).json()
    assert view["nodes_readable"] is False and view["quota"] == {"gpus": 16, "used": 4}
    response = await client.post(
        f"/api/v1/clusters/{cluster['id']}/pools", json={"namespace": True}
    )
    assert response.status_code == 200, response.text
    assert response.json()["registered"] == ["test-default"]
    assert response.json()["namespace_pool"]["name"] == "test-default"
    assert response.json()["registered_nodes"] == ["test-ns"]
    async with client.factory() as session:
        machine = (await session.execute(
            Node.__table__.select().where(Node.name == "test-ns"))).one()
    assert (machine.node_selector, machine.gpu_count, machine.gpu_free) == ("", 16, 12)
    again = await client.post(f"/api/v1/clusters/{cluster['id']}/pools", json={"namespace": True})
    assert again.status_code == 409


async def test_a_checked_add_keeps_only_a_cluster_it_can_reach(client, monkeypatch):  # noqa: F811
    probe = {"reachable": False, "warnings": ["cannot list pods: connection refused"]}
    monkeypatch.setattr(clusters_api, "_probe", lambda cluster: dict(probe))
    body = {"name": "test", "kubeconfig": KUBECONFIG}
    refused = await client.post("/api/v1/clusters?check=true", json=body)
    assert refused.status_code == 422
    assert refused.json()["error"]["details"]["probe"]["warnings"] == probe["warnings"]
    assert (await client.get("/api/v1/clusters")).json() == []

    probe.update(reachable=True, crd_present=False, warnings=["llmservices cannot be listed"])
    added = await client.post("/api/v1/clusters?check=true", json=body)
    assert added.status_code == 201, added.text
    assert added.json()["last_probe"]["crd_present"] is False


async def test_adjust_pool_in_place_preserves_lease_and_rejects_overlap(
    client, cluster_nodes, monkeypatch,  # noqa: F811
):
    class Api:
        def list(self, kind, label_selector=""):
            if kind != "nodes":
                return []
            if not label_selector:
                return cluster_nodes
            key, value = label_selector.split("=")
            return [n for n in cluster_nodes if n["metadata"]["labels"].get(key) == value]

    monkeypatch.setattr(clusters_api, "get_k8s_api", lambda cluster: Api())
    cluster_nodes[1]["spec"] = {}
    cluster_nodes[0]["metadata"]["labels"]["kubernetes.io/hostname"] = "host-one"
    cid = (await _add(client))["id"]
    base = f"/api/v1/clusters/{cid}"
    product = "NVIDIA-H800"
    # A legacy product-wide binding can narrow to a physical node. New
    # registrations already create one Node per hostname.
    name = "legacy"
    async with client.factory() as session:
        pool = resource_pool("H800", name="legacy-pool", cluster_id=cid)
        m = Node(pool=pool, name=name, node_selector=f"nvidia.com/gpu.product={product}",
                 gpu_count=16)
        session.add(m)
        await session.flush()
        m.state, m.lease_state, m.lease_holder = "available", "active", "owner"
        url = f"{base}/nodes/{m.id}/scope"
        body = {"current_selector": m.node_selector, "product": product}
        await session.commit()
    assert (await client.put(url, json={**body, "hostname": "a100-5"})).status_code == 422
    pinned = await client.put(url, json={**body, "hostname": "host-one"})
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["gpu_count"] == 8
    assert pinned.json()["selector"] == "kubernetes.io/hostname=host-one"
    assert (await client.put(url, json=body)).status_code == 409  # stale editor
    widened = await client.put(url, json={**body, "current_selector": pinned.json()["selector"]})
    assert widened.status_code == 200 and widened.json()["gpu_count"] == 16
    assert (await client.put(url, json={**body, "hostname": "host-one"})).status_code == 200
    assert (await client.post(base + "/nodes", json={"nodes": ["gpu-node-2"]})).is_success
    conflict = await client.put(url, json={**body, "current_selector": pinned.json()["selector"]})
    assert conflict.status_code == 409
    async with client.factory() as session:
        m = await session.get(Node, pinned.json()["id"])
        assert (m.name, m.lease_state, m.lease_holder) == (name, "active", "owner")
        assert m.node_selector == pinned.json()["selector"]
        m.state = "reserved"
        await session.commit()
    locked = await client.put(url, json={**body, "current_selector": pinned.json()["selector"]})
    assert locked.status_code == 409 and "live run" in locked.text
