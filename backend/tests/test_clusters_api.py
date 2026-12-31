"""The clusters API: write-only kubeconfig, encrypted at rest, and the guards
that keep a cluster in use from being removed."""

from itertools import count

import httpx
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.auth import create_token
from app.core.secrets import decrypt_secret
from app.db.base import Base, get_async_session
from app.db.models import Cluster, Node, User
from app.main import app
from tests.resources import resource_pool

_counter = count()


@pytest_asyncio.fixture
async def client(monkeypatch):
    from app.core.config import get_settings
    # These fixtures exercise updates of pre-existing Deployment rows.
    monkeypatch.setattr(get_settings(), "k8s_allow_legacy_deployment", True)
    name = f"cl_{next(_counter)}"
    db = f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true"
    engine = create_async_engine(db)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_session] = _session
    async with factory() as session:
        session.add(User(id=1, username="admin", password_hash="x", role="admin"))
        await session.commit()
        token = create_token(await session.get(User, 1))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        http.factory = factory
        yield http

    app.dependency_overrides.clear()
    await engine.dispose()


KUBECONFIG = """
apiVersion: v1
kind: Config
clusters:
- cluster: {server: https://cluster-a.example:6443, insecure-skip-tls-verify: true}
  name: c
contexts:
- context: {cluster: c, user: u, namespace: gpu-test}
  name: ctx
current-context: ctx
users:
- name: u
  user: {token: super-secret-token}
"""


async def _add(client, name="gpu-cluster-a", **over) -> dict:
    body = {
        "name": name,
        "kubeconfig": KUBECONFIG,
        "namespace": "gpu-test",
        "workload_kind": "deployment",
        "node_host": "198.51.100.10",
        **over,
    }
    return (await client.post("/api/v1/clusters", json=body)).json()


async def test_deployment_requires_site_opt_in(client, monkeypatch):
    from app.core.config import get_settings
    old = await _add(client)
    monkeypatch.setattr(get_settings(), "k8s_allow_legacy_deployment", False)
    body = {"name": "new", "namespace": "gpu", "workload_kind": "deployment"}
    assert (await client.post("/api/v1/clusters", json=body)).status_code == 422
    created = await client.post("/api/v1/clusters", json={"name": "new", "namespace": "gpu"})
    assert created.json()["workload_kind"] == "llmservice"
    path = "/api/v1/clusters/" + str(created.json()["id"])
    assert (await client.put(path, json=body)).status_code == 422
    path = "/api/v1/clusters/" + str(old["id"])
    resp = await client.put(path, json={"name": old["name"], "notes": "legacy"})
    assert resp.status_code == 200
    resp = await client.put(path, json={"name": old["name"], "workload_kind": "llmservice"})
    assert resp.status_code == 200


async def test_create_stores_encrypted_and_never_returns_the_kubeconfig(client):
    created = await _add(client)
    assert created["name"] == "gpu-cluster-a"
    assert created["has_kubeconfig"] is True
    assert "kubeconfig" not in created and "kubeconfig_enc" not in created

    async with client.factory() as session:
        row = await session.get(Cluster, created["id"])
        assert row.kubeconfig_enc != KUBECONFIG
        assert "super-secret-token" not in row.kubeconfig_enc
        assert decrypt_secret(row.kubeconfig_enc) == KUBECONFIG

    listed = (await client.get("/api/v1/clusters")).json()
    assert [c["name"] for c in listed] == ["gpu-cluster-a"]
    assert all("kubeconfig" not in c for c in listed)


async def test_update_with_empty_kubeconfig_keeps_the_stored_one(client):
    created = await _add(client)
    body = {
        "name": "gpu-cluster-a", "kubeconfig": "", "namespace": "gpu-test",
        "workload_kind": "deployment",
    }
    edited = (await client.put(f"/api/v1/clusters/{created['id']}", json=body)).json()
    assert edited["has_kubeconfig"] is True
    async with client.factory() as session:
        stored = decrypt_secret((await session.get(Cluster, created["id"])).kubeconfig_enc)
    assert stored == KUBECONFIG


async def test_update_with_a_new_kubeconfig_rotates_it(client):
    created = await _add(client)
    body = {
        "name": "gpu-cluster-a", "kubeconfig": KUBECONFIG.replace("super-secret", "rotated"),
        "namespace": "gpu-test", "workload_kind": "deployment",
    }
    await client.put(f"/api/v1/clusters/{created['id']}", json=body)
    async with client.factory() as session:
        stored = decrypt_secret((await session.get(Cluster, created["id"])).kubeconfig_enc)
    assert "rotated" in stored


