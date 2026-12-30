"""Agent hosting (plan P3d): the platform runs a hosted kind's pod for a
workspace while it runs, takes it down on pause and stop, keeps its volume,
and gives it a fresh token and the LLM endpoint the settings name, never
writing either into the pod's spec."""

from __future__ import annotations

import pytest
from sqlalchemy.orm import Session

from app.db.models import AgentKindRow, Cluster, LlmEndpoint, Workspace
from app.workspaces import hosting
from tests.test_workspaces import _ticks, stack  # noqa: F401

POD = {"containers": [
    {"name": "runtime", "image": "reg/agent:1", "command": ["node", "/app/main.ts"],
     "env": {"TA_URL": "{api}", "TA_WORKSPACE": "{workspace}", "TA_TOKEN": "{token}",
             "TA_LLM_BASE_URL": "{llm.base_url}", "TA_LLM_MODEL": "{llm.model}",
             "TA_LLM_API_KEY": "{llm.api_key}", "STYLE": "{params.style}"},
     "mounts": {"/ws": "ws", "/runtime": "runtime"}},
    {"name": "sandbox", "image": "reg/sandbox:1", "env": {"TA_TOKEN": "{token}"},
     "mounts": {"/ws": "ws"}, "workdir": "/ws"},
]}


@pytest.mark.parametrize("managed", [False, True])
@pytest.mark.parametrize("count", [1, 2])
def test_agents_without_mounts_need_no_storage_or_image_utilities(managed, count):
    ws = Workspace(id=4, agent={"hosting": "hosted"}, isolated=managed, hands_off=managed)
    containers = [
        {"name": "agent", "image": "reg/distroless:1", "env": {"TOKEN": "{token}"}},
        {"name": "sidecar", "image": "reg/metrics:1", "mounts": {}},
    ]
    kind = AgentKindRow(pod=hosting.check_pod({"containers": containers[:count]}))
    conf = {"api_url": "https://agent.example/api/v1", "gateway_ip": "192.0.2.10",
            "storage_class": "ceph-block", "volume_gi": 20}
    with Session() as session:
        secret, sts = hosting.manifests(session, ws, kind, conf, "test-token")
    pod = sts["spec"]["template"]["spec"]
    assert "volumeClaimTemplates" not in sts["spec"]
    assert "persistentVolumeClaimRetentionPolicy" not in sts["spec"]
    assert not pod.get("initContainers") and not pod.get("volumes")
    assert len(pod["containers"]) == count
    assert all(not c.get("volumeMounts") for c in pod["containers"])
    assert not pod["automountServiceAccountToken"]
    assert secret["stringData"]["token"] == "test-token" and "test-token" not in str(sts)
    if managed:
        assert pod["dnsPolicy"] == "None"
        assert pod["dnsConfig"]["nameservers"] == ["127.0.0.1"]
        assert pod["hostAliases"] == [{"ip": "192.0.2.10", "hostnames": ["agent.example"]}]


class FakeKube:
    def __init__(self):
        self.objects: dict[tuple[str, str], dict] = {}
        self.deleted: list[tuple[str, str]] = []

    def apply(self, manifest):
        for item in manifest if isinstance(manifest, list) else [manifest]:
            self.objects[(item["kind"].lower(), item["metadata"]["name"])] = item
            if item["kind"] == "StatefulSet":
                name = item["metadata"]["name"] + "-0"
                self.objects[("pod", name)] = {"spec": {"nodeName": "a100-5"}, "status": {
                    "phase": "Running", "containerStatuses": [
                        {"ready": True, "restartCount": 0, "state": {"running": {}}}] * 2}}

    def get(self, resource, name):
        return self.objects.get((resource, name))

    def delete(self, resource, name):
        self.deleted.append((resource, name))
        self.objects.pop((resource, name), None)
        if resource == "statefulset":
            self.objects.pop(("pod", f"{name}-0"), None)

    def logs(self, selector, tail=200):
        return f"logs of {selector}"


