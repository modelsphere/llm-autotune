"""A hosted, metered workspace may spend its own LLM budget to draft a plan."""

import json
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from app.api.v1 import llm_proxy
from app.core.auth import create_token
from app.db.models import Cluster, LlmEndpoint, User, Workspace
from app.workspaces import brief, hosting
from tests.test_hosting import FakeKube
from tests.test_workspaces import METRIC, _ticks, stack  # noqa: F401

CHAT = "/llm-proxy/chat/completions"
PROMPT = {"messages": [{"role": "user", "content": "Draft a plan"}], "stream": True}


@pytest_asyncio.fixture
async def drafting(stack, monkeypatch):  # noqa: F811
    http, sup, factory, configs = stack
    kube = FakeKube()
    monkeypatch.setattr(hosting, "kube_for", lambda session, conf: kube)
    with factory() as session:
        alice = User(id=2, username="alice", password_hash="x", role="user")
        session.add_all([
            alice, Cluster(id=7, name="agent-host", namespace="agents"),
            LlmEndpoint(id=3, name="mock", base_url="https://mock.invalid", model="planner",
                        input_price_per_1m=2.0, output_price_per_1m=10.0),
        ])
        session.commit()
        owner = {"Authorization": f"Bearer {create_token(alice)}"}
    settings = {"cluster": 7, "api_url": "http://server/api/v1", "llm_endpoint": 3}
    assert (await http.put("/agents/hosting", json=settings)).status_code == 200
    manifest = Path(__file__).resolve().parents[2] / "agents/multi-container-v2.yaml"
    agent = await http.post("/agents/import", content=manifest.read_bytes(), headers=owner)
    target = await http.post("/targets", headers=owner, json={
        "model": {"hf_id": "Qwen/Qwen3.6"}, "card_type": "H100", "benchmark": "bench",
        "objective": METRIC, "model_path": "/models/qwen",
    })
    workspace = await http.post("/workspaces", headers=owner, json={
        "name": "hosted", "target": {"id": target.json()["id"]},
        "search": {"start": {"config": configs[0]}},
        "grant": {"pool": "test", "cards_per_node": 4, "hours": 2, "llm": {"tokens": 300000}},
        "agent": agent.json()["agent"],
    })
    assert workspace.status_code == 201, workspace.text
    wid = int(workspace.json()["id"])
    path = f"/workspaces/{wid}"
    assert (await http.post(path + "/brief")).status_code == 403  # Another user, even admin.
    response = await http.post(path + "/brief", headers=owner)
    assert response.status_code == 202 and response.json()["inference"]["status"] == "available"
    _ticks(sup, 1)
    token = kube.objects["secret", f"agent-ws{wid}"]["stringData"]["llm_api_key"]
    calls = []

    def reply(request):
        calls.append(json.loads(request.content))
        stream = 'data: {"usage":{"prompt_tokens":100,"completion_tokens":20}}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=stream, headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(llm_proxy, "_transport", lambda: httpx.MockTransport(reply))
    return http, factory, wid, path, owner, {"Authorization": f"Bearer {token}"}, calls


async def test_draft_uses_one_model_and_grant_until_the_plan_is_submitted(drafting):
    http, _, _, path, owner, token, calls = drafting
    assert (await http.get("/llm-proxy/models", headers=token)).status_code == 403
    other = await http.post(CHAT, json={**PROMPT, "model": "other"}, headers=token)
    assert other.status_code == 403
    assert not calls
    assert (await http.post(CHAT, json=PROMPT, headers=token)).status_code == 200
    assert calls[0]["model"] == "planner" and calls[0]["stream_options"]["include_usage"]
    state = (await http.get(path, headers=owner)).json()
    assert state["status"] == "ready" and state["allocation"] is None
    assert state["grant"]["used"]["llm_tokens"] == 120
    assert state["grant"]["used"]["llm_cost_usd"] == pytest.approx(0.0004)
    plan = await http.put(path + "/brief", json={"plan": "one job"}, headers=token)
    assert plan.status_code == 200
    assert "inference" not in (await http.get(path + "/brief", headers=owner)).json()
    assert (await http.post(CHAT, json=PROMPT, headers=token)).status_code == 409
    assert len(calls) == 1