async def _pool(client, cid, name):
    created = await client.post("/api/v1/pools", json={
        "name": name, "cluster_id": cid, "gpu_type": "B300",
    })
    assert created.status_code == 201, created.text
    return created.json()


async def test_pool_card_type_is_canonical_on_creation_and_edit(client):
    cluster = await _add(client)
    path = "/api/v1/pools"
    body = {"name": "pool", "cluster_id": cluster["id"]}
    invalid = await client.post(path, json={**body, "gpu_type": "RTX30900"})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["problems"][0]["path"] == "/gpu_type"
    created = await client.post(path, json={**body, "gpu_type": "NVIDIA-GeForce-RTX-3090"})
    assert created.status_code == 201
    assert created.json()["gpu_type"] == "RTX3090"
    pool = path + "/pool"
    invalid = await client.patch(pool, json={"gpu_type": "RTX3090-Ti"})
    assert invalid.status_code == 422
    assert (await client.get(pool)).json()["gpu_type"] == "RTX3090"
    updated = await client.patch(pool, json={"gpu_type": "A100-SXM4-80GB"})
    assert updated.json()["gpu_type"] == "A100"
    cpu = await client.post(path, json={**body, "name": "cpu-only", "gpu_type": "cpu"})
    assert cpu.status_code == 201
    assert cpu.json()["gpu_type"] == "CPU"


async def test_machine_carries_its_cluster(client):
    created = await _add(client)
    pool = await _pool(client, created["id"], "pool")
    body = {"name": "gpu-slice", "host": "k8s", "pool_id": pool["pool_id"],
            "gpu_count": 8}
    machine = (await client.post("/api/v1/nodes", json=body)).json()
    assert machine["cluster_id"] == created["id"]
    assert machine["cluster_name"] == "gpu-cluster-a"

    listed = (await client.get("/api/v1/nodes")).json()["items"]
    assert listed[0]["cluster_name"] == "gpu-cluster-a"


async def test_a_k8s_machine_says_how_its_runs_launch(client):
    """The machine list shows how a machine is backed: its cluster's workload
    kind, or the platform default's for a k8s machine with no cluster."""
    created = await _add(client)
    async with client.factory() as session:
        session.add(
            Node(
                pool=resource_pool("H100", name="on-cluster", cluster_id=created["id"]),
                name="on-cluster",
                host="k8s",
                gpu_count=8,
            )
        )
        session.add(
            Node(
                pool=resource_pool(driver="k8s", name="on-default"),
                name="on-default",
                host="k8s",
                gpu_count=8,
            )
        )
        session.add(Node(pool=resource_pool(), name="by-ssh", host="10.0.0.1", gpu_count=8))
        await session.commit()
    listed = {
        m["name"]: m["launch_kind"] for m in (await client.get("/api/v1/nodes")).json()["items"]
    }
    assert listed == {"on-cluster": "deployment", "on-default": "llmservice",
                      "by-ssh": "ssh_docker"}


async def test_delete_refused_while_a_machine_names_the_cluster(client):
    created = await _add(client)
    pool = await _pool(client, created["id"], "pool")
    await client.post(
        "/api/v1/nodes",
        json={"name": "gpu-slice", "host": "k8s", "pool_id": pool["pool_id"], "gpu_count": 8},
    )
    refused = await client.delete(f"/api/v1/clusters/{created['id']}")
    assert refused.status_code == 409
    assert "still belong to it" in refused.json()["error"]["message"]

    assert (await client.delete("/api/v1/nodes/1")).status_code == 200
    assert (await client.delete("/api/v1/pools/pool")).status_code == 200
    assert (await client.delete(f"/api/v1/clusters/{created['id']}")).status_code == 200


async def test_previous_host_protected_until_workspace_cleanup(client):
    from app.db.models import Workspace

    first, second = await _add(client, "old"), await _add(client, "new")
    path = f"/api/v1/clusters/{first['id']}"
    host = {"cluster": second["id"], "api_url": "https://platform.test/api/v1"}
    assert (await client.put("/api/v1/agents/hosting", json=host)).is_success
    location = {"cluster": first["id"], "namespace": "agents"}
    async with client.factory.begin() as session:
        ws = Workspace(owner_id=1, status="stopped", pod_applied=True,
                       agent={"hosting": "hosted"}, hosting={"location": location})
        session.add(ws)
    assert (await client.delete(path)).status_code == 409
    async with client.factory.begin() as session:
        row = await session.get(Workspace, ws.id)
        row.hosting = {"retained_secret": location}
    assert (await client.delete(path)).status_code == 409
    async with client.factory.begin() as session:
        row = await session.get(Workspace, ws.id)
        row.pod_applied = False
    assert (await client.delete(path)).status_code == 200