def test_agent_image_snapshot_uses_only_declared_container_references():
    digest = "sha256:" + "a" * 64
    row = AgentKindRow(hosting="hosted", image="reg/agent:1", digest_map={"runtime": digest})
    first = {"tag": row.image, "digest": ""}
    assert hosting.agent_image_snapshot(row) == {"image": first}
    helper = f"reg/helper@{digest}"
    row.pod = {"containers": [
        {"name": "runtime", "image": row.image, "env": {"KEY": "{llm.api_key}"}},
        {"name": "helper", "image": helper, "command": ["private"]},
    ]}
    assert hosting.agent_image_snapshot(row) == {
        "image": first,
        "images": {"runtime": row.image, "helper": helper},
        "digest_map": {"helper": digest},
    }


@pytest.mark.parametrize("legacy, stop_at", [
    pytest.param(False, "running", id="False"), pytest.param(True, "running", id="True"),
    pytest.param(False, "paused", id="paused"), pytest.param(False, "waiting", id="waiting"),
])
async def test_a_hosted_agent_runs_while_its_workspace_runs(
    stack, monkeypatch, legacy, stop_at,  # noqa: F811
):
    http, sup, factory, configs = stack
    kube = FakeKube()
    monkeypatch.setattr(hosting, "kube_for", lambda session, conf: kube)
    with factory() as s:
        s.add(Cluster(id=7, name="agents", namespace="agents"))
        endpoint = LlmEndpoint(id=3, name="kimi", base_url="http://llm/v1/", model="kimi-k3")
        endpoint.set_api_key("sk-secret")
        s.add(endpoint)
        s.commit()

    bad = await http.post("/agents", json={"kind": "ta", "version": "1", "contract": "1",
                                           "hosting": "hosted"})
    assert bad.status_code == 422 and bad.json()["error"]["problems"][0]["path"] == "/pod"
    kind = await http.post("/agents", json={"kind": "ta", "version": "1", "contract": "1",
                                            "hosting": "hosted", "pod": POD,
                                            "capabilities": ["steer"]})
    assert kind.status_code == 201, kind.text
    assert kind.json()["image"] == "reg/agent:1"

    r = await http.post("/targets", json={"model": {"hf_id": "Qwen/Qwen3.6"}, "card_type": "H100",
                                          "benchmark": "bench", "objective": "x",
                                          "model_path": "/models/qwen"})
    target = r.json()["id"]
    body = {"name": "hosted", "target": {"id": target}, "search": {"start": {"config": configs[0]}},
            "grant": {"pool":"test","nodes":["node-1"],"cards_per_node":4, "hours": 2},
            "agent": {"kind": "ta", "params": {"style": "careful"}}}
    refused = await http.post("/workspaces", json=body)
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "not_supported"

    nope = await http.put("/agents/hosting", json={"cluster": 99, "api_url": "http://x"})
    assert nope.status_code == 422
    put = await http.put("/agents/hosting", json={
        "cluster": 7, "namespace": "agents", "llm_endpoint": 3, "api_url": "http://plat/api/v1/",
        "node_selector": {"kubernetes.io/hostname": "a100-5"}, "storage_class": "ceph-block"})
    assert put.status_code == 200, put.text
    assert put.json()["api_url"] == "http://plat/api/v1"

    ws = (await http.post("/workspaces", json=body)).json()
    wid = ws["id"]
    assert ws["agent"]["image"] == {"tag": "reg/agent:1", "digest": ""}
    assert ws["agent"]["images"] == {"runtime": "reg/agent:1", "sandbox": "reg/sandbox:1"}
    assert ws["agent"]["digest_map"] == {}
    # Older Workspaces still resolve the whole registered pod when started.
    if legacy:
        with factory.begin() as db:
            old = db.get(Workspace, int(wid))
            old.agent = {k: v for k, v in old.agent.items() if k not in {"images", "digest_map"}}
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 1)
    name = f"agent-ws{wid}"
    secret = kube.objects[("secret", name)]
    assert secret["stringData"]["llm_api_key"] == secret["stringData"]["token"]
    assert secret["stringData"]["token"].startswith("atk_")
    sts = kube.objects[("statefulset", name)]
    spec = sts["spec"]["template"]["spec"]
    assert "persistentVolumeClaimRetentionPolicy" not in sts["spec"]
    assert spec["nodeSelector"] == {"kubernetes.io/hostname": "a100-5"}
    assert sts["spec"]["volumeClaimTemplates"][0]["spec"]["storageClassName"] == "ceph-block"
    env = {e["name"]: e for e in spec["containers"][0]["env"]}
    assert env["TA_URL"]["value"] == "http://plat/api/v1" and env["TA_WORKSPACE"]["value"] == wid
    assert env["TA_LLM_BASE_URL"]["value"] == "http://plat/api/v1/llm-proxy"
    assert env["STYLE"]["value"] == "careful"
    assert env["TA_TOKEN"]["valueFrom"]["secretKeyRef"] == {"name": name, "key": "token"}
    assert "sk-secret" not in str(sts) and "atk_" not in str(sts), "secrets stay in the Secret"
    assert spec["containers"][1]["workingDir"] == "/ws"
    assert spec["initContainers"][0]["command"] == ["mkdir", "-p", "/data/runtime", "/data/ws"]

    # The token works for the agent, and the workspace shows the pod.
    token = secret["stringData"]["token"]
    beat = await http.post(f"/workspaces/{wid}/agent/heartbeat", json={},
                           headers={"Authorization": f"Bearer {token}"})
    assert beat.status_code == 200
    _ticks(sup, 1)
    current = (await http.get(f"/workspaces/{wid}")).json()["agent"]
    if legacy:
        assert "images" not in current and "digest_map" not in current
    else:
        assert current["images"] == ws["agent"]["images"] and current["digest_map"] == {}
    shown = current["pod"]
    assert shown["applied"] and shown["pod"]["phase"] == "Running" and shown["pod"]["ready"]
    assert (await http.post(f"/workspaces/{wid}/agent/restart")).status_code == 202
    assert ("pod", f"{name}-0") in kube.deleted
    assert "logs of autotune/workspace=" in (await http.get(f"/workspaces/{wid}/agent/logs")).text

    # Paused: the pod goes, the Secret and the volume stay; resumed: back, a new token.
    await http.post(f"/workspaces/{wid}/pause")
    assert (await http.post(f"/workspaces/{wid}/agent/restart")).status_code == 409
    _ticks(sup, 1)
    assert ("statefulset", name) in kube.deleted and ("secret", name) not in kube.deleted
    assert ("statefulset", name) not in kube.objects
    if stop_at != "paused":
        assert (await http.post(f"/workspaces/{wid}/resume")).status_code == 202
    if stop_at == "running":
        _ticks(sup, 2)
        assert kube.objects[("secret", name)]["stringData"]["token"] != token
        assert ("statefulset", name) in kube.objects
    assert (await http.get(f"/workspaces/{wid}")).json()["status"] == stop_at
    last_token = kube.objects[("secret", name)]["stringData"]["token"]

    # Stopping cannot replace a pod, even before the worker sees the request.
    await http.post(f"/workspaces/{wid}/stop")
    assert (await http.post(f"/workspaces/{wid}/agent/restart")).status_code == 409
    _ticks(sup, 3)
    assert kube.deleted.count(("pod", f"{name}-0")) == 1
    assert kube.deleted.count(("secret", name)) == 1
    assert ("statefulset", name) not in kube.objects and ("secret", name) not in kube.objects
    with factory() as s:
        row = s.get(Workspace, int(wid))
        assert row.status == "stopped" and not row.pod_applied
    for expired in (token, last_token):
        dead = await http.post(f"/workspaces/{wid}/agent/heartbeat", json={},
                               headers={"Authorization": f"Bearer {expired}"})
        assert dead.status_code == 401


