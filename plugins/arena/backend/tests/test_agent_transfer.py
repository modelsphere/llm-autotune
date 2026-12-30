"""An Arena enrollment must remain usable on a separate Core-only installation."""

from contextlib import asynccontextmanager

import httpx
import pytest
import yaml
from app import plugins
from app.api import v1
from app.api.v1 import setup, workspaces
from app.control.recipe.legacy import from_fields
from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import Cluster, LlmEndpoint, Pool, User
from app.evaluation.llmbench import LLMBenchClient
from app.ledger import configs
from app.workspaces import hosting
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from autotune_arena.models import ArenaAgentCheck

from .test_arena_e2e import FakeHost, hosted, stack  # noqa: F401

PRODUCT_API = "https://product.example.test/api/v1"
HELPER = "registry.test/helper@sha256:" + "b" * 64
OBSERVER = "registry.test/observer@sha256:" + "c" * 64


async def _enrollment_yaml(source, depth):
    client, admin, owner = source["client"], source["admin"], source["alice"]
    tournaments = "/api/v1/arena/tournaments"
    slug = f"cup-{depth}"
    created = await client.post(tournaments, headers=admin, json={"slug": slug, "name": slug})
    assert created.is_success, created.text
    cup = f"{tournaments}/{slug}"
    assert (await client.post(cup + "/open", headers=admin)).is_success
    enrolled = await client.post(
        cup + "/enrollments", headers=owner,
        json={"agent_kind": "winner", "agent_version": "1.0", "params": {"depth": depth}},
    )
    assert enrolled.status_code == 201, enrolled.text
    exported = await client.get(
        f"{cup}/enrollments/{enrolled.json()['id']}/export", headers=admin,
    )
    assert exported.status_code == 200, exported.text
    doc = exported.json()
    assert doc["schema_version"] == "2"
    assert doc["values"] == {"depth": depth} and doc["params"]["depth"]["default"] == 2
    assert not (doc.keys() & {"owner", "llm_endpoint", "workspace", "status", "score"})
    return yaml.safe_dump(doc, sort_keys=False).encode()


@asynccontextmanager
async def _product(path, monkeypatch):
    """Fresh DB and product identities. Only the exported YAML crosses installations."""
    monkeypatch.setattr(plugins, "enabled", lambda: ())
    host = FakeHost()
    monkeypatch.setattr(hosting, "kube_for", lambda *args: host)
    monkeypatch.setattr(
        LLMBenchClient, "get_benchmark", lambda *_: {"is_locked": True, "config_hash": "test"},
    )
    app = FastAPI()
    v1.install(app)
    app.include_router(workspaces.router, prefix="/api/v1")
    app.include_router(setup.router, prefix="/api/v1")
    sync = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(sync)
    factory = sessionmaker(sync, expire_on_commit=False)
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def session():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_async_session] = session
    with factory.begin() as db:
        admin = User(id=11, username="operator", password_hash="x", role="admin")
        user = User(id=12, username="engineer", password_hash="x", role="user")
        model = LlmEndpoint(id=17, name="local", base_url="https://model.invalid", model="planner")
        model.set_api_key("test-model-secret")
        db.add_all([admin, user, model, Cluster(id=20, name="local", namespace="agents")])
        db.flush()
        db.add(Pool(id=23, name="target", cluster_id=20, gpu_type="H100"))
        recipe = from_fields(
            engine="sglang", image="sglang:v1", served_model_name="qwen", engine_args={"tp": 1},
        )
        start = str(configs.record(db, recipe, model="qwen").id)
    owner = {"Authorization": "Bearer " + create_token(user)}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=PRODUCT_API,
            headers={"Authorization": "Bearer " + create_token(admin)},
        ) as client:
            configured = await client.put(
                "/agents/hosting", json={"cluster": 20, "llm_endpoint": 17, "api_url": PRODUCT_API},
            )
            assert configured.status_code == 200, configured.text
            target = await client.post("/targets", headers=owner, json={
                "model": {"hf_id": "qwen"}, "card_type": "H100", "benchmark": "bench",
                "objective": "x", "model_path": "/models/qwen",
            })
            assert target.status_code == 201, target.text
            # Intentionally omit agent, as on the production Workspace creation path.
            body = {
                "target": {"id": target.json()["id"]}, "search": {"start": {"config": start}},
                "grant": {"pool": "target", "hours": 1},
            }
            yield client, owner, body, factory, host
    finally:
        await engine.dispose()
        sync.dispose()


async def _start_brief(product, wid, depth, registered):
    client, user, _, factory, host = product
    path = f"/workspaces/{wid}"
    assert (await client.post(path + "/brief", headers=user)).status_code == 202
    with factory.begin() as db:
        hosting.reconcile(db)
    name = "agent-ws" + wid
    secret = host.objects["secret", name]["stringData"]
    assert secret["token"] == secret["llm_api_key"]
    pod = host.objects["statefulset", name]["spec"]["template"]["spec"]
    assert "test-model-secret" not in str(pod) and secret["token"] not in str(pod)
    containers = pod["containers"]
    assert [(c["name"], c["image"]) for c in containers] == [
        (c["name"], c["image"]) for c in registered["pod"]["containers"]
    ]
    env = {v["name"]: v for v in containers[0]["env"]}
    assert env["DEPTH"]["value"] == str(depth)
    assert env["AUTOTUNE_API"]["value"] == PRODUCT_API
    assert env["AUTOTUNE_WORKSPACE"]["value"] == wid
    assert env["LLM_BASE_URL"]["value"] == PRODUCT_API + "/llm-proxy"
    for var, key in (("AUTOTUNE_TOKEN", "token"), ("LLM_API_KEY", "llm_api_key")):
        assert env[var]["valueFrom"]["secretKeyRef"] == {"name": name, "key": key}
    if len(containers) > 1:
        for sidecar in containers[1:]:
            assert sidecar["command"] == [sidecar["name"]] and sidecar["workingDir"] == "/work"
            assert not sidecar["env"]
        assert all(c["volumeMounts"][0]["subPath"] == "shared" for c in containers)
    headers = {"Authorization": "Bearer " + secret["token"]}
    response = await client.post(
        path + "/agent/heartbeat", json={"doing": "planning"}, headers=headers,
    )
    assert response.status_code == 200, response.text
    return headers