async def test_hosting_protects_a_cluster_without_pools_until_reassigned(client):
    first = await _add(client, "agents")
    second = await _add(client, "other-agents")
    path = f"/api/v1/clusters/{first['id']}"
    host = "/api/v1/agents/hosting"
    config = {"cluster": str(first["id"]), "api_url": "http://platform/api/v1"}
    assert (await client.put(host, json=config)).status_code == 200
    refused = await client.delete(path)
    assert refused.status_code == 409
    assert "agent hosting" in refused.json()["error"]["message"]
    assert (await client.get(host)).json()["cluster"] == first["id"]

    moved = await client.put("/api/settings/categories/agent_hosting",
                             json={"cluster": second["id"]})
    assert moved.status_code == 200, moved.text
    assert (await client.delete(path)).status_code == 200
    assert (await client.delete(f"/api/v1/clusters/{second['id']}")).status_code == 409


async def test_public_endpoint_configuration_round_trips_on_create_and_edit(client):
    created = await _add(client, service_nodeport=31080)
    assert created["node_host"] == "198.51.100.10"
    assert created["service_nodeport"] == 31080
    listed = (await client.get("/api/v1/clusters")).json()[0]
    # The edit form sends these fields back while keeping the stored credential.
    response = await client.put(f"/api/v1/clusters/{created['id']}", json={
        "name": listed["name"], "namespace": listed["namespace"],
        "node_host": listed["node_host"], "service_nodeport": listed["service_nodeport"],
        "kubeconfig": "", "notes": "edited",
    })
    assert response.status_code == 200
    edited = response.json()
    assert edited["service_nodeport"] == 31080
    assert edited["node_host"] == "198.51.100.10"
    assert edited["has_kubeconfig"] is True
    async with client.factory() as session:
        from app.control.launch.clusters import K8sClusterSettings
        from app.core.config import get_settings

        settings = K8sClusterSettings.from_row(
            await session.get(Cluster, created["id"]), get_settings(),
        )
        assert settings.k8s_node_host == "198.51.100.10"
        assert settings.k8s_service_nodeport == 31080


async def test_probe_reports_unavailable_without_touching_a_cluster(client):
    created = await _add(client, api_mode="unavailable")
    resp = await client.post(f"/api/v1/clusters/{created['id']}/probe")
    assert resp.status_code == 200
    probe = resp.json()["probe"]
    assert probe["reachable"] is False
    assert any("unavailable" in w for w in probe["warnings"])
    # The result is stored so the page need not re-probe on every load.
    assert (await client.get("/api/v1/clusters")).json()[0]["last_probe"][
        "api_mode"
    ] == "unavailable"


async def test_a_group_may_not_span_two_clusters(client):
    a = await _add(client, name="cluster-a")
    b = await _add(client, name="cluster-b")
    for name, cid in (("m-a", a["id"]), ("m-b", b["id"])):
        pool = await _pool(client, cid, name)
        reg = await client.post("/api/v1/nodes", json={
            "name": name, "host": "10.0.0.1", "pool_id": pool["pool_id"], "gpu_count": 8,
        })
        assert reg.status_code == 201, reg.text
    resp = await client.patch("/api/v1/pools/m-a", json={
        "gang_groups": [{"name": "gang", "nodes": ["m-a", "m-b"]}],
    })
    assert resp.status_code == 422
    assert "not in this pool" in resp.json()["error"]["message"]