async def test_stopping_never_launches_a_fresh_agent(stack):  # noqa: F811
    _, _, factory, _ = stack
    kube = FakeKube()
    with factory() as session:
        agent = {"kind": "hosted", "version": "1", "hosting": "hosted"}
        session.add(AgentKindRow(**agent, pod=hosting.check_pod(POD)))
        ws = Workspace(status="stopping", owner_id=1, agent=agent)
        session.add(ws)
        session.flush()
        hosting._one(session, kube, {"api_url": "https://product.test/api/v1"}, ws)
        assert not ws.pod_applied and not kube.objects


def _ordinary_workspace(session):
    session.add(Cluster(id=7, name="agents", namespace="default-agents"))
    agent = {"kind": "hosted", "version": "1", "hosting": "hosted"}
    session.add(AgentKindRow(**agent, pod=hosting.check_pod(POD)))
    ws = Workspace(status="running", owner_id=1, agent=agent)
    session.add(ws)
    session.flush()
    hosting.put_settings(session, {"cluster": 7, "api_url": "https://agent.test/api/v1"}, 1)
    return ws


async def test_removed_host_cannot_launch_from_stale_settings(stack, monkeypatch):  # noqa: F811
    _, _, factory, _ = stack
    kube = FakeKube()
    monkeypatch.setattr(hosting, "kube_for", lambda session, conf: kube)
    with factory.begin() as session:
        ws = _ordinary_workspace(session)
        # The previous hosting target vanished between reading the setting
        # and acquiring the cluster row for the first launch.
        previous = hosting.settings(session)
        session.delete(session.get(Cluster, 7))
        session.flush()
        monkeypatch.setattr(hosting, "settings", lambda _: previous)
        hosting.reconcile(session)
        assert not kube.objects and not ws.pod_applied


