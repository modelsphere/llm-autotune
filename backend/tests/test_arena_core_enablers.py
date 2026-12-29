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
    Node,
    NodeState,
    Pool,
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
        s.add(
            Cluster(id=1, name="agent-cluster", driver="k8s", namespace="autotune", in_cluster=True)
        )
        s.add(Cluster(id=2, name="ssh-lab", driver="ssh_docker", namespace=""))
        s.flush()
        p_h100 = Pool(id=1, cluster_id=2, name="h100-pool", gpu_type="H100")
        p_spare = Pool(id=2, cluster_id=2, name="h100-spare", gpu_type="H100")
        p_b200 = Pool(id=3, cluster_id=2, name="b200-pool", gpu_type="B200")
        s.add_all([p_h100, p_spare, p_b200])
        s.flush()
        s.add(Node(id=1, pool_id=p_h100.id, name="h100-a", host="10.0.0.1", gpu_count=8,
                   state=NodeState.AVAILABLE.value))
        s.add(Node(id=2, pool_id=p_spare.id, name="h100-b", host="10.0.0.2", gpu_count=8,
                   state=NodeState.AVAILABLE.value))
        s.add(Node(id=3, pool_id=p_b200.id, name="b200-a", host="10.0.0.3", gpu_count=8,
                   state=NodeState.AVAILABLE.value))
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
        ext_run = Run(
            node_id=1, pool_id=p_h100.id, benchmark_slug="bench", status=RunStatus.SUCCEEDED.value
        )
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
            "async_pool": engine.pool,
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
    assert r.json()["smoke_check_timeout_minutes"] == 8
    assert "smoke_check_machine" not in r.json()
    assert "smoke_check_benchmark_slug" not in r.json()

    # 3. GET /api/settings stays backward-compatible AND includes categories
    r = await c.get("/api/settings", headers=admin)
    assert r.status_code == 200
    data = r.json()
    assert "victorialogs_url" in data
    assert data["categories"]["agent_hosting"]["max_containers_per_agent"] == 3
    assert data["categories"]["arena"]["smoke_check_timeout_minutes"] == 8
    assert data["categories"]["agent_hosting"]["llm_endpoint"] == ep["id"]
    assert (await c.delete(f"/api/llm-endpoints/{ep['id']}", headers=admin)).status_code == 409
    cleared = await c.put(
        "/api/settings/categories/agent_hosting", headers=admin, json={"clear_llm_endpoint": True}
    )
    assert cleared.json()["llm_endpoint"] is None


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
                "pool": "h100-pool",
                "nodes": ["h100-a"],
                "cards_per_node": 2,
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
            s, ws_row, kind,
            {"api_url": "https://agent.example/api/v1", "gateway_ip": "192.0.2.10"},
            "atk_wstok"
        )
        assert secret["stringData"]["llm_api_key"] == "atk_wstok"
        assert sts["spec"]["persistentVolumeClaimRetentionPolicy"] == {"whenDeleted": "Delete"}
        assert sts["spec"]["template"]["spec"]["hostAliases"] == [
            {"ip": "192.0.2.10", "hostnames": ["agent.example"]},
        ]
        env_map = {
            e["name"]: e.get("value")
            for e in sts["spec"]["template"]["spec"]["containers"][0]["env"]
        }
        assert env_map["OPENAI_BASE_URL"] == "https://agent.example/api/v1/llm-proxy"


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
            "grant": {"pool": "h100-pool", "nodes": ["h100-a"], "cards_per_node": 2, "hours": 1},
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

    target_path = f"/api/v1/targets/{t.json()['id']}"
    assert (await c.get(target_path, headers=agent_hdr)).status_code == 200
    denied_paths = (target_path + "?revision=2", "/api/v1/benchmarks/other",
                    "/api/v1/datasets/other")
    for path in denied_paths:
        result = await c.get(path, headers=agent_hdr)
        assert result.status_code == 404 and "workspace" in result.text

    # Isolated agent sees ONLY start config (c1), NOT c2
    cfgs = (await c.get("/api/v1/configs", headers=agent_hdr)).json()["items"]
    assert [row["id"] for row in cfgs] == [env["c1"]]
    assert (await c.get(f"/api/v1/configs/{env['c2']}", headers=agent_hdr)).status_code == 404
    assert (await c.get(f"/api/v1/configs/{env['c1']}", headers=agent_hdr)).status_code == 200

    for path in ("configs/check", f"workspaces/{ws_id}/configs/check",
                 f"workspaces/{ws_id}/jobs", f"workspaces/{ws_id}/deployments"):
        for ref in (env["c2"], {"id": env["c2"]}, {"from": env["c2"]}):
            denied = await c.post("/api/v1/" + path, headers=agent_hdr, json={"config": ref})
            assert denied.status_code == 404, (path, denied.text)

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
async def test_cluster_pool_node_containment_live_move_and_pp_gangs(env):
    c, admin, sup = env["client"], env["admin"], env["sup"]

    # 1. Strict containment: pool requires cluster_id, node requires pool_id,
    #    cannot delete non-empty pool, cannot move node across clusters.
    r = await c.post("/api/v1/pools", headers=admin, json={"name": "orphan-pool"})
    assert r.status_code == 422

    r = await c.delete("/api/v1/pools/h100-pool", headers=admin)
    assert r.status_code == 409

    k8s_pool = await c.post(
        "/api/v1/pools",
        headers=admin,
        json={"cluster_id": 1, "name": "k8s-h100", "gpu_type": "H100"},
    )
    assert k8s_pool.status_code == 201, k8s_pool.text
    # Moving ssh-lab's h100-a into agent-cluster's k8s-h100 must be refused!
    r = await c.patch("/api/v1/nodes/h100-a", headers=admin, json={"pool": "k8s-h100"})
    assert r.status_code == 422

    # Preflight pool
    pf = (
        await c.post(
            "/api/v1/pools/h100-pool/preflight",
            headers=admin,
            json={"min_cards": 4},
        )
    ).json()
    assert pf["ok"] is True
    assert pf["homogeneous"] is True

    # 2. Start Workspace #1 on h100-pool (takes 8 cards on h100-a)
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

    # Reject cross-pool node pin (h100-a is in h100-pool, b200-a is in b200-pool)
    bad_ws = await c.post(
        "/api/v1/workspaces",
        headers=admin,
        json={
            "name": "bad-ws",
            "target": {"id": tid},
            "search": {"start": {"config": env["c1"]}},
            "grant": {"pool": "h100-pool", "nodes": ["b200-a"], "cards_per_node": 2, "hours": 1},
            "agent": {"kind": "pool-agent", "version": "1.0"},
        },
    )
    assert bad_ws.status_code == 422

    ws1 = (
        await c.post(
            "/api/v1/workspaces",
            headers=admin,
            json={
                "name": "ws1",
                "target": {"id": tid},
                "search": {"start": {"config": env["c1"]}},
                "grant": {"pool": "h100-pool", "cards_per_node": 8, "hours": 1},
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
                "grant": {"pool": "h100-pool", "cards_per_node": 8, "hours": 1},
                "agent": {"kind": "pool-agent", "version": "1.0"},
            },
        )
    ).json()["id"]
    await c.post(f"/api/v1/workspaces/{ws2}/confirm", headers=admin)
    sup.tick()
    assert (await c.get(f"/api/v1/workspaces/{ws2}", headers=admin)).json()["status"] == "waiting"

    # 3. Live move h100-b INTO h100-pool and move h100-a OUT to h100-spare while ws1 runs!
    r = await c.patch("/api/v1/nodes/h100-b", headers=admin, json={"pool": "h100-pool"})
    assert r.status_code == 200
    r = await c.patch("/api/v1/nodes/h100-a", headers=admin, json={"pool": "h100-spare"})
    assert r.status_code == 200

    # Next tick: ws1 stays running undisturbed on h100-a, AND ws2 launches on h100-b!
    sup.tick()
    ws1_after = (await c.get(f"/api/v1/workspaces/{ws1}", headers=admin)).json()
    ws2_after = (await c.get(f"/api/v1/workspaces/{ws2}", headers=admin)).json()
    assert ws1_after["status"] == "running"
    assert list(ws1_after["allocation"]["cards"].keys()) == ["h100-a"]
    assert ws2_after["status"] == "running"
    assert list(ws2_after["allocation"]["cards"].keys()) == ["h100-b"]

    # 4. Explicit PP gang topology inside a Pool
    pp_pool = await c.post(
        "/api/v1/pools",
        headers=admin,
        json={
            "cluster_id": 2,
            "name": "pp-h200",
            "gpu_type": "H200",
            "gang_mode": "explicit",
            "nccl_env": {"NCCL_IB_DISABLE": "0"},
        },
    )
    assert pp_pool.status_code == 201, pp_pool.text
    for nm, ip in (("pp-n1", "10.0.1.1"), ("pp-n2", "10.0.1.2")):
        nr = await c.post(
            "/api/v1/nodes",
            headers=admin,
            json={"pool": "pp-h200", "name": nm, "host": ip, "gpu_count": 8},
        )
        assert nr.status_code == 201, nr.text
    upd = await c.patch(
        "/api/v1/pools/pp-h200",
        headers=admin,
        json={"gang_groups": [{"name": "rail-0", "nodes": ["pp-n1", "pp-n2"]}]},
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["gangs"][0]["name"] == "rail-0"
    assert upd.json()["gangs"][0]["deployable"] is True

    # Multi-node (PP=2) workspace allocation acquires both gang nodes in order!
    ws_pp = (
        await c.post(
            "/api/v1/workspaces",
            headers=admin,
            json={
                "name": "ws-pp",
                "target": {"id": tid},
                "search": {"start": {"config": env["c1"]}},
                "grant": {
                    "pool": "pp-h200",
                    "nodes_count": 2,
                    "cards_per_node": 8,
                    "hours": 1,
                },
                "agent": {"kind": "pool-agent", "version": "1.0"},
            },
        )
    ).json()["id"]
    await c.post(f"/api/v1/workspaces/{ws_pp}/confirm", headers=admin)
    sup.tick()
    ws_pp_state = (await c.get(f"/api/v1/workspaces/{ws_pp}", headers=admin)).json()
    assert ws_pp_state["status"] == "running"
    assert list(ws_pp_state["allocation"]["cards"].keys()) == ["pp-n1", "pp-n2"]


async def _priced_task(env, tokens):
    from datetime import UTC, datetime, timedelta

    from app.workspaces import core, metering

    endpoint = await env["client"].post("/api/llm-endpoints", headers=env["admin"], json={
        "name": "arena", "base_url": "https://example.test/v1", "model": "approved",
        "api_key": "private-upstream", "input_price_per_1m": 2.5, "cached_input_price_per_1m": 0.25,
        "output_price_per_1m": 10.0,
    })
    assert endpoint.is_success, endpoint.text
    with env["factory"]() as s:
        ws = Workspace(
            status="running", owner_id=2, owner="alice", isolated=True, hands_off=True,
            deadline=datetime.now(UTC) + timedelta(minutes=10),
            agent={"hosting": "hosted",
                   "llm": metering.managed_llm_snapshot(s, endpoint.json()["id"])},
            grant={"llm": {"tokens": tokens}},
        )
        s.add(ws)
        s.flush()
        wid = ws.id
        token = core.issue_token(s, ws)
        s.commit()
    return wid, token


async def test_managed_abandoned_inference_cannot_reuse_budget(env, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.workspaces import core, metering

    wid, token = await _priced_task(env, 500)
    with env["factory"].begin() as s:
        ws = s.get(Workspace, wid)
        metering.begin_usage(ws)
        ws.llm_proxy_until = datetime.now(UTC) - timedelta(seconds=1)

    def unexpected(req):
        pytest.fail("a lost invoice cannot be replaced by another request")

    monkeypatch.setattr(llm_proxy, "_transport", lambda: httpx.MockTransport(unexpected))
    result = await env["client"].post("/api/v1/llm-proxy/chat/completions",
                                      headers={"Authorization": "Bearer " + token},
                                      json={"messages": []})
    assert result.status_code == 429
    with env["factory"].begin() as s:
        ws = s.get(Workspace, wid)
        assert (ws.status, ws.stop_reason) == ("stopping", "missing_llm_usage")
        core.advance(s)
        assert ws.status == "stopped"
        assert len(ws.outcome) <= Workspace.__table__.c.outcome.type.length
        view = core.out(s, ws)
        assert view["outcome"] == "missing_llm_usage"
        assert view["grant"]["used"]["llm_cost_usd"] is None


async def test_managed_agent_gets_card_limits_without_placement_identifiers(env):
    wid, token = await _priced_task(env, 500)
    with env["factory"].begin() as session:
        ws = session.get(Workspace, wid)
        ws.grant = {**ws.grant, "candidate_pool_ids": [1, 2], "gang_name": "private-group",
                    "cards_per_node": 4, "nodes_count": 2, "gpu_type": "H100"}
    path = f"/api/v1/workspaces/{wid}"
    client = env["client"]
    response = await client.get(path, headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    item = response.json()
    grant = item["grant"]
    assert not {"nodes", "pool", "pool_id", "node_ids", "candidate_pool_ids", "gang_name"} & set(
        grant
    )
    assert grant["cards_per_node"] == 4 and grant["nodes_count"] == 2
    assert grant["gpu_type"] == "H100"
    assert "allocation" not in item
    owner_view = (await client.get(path, headers=env["admin"])).json()
    assert owner_view["grant"]["candidate_pool_ids"] == [1, 2]


@pytest.mark.parametrize("fault", [
    "ok", "read-error", "timeout", "bad-body", "missing", "cancel", "send-error",
    "write-error", "connect-error", "cancel-complete", "close-error", "exact", "over",
])
async def test_managed_json_settlement(env, monkeypatch, fault, caplog):
    """Once HTTP 200 is accepted, settle exactly once, even on a broken connection."""
    from datetime import UTC, datetime, timedelta

    import anyio
    from sqlalchemy import select

    from app.api.arena_gateway import app as gateway
    from app.db.models import ApiKey
    from app.workspaces import core

    limit = {"exact": 15, "over": 14}.get(fault, 40)
    wid, token = await _priced_task(env, limit)
    raw = (b'{"usage":{"prompt_tokens":10,"completion_tokens":5,'
           b'"prompt_tokens_details":{"cached_tokens":4}}}')
    closed, writes, sent = [], [], []
    record_usage = llm_proxy._record_usage_sync

    def record(session, workspace_id, target, usage):
        writes.append(usage.total)
        return record_usage(session, workspace_id, target, usage)

    class Upstream(httpx.AsyncByteStream):
        async def __aiter__(self):
            if fault == "missing":
                yield b'{"choices":[]}'
                return
            yield raw[:10]
            if fault == "read-error":
                raise httpx.ReadError("private-upstream")
            if fault == "timeout":
                raise httpx.ReadTimeout("private-upstream")
            if fault == "bad-body":
                return
            if fault == "cancel":
                cancel.cancel()
                await anyio.sleep_forever()
            yield raw[10:]
            if fault == "cancel-complete":
                cancel.cancel()
                await anyio.sleep_forever()

        async def aclose(self):
            await anyio.sleep(0)
            closed.append("response")
            if fault == "close-error":
                raise httpx.CloseError("private-upstream")

    class Transport(httpx.MockTransport):
        async def aclose(self):
            await anyio.sleep(0)
            closed.append("client")

    def handler(request):
        if fault == "write-error":
            raise httpx.WriteError("private-upstream")
        if fault == "connect-error":
            raise httpx.ConnectError("private-upstream")
        return httpx.Response(200, headers={"content-type": "application/json"}, stream=Upstream())

    monkeypatch.setattr(llm_proxy, "_transport", lambda: Transport(handler))
    monkeypatch.setattr(llm_proxy, "_record_usage_sync", record)
    monkeypatch.setitem(gateway.dependency_overrides, get_async_session,
                        app.dependency_overrides[get_async_session])
    scope = {
        "type": "http", "method": "POST", "path": "/api/v1/llm-proxy/chat/completions",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "scheme": "https", "query_string": b"", "server": ("gateway.test", 443),
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    }

    async def receive():
        return {"type": "http.request", "body": b'{"messages":[],"stream":false}'}

    async def send(message):
        sent.append(message)
        if fault == "send-error" and message["type"] == "http.response.body":
            raise OSError("downstream disconnected")

    with anyio.fail_after(5), anyio.CancelScope() as cancel:
        if fault == "send-error":
            with pytest.raises(OSError, match="downstream disconnected"):
                await gateway(scope, receive, send)
        else:
            await gateway(scope, receive, send)

    assert "private-upstream" not in caplog.text
    assert "private-upstream" not in repr(sent)
    assert env["async_pool"].checkedout() == 0
    accepted = fault not in ("write-error", "connect-error")
    assert closed == (["response", "client"] if accepted else ["client"])
    replied = fault in ("ok", "send-error", "exact", "over")
    if fault in ("cancel", "cancel-complete"):
        assert cancel.cancelled_caught
    else:
        assert sent[0]["status"] == (200 if replied else 502)
    with env["factory"]() as s:
        ws = s.get(Workspace, wid)
        revoked = s.scalar(select(ApiKey.revoked_at).where(ApiKey.workspace_id == wid))
        assert ws.llm_proxy_until.replace(tzinfo=UTC) <= datetime.now(UTC) + timedelta(seconds=1)
        if replied or fault in ("cancel-complete", "close-error"):
            if replied:
                assert sent[1]["body"] == raw
            assert writes == [15] and core.total_llm_tokens(ws) == 15
            assert ws.llm_cost_usd == pytest.approx(0.000066)
            if limit <= 15:
                assert (ws.status, ws.stop_reason) == ("stopping", "budget")
                assert revoked is not None
            else:
                assert ws.status == "running" and revoked is None
        elif accepted:
            assert writes == [0] and core.total_llm_tokens(ws) == 0
            assert (ws.status, ws.stop_reason) == ("stopping", "missing_llm_usage")
            assert revoked is not None
        else:
            assert writes == [] and core.total_llm_tokens(ws) == 0
            assert ws.status == "running" and revoked is None


@pytest.mark.parametrize("disconnect", [
    "none", "done", "sending", "before-usage", "after-usage", "send-error", "external",
    "malformed", "read-error", "close-error",
])
async def test_managed_stream_disconnect(env, monkeypatch, disconnect, caplog):
    """Exercise ASGI disconnects directly. ASGITransport buffers the entire response."""
    from datetime import UTC, datetime, timedelta

    import anyio
    from starlette.requests import ClientDisconnect

    from app.api.arena_gateway import app as gateway
    from app.workspaces import core

    wid, token = await _priced_task(env, 15 if disconnect == "done" else 40)
    disconnected = anyio.Event()
    closed = []
    malformed = b'data: {"usage":{"prompt_tokens":"invalid"}}\n\n'
    first = b'data: {"choices":[]}\n\n'
    usage = (b'data: {"usage":{"prompt_tokens":10,"completion_tokens":5,'
             b'"prompt_tokens_details":{"cached_tokens":4}}}\n\n')
    done = b'data: [DONE]\n\n'

    class Upstream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield first
            if disconnect == "malformed":
                yield malformed
                yield done
                return
            if disconnect == "read-error":
                raise httpx.ReadError("private-upstream")
            if disconnect == "before-usage":
                disconnected.set()
                await anyio.sleep_forever()
            yield usage[:13]
            yield usage[13:]
            if disconnect == "after-usage":
                disconnected.set()
                await anyio.sleep_forever()
            yield usage
            yield done
            if disconnect == "done":
                await anyio.sleep_forever()

        async def aclose(self):
            await anyio.sleep(0)
            closed.append("response")
            if disconnect == "close-error":
                raise httpx.CloseError("private-upstream")

    class Transport(httpx.MockTransport):
        async def aclose(self):
            await anyio.sleep(0)
            closed.append("client")

    def handler(request):
        return httpx.Response(200, headers={
            "content-type": "text/event-stream; src=private-upstream", "x-upstream": "private",
        }, stream=Upstream())

    monkeypatch.setattr(llm_proxy, "_transport", lambda: Transport(handler))
    monkeypatch.setitem(gateway.dependency_overrides, get_async_session,
                        app.dependency_overrides[get_async_session])
    scope = {
        "type": "http", "method": "POST", "path": "/api/v1/llm-proxy/chat/completions",
        "asgi": {"version": "3.0", "spec_version": "2.4" if disconnect == "send-error" else "2.3"},
        "scheme": "https", "query_string": b"", "server": ("gateway.test", 443),
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    }
    body = b'{"messages":[],"stream":true}'
    chunks = []

    async def receive():
        nonlocal body
        if body:
            chunk, body = body, None
            return {"type": "http.request", "body": chunk}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            headers = dict(message["headers"])
            assert b"x-upstream" not in headers
            assert b"private-upstream" not in headers[b"content-type"]
            return
        chunks.append(message["body"])
        if message["body"] == done:
            if disconnect == "send-error":
                raise OSError("peer closed")
            if disconnect == "external":
                scope_cancel.cancel()
                await anyio.sleep_forever()
            if disconnect in ("sending", "done", "close-error"):
                disconnected.set()
                if disconnect != "done":
                    await anyio.sleep_forever()

    started = datetime.now(UTC)
    with anyio.fail_after(5), anyio.CancelScope() as scope_cancel:
        if disconnect == "send-error":
            with pytest.raises(ClientDisconnect):
                await gateway(scope, receive, send)
        elif disconnect == "read-error":
            with pytest.raises(httpx.ReadError, match="^inference stream interrupted$"):
                await gateway(scope, receive, send)
        else:
            await gateway(scope, receive, send)
    assert "private-upstream" not in caplog.text
    assert closed == ["response", "client"]
    assert env["async_pool"].checkedout() == 0
    with env["factory"]() as s:
        ws = s.get(Workspace, wid)
        expiry = ws.llm_proxy_until.replace(tzinfo=UTC)
        assert started + timedelta(seconds=1) <= expiry <= datetime.now(UTC) + timedelta(seconds=1)
        if disconnect in ("before-usage", "malformed", "read-error"):
            tail = malformed + done if disconnect == "malformed" else b""
            assert b"".join(chunks) == first + tail
            assert core.total_llm_tokens(ws) == 0
            assert (ws.status, ws.stop_reason) == ("stopping", "missing_llm_usage")
        else:
            remaining = b"" if disconnect == "after-usage" else usage + done
            assert b"".join(chunks) == first + usage + remaining
            counts = (ws.llm_input_tokens, ws.llm_cached_input_tokens, ws.llm_output_tokens)
            assert counts == (6, 4, 5)
            assert ws.llm_cost_usd == pytest.approx(0.000066)
            if disconnect == "done":
                assert (ws.status, ws.stop_reason) == ("stopping", "budget")
            else:
                assert ws.status == "running"


@pytest.mark.asyncio
async def test_managed_gateway_and_metering(env, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.api.arena_gateway import app as gateway
    from app.workspaces import core

    endpoint = await env["client"].post("/api/llm-endpoints", headers=env["admin"], json={
        "name": "arena", "base_url": "https://example.test/v1", "model": "approved",
        "api_key": "private-upstream",
    })
    assert endpoint.is_success, endpoint.text
    with env["factory"]() as s:
        ws = Workspace(
            status="running", owner_id=2, owner="alice", isolated=True, hands_off=True,
            deadline=datetime.now(UTC) + timedelta(minutes=10),
            agent={"hosting": "hosted", "llm": {"endpoint": endpoint.json()["id"]}},
            grant={"llm": {"tokens": 40}},
        )
        s.add(ws)
        s.flush()
        wid = ws.id
        old = core.issue_token(s, ws)
        s.flush()
        token = core.issue_token(s, ws)
        ordinary = Workspace(status="running", owner_id=2)
        s.add(ordinary)
        s.flush()
        other = core.issue_token(s, ordinary)
        sibling = Workspace(
            status="running", owner_id=2, owner="alice", isolated=True, hands_off=True,
            deadline=ws.deadline, agent={"hosting": "hosted"},
        )
        s.add(sibling)
        s.flush()
        sibling_token = core.issue_token(s, sibling)
        sibling_url = f"/api/v1/workspaces/{sibling.id}"
        s.commit()

    seen = []
    def handler(request):
        import json
        seen.append(request)
        assert request.headers["authorization"] == "Bearer private-upstream"
        assert "cookie" not in request.headers
        assert json.loads(request.content)["model"] == "approved"
        assert json.loads(request.content)["stream_options"]["include_usage"]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            b'data: {"usage":{"prompt_tokens":10,"completion_tokens":5}}\n\ndata: [DONE]\n\n'
        ))

    monkeypatch.setattr(llm_proxy, "_transport", lambda: httpx.MockTransport(handler))
    monkeypatch.setitem(gateway.dependency_overrides, get_async_session,
                        app.dependency_overrides[get_async_session])
    auth = {"Authorization": f"Bearer {token}"}
    w = f"/api/v1/workspaces/{wid}"
    llm = "/api/v1/llm-proxy/chat/completions"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=gateway), base_url="https://gateway.test"
    ) as client:
        for headers in ({}, env["admin"], env["alice"], {"X-API-Key": old},
                        {"X-API-Key": other}, {**auth, "X-API-Key": token}):
            assert (await client.get(w, headers=headers)).status_code in (401, 403)
        assert (await client.get(w, headers=auth)).status_code == 200
        sibling_auth = {"X-API-Key": sibling_token}
        assert (await client.get(sibling_url, headers=sibling_auth)).status_code == 200
        assert (await client.get(sibling_url, headers=auth)).status_code == 403
        assert (await client.get(w, headers=sibling_auth)).status_code == 403
        assert (await client.post(w + "/stop", headers=sibling_auth)).status_code == 403
        event = {"kind": "agent.round_digest", "text": "complete"}
        url = w + "/agent/events"
        assert (await client.post(url, headers=auth, json=event)).status_code == 201
        assert (await client.post(url, headers=auth, json={
            **event, "data": {"workspace": 999},
        })).status_code == 422
        with env["factory"]() as s:
            from app.db.models import Event

            s.add_all(Event(workspace_id=wid, actor="agent", kind="agent_round_digest")
                      for _ in range(59))
            s.commit()
        assert (await client.post(url, headers=auth, json=event)).status_code == 429
        assert (await client.get("/api/v1/agents", headers=auth)).status_code == 403
        assert (await client.get("/api/v1/workspaces/9999", headers=auth)).status_code == 403
        bad = ({"model": "another"}, {"tools": [{"type": "web_search"}]},
               {"messages": [{"content": [{"image_url": "https://example.test"}]}]})
        for body in bad:
            assert (await client.post(llm, headers=auth, json=body)).status_code == 403
        assert (await client.post(llm + "?a=1", headers=auth, json={})).status_code == 403
        large = await client.post(llm, headers=auth, content=b"x" * (1024 * 1024 + 1))
        assert large.status_code == 413
        r = await client.post(llm, headers={**auth, "cookie": "example"},
                              json={"messages": [], "stream": True})
        assert r.status_code == 200, r.text
        assert len(seen) == 1
        used = await client.post(w + "/agent/usage", headers=auth,
                                 json={"input_tokens": 700, "output_tokens": 500})
        assert used.is_success
        with env["factory"]() as s:
            ws = s.get(Workspace, wid)
            assert core.total_llm_tokens(ws) == 15
            ws.llm_proxy_until = datetime.now(UTC) + timedelta(minutes=1)
            s.commit()
        assert (await client.post(llm, headers=auth, json={})).status_code == 429
        with env["factory"]() as s:
            ws = s.get(Workspace, wid)
            ws.deadline = datetime.now(UTC) - timedelta(seconds=1)
            s.commit()
        assert (await client.get(w, headers=auth)).status_code == 401
        assert (await client.post(llm, headers=auth, json={})).status_code == 401
        assert len(seen) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("example", ["minimal/agent-v2.yaml", "multi-container-v2.yaml",
                                     "multi-container.yaml"])
