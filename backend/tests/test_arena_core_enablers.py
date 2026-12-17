"""Tests for Milestone 1 Core platform enablers for TuningAgent Arena:
- Categorized site-wide admin settings & LlmEndpoint 3-part pricing
- Lightweight transparent LLM metering proxy (OpenAI + Anthropic, SSE + JSON, budget cutoff)
- Strict workspace-token Ledger isolation & hands-off mode
- Self-service AgentKind registration, attribution, namespace protection & resource envelope
- Unified live-editable MachinePools, ANY-OF allocation scheduling, and pool preflight
"""

from __future__ import annotations

import itertools

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api.v1 import llm_proxy
from app.api.v1 import workspaces as ws_route
from app.control.orchestrator.supervisor import Supervisor
from app.control.recipe.legacy import from_fields
from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import (
    Cluster,
    Machine,
    MachineState,
    Result,
    Run,
    RunStatus,
    User,
    UserRole,
    Workspace,
)
from app.ledger import configs as ledger_configs
from app.main import app
from app.workspaces import hosting
from tests.fakes import CompletingDriver, StubEvaluator

_counter = itertools.count()


class _FakeLLMBench:
    def __init__(self, *a, **k):
        pass

    def get_benchmark(self, slug):
        return {"is_locked": True, "config_hash": "abcd1234"} if slug == "bench" else None


@pytest_asyncio.fixture
async def env(monkeypatch, tmp_path):
    monkeypatch.setattr(ws_route, "LLMBenchClient", _FakeLLMBench)
    path = tmp_path / f"arena_core_{next(_counter)}.db"
    sync = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(sync)
    factory = sessionmaker(sync, expire_on_commit=False)
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    afactory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with afactory() as session:
            yield session

    app.dependency_overrides[get_async_session] = _session
    with factory() as s:
        admin = User(id=1, username="admin", password_hash="x", role=UserRole.ADMIN.value)
        alice = User(id=2, username="alice", password_hash="x", role=UserRole.USER.value)
        bob = User(id=3, username="bob", password_hash="x", role=UserRole.USER.value)
        s.add_all([admin, alice, bob])
        s.add(Machine(id=1, name="h100-a", host="10.0.0.1", gpu_count=8, gpu_type="H100",
                      state=MachineState.AVAILABLE.value))
        s.add(Machine(id=2, name="h100-b", host="10.0.0.2", gpu_count=8, gpu_type="H100",
                      state=MachineState.AVAILABLE.value))
        s.add(Machine(id=3, name="b200-a", host="10.0.0.3", gpu_count=8, gpu_type="B200",
                      state=MachineState.AVAILABLE.value))
        s.add(Cluster(id=1, name="agent-cluster", namespace="autotune", in_cluster=True))
        c1 = ledger_configs.record(
            s,
            from_fields(engine="sglang", image="img:1", served_model_name="qwen",
                        engine_args={"tp": 2, "mem-fraction-static": 0.85}),
            model="qwen",
        )
        c2 = ledger_configs.record(
            s,
            from_fields(engine="sglang", image="img:1", served_model_name="qwen",
                        engine_args={"tp": 2, "mem-fraction-static": 0.92}),
            model="qwen",
        )
        # External measurement on c2 that an isolated workspace must never see.
        ext_run = Run(machine_id=1, benchmark_slug="bench", status=RunStatus.SUCCEEDED.value)
        s.add(ext_run)
        s.flush()
        s.add(
            Result(
                run_id=ext_run.id,
                source="llmbench",
                config_id=c2.id,
                benchmark_hash="abcd1234",
                method="llmbench",
                passed=True,
                metrics={"throughput": 999.0},
            )
        )
        s.commit()
        admin_tok = create_token(admin)
        alice_tok = create_token(alice)
        bob_tok = create_token(bob)
        c1_id, c2_id = str(c1.id), str(c2.id)

    sup = Supervisor(factory, health_evaluator=StubEvaluator(), bench_evaluator=StubEvaluator())
    sup.driver = CompletingDriver()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield {
            "client": client,
            "factory": factory,
            "sup": sup,
            "admin": {"Authorization": f"Bearer {admin_tok}"},
            "alice": {"Authorization": f"Bearer {alice_tok}"},
            "bob": {"Authorization": f"Bearer {bob_tok}"},
            "c1": c1_id,
            "c2": c2_id,
        }
    app.dependency_overrides.clear()
    await engine.dispose()
    sync.dispose()


