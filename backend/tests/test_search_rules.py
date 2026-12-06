"""What a search lets the agent do, and what the platform tells it (plan P3,
from TuningAgent's phase checks): the levers (another image, files,
precision), the LLM grant nearly spent, an idle deployment, a config whose
mean is settled."""

from __future__ import annotations

from datetime import timedelta

from app.db.models import Job, Workspace
from app.workspaces import core
from tests.test_workspaces import _ticks, _workspace, stack  # noqa: F401


async def _running(http, sup, configs, **search):
    ws = await _workspace(http, configs, **search)
    wid = ws["id"]
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 1)
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    return wid, {"Authorization": f"Bearer {token}"}


async def test_the_levers_decide_what_a_config_may_change(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs)
    jobs = f"/workspaces/{wid}/jobs"
    image = await http.post(jobs, headers=agent, json={"config": {"from": configs[0],
                                                                  "image": "other:2"}})
    assert image.status_code == 422 and image.json()["error"]["code"] == "lever_not_allowed"
    assert "img:1" in image.json()["error"]["message"]
    files = await http.post(jobs, headers=agent, json={"config": {
        "from": configs[0], "files": {"/opt/patch.py": "x = 1"}}})
    assert files.status_code == 422 and "files lever" in files.json()["error"]["message"]
    precision = await http.post(jobs, headers=agent, json={"config": {
        "from": configs[0], "changes": {"kv-cache-dtype": "fp8_e4m3", "quantization": "fp8"}}})
    assert precision.status_code == 422
    assert [p["path"] for p in precision.json()["error"]["problems"]] == [
        "/config/kv_cache_dtype", "/config/quantization"]
    deploy = await http.post(f"/workspaces/{wid}/deployments", headers=agent, json={
        "config": {"from": configs[0], "changes": {"quantization": "fp8"}}})
    assert deploy.status_code == 422, "deployments keep to the same levers"
    fine = await http.post(jobs, headers=agent, json={"config": {
        "from": configs[0], "changes": {"cuda-graph-max-bs": 256}}})
    assert fine.status_code == 202, fine.text


async def test_with_the_levers_open_they_are_allowed(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs,
                                levers={"precision": True, "files": {"allowed": True}})
    for change in ({"changes": {"kv-cache-dtype": "fp8_e4m3"}},
                   {"files": {"/opt/patch.py": "x = 1"}}):
        r = await http.post(f"/workspaces/{wid}/jobs", headers=agent,
                            json={"config": {"from": configs[0], **change}})
        assert r.status_code == 202, (change, r.text)


async def test_the_agent_hears_its_grant_running_out_and_an_idle_deployment(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs)
    with factory() as s:
        ws = s.get(Workspace, int(wid))
        ws.grant = {**ws.grant, "llm": {"tokens": 1000}}
        s.commit()
    await http.post(f"/workspaces/{wid}/agent/usage", headers=agent,
                    json={"input_tokens": 850, "output_tokens": 0})
    d = (await http.post(f"/workspaces/{wid}/deployments", headers=agent,
                         json={"config": configs[1]})).json()
    _ticks(sup, 4)
    with factory() as s:  # served, nothing of the agent's since: long ago
        job = s.get(Job, int(d["id"]))
        steps = dict(job.steps)
        steps["serve"] = {**steps["serve"], "started_at": (
            core.now() - core.IDLE_DEPLOYMENT - timedelta(minutes=1)).isoformat()}
        job.steps = steps
        s.commit()
    _ticks(sup, 2)
    inbox = (await http.get(f"/workspaces/{wid}/agent/inbox", headers=agent)).json()["items"]
    told = [m["notice"] for m in inbox if m["kind"] == "notice"]
    budget = [n for n in told if n["type"] == "budget_near"]
    idle = [n for n in told if n["type"] == "idle_deployment"]
    assert len(budget) == 1 and budget[0]["used"] == 850 and budget[0]["limit"] == 1000
    assert len(idle) == 1 and idle[0]["deployment"] == d["id"] and idle[0]["idle_minutes"] >= 20
    assert (await http.get(f"/workspaces/{wid}/deployments/{d['id']}",
                           headers=agent)).json()["status"] == "serving", "never released for it"
    events = (await http.get(f"/workspaces/{wid}/events",
                             params={"kind": "workspace.notice"})).json()["items"]
    assert {e["data"]["notice"] for e in events} >= {"started", "budget_near", "idle_deployment"}


async def test_a_config_with_a_settled_mean_is_noted_and_still_measured(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs)
    for _ in range(5):
        r = await http.post(f"/workspaces/{wid}/jobs", headers=agent,
                            json={"config": configs[1]})
        assert "note" not in r.json()
        _ticks(sup, 6)
    sixth = (await http.post(f"/workspaces/{wid}/jobs", headers=agent,
                             json={"config": configs[1]})).json()
    assert sixth["status"] == "queued" and "already has 5 runs" in sixth["note"]