async def test_agent_transfer_roundtrip(env, example):
    from pathlib import Path

    import yaml

    client = env["client"]
    doc = yaml.safe_load((Path(__file__).resolve().parents[2] / "agents" / example).read_bytes())
    doc["kind"] = "roundtrip"
    url = "/api/v1/agents/import"
    export = f"/api/v1/agents/roundtrip/{doc['version']}/export"
    uploaded = await client.post(url, headers=env["alice"], content=yaml.safe_dump(doc))
    assert uploaded.status_code == 201, uploaded.text
    pinned = uploaded.json()["agent"]
    assert (await client.get(export, headers=env["bob"])).status_code == 404
    exported = await client.get(export, headers=env["admin"])
    assert exported.status_code == 200, exported.text
    template = exported.json()
    assert template["schema_version"] == "2"
    assert not (template.keys() & {"params_schema", "values", "owner", "status", "workspace"})
    assert template.get("extensions") == doc.get("extensions")
    assert len(template["pod"]["containers"]) == len(doc["pod"]["containers"])
    if "params" in pinned:
        assert pinned["params"]["llm_thinking"] in {"medium", "high"}
        if doc["schema_version"] == "2":
            assert pinned["params"]["llm_context"] == 32768
            assert template["params"]["llm_thinking"]["default"] == "medium"
        template["values"] = pinned["params"]
    again = await client.post(url, headers=env["alice"], json=template)
    assert again.status_code == 201, again.text
    assert again.json()["agent"] == pinned
    template["pod"]["containers"][0]["command"] = ["different"]
    assert (await client.post(url, headers=env["alice"], json=template)).status_code == 409
    assert (await client.post(url, headers=env["alice"], content="x" * 65537)).status_code == 413