@pytest.mark.parametrize("sidecars", [
    pytest.param({}, id="shorthand"),
    pytest.param({"helper": hosted("winner", "1.0")["image"]}, id="shared-image"),
    pytest.param({"helper": HELPER}, id="runtime-and-helper"),
    pytest.param({"helper": HELPER, "observer": OBSERVER}, id="three-images"),
])
async def test_enrollment_to_product_default(stack, tmp_path, monkeypatch, sidecars):  # noqa: F811
    implementation = {
        **hosted("winner", "1.0"), "capabilities": ["brief"],
        "params": {"depth": {"default": 2, "max": 8}},
    }
    images = {"runtime" if sidecars else "agent": implementation["image"], **sidecars}
    if sidecars:
        implementation["pod"] = {"containers": [
            {"name": "runtime", "image": implementation.pop("image"),
             "env": {"AUTOTUNE_API": "{api}", "AUTOTUNE_WORKSPACE": "{workspace}",
                     "AUTOTUNE_TOKEN": "{token}", "DEPTH": "{params.depth}",
                     "LLM_BASE_URL": "{llm.base_url}", "LLM_API_KEY": "{llm.api_key}"},
             "mounts": {"/work": "shared"}},
            *[{"name": name, "image": image, "cpu": "0.25", "mounts": {"/work": "shared"},
               "workdir": "/work", "command": [name]} for name, image in sidecars.items()],
        ]}
    else:
        implementation["cpu"] = "0.5"  # Arena's registration form uses fractional cores.
        implementation["env"] = {"DEPTH": "{params.depth}"}
    registered = await stack["client"].post(
        "/api/v1/agents", headers=stack["alice"], json=implementation,
    )
    assert registered.status_code == 201, registered.text
    assert registered.json()["digest_map"] == {
        name: image.split("@")[1] for name, image in images.items()
    }
    # The full CPU check is exercised by the scoring and handoff test.
    with stack["factory"].begin() as db:
        db.add(ArenaAgentCheck(agent_kind="winner", agent_version="1.0", status="passed"))
    first = await _enrollment_yaml(stack, 3)
    second = await _enrollment_yaml(stack, 7)

    async with _product(tmp_path / "core.db", monkeypatch) as product:
        client, user, body, _, _ = product
        workspace_ids = []
        assert (await client.get("/agents")).json()["items"] == []
        for depth, document in [(3, first), (7, second)]:
            imported = await client.post(
                "/agents/import", content=document, headers={"Content-Type": "application/yaml"},
            )
            assert imported.status_code == 201, imported.text
            item = imported.json()["registered"]
            assert item["digest_map"] == registered.json()["digest_map"]
            assert item["owner"] == "operator"
            assert item["pod"] == registered.json()["pod"]
            agent = imported.json()["agent"]
            assert agent == {"kind": "winner", "version": "1.0", "params": {"depth": depth}}
            # Importing a configuration must not select it implicitly.
            previous = await client.get("/agents?status=active", headers=user)
            if depth == 3:
                assert "default_agent" not in previous.json()
            else:
                assert previous.json()["default_agent"]["params"] == {"depth": 3}
            selected = await client.put("/agents/default", json=agent)
            assert selected.status_code == 200, selected.text
            assert selected.json()["default_agent"] == agent
            created = await client.post("/workspaces", headers=user, json=body)
            assert created.status_code == 201, created.text
            ws = created.json()
            assert ws["owner"] == "engineer"
            assert all(ws["agent"][key] == value for key, value in agent.items())
            assert ws["agent"]["llm"]["metered"] is True
            assert ws["agent"]["images"] == images
            assert ws["agent"]["digest_map"] == item["digest_map"]
            workspace_ids.append(ws["id"])
        # Changing only the final container must conflict even if the runtime is unchanged.
        changed = yaml.safe_load(first)
        last = changed["pod"]["containers"][-1]
        last["image"] = last["image"].split("@")[0] + "@sha256:" + "d" * 64
        conflict = await client.post(
            "/agents/import", content=yaml.safe_dump(changed),
            headers={"Content-Type": "application/yaml"},
        )
        assert conflict.status_code == 409, conflict.text
        catalog = (await client.get("/agents", headers=user)).json()
        assert catalog["default_agent"]["params"] == {"depth": 7}
        assert [a["digest_map"] for a in catalog["items"]] == [registered.json()["digest_map"]]
        # Start both Briefs after the second promotion. The first Workspace still uses
        # the parameters it was created with and obtains a distinct scoped credential.
        first_id, second_id = workspace_ids
        await _start_brief(product, first_id, 3, registered.json())
        second_agent = await _start_brief(product, second_id, 7, registered.json())
        denied = await client.post(
            f"/workspaces/{first_id}/agent/heartbeat", json={}, headers=second_agent,
        )
        assert denied.status_code == 403