async def test_create_requires_admin(client):
    async with client.factory() as session:
        session.add(User(id=2, username="bob", password_hash="x", role="user"))
        await session.commit()
        token = create_token(await session.get(User, 2))
    resp = await client.post(
        "/api/v1/clusters",
        json={"name": "nope", "kubeconfig": KUBECONFIG},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403


async def test_an_unbound_node_has_no_implicit_cluster(client):
    refused = await client.post("/api/v1/nodes", json={
        "name": "node-1", "host": "10.0.0.1", "gpu_count": 8,
    })
    assert refused.status_code == 422
    assert refused.json()["error"]["problems"][0]["path"] == "/pool_id"
    async with client.factory() as session:
        assert (await session.get(Node, 1)) is None


async def test_only_an_admin_adds_edits_or_removes_machines(client):
    async with client.factory() as session:
        session.add(User(id=2, username="bob", password_hash="x", role="user"))
        session.add(Node(pool=resource_pool(), id=5, name="box", host="10.0.0.1", gpu_count=8))
        await session.commit()
        bob = {"Authorization": f"Bearer {create_token(await session.get(User, 2))}"}
    body = {"name": "mine", "host": "10.0.0.2", "gpu_count": 8}
    assert (await client.post("/api/v1/nodes", json=body, headers=bob)).status_code == 403
    assert (await client.patch("/api/v1/nodes/5", json=body, headers=bob)).status_code == 403
    assert (await client.delete("/api/v1/nodes/5", headers=bob)).status_code == 403
    group = {"name": "g", "members": ["box"]}
    assert (await client.post("/api/v1/pools", json=group, headers=bob)).status_code == 403
    # Leasing registers a machine the first time: that part is admin work too.
    lease = {"name": "new-box", "host": "10.0.0.3"}
    assert (
        await client.post("/api/v1/nodes/box/lease", json=lease, headers=bob)
    ).status_code == 403
    # Everyone still sees them.
    assert (await client.get("/api/v1/nodes", headers=bob)).status_code == 200


async def _cluster_with_a_live_run(client, *, teardown_pending=False, status="serving"):
    from app.db.models import Campaign, Candidate, Run

    created = await _add(client)
    async with client.factory() as session:
        session.add(
            Node(
                pool=resource_pool("H100", name="pool", cluster_id=created["id"]),
                id=9,
                name="pool",
                host="",
                gpu_count=8,
            )
        )
        session.add(Campaign(id=3, owner_id=1, name="night", engine="sglang", image="img",
                             model_path="/m", served_model_name="m", search_space={},
                             objective={}))
        session.add(Candidate(id=1, campaign_id=3, config={}, config_hash="h"))
        session.add(Run(id=11, campaign_id=3, candidate_id=1, node_id=9, status=status,
                        teardown_pending=teardown_pending))
        await session.commit()
    return created


async def test_kind_or_namespace_cannot_change_under_live_runs(client):
    created = await _cluster_with_a_live_run(client)
    body = {"name": "gpu-cluster-a", "kubeconfig": "", "namespace": "gpu-test",
            "workload_kind": "llmservice"}
    resp = await client.put(f"/api/v1/clusters/{created['id']}", json=body)
    assert resp.status_code == 409
    detail = resp.json()["error"]["details"]
    assert detail["fields"] == ["workload_kind"]
    runs = [(r["id"], r["campaign"], r["node"]) for r in detail["runs"]]
    assert runs == [(11, "night", "pool")]
    live = (await client.get(f"/api/v1/clusters/{created['id']}/live")).json()
    assert [r["id"] for r in live["runs"]] == [11]

    # Anything else may change.
    same = {**body, "workload_kind": "deployment", "notes": "re-labelled"}
    assert (await client.put(f"/api/v1/clusters/{created['id']}", json=same)).status_code == 200


async def test_a_jobs_run_counts_as_live_work(client):
    """A job's run has no campaign; joining runs to campaigns hid it, so the
    kind or namespace could change under it and strand its pods."""
    from app.control.orchestrator import jobs as job_book
    from app.control.recipe.legacy import from_fields
    from app.db.models import Run
    from app.ledger import configs as ledger_configs

    created = await _add(client)
    async with client.factory() as session:
        session.add(
            Node(
                pool=resource_pool("H100", name="pool", cluster_id=created["id"]),
                id=9,
                name="pool",
                host="",
                gpu_count=8,
            )
        )
        await session.flush()

        def job(s):
            recipe = from_fields(engine="sglang", image="img", served_model_name="m",
                                 engine_args={})
            config = ledger_configs.record(s, recipe, {}, model="m", origin_kind="recipe")
            return job_book.create_job(s, config=config, benchmark_slug="b",
                                       node_ids=[9], model_path="/m",
                                       actor="alice", origin_kind="api").id

        job_id = await session.run_sync(job)
        session.add(Run(id=12, job_id=job_id, node_id=9, status="serving"))
        await session.commit()
    body = {"name": "gpu-cluster-a", "kubeconfig": "", "namespace": "elsewhere",
            "workload_kind": "deployment"}
    resp = await client.put(f"/api/v1/clusters/{created['id']}", json=body)
    assert resp.status_code == 409, resp.text
    runs = [(r["id"], r["job_id"], r["campaign"]) for r in resp.json()["error"]["details"]["runs"]]
    assert runs == [(12, job_id, f"job {job_id}")]


async def test_a_run_still_tearing_down_counts_as_live(client):
    created = await _cluster_with_a_live_run(client, status="failed", teardown_pending=True)
    body = {"name": "gpu-cluster-a", "kubeconfig": "", "namespace": "other",
            "workload_kind": "deployment"}
    resp = await client.put(f"/api/v1/clusters/{created['id']}", json=body)
    assert resp.status_code == 409
    assert resp.json()["error"]["details"]["runs"][0]["teardown_pending"] is True


async def test_an_edit_keeps_what_the_form_does_not_send(client):
    """The platform's own cluster is registered in-cluster; its edit form has no
    such field, and saving it once reset in_cluster to the schema's False,
    leaving the row with no way to reach its API server."""
    async with client.factory() as session:
        session.add(Cluster(id=9, name="local", in_cluster=True, namespace="runs",
                            workload_kind="llmservice", endpoint="dns",
                            tolerate_gpu_taint=False, model_pvc="weights"))
        await session.commit()
    form = {"name": "local", "kubeconfig": "", "namespace": "runs",
            "workload_kind": "llmservice", "endpoint": "dns", "notes": "edited"}
    resp = await client.put("/api/v1/clusters/9", json=form)
    assert resp.status_code == 200, resp.text
    async with client.factory() as session:
        row = await session.get(Cluster, 9)
        assert (row.in_cluster, row.tolerate_gpu_taint, row.model_pvc, row.notes) == (
            True, False, "weights", "edited")


async def test_a_chart_repo_llm_operator_would_refuse_is_refused(client):
    """llm-operator accepts only https:// and oci:// chart repositories; an
    http:// one saved, and every run then failed at launch with a bare 422."""
    body = {"name": "plain", "kubeconfig": KUBECONFIG, "chart_repo": "http://charts.local"}
    resp = await client.post("/api/v1/clusters", json=body)
    assert resp.status_code == 422
    assert "https:// or oci://" in resp.text
    for repo in ("https://charts.example.com", "oci://registry.example/charts", ""):
        assert (await client.post("/api/v1/clusters", json={**body, "name": f"ok{len(repo)}",
                                                         "chart_repo": repo})).status_code == 201


async def test_the_scheduler_and_card_request_name_round_trip(client):
    created = await _add(client)
    assert created["scheduler_name"] == "" and created["gpu_request_resource"] == ""
    body = {
        "name": "gpu-cluster-a", "kubeconfig": "", "namespace": "gpu-test",
        "workload_kind": "llmservice", "gpu_resource": "huawei.com/npu",
        "scheduler_name": "volcano", "gpu_request_resource": "volcano.sh/Ascend910B4-1",
    }
    edited = (await client.put(f"/api/v1/clusters/{created['id']}", json=body)).json()
    assert edited["scheduler_name"] == "volcano"
    assert edited["gpu_request_resource"] == "volcano.sh/Ascend910B4-1"

    # And both are among what a cluster's row sets for its driver.
    from app.control.launch.clusters import _ROW_MAP

    assert _ROW_MAP["scheduler_name"] == "k8s_scheduler_name"
    assert _ROW_MAP["gpu_request_resource"] == "k8s_gpu_request_resource"


async def test_pod_keys_round_trip_one_per_line_and_bad_ones_are_refused(client):
    created = await _add(client)
    assert created["pod_labels"] == "" and created["pod_annotations"] == ""
    body = {
        "name": "gpu-cluster-a", "kubeconfig": "", "namespace": "gpu-test",
        "workload_kind": "llmservice",
        "pod_labels": " example.com/pool = whole-card-pool ",
        "pod_annotations": "hami.io/resource-pool=whole-card-pool, hami.io/compute-mode=whole",
    }
    edited = (await client.put(f"/api/v1/clusters/{created['id']}", json=body)).json()
    assert edited["pod_labels"] == "example.com/pool=whole-card-pool"
    assert edited["pod_annotations"] == (
        "hami.io/resource-pool=whole-card-pool\nhami.io/compute-mode=whole")

    for field, bad, why in (
        ("pod_labels", "pool", "key=value"),
        ("pod_labels", "a/b=has space", "label value"),
        ("pod_labels", "autotune.modelsphere.dev/run=1", "AutoTune sets"),
        ("pod_annotations", "Bad_Prefix/x=1", "DNS subdomain"),
    ):
        resp = await client.put(f"/api/v1/clusters/{created['id']}", json={**body, field: bad})
        assert resp.status_code == 422 and why in resp.text, (field, bad, resp.text)
    # An annotation's value is free text.
    ok = await client.put(f"/api/v1/clusters/{created['id']}",
                          json={**body, "pod_annotations": "note=any text: a/b c"})
    assert ok.status_code == 200

    from app.control.launch.clusters import _ROW_MAP

    assert _ROW_MAP["pod_labels"] == "k8s_pod_labels"
    assert _ROW_MAP["pod_annotations"] == "k8s_pod_annotations"