async def test_review_keeps_the_plan_visible_if_the_last_answer_exhausted_the_budget(drafting):
    http, factory, wid, path, owner, token, _ = drafting
    with factory() as session:
        ws = session.get(Workspace, wid)
        ws.grant = {**ws.grant, "llm": {"tokens": 120}}
        session.commit()
    assert (await http.post(CHAT, json=PROMPT, headers=token)).status_code == 200
    response = await http.put(path + "/brief", json={"plan": "measure once"}, headers=token)
    assert response.status_code == 200
    plan = (await http.get(path + "/brief", headers=owner)).json()
    assert plan["status"] == "waiting_for_user"
    assert plan["plan"] == "measure once"
    assert plan["inference"]["status"] == "budget_exhausted"
    assert (await http.post(path + "/confirm", headers=owner)).status_code == 409
    assert (await http.get(path, headers=owner)).json()["allocation"] is None


@pytest.mark.parametrize("reason", ["expired", "token_limit", "budget_exhausted", "cost"])
async def test_repeated_request_never_extends_planning_limits(drafting, reason):
    http, factory, wid, path, owner, token, calls = drafting
    with factory() as session:
        ws = session.get(Workspace, wid)
        if reason == "expired":
            start = brief.now() - timedelta(minutes=15)
            ws.brief = {**ws.brief, "started_at": start.isoformat()}
        elif reason == "token_limit":
            ws.llm_input_tokens = 127999
            ws.llm_cached_input_tokens = 1
        elif reason == "cost":
            ws.grant = {**ws.grant, "llm": {"cost_usd": 0.5}}
            ws.llm_cost_usd = 0.5
        else:
            ws.grant = {**ws.grant, "llm": {"tokens": 1000}}
            ws.llm_output_tokens = 1000
        session.commit()
    info = (await http.get(path + "/brief", headers=owner)).json()["inference"]
    assert info["status"] == ("budget_exhausted" if reason == "cost" else reason)
    assert info["token_limit"] == (1000 if reason == "budget_exhausted" else 128000)
    assert (await http.post(path + "/brief", headers=owner)).json()["inference"] == info
    refused = await http.post(CHAT, json=PROMPT, headers=token)
    assert refused.status_code == 429 and not calls
    assert refused.json()["error"]["code"] == "brief_" + info["status"]
    confirm = await http.post(path + "/confirm", headers=owner)
    assert confirm.status_code == (409 if info["status"] == "budget_exhausted" else 200)


async def test_draft_requires_its_own_explicit_request_and_stops_on_missing_usage(
    drafting, monkeypatch
):
    http, factory, wid, path, owner, token, calls = drafting
    with factory() as session:
        ws = session.get(Workspace, wid)
        original = ws.brief
        for status in ("waiting", "paused", "stopping", "stopped"):
            ws.status = status
            assert brief.inference(ws) is None
        ws.status = "ready"
        ws.brief = {}
        assert brief.inference(ws) is None
        ws.brief = original
        ws.isolated = ws.hands_off = True
        assert brief.inference(ws) is None
        ws.isolated = ws.hands_off = False
        ws.brief = {**original, "requested_by_id": 1}
        session.commit()
    assert (await http.post(CHAT, json=PROMPT, headers=token)).status_code == 403
    with factory() as session:
        ws = session.get(Workspace, wid)
        ws.brief = original
        ws.llm_proxy_until = brief.now() + timedelta(minutes=1)
        session.commit()
    assert (await http.post(CHAT, json=PROMPT, headers=token)).status_code == 429
    assert not calls
    with factory() as session:
        session.get(Workspace, wid).llm_proxy_until = None
        session.commit()
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={"choices": []}))
    monkeypatch.setattr(llm_proxy, "_transport", lambda: transport)
    assert (await http.post(CHAT, json=PROMPT, headers=token)).status_code == 502
    assert (await http.get(path, headers=owner)).json()["outcome"] == "missing_llm_usage"