@pytest.mark.asyncio
async def test_arena_network_settings_fail_closed(env, monkeypatch):
    from app.workspaces import hosting

    c, admin = env["client"], env["admin"]
    url = "/api/v1/agents/hosting"
    host = {"cluster": 1, "api_url": "https://product.test/api/v1", "namespace": "product"}
    isolated = {"namespace": "arena", "api_url": "https://arena.test/api/v1",
                "gateway_ip": "192.0.2.10"}
    for bad in [{"api_url": "http://arena.test/api/v1"}, {"api_url": host["api_url"]},
                {"namespace": "product"}, {"namespace": "autotune"},
                {"gateway_ip": "169.254.169.254"}, {"gateway_ip": "192.0.2.0/24"},
                {"gateway_namespace": "arena"}, {"gateway_namespace": ""},
                {"gateway_namespace": "Gateway"}, {"gateway_namespace": 12},
                {"gateway_namespace": None}, {"gateway_namespace": "a" * 64}]:
        r = await c.put(url, headers=admin, json={**host, "arena": {**isolated, **bad}})
        assert r.status_code == 422, r.text
    assert (await c.put(url, headers=admin, json={**host, "arena": isolated})).is_success
    monkeypatch.setattr(hosting, "kube_for", lambda *args: pytest.fail("unverified CNI"))
    with env["factory"]() as s:
        assert not hosting.arena_hosting_ready(s)