@pytest.mark.parametrize("move", [{"namespace": "other"}, {"cluster": 8}])
async def test_running_agent_keeps_its_original_host(stack, monkeypatch, move):  # noqa: F811
    from app.workspaces import core

    http, _, factory, _ = stack
    kube = FakeKube()
    locations = []

    def resolve(session, conf):
        locations.append((conf["cluster"], conf["namespace"]))
        return kube

    monkeypatch.setattr(hosting, "kube_for", resolve)
    with factory.begin() as session:
        session.add(Cluster(id=8, name="other"))
        ws = _ordinary_workspace(session)
        hosting.reconcile(session)
        wid = ws.id
    locations.clear()
    new = {"cluster": 7, "api_url": "https://agent.test/api/v1", **move}
    assert (await http.put("/agents/hosting", json=new)).status_code == 200
    with factory.begin() as session:
        ws = session.get(Workspace, wid)
        hosting.reconcile(session)
        hosting.logs(session, ws)
        hosting.restart(session, ws)
        if "namespace" in move:
            core.pause(session, ws, actor="admin")
            hosting.reconcile(session)
            assert set(kube.objects) == {("secret", f"agent-ws{wid}")}
        core.request_stop(session, ws, by="admin", reason="user")
        if ws.status == "stopping":
            core._advance_one(session, ws)
        hosting.reconcile(session)
        assert ws.status == "stopped" and not ws.pod_applied
    assert set(locations) == {(7, "default-agents")}
    assert not kube.objects


