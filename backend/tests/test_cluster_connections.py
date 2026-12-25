"""Shared kubeconfig lifecycle and resource discovery on Campaign clusters."""

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.api import clusters as api
from app.control.baseline import resolve_baseline
from app.control.launch.clusters import K8sClusterSettings
from app.core.auth import create_token
from app.core.config import get_settings
from app.db.models import Cluster, ClusterConnection, Machine, User
from tests.test_cluster_nodes import _node
from tests.test_clusters_api import KUBECONFIG, _add, client  # noqa: F401

NPU = {"name": "npu", "gpu_resource": "huawei.com/Ascend910",
       "gpu_product_label": "accelerator/huawei-ascend910"}


@pytest.fixture
def nodes(monkeypatch):
    npu = _node("npu-1", 0, None)
    npu["status"]["allocatable"][NPU["gpu_resource"]] = "4"
    npu["metadata"]["labels"][NPU["gpu_product_label"]] = "Ascend-910B3"
    fleet = [_node("gpu-1", 2, "NVIDIA-GeForce-RTX-3090"), npu, _node("cpu", 0, None)]

    class FakeApi:
        def __init__(self, settings):
            self.settings = settings

        def list(self, kind):
            if "denied" in self.settings.kubeconfig_content:
                raise RuntimeError("denied super-secret-token")
            return fleet if kind == "nodes" else []

    monkeypatch.setattr(api, "get_k8s_api", FakeApi)
    return fleet


async def test_one_credential_two_resource_configs_and_independent_leases(client, nodes):  # noqa: F811
    first = await _add(client)
    cid = first["id"]
    key = first["connection_id"]
    assert key
    preview = (await client.get(f"/api/clusters/{cid}/accelerators")).json()["resources"]
    assert [(r["gpu_resource"], r["gpu_count"]) for r in preview] == [
        ("nvidia.com/gpu", 2), ("huawei.com/Ascend910", 4),
    ]
    async with client.factory() as session:
        session.add(Machine(name="original", cluster_id=cid, gpu_type="RTX3090", gpu_count=2,
                            host="", driver="k8s", lease_state="active"))
        await session.commit()
    result = await client.post("/api/clusters", json={**NPU, "connection_id": key})
    assert result.status_code == 201, result.text
    second = result.json()
    assert second["connection_id"] == key and second["id"] != cid
    assert second["namespace"] == first["namespace"] and second["runtime_class"] == ""
    assert second["last_probe"]["gpu_types"] == ["ASCEND-910B3"]
    assert "super-secret-token" not in result.text
    assert second["machine_count"] == 0
    for cluster, card, count in [(first, "RTX3090", 2), (second, "ASCEND-910B3", 4)]:
        view = (await client.get(f"/api/clusters/{cluster['id']}/nodes")).json()
        assert [(n["gpu_type"], n["gpu_count"]) for n in view["nodes"]] == [(card, count)]
    async with client.factory() as session:
        machines = (await session.scalars(sa.select(Machine))).all()
        assert [(m.cluster_id, m.lease_state) for m in machines] == [(cid, "active")]
        assert await session.scalar(sa.select(sa.func.count()).select_from(ClusterConnection)) == 1

    # A failed rotation rolls back both consumers. Do not echo Kubernetes errors.
    update = {"name": "npu", "kubeconfig": KUBECONFIG.replace("super-secret", "denied")}
    rejected = await client.put(f"/api/clusters/{second['id']}", json=update)
    assert rejected.status_code == 422 and "super-secret-token" not in rejected.text
    async with client.factory() as session:
        for row in await session.scalars(sa.select(Cluster)):
            assert K8sClusterSettings.from_row(row, get_settings()).kubeconfig_content == KUBECONFIG
    update["kubeconfig"] = KUBECONFIG.replace("super-secret", "changed")
    rotated = await client.put(f"/api/clusters/{second['id']}", json=update)
    assert rotated.status_code == 200 and "changed-token" not in rotated.text
    async with client.factory() as session:
        for row in await session.scalars(sa.select(Cluster)):
            settings = K8sClusterSettings.from_row(row, get_settings())
            assert settings.kubeconfig_content == update["kubeconfig"]


async def test_delete_one_reference_keeps_the_connection_until_last_delete(client, nodes):  # noqa: F811
    first = await _add(client)
    key = first["connection_id"]
    second = (await client.post("/api/clusters", json={**NPU, "connection_id": key})).json()
    for cluster, retained in [(first, True), (second, False)]:
        assert (await client.delete(f"/api/clusters/{cluster['id']}")).status_code == 200
        async with client.factory() as session:
            assert bool(await session.get(ClusterConnection, key)) == retained