@pytest.mark.asyncio
async def test_arena_gateway_peers_and_location_are_exclusive(env, monkeypatch):
    from types import SimpleNamespace

    from app.workspaces import core

    url = "/api/v1/agents/hosting"
    host = {"cluster": 1, "api_url": "https://product.test/api/v1", "namespace": "product"}
    arena = {
        "namespace": "arena", "api_url": "https://arena.test/api/v1", "gateway_ip": "192.0.2.10",
        "gateway_namespace": "arena-gw", "cni_verified": True,
    }
    r = await env["client"].put(url, headers=env["admin"], json={**host, "arena": arena})
    assert r.is_success, r.text
    rules = hosting.arena_policies(arena["gateway_ip"], arena["gateway_namespace"])
    policies = [{"metadata": {"name": name}, "spec": spec} for name, spec in rules.items()]
    kube = SimpleNamespace(list=lambda resource: policies)
    monkeypatch.setattr(hosting, "kube_for", lambda *args: kube)
    stopped = []
    monkeypatch.setattr(core, "request_stop", lambda *args, **kw: stopped.append(kw["reason"]))
    monkeypatch.setattr(hosting, "_one", lambda *args: None)
    ws = Workspace(status=hosting.St.RUNNING.value, pod_applied=False)
    with env["factory"]() as session:
        conf = hosting.settings(session)
        assert conf["arena"] == arena
        assert hosting.arena_hosting_ready(session)
        hosting._managed_tick(session, conf, ws)
        assert ws.hosting["location"]["gateway_namespace"] == "arena-gw"
        assert not stopped
        egress = rules["arena-gateway"]["egress"][0]
        peer = {
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "arena-gw"}},
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "autotune-arena-gateway"}},
        }
        assert egress == {"to": [peer], "ports": [{"protocol": "TCP", "port": 443}]}
        cidr = {"ipBlock": {"cidr": "192.0.2.10/32"}}
        for wrong in ([{k: v} for k, v in peer.items()], [peer, cidr], [cidr]):
            egress["to"] = wrong
            assert not hosting.arena_hosting_ready(session)
        # Even a valid change back to IP mode must stop a running agent.
        del conf["arena"]["gateway_namespace"]
        hosting._managed_tick(session, conf, ws)
        assert stopped == ["isolation"]
        old = Workspace(status=hosting.St.RUNNING.value, pod_applied=False)
        hosting._managed_tick(session, conf, old)
        assert "gateway_namespace" not in old.hosting["location"]
        assert stopped == ["isolation"]