@pytest.mark.asyncio
async def test_categorized_settings_and_llm_3part_pricing(env):
    c, admin = env["client"], env["admin"]

    # 1. Create LLM endpoint with 3-part pricing
    r = await c.post(
        "/api/llm-endpoints",
        headers=admin,
        json={
            "name": "gpt-judge",
            "base_url": "https://llm.example/v1",
            "model": "gpt-5",
            "api_key": "sk-secret",
            "input_price_per_1m": 2.5,
            "cached_input_price_per_1m": 0.25,
            "output_price_per_1m": 10.0,
            "currency": "usd",
        },
    )
    assert r.status_code == 201, r.text
    ep = r.json()
    assert ep["input_price_per_1m"] == 2.5
    assert ep["cached_input_price_per_1m"] == 0.25
    assert ep["output_price_per_1m"] == 10.0
    assert ep["currency"] == "USD"
    assert ep["has_api_key"] is True

    # 2. Update categorized settings via category routes
    r = await c.put(
        "/api/settings/categories/agent_hosting",
        headers=admin,
        json={
            "cluster": 1,
            "api_url": "http://autotune:8000/api/v1",
            "llm_endpoint": ep["id"],
            "max_containers_per_agent": 3,
            "max_container_memory_gi": 4.0,
            "max_pod_memory_gi": 8.0,
            "allowed_image_registries": ["ghcr.io/myorg/"],
            "require_digest_pin": True,
        },
    )
    assert r.status_code == 200, r.text
    ah = r.json()
    assert ah["max_containers_per_agent"] == 3
    assert ah["allowed_image_registries"] == ["ghcr.io/myorg/"]
    assert ah["require_digest_pin"] is True

    r = await c.put(
        "/api/settings/categories/arena",
        headers=admin,
        json={
            "smoke_check_machine": "mock-cpu",
            "smoke_check_benchmark_slug": "autotune-quickstart-v1",
            "smoke_check_timeout_minutes": 8,
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["smoke_check_machine"] == "mock-cpu"

    # 3. GET /api/settings stays backward-compatible AND includes categories
    r = await c.get("/api/settings", headers=admin)
    assert r.status_code == 200
    data = r.json()
    assert "victorialogs_url" in data
    assert data["categories"]["agent_hosting"]["max_containers_per_agent"] == 3
    assert data["categories"]["arena"]["smoke_check_machine"] == "mock-cpu"


@pytest.mark.asyncio
async def test_self_service_agent_registration_constraints_and_ownership(env):
    c, admin, alice, bob = env["client"], env["admin"], env["alice"], env["bob"]

    # Configure strict global registration caps
    r = await c.put(
        "/api/settings/categories/agent_hosting",
        headers=admin,
        json={
            "allow_self_service_registration": True,
            "max_containers_per_agent": 2,
            "max_container_memory_gi": 4.0,
            "max_pod_memory_gi": 6.0,
            "allowed_image_registries": ["ghcr.io/team/"],
            "require_digest_pin": True,
        },
    )
    assert r.status_code == 200

    digest = "sha256:" + "a" * 64
    # Reject untrusted registry
    r = await c.post(
        "/api/v1/agents",
        headers=alice,
        json={
            "kind": "alice-agent",
            "version": "1.0",
            "contract": "1",
            "hosting": "hosted",
            "image": f"docker.io/evil/agent@{digest}",
        },
    )
    assert r.status_code == 422

    # Reject unpinned digest when require_digest_pin is True
    r = await c.post(
        "/api/v1/agents",
        headers=alice,
        json={
            "kind": "alice-agent",
            "version": "1.0",
            "contract": "1",
            "hosting": "hosted",
            "image": "ghcr.io/team/agent:latest",
        },
    )
    assert r.status_code == 422

    # Reject memory over cap
    r = await c.post(
        "/api/v1/agents",
        headers=alice,
        json={
            "kind": "alice-agent",
            "version": "1.0",
            "contract": "1",
            "hosting": "hosted",
            "image": f"ghcr.io/team/agent@{digest}",
            "memory": "8Gi",
        },
    )
    assert r.status_code == 422

    # Accept valid single-image shorthand -> normalized into unified 1-container pod
    r = await c.post(
        "/api/v1/agents",
        headers=alice,
        json={
            "kind": "alice-agent",
            "version": "1.0",
            "contract": "1",
            "hosting": "hosted",
            "image": f"ghcr.io/team/agent@{digest}",
            "memory": "2Gi",
            "cpu": "1",
            "mounts": {"/work": "work"},
        },
    )
    assert r.status_code == 201, r.text
    ag = r.json()
    assert ag["owner"] == "alice"
    assert ag["owner_id"] == 2
    assert ag["pod"]["containers"][0]["name"] == "agent"
    assert ag["digest_map"] == {"agent": digest}

    # Bob cannot hijack alice's kind namespace
    r = await c.post(
        "/api/v1/agents",
        headers=bob,
        json={
            "kind": "alice-agent",
            "version": "2.0",
            "contract": "1",
            "hosting": "external",
        },
    )
    assert r.status_code == 403

    # Alice can archive her own version; Bob cannot
    r = await c.patch(
        "/api/v1/agents/alice-agent/1.0", headers=bob, json={"status": "archived"}
    )
    assert r.status_code == 403
    r = await c.patch(
        "/api/v1/agents/alice-agent/1.0", headers=alice, json={"status": "archived"}
    )
    assert r.status_code == 200
    assert r.json()["status"] == "archived"


@pytest.mark.asyncio
async def test_llm_proxy_openai_anthropic_streaming_and_budget_cutoff(env, monkeypatch):
    c, admin, sup = env["client"], env["admin"], env["sup"]

    # Create priced LLM endpoint: $2/1M uncached in, $0.5/1M cached in, $10/1M out
    r = await c.post(
        "/api/llm-endpoints",
        headers=admin,
        json={
            "name": "priced-llm",
            "base_url": "https://upstream.llm/v1",
            "model": "test-model",
            "api_key": "sk-real-upstream-key",
            "input_price_per_1m": 2.0,
            "cached_input_price_per_1m": 0.5,
            "output_price_per_1m": 10.0,
        },
    )
    ep_id = r.json()["id"]

    # Register external agent & create workspace with tight cost budget ($0.02)
    await c.post(
        "/api/v1/agents",
        headers=admin,
        json={"kind": "ext-tuner", "version": "1.0", "contract": "1", "hosting": "external"},
    )
    t_resp = await c.post(
        "/api/v1/targets",
        headers=admin,
        json={
            "model": {"hf_id": "qwen/qwen-7b"},
            "card_type": "H100",
            "benchmark": "bench",
            "objective": "throughput",
        },
    )
    target_id = t_resp.json()["id"]
    ws_resp = await c.post(
        "/api/v1/workspaces",
        headers=admin,
        json={
            "name": "metered-ws",
            "target": {"id": target_id},
            "search": {"start": {"config": env["c1"]}},
            "grant": {
                "cards": [{"machine": "h100-a", "count": 2}],
                "hours": 1,
                "llm": {"tokens": 50000, "cost_usd": 0.02},
            },
            "agent": {
                "kind": "ext-tuner",
                "version": "1.0",
                "llm": {"endpoint": ep_id, "metered": True},
            },
            "isolated": True,
            "hands_off": True,
        },
    )
    assert ws_resp.status_code == 201, ws_resp.text
    ws_id = ws_resp.json()["id"]
    await c.post(f"/api/v1/workspaces/{ws_id}/confirm", headers=admin)
    sup.tick()  # WAITING -> RUNNING

    tok_resp = await c.post(f"/api/v1/workspaces/{ws_id}/agent/token", headers=admin)
    ws_token = tok_resp.json()["token"]

    seen_requests: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((
            str(request.url),
            request.headers.get("authorization") or request.headers.get("x-api-key") or "",
            request.content,
        ))
        if request.url.path.endswith("/chat/completions"):
            # OpenAI streaming SSE with cached tokens:
            # prompt_tokens=1000 (cached=400 -> uncached=600), completion_tokens=200
            # cost = (600*2 + 400*0.5 + 200*10) / 1e6 = (1200 + 200 + 2000) / 1e6 = $0.0034
            sse = (
                'data: {"id":"cmpl-1","choices":[{"delta":{"content":"hi"}}]}\n\n'
                'data: {"id":"cmpl-1","choices":[],"usage":{"prompt_tokens":1000,'
                '"prompt_tokens_details":{"cached_tokens":400},"completion_tokens":200}}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(
                200, content=sse.encode(), headers={"content-type": "text/event-stream"}
            )
        if request.url.path.endswith("/messages"):
            # Anthropic SSE: message_start (input=1000 uncached, cache_read=2000),
            # message_delta (output=1600) -> cost = (1000*2 + 2000*0.5 + 1600*10)/1e6 = $0.019
            # Cumulative cost = 0.0034 + 0.019 = $0.0224 > $0.02 budget!
            sse = (
                'event: message_start\ndata: {"type":"message_start","message":{"usage":'
                '{"input_tokens":1000,"cache_read_input_tokens":2000,"output_tokens":1}}}\n\n'
                'event: message_delta\ndata: {"type":"message_delta",'
                '"usage":{"output_tokens":1600}}\n\n'
            )
            return httpx.Response(
                200, content=sse.encode(), headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(404)

    monkeypatch.setattr(llm_proxy, "_transport", lambda: httpx.MockTransport(handler))

    # 1. OpenAI streaming call via Bearer workspace token
    payload = b'{"model":"test-model","stream":true,"messages":[{"role":"user","content":"go"}]}'
    r = await c.post(
        "/api/v1/llm-proxy/chat/completions",
        headers={"Authorization": f"Bearer {ws_token}", "Content-Type": "application/json"},
        content=payload,
    )
    assert r.status_code == 200, r.text
    assert '"content":"hi"' in r.text
    assert seen_requests[0][0] == "https://upstream.llm/v1/chat/completions"
    assert seen_requests[0][1] == "Bearer sk-real-upstream-key"
    assert seen_requests[0][2] == payload  # byte-for-byte unchanged

    # Verify metering recorded on workspace
    ws_data = (await c.get(f"/api/v1/workspaces/{ws_id}", headers=admin)).json()
    used = ws_data["grant"]["used"]
    assert used["llm_input_tokens"] == 600
    assert used["llm_cached_input_tokens"] == 400
    assert used["llm_output_tokens"] == 200
    assert pytest.approx(used["llm_cost_usd"], abs=1e-6) == 0.0034

    # 2. Anthropic streaming call via x-api-key header (pushes cost over $0.02)
    r = await c.post(
        "/api/v1/llm-proxy/messages",
        headers={"x-api-key": ws_token, "anthropic-version": "2023-06-01"},
        json={"model": "claude", "messages": []},
    )
    assert r.status_code == 200, r.text
    assert seen_requests[1][1] == "sk-real-upstream-key"

    ws_data = (await c.get(f"/api/v1/workspaces/{ws_id}", headers=admin)).json()
    assert pytest.approx(ws_data["grant"]["used"]["llm_cost_usd"], abs=1e-6) == 0.0224
    # Budget crossing requested stop immediately
    assert ws_data["status"] == "stopping"

    # 3. Subsequent request is refused (not forwarded upstream!)
    r = await c.post(
        "/api/v1/llm-proxy/chat/completions",
        headers={"Authorization": f"Bearer {ws_token}"},
        json={"model": "test-model", "messages": []},
    )
    assert r.status_code in (409, 429)
    assert len(seen_requests) == 2

    # Also verify hosting.manifests wires metered LLM to /llm-proxy using workspace token
    with env["factory"]() as s:
        ws_row = s.get(Workspace, int(ws_id))
        ws_row.agent = {**ws_row.agent, "hosting": "hosted"}
        from app.db.models import AgentKindRow

        kind = AgentKindRow(
            kind="hosted-tuner",
            version="1.0",
            hosting="hosted",
            pod={
                "containers": [
                    {
                        "name": "agent",
                        "image": "img:1",
                        "command": [],
                        "env": {
                            "OPENAI_BASE_URL": "{llm.base_url}",
                            "OPENAI_API_KEY": "{llm.api_key}",
                        },
                        "mounts": {"/work": "work"},
                        "workdir": "/work",
                        "memory": "2Gi",
                    }
                ]
            },
        )
        secret, sts = hosting.manifests(
            s, ws_row, kind, {"api_url": "http://api:8000/api/v1"}, "atk_wstok"
        )
        assert secret["stringData"]["llm_api_key"] == "atk_wstok"
        env_map = {
            e["name"]: e.get("value")
            for e in sts["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        assert env_map["OPENAI_BASE_URL"] == "http://api:8000/api/v1/llm-proxy"


@pytest.mark.asyncio
async def test_workspace_isolation_and_hands_off(env):
    c, admin, sup = env["client"], env["admin"], env["sup"]

    await c.post(
        "/api/v1/agents",
        headers=admin,
        json={
            "kind": "iso-agent",
            "version": "1.0",
            "contract": "1",
            "hosting": "external",
            "capabilities": ["steer", "ask"],
        },
    )
    t = await c.post(
        "/api/v1/targets",
        headers=admin,
        json={
            "model": {"hf_id": "qwen/qwen-7b"},
            "card_type": "H100",
            "benchmark": "bench",
            "objective": "throughput",
        },
    )
    ws_resp = await c.post(
        "/api/v1/workspaces",
        headers=admin,
        json={
            "name": "isolated-ws",
            "target": {"id": t.json()["id"]},
            "search": {"start": {"config": env["c1"]}},
            "grant": {"cards": [{"machine": "h100-a", "count": 2}], "hours": 1},
            "agent": {"kind": "iso-agent", "version": "1.0"},
            "isolated": True,
            "hands_off": True,
        },
    )
    ws_id = ws_resp.json()["id"]
    await c.post(f"/api/v1/workspaces/{ws_id}/confirm", headers=admin)
    sup.tick()
    tok_r = await c.post(f"/api/v1/workspaces/{ws_id}/agent/token", headers=admin)
    ws_tok = tok_r.json()["token"]
    agent_hdr = {"Authorization": f"Bearer {ws_tok}"}

    # Isolated agent sees ONLY start config (c1), NOT c2
    cfgs = (await c.get("/api/v1/configs", headers=agent_hdr)).json()["items"]
    assert [row["id"] for row in cfgs] == [env["c1"]]
    assert (await c.get(f"/api/v1/configs/{env['c2']}", headers=agent_hdr)).status_code == 404
    assert (await c.get(f"/api/v1/configs/{env['c1']}", headers=agent_hdr)).status_code == 200

    # Isolated agent cannot import from catalog/hub_entry/live
    r = await c.post(
        "/api/v1/configs/import",
        headers=agent_hdr,
        json={"catalog": {"model": "qwen", "variant": "base"}},
    )
    assert r.status_code == 403

    # Hands-off workspace rejects human steering & agent blocking asks
    r = await c.post(
        f"/api/v1/workspaces/{ws_id}/messages",
        headers=admin,
        json={"kind": "steer", "text": "try fp8"},
    )
    assert r.status_code == 403
    r = await c.post(
        f"/api/v1/workspaces/{ws_id}/messages",
        headers=agent_hdr,
        json={"kind": "ask", "text": "should I?", "blocking": True},
    )
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_unified_machine_pool_live_edit_and_any_of_allocation(env):
    c, admin, sup = env["client"], env["admin"], env["sup"]

    # Reject heterogeneous pool (H100 + B200)
    r = await c.post(
        "/api/v1/machine-pools",
        headers=admin,
        json={"name": "bad-pool", "machines": ["h100-a", "b200-a"]},
    )
    assert r.status_code == 422

    # Create homogeneous H100 pool with 1 machine initially
    r = await c.post(
        "/api/v1/machine-pools",
        headers=admin,
        json={"name": "h100-pool", "machines": ["h100-a"], "description": "Arena H100s"},
    )
    assert r.status_code == 201, r.text
    pool = r.json()
    assert pool["gpu_type"] == "H100"
    assert pool["machine_count"] == 1

    # Preflight pool
    pf = (
        await c.post(
            "/api/v1/machine-pools/h100-pool/preflight",
            headers=admin,
            json={"min_cards": 4},
        )
    ).json()
    assert pf["ok"] is True
    assert pf["homogeneous"] is True

    # Start Workspace #1 on the pool (takes 8 cards on h100-a)
    await c.post(
        "/api/v1/agents",
        headers=admin,
        json={"kind": "pool-agent", "version": "1.0", "contract": "1", "hosting": "external"},
    )
    t = await c.post(
        "/api/v1/targets",
        headers=admin,
        json={
            "model": {"hf_id": "qwen/qwen-7b"},
            "card_type": "H100",
            "benchmark": "bench",
            "objective": "throughput",
        },
    )
    tid = t.json()["id"]
    ws1 = (
        await c.post(
            "/api/v1/workspaces",
            headers=admin,
            json={
                "name": "ws1",
                "target": {"id": tid},
                "search": {"start": {"config": env["c1"]}},
                "grant": {"pool": "h100-pool", "cards_per_run": 8, "hours": 1},
                "agent": {"kind": "pool-agent", "version": "1.0"},
            },
        )
    ).json()["id"]
    await c.post(f"/api/v1/workspaces/{ws1}/confirm", headers=admin)
    sup.tick()
    ws1_state = (await c.get(f"/api/v1/workspaces/{ws1}", headers=admin)).json()
    assert ws1_state["status"] == "running"
    assert list(ws1_state["allocation"]["cards"].keys()) == ["h100-a"]

    # Workspace #2 on same pool queues (h100-a is full)
    ws2 = (
        await c.post(
            "/api/v1/workspaces",
            headers=admin,
            json={
                "name": "ws2",
                "target": {"id": tid},
                "search": {"start": {"config": env["c1"]}},
                "grant": {"pool": "h100-pool", "cards_per_run": 8, "hours": 1},
                "agent": {"kind": "pool-agent", "version": "1.0"},
            },
        )
    ).json()["id"]
    await c.post(f"/api/v1/workspaces/{ws2}/confirm", headers=admin)
    sup.tick()
    assert (await c.get(f"/api/v1/workspaces/{ws2}", headers=admin)).json()["status"] == "waiting"

    # Live add h100-b AND live remove h100-a while ws1 is still running!
    r = await c.post(
        "/api/v1/machine-pools/h100-pool/members",
        headers=admin,
        json={"machines": ["h100-b"]},
    )
    assert r.status_code == 200
    r = await c.delete("/api/v1/machine-pools/h100-pool/members/h100-a", headers=admin)
    assert r.status_code == 200  # Pain-free live removal!

    # Next tick: ws1 is STILL running undisturbed on h100-a, AND ws2 immediately launches on h100-b!
    sup.tick()
    ws1_after = (await c.get(f"/api/v1/workspaces/{ws1}", headers=admin)).json()
    ws2_after = (await c.get(f"/api/v1/workspaces/{ws2}", headers=admin)).json()
    assert ws1_after["status"] == "running"
    assert list(ws1_after["allocation"]["cards"].keys()) == ["h100-a"]
    assert ws2_after["status"] == "running"
    assert list(ws2_after["allocation"]["cards"].keys()) == ["h100-b"]