@pytest.mark.parametrize("failure", ["secret", "statefulset", "read"])
async def test_stop_after_interrupted_agent_launch(stack, monkeypatch, failure):  # noqa: F811
    from app.db.models import ApiKey
    from app.workspaces import core

    _, _, factory, _ = stack
    kube = FakeKube()
    monkeypatch.setattr(hosting, "kube_for", lambda session, conf: kube)
    apply = kube.apply

    def interrupted(objects):
        apply(objects[:1] if failure == "secret" else objects)
        if failure != "read":
            raise TimeoutError("apply response lost")

    def unavailable(resource, name):
        raise TimeoutError("pod read failed")

    with factory.begin() as session, monkeypatch.context() as fault:
        ws = _ordinary_workspace(session)
        wid = ws.id
        fault.setattr(kube, "apply", interrupted)
        fault.setattr(kube, "get", unavailable)
        hosting.reconcile(session)
        assert ("secret", f"agent-ws{wid}") in kube.objects
    with factory.begin() as session:
        ws = session.get(Workspace, wid)
        # Only an acknowledged deployment owns a usable workspace token.
        assert session.query(ApiKey).filter_by(workspace_id=wid).count() == int(failure == "read")
        core.request_stop(session, ws, by="admin", reason="user")
        core._advance_one(session, ws)
        hosting.reconcile(session)
        assert ws.status == "stopped" and not ws.pod_applied
    assert not kube.objects


async def test_missing_agent_cluster_blocks_only_hosted_workspaces(stack):  # noqa: F811
    http, _, factory, configs = stack
    with factory() as session:
        session.add(Cluster(id=7, name="agents", namespace="agents"))
        session.commit()
    conf = {"cluster": 7, "api_url": "http://platform/api/v1"}
    assert (await http.put("/agents/hosting", json=conf)).status_code == 200
    with factory() as session:
        # Simulate a database where an earlier release allowed deleting this cluster.
        session.delete(session.get(Cluster, 7))
        session.commit()
    for kind, pod in (("hosted", {"pod": POD}), ("external", {})):
        registered = await http.post("/agents", json={
            "kind": kind, "version": "1", "contract": "1", "hosting": kind, **pod,
        })
        assert registered.status_code == 201, registered.text
    target = await http.post("/targets", json={
        "model": {"hf_id": "Qwen/Qwen3.6"}, "card_type": "H100", "benchmark": "bench",
        "objective": "x", "model_path": "/models/qwen",
    })
    body = {"target": {"id": target.json()["id"]}, "search": {"start": {"config": configs[0]}},
            "grant": {"pool": "test", "hours": 1}, "agent": {"kind": "hosted"}}
    refused = await http.post("/workspaces", json=body)
    assert refused.status_code == 422
    error = refused.json()["error"]
    assert error["code"] == "not_supported" and error["problems"][0]["path"] == "/agent/kind"
    assert "cluster 7" in error["message"] and "/api/v1/agents/hosting" in error["message"]
    assert (await http.get("/workspaces")).json()["items"] == []

    external = await http.post("/workspaces", json={**body, "agent": {"kind": "external"}})
    assert external.status_code == 201, external.text
    assert not external.json()["agent"].keys() & {"images", "digest_map"}
    assert (await http.put("/agents/hosting", json={**conf, "cluster": 1})).status_code == 200
    assert (await http.post("/workspaces", json=body)).status_code == 201


async def test_portable_agent_for_online_model_draft(stack):  # noqa: F811
    """Exercise the v1 mapping without contacting a replica or launching any workload."""
    from pathlib import Path

    import yaml

    http, _, _, _ = stack
    manifest = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "agents/multi-container.yaml").read_text()
    )
    registration = {key: manifest[key] for key in (
        "kind", "version", "hosting", "contract", "capabilities", "params_schema", "pod"
    )}
    agent = await http.post("/agents", json=registration)
    assert agent.status_code == 201, agent.text
    assert set(agent.json()["digest_map"]) == {"runtime", "sandbox"}
    assert (await http.put("/agents/hosting", json={
        "cluster": 1, "api_url": "http://test/api/v1"
    })).is_success
    pinned = {key: manifest[key] for key in ("kind", "version", "params")}
    draft = await http.post("/workspaces", json={
        "target": {"model": {"hf_id": "example/online"},
                   "workload": {"online": {"endpoint": "demo"}}},
        "grant": {"pool": "test", "cards_per_node": 2, "hours": 1},
        "agent": pinned,
    })
    assert draft.status_code == 201, draft.text
    assert draft.json()["status"] == "draft"
    assert draft.json()["agent"]["images"] == {
        c["name"]: c["image"] for c in manifest["pod"]["containers"]
    }
    assert draft.json()["agent"]["digest_map"] == agent.json()["digest_map"]
    for key, value in pinned.items():
        assert draft.json()["agent"][key] == value