@pytest.mark.asyncio
async def test_allocation_rechecks_caps_membership_and_weights_in_candidate_order(env):
    from app.control import pools
    from app.control.orchestrator import allocations
    from app.workspaces import core

    sup = env["sup"]
    with env["factory"].begin() as s:
        a, b = s.get(Node, 1), s.get(Node, 2)
        grant = core._grant({"candidate_pool_ids": [1, 2], "nodes_count": 1,
                             "cards_per_node": 4, "hours": 1}, s)
        assert grant["gpu_type"] == "H100"
        check = pools.preflight_pool(pools.grant_nodes(s, grant), min_cards=4)
        assert check["ok"] and [c["pool_id"] for c in check["choices"]] == [1, 2]
        assert not pools.preflight_pool([a, b], min_cards=4, nodes_count=2)["ok"]

        def request(**kwargs):
            return allocations.request_allocation(s, minutes=60, cards=4, **kwargs)

        row = request(annotations=grant)
        a.capacity_issue = "cordon"
        assert sup._grant_allocation(s, row)
        assert row.held_cards == {"h100-b": [0, 1, 2, 3]} and row.pool_id == 2
        assert row.annotations["assigned_node_ids"] == [2]
        assert "cordon" in row.annotations["placement_blockers"]["h100-a"]
        allocations.release_allocation(s, row)
        assert not allocations.taken_on(s, b)
        a.capacity_issue = ""
        b.pool = a.pool
        s.flush()
        sup.driver.model_presence = lambda info, **kw: [{"present": info.name == "h100-b"}]
        row = request(pool_id=1, node_ids=[1, 2], annotations={"model_path": "/weights"})
        assert sup._grant_allocation(s, row)
        assert row.annotations["assigned_node_ids"] == [2]
        allocations.release_allocation(s, row)
        row = request(pool_id=1, node_ids=[1, 2], nodes_count=2)
        assert sup._grant_allocation(s, row)
        assert row.annotations["assigned_node_ids"] == [1, 2]
        assert sum(map(len, row.held_cards.values())) == 8
        allocations.release_allocation(s, row)
        row = request(pool_id=1, node_ids=[1, 2])
        b.pool_id = 2
        s.flush()
        assert not sup._grant_allocation(s, row)
        assert row.status == "released" and not row.held_cards
        for invalid in (
            {"pool_id": 1, "nodes_count": 2, "cards_per_node": 4, "max_gpus": 7},
            {"candidate_pool_ids": [1, 3]},
            {"pool_id": 1, "candidate_pool_ids": [2]},
            {"pool_id": 1, "node_ids": [1, 1]},
        ):
            with pytest.raises(core.WorkspaceRefused):
                core._grant({"hours": 1, **invalid}, s)