async def test_reuse_requires_admin_and_verified_nodes(client, nodes):  # noqa: F811
    first = await _add(client)
    body = {**NPU, "connection_id": first["connection_id"]}
    async with client.factory() as session:
        user = User(id=2, username="bob", password_hash="x", role="user")
        session.add(user)
        await session.commit()
        auth = {"Authorization": f"Bearer {create_token(user)}"}
    assert (await client.post("/api/clusters", json=body, headers=auth)).status_code == 403
    path = f"/api/clusters/{first['id']}/accelerators"
    assert (await client.get(path, headers=auth)).status_code == 403
    for extra, code in [({"connection_id": 999}, 404), ({"kubeconfig": KUBECONFIG}, 422),
                        ({"in_cluster": True}, 422), ({"context": "other"}, 422),
                        ({"gpu_resource": "other.com/gpu"}, 422)]:
        result = await client.post("/api/clusters", json={**body, **extra})
        assert result.status_code == code and "super-secret-token" not in result.text
    assert (await client.get("/api/clusters")).json() == [first]


async def test_recipe_products_and_discovered_baselines_share_identity(client, nodes):  # noqa: F811
    nodes.append(_node("future", 2, "NVIDIA-Research-9000"))
    cluster = await _add(client)
    result = await client.post(f"/api/clusters/{cluster['id']}/nodes", json={"nodes": ["future"]})
    assert result.status_code == 200
    labels = ["NVIDIA-GeForce-RTX-3060", "NVIDIA-GeForce-RTX-3090", "Ascend-910B3",
              "NVIDIA-L40S", "NVIDIA-Research-9000", "not-yet-observed"]
    response = await client.get("/api/machines/gpu-types", params={"product": labels})
    data = response.json()
    cards = [r["gpu_type"] for r in data["products"]]
    assert cards == ["RTX3060", "RTX3090", "ASCEND-910B3", "L40S",
                     "RAW:NVIDIA-RESEARCH-9000", None]
    assert set(cards[:-1]) <= set(data["gpu_types"])
    for card in ["", *cards[:-1]]:
        body = {"engine": "sglang", "served_model_name": "m", "card_type": card,
                "engine_args": {"tp": 1}}
        assert (await client.post("/api/baselines", json=body)).status_code == 200
    async with client.factory() as session:
        for card in cards[:-1]:
            match = await session.run_sync(resolve_baseline, "m", "sglang", card)
            assert match.card_type == card


def test_migration_round_trip_preserves_ciphertext_and_existing_ids(monkeypatch):
    path = Path(__file__).parents[1] / "alembic/versions/038_cluster_connections.py"
    spec = importlib.util.spec_from_file_location("migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with sa.create_engine("sqlite://").begin() as db:
        db.exec_driver_sql("CREATE TABLE clusters (id INTEGER PRIMARY KEY, kubeconfig_enc TEXT)")
        db.exec_driver_sql("INSERT INTO clusters VALUES (9, 'ciphertext'), (15, '')")
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(db)))
        migration.upgrade()
        migration.upgrade()
        assert db.exec_driver_sql("SELECT * FROM cluster_connections").all() == [(1, "")]
        stored = db.exec_driver_sql("SELECT kubeconfig_enc FROM clusters WHERE id=9").scalar()
        assert stored == "ciphertext"
        db.exec_driver_sql("UPDATE cluster_connections SET kubeconfig_enc='rotated'")
        db.exec_driver_sql("UPDATE clusters SET kubeconfig_enc='' WHERE id=9")
        db.exec_driver_sql("INSERT INTO clusters VALUES (20, '', 1)")
        migration.downgrade()
        assert db.exec_driver_sql("SELECT * FROM clusters ORDER BY id").all() == [
            (9, "rotated"), (15, ""), (20, "rotated"),
        ]


async def test_legacy_credential_promotes_only_on_successful_reuse(client, nodes):  # noqa: F811
    from app.core.secrets import encrypt_secret

    ciphertext = encrypt_secret(KUBECONFIG)
    async with client.factory() as session:
        old = Cluster(name="old", legacy_kubeconfig_enc=ciphertext,
                      connection=ClusterConnection(kubeconfig_enc=""))
        session.add(old)
        await session.commit()
        key = old.connection_id

    body = {**NPU, "connection_id": key}
    rejected = await client.post("/api/clusters", json={**body, "gpu_product_label": "wrong"})
    assert rejected.status_code == 422
    async with client.factory() as session:
        assert (await session.get(Cluster, old.id)).legacy_kubeconfig_enc == ciphertext
        assert not (await session.get(ClusterConnection, key)).kubeconfig_enc
    created = await client.post("/api/clusters", json=body)
    assert created.status_code == 201
    async with client.factory() as session:
        assert (await session.get(ClusterConnection, key)).kubeconfig_enc == ciphertext
        for row in await session.scalars(sa.select(Cluster)):
            assert not row.legacy_kubeconfig_enc and row.kubeconfig_enc == ciphertext


async def test_refresh_clears_capacity_when_the_last_gpu_leaves(client, monkeypatch):  # noqa: F811
    from app.api import machines

    async def no_devices(machine):
        return {"supported": True, "node_count": 1, "gpu_count": 0, "gpu_type": ""}

    monkeypatch.setattr(machines, "_probe_capacity", no_devices)
    async with client.factory() as session:
        session.add(Machine(id=9, name="former-gpu", gpu_count=1, gpu_type="RTX3060", host="a"))
        await session.commit()
    response = await client.post("/api/machines/9/probe-capacity")
    assert response.status_code == 200
    body = (await client.get("/api/machines")).json()[0]
    assert (body["gpu_count"], body["gpu_type"]) == (0, "")