async def test_live_isolation_cleanup(stack, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from app.db.models import User
    from app.workspaces import core

    http, _, factory, _ = stack
    fake = FakeKube()
    locations = []

    def kube(session, conf):
        locations.append(conf["namespace"])
        return fake

    monkeypatch.setattr(hosting, "kube_for", kube)
    with factory() as session:
        owner = session.query(User).first()
        ws = Workspace(status="running", owner_id=owner.id, owner=owner.username,
                       isolated=True, hands_off=True, pod_applied=True,
                       agent={"hosting": "hosted"}, deadline=datetime.now(UTC)+timedelta(hours=1),
                       hosting={"applied": True,
                                "location": {"cluster": 1, "namespace": "arena-original"}})
        session.add(ws)
        session.flush()
        wid = ws.id
        token = core.issue_token(session, ws)
        session.commit()
        hosting.reconcile(session)
        session.commit()
        assert ws.status == "stopping"
        assert not ws.pod_applied
    assert locations == ["arena-original"]
    assert fake.deleted == [("statefulset", f"agent-ws{wid}"), ("secret", f"agent-ws{wid}")]
    old = await http.get(f"/workspaces/{wid}", headers={"Authorization": f"Bearer {token}"})
    assert old.status_code == 401


async def test_first_launch_serializes_with_cluster_deletion(monkeypatch):
    """Exercise the PostgreSQL row lock in a private schema. Fake only Kubernetes."""
    import asyncio
    from uuid import uuid4

    from fastapi import HTTPException
    from sqlalchemy import create_engine, select, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from app.api.clusters import delete_cluster
    from app.core.config import get_settings
    from app.db.base import Base
    from app.db.models import PlatformSetting, User

    url = make_url(get_settings().sync_database_url)
    if url.get_backend_name() != "postgresql":
        pytest.skip("cluster deletion serialization requires Postgres")
    schema = "hosting_" + uuid4().hex
    sync = create_engine(url, connect_args={
        "options": f"-c search_path={schema}", "connect_timeout": 3,
    })
    try:
        with sync.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {schema}"))
    except OperationalError:
        sync.dispose()
        pytest.skip("no Postgres reachable for the cluster deletion test")

    engine = create_async_engine(
        url.set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": schema}},
    )
    factory = sessionmaker(sync)
    kube = FakeKube()
    monkeypatch.setattr(hosting, "kube_for", lambda *_: kube)
    try:
        Base.metadata.create_all(sync)
        with factory.begin() as db:
            db.add(User(id=1, username="admin", password_hash="x"))
            db.flush()
            _ordinary_workspace(db)
        async with AsyncSession(engine) as deleting:
            pid = await deleting.scalar(text("SELECT pg_backend_pid()"))
            admin = await deleting.get(User, 1)
            with factory.begin() as launching:
                hosting.reconcile(launching)
                assert launching.scalar(select(Workspace)).pod_applied
                # Clear the default before the first launch commits its cleanup location.
                with factory.begin() as changed:
                    changed.delete(changed.get(PlatformSetting, hosting.SETTING))
                task = asyncio.create_task(delete_cluster(7, admin, deleting))
                # Observe the actual lock dependency instead of relying on a fixed delay.
                blocked = text("SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))")
                async with asyncio.timeout(5):
                    while not launching.scalar(blocked, {"pid": pid}):
                        assert not task.done(), "delete did not wait for launch"
                        await asyncio.sleep(0.01)
            with pytest.raises(HTTPException) as error:
                await asyncio.wait_for(task, timeout=5)
            assert error.value.status_code == 409 and "agent resources" in error.value.detail
    finally:
        await engine.dispose()
        with sync.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        sync.dispose()