@pytest.mark.parametrize(("pinned", "holder_shares", "request_shares", "cards", "reason"), [
    (True, False, False, 1, "exclusive node access required"),
    (True, False, True, 1, "exclusive node access required"),
    (True, True, False, 1, "exclusive node access required"),
    (True, True, True, 2, "insufficient unreserved cards"),
    (True, True, True, 1, ""),
    (False, False, False, 1, ""),
])
async def test_workspace_wait_on_three_gpu_node(
    env, monkeypatch, pinned, holder_shares, request_shares, cards, reason,
):
    from app.control.orchestrator import allocations
    from app.db.models import Allocation

    sup = env["sup"]
    monkeypatch.setattr(sup, "_driver_for", lambda *a: sup.driver)
    # The first grant has not launched a pod yet. K8s still sees three free GPUs.
    sup.driver.probe_capacity = lambda info: {
        "supported": True, "node_count": 1, "gpu_free": 3, "node_gpu_max": 3,
    }
    with env["factory"].begin() as s:
        node = s.get(Node, 1)
        node.pool.cluster = s.get(Cluster, 1)
        node.gpu_count = 3
        node.node_selector = "kubernetes.io/hostname=test-host" if pinned else ""
        s.flush()

        def request(actor, share):
            return allocations.request_allocation(
                s, pool_id=1, node_ids=[1], cards=cards, minutes=30,
                actor=actor, share_machine=share,
            )

        first = request("bob", holder_shares)
        assert sup._grant_allocation(s, first)
        second = request("alice", request_shares)
        sup._schedule(s)
        if not reason:
            assert second.held_cards == {node.name: [1]}
            return
        assert second.status == "waiting"
        assert second.annotations["placement_blockers"] == {node.name: reason}
        ws = Workspace(status="waiting", owner_id=2, owner="alice", allocation_id=second.id)
        s.add(ws)
        s.flush()

    response = await env["client"].get(f"/api/v1/workspaces/{ws.id}", headers=env["alice"])
    assert response.status_code == 200, response.text
    item = response.json()
    assert item["allocation"]["blockers"] == {node.name: reason}
    # No ticket label, allocation ID or identity of the person holding the node.
    assert item["queue"] == {"position": 1, "reason": reason}
    with env["factory"].begin() as s:
        allocations.release_allocation(s, s.get(Allocation, first.id))
        sup._schedule(s)
        assert s.get(Allocation, second.id).status == "held"


async def test_workspace_queue_distinguishes_earlier_ticket_from_exclusive_holder(env):
    from app.control.orchestrator import allocations
    from app.workspaces import core

    with env["factory"].begin() as s:
        first, second, third = [
            allocations.request_allocation(s, node_ids=[1], cards=1, minutes=30)
            for _ in range(3)
        ]
        env["sup"]._schedule(s)
        assert first.status == "held"
        assert second.status == third.status == "waiting"
        ws = Workspace(status="waiting", allocation_id=third.id)
        assert core.out(s, ws)["queue"] == {
            "position": 2, "reason": "waiting for an earlier request",
        }
        allocations.release_allocation(s, first)
        env["sup"]._schedule(s)
        assert second.status == "held"
        assert core.out(s, ws)["queue"] == {
            "position": 1, "reason": "exclusive node access required",
        }


def test_no_queue_summary_for_conflicting_or_private_node_details():
    from app.control.orchestrator import allocations

    assert allocations.wait_reason({"a": "busy", "b": allocations.EXCLUSIVE}) == ""
    assert allocations.wait_reason({"a": "weight check failed: private host"}) == ""


@pytest.mark.asyncio
async def test_preflight_and_allocation_require_devices_on_a_host_with_weights(env, monkeypatch):
    from app.control import pools
    from app.control.orchestrator import allocations

    sup = env["sup"]
    with env["factory"].begin() as s:
        node = s.get(Node, 1)
        node.pool.cluster = s.get(Cluster, 1)
        node.gpu_free = 8
        s.flush()
        monkeypatch.setattr(pools, "get_driver", lambda *a, **kw: sup.driver)
        monkeypatch.setattr(sup, "_driver_for", lambda *a: sup.driver)
        sup.driver.probe_capacity = lambda info: {
            "supported": True, "node_count": 2, "gpu_free": 8, "node_gpu_max": 8,
        }
        witnesses = [
            {"node": "host1", "present": True, "cards": 2},
            {"node": "host2", "present": False, "cards": 8},
        ]
        sup.driver.model_presence = lambda *a, **kw: witnesses
        context = {"model_path": "/weights"}
        row = allocations.request_allocation(
            s, pool_id=node.pool_id, minutes=30, cards=4, annotations=context,
        )

        def check(expected):
            result = pools.preflight_pool([node], min_cards=4, **context)
            assert result["ok"] == bool(result["choices"]) == expected, result
            assert sup._grant_allocation(s, row) == expected
            if not expected:
                assert row.annotations["placement_blockers"][node.name]
                assert not row.held_cards

        check(False)
        witnesses[0]["present"] = None
        check(False)
        witnesses[1]["present"] = True
        check(True)
        assert row.annotations["weight_hosts"] == ["host2"]
        allocations.release_allocation(s, row)
        witnesses.clear()
        result = pools.preflight_pool([node], min_cards=4, **context)
        assert result["ok"]
        assert result["nodes"][0]["checks"][-1]["status"] == "warn"
        other = s.get(Node, 2)
        other.pool = node.pool
        other.gpu_free = 8
        s.flush()
        assert not pools.placement_groups([node, other], nodes_count=2)
        topology = pools.preflight_pool([node, other], min_cards=1, nodes_count=2)
        assert not topology["ok"] and not topology["choices"]
        assert all(not item["ok"] for item in topology["nodes"])


async def test_managed_dispatch_pins_default_model_and_dollar_rates(env, monkeypatch):
    from app.api.v1 import llm_proxy
    from app.core import platform_settings as ps
    from app.db.models import LlmEndpoint
    from app.workspaces import core

    target = await env["client"].post("/api/v1/targets", headers=env["admin"], json={
        "model": {"hf_id": "qwen/qwen-7b"}, "card_type": "H100",
        "benchmark": "bench", "objective": "throughput",
    })
    assert target.is_success, target.text
    defaults = {}
    monkeypatch.setattr(ps, "agent_hosting_settings", lambda session: defaults)
    with env["factory"]() as s:
        ep = LlmEndpoint(
            name="first", base_url="https://first.invalid/v1", model="approved",
            input_price_per_1m=2.5, output_price_per_1m=10.0, currency="USD",
        )
        s.add(ep)
        s.flush()

        def create(limit=None):
            grant = {"pool": "h100-pool", "cards_per_node": 2, "hours": 1,
                     "llm": {"tokens": 1000, "cost_usd": limit}}
            body = {
                "target": {"id": target.json()["id"]}, "search": {"start": {"config": env["c1"]}},
                "grant": grant, "isolated": True, "hands_off": True,
                "annotations": {"_managed_llm_usage": "unknown", "arena_run_id": 42},
            }
            return core.create(
                s, body, owner=s.get(User, 2), actor="arena",
                agent={"kind": "test", "hosting": "hosted", "llm": {"rates_usd": {}}},
            )

        no_endpoint = create()
        defaults["llm_endpoint"] = ep.id
        assert llm_proxy._resolve_endpoint(s, no_endpoint) is None
        assert hosting._llm(s, defaults, no_endpoint) is None
        priced = create(limit=1)
        assert priced.annotations == {"arena_run_id": 42}
        pinned = priced.agent["llm"]
        assert set(pinned) == {"metered", "model", "endpoint", "rates_usd"}
        assert pinned["rates_usd"] == {
            "input_price_per_1m": 2.5, "cached_input_price_per_1m": 2.5,
            "output_price_per_1m": 10.0,
        }
        defaults.clear()
        ep.input_price_per_1m = 50
        ep.output_price_per_1m = 100
        ep.cached_input_price_per_1m = 1
        ep.currency = "EUR"
        s.flush()
        assert hosting._llm(s, defaults, priced) == ep
        chosen = llm_proxy._resolve_endpoint(s, priced)
        assert chosen.model == "approved" and chosen.currency == "USD"
        usage = llm_proxy.TokenUsage(100, 40, 5)
        llm_proxy._record_usage_sync(s, priced.id, chosen, usage)
        assert priced.llm_cost_usd == pytest.approx(0.0004)
        assert core.summary(s, priced)["usage"]["llm_cost_usd"] == pytest.approx(0.0004)

        defaults["llm_endpoint"] = ep.id
        with pytest.raises(core.WorkspaceRefused, match="USD"):
            create(limit=1)
        unpriced = create()
        ep.currency = "USD"
        ep.input_price_per_1m = None
        with pytest.raises(core.WorkspaceRefused, match="USD"):
            create(limit=1)
        ep.input_price_per_1m = ep.output_price_per_1m = ep.cached_input_price_per_1m = 0
        free = create(limit=1)
        for ws, amount in ((unpriced, None), (free, 0.0)):
            llm_proxy._record_usage_sync(s, ws.id, llm_proxy._resolve_endpoint(s, ws), usage)
            assert core.summary(s, ws)["usage"]["llm_tokens"] == 145
            assert core.summary(s, ws)["usage"]["llm_cost_usd"] == amount
            assert core.out(s, ws)["grant"]["used"]["llm_cost_usd"] == amount

        ep.model = "different"
        assert llm_proxy._resolve_endpoint(s, priced) is None
        with pytest.raises(hosting.HostingRefused, match="model changed"):
            hosting._llm(s, defaults, priced)

        # Existing managed workspaces and ordinary users keep their original selection policy.
        for isolated, llm in [(True, {}), (False, pinned)]:
            ws = Workspace(agent={"hosting": "hosted", "llm": llm},
                           isolated=isolated, hands_off=True)
            assert llm_proxy._resolve_endpoint(s, ws).model == "different"
            assert llm_proxy._resolve_endpoint(s, ws).input_price_per_1m == 0
