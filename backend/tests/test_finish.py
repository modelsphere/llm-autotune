"""Watch and Hand-off (plan P5): a run that reaches its deadline still ends
with a final result when it has a declared best; the final check runs the
target's final benchmark and holds its quality floors; the report; and the
platform's own hand-offs, to the catalog (preview, then publish) and to a
deploy repository as a merge request (a dry run, then publish)."""

from __future__ import annotations

from datetime import timedelta

import httpx
from sqlalchemy import select

from app.api import catalog_export as catalog_route
from app.control.catalog_export import CatalogExport, CatalogFile
from app.control.catalog_export import publish as publish_mod
from app.core import platform_settings
from app.db.models import Job, PlatformSetting, Target, TargetRevision, Workspace
from app.workspaces import core, merge_request
from tests.test_workspaces import _ticks, _workspace, stack  # noqa: F401


async def _running(http, sup):
    _, _, _, configs = sup
    ws = await _workspace(http, configs)
    wid = ws["id"]
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup[1], 1)
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    return wid, {"Authorization": f"Bearer {token}"}


async def _measured_best(http, sup, factory, configs):
    wid, agent = await _running(http, (http, sup, factory, configs))
    for c in configs[:2]:
        await http.post(f"/workspaces/{wid}/jobs", headers=agent, json={"config": c})
    _ticks(sup, 12)
    rows = (await http.get(f"/workspaces/{wid}/results", headers=agent)).json()["items"]
    best = next(r for r in rows if r["config"]["id"] == configs[1])
    return wid, agent, best


async def test_the_platform_runs_the_final_check_before_the_deadline(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent, best = await _measured_best(http, sup, factory, configs)
    await http.post(f"/workspaces/{wid}/results/{best['id']}/declare", headers=agent,
                    json={"as": "best"})
    with factory() as s:
        ws = s.get(Workspace, int(wid))
        reserve = core.final_check_reserve(s, ws)
        assert reserve == timedelta(minutes=30), "a short run's jobs: the floor"
        ws.deadline = core.now() + reserve + timedelta(minutes=10)  # warned, not yet
        s.commit()
    _ticks(sup, 1)
    inbox = (await http.get(f"/workspaces/{wid}/agent/inbox", headers=agent)).json()["items"]
    told = [m["notice"]["type"] for m in inbox if m["kind"] == "notice"]
    assert "final_check_soon" in told and "final_check_due" not in told
    with factory() as s:
        ws = s.get(Workspace, int(wid))
        ws.deadline = core.now() + reserve - timedelta(minutes=1)
        s.commit()
    _ticks(sup, 1)
    checked = (await http.get(f"/workspaces/{wid}/results/{best['id']}", headers=agent)).json()
    assert checked["final_check"]["status"] == "running"
    _ticks(sup, 8)
    checked = (await http.get(f"/workspaces/{wid}/results/{best['id']}", headers=agent)).json()
    assert checked["declared"] == "final" and checked["final_check"]["status"] == "passed"
    _ticks(sup, 2)
    inbox = (await http.get(f"/workspaces/{wid}/agent/inbox", headers=agent)).json()["items"]
    due = [m["notice"] for m in inbox if m["kind"] == "notice"
           and m["notice"]["type"] == "final_check_due"]
    assert len(due) == 1 and due[0]["result"] == best["id"], "said once"
    summary = (await http.get(f"/workspaces/{wid}/summary")).json()
    assert summary["final"]["config"] == configs[1]
    assert summary["report"] == f"/api/v1/workspaces/{wid}/report"
    report = (await http.get(f"/workspaces/{wid}/report")).text
    assert "## Outcome" in report and "Final result: config" in report
    assert "| Config | Runs |" in report and "final_check_passed" in report


async def test_without_a_declared_best_the_run_ends_without_a_final(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent, best = await _measured_best(http, sup, factory, configs)
    with factory() as s:
        ws = s.get(Workspace, int(wid))
        ws.deadline = core.now() + timedelta(minutes=5)
        s.commit()
    _ticks(sup, 2)
    inbox = (await http.get(f"/workspaces/{wid}/agent/inbox", headers=agent)).json()["items"]
    due = [m["notice"] for m in inbox if m["kind"] == "notice"
           and m["notice"]["type"] == "final_check_due"]
    assert due and due[0]["result"] is None
    with factory() as s:
        assert not s.scalars(select(Job).where(Job.workspace_id == int(wid),
                                               Job.final.is_(True))).all()


async def test_the_final_check_runs_the_final_benchmark_and_holds_quality(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent, best = await _measured_best(http, sup, factory, configs)
    with factory() as s:
        ws = s.get(Workspace, int(wid))
        rev = s.scalars(select(TargetRevision).where(
            TargetRevision.target_id == ws.target_id)).one()
        rev.document = {**rev.document, "final_benchmark": {"id": "bench-final",
                                                            "benchmark_hash": "f1"},
                        "quality": [{"task": "gpqa_diamond", "floor": 0.6}]}
        s.commit()
        assert s.get(Target, ws.target_id) is not None
    await http.post(f"/workspaces/{wid}/results/{best['id']}/declare", headers=agent,
                    json={"as": "final"})
    with factory() as s:
        job = s.scalars(select(Job).where(Job.workspace_id == int(wid),
                                          Job.final.is_(True))).one()
        assert job.benchmark_slug == "bench-final"
        reserve = core.final_check_reserve(s, s.get(Workspace, int(wid)))
        # 30 + 40 for the quality tasks, held to half the 2-hour grant.
        assert reserve == timedelta(minutes=60), "the quality tasks are kept time for too"
    _ticks(sup, 8)
    checked = (await http.get(f"/workspaces/{wid}/results/{best['id']}", headers=agent)).json()
    assert checked["final_check"]["status"] == "failed"
    assert checked["final_check"]["problems"][0]["path"] == "accuracy[gpqa_diamond]"


async def _final(http, sup, factory, configs):
    wid, agent, best = await _measured_best(http, sup, factory, configs)
    await http.post(f"/workspaces/{wid}/results/{best['id']}/declare", headers=agent,
                    json={"as": "final"})
    _ticks(sup, 8)
    return wid, best


async def test_a_catalog_hand_off_is_previewed_then_published(stack, monkeypatch):  # noqa: F811
    http, sup, factory, configs = stack
    wid, best = await _final(http, sup, factory, configs)
    asked = []

    async def fake_export(request, session, *, with_report=True):
        asked.append(request)
        return CatalogExport(name=request.name or "qwen3-6", files=[
            CatalogFile("models/qwen3-6/variants/sglang-tp2.yaml", "variant", "id: x\n")])

    monkeypatch.setattr(catalog_route, "_export", fake_export)
    r = await http.post("/handoffs", json={
        "config": best["config"]["id"], "evidence": {"workspace": {"id": wid,
                                                                   "result": best["id"]}},
        "to": {"catalog": {"model": "qwen3-6", "variant": "sglang-tp2-h100-optimized"}}})
    assert r.status_code == 202, r.text
    h = r.json()
    assert h["status"] == "preview" and h["preview"]["valid"]
    assert h["preview"]["files"][0]["path"].endswith("sglang-tp2.yaml")
    roles = [(v.config_id, v.role) for v in asked[0].variants]
    assert roles == [(int(configs[0]), "baseline"), (int(best["config"]["id"]), "optimized")]
    assert asked[0].variants[1].benchmark_hash == "abcd1234"

    nowhere = await http.post(f"/handoffs/{h['id']}/publish")
    assert nowhere.json()["status"] == "failed", "no catalog server is set"

    r = await http.post("/handoffs", json={
        "config": best["config"]["id"], "evidence": {"workspace": {"id": wid,
                                                                   "result": best["id"]}},
        "to": {"catalog": {"model": "qwen3-6"}}})
    h = r.json()
    with factory() as s:
        s.add(PlatformSetting(key=platform_settings.CATALOG_URL, value="http://catalog",
                              secret=""))
        s.add(PlatformSetting(key=platform_settings.CATALOG_TOKEN, value="",
                              secret=platform_settings.encrypt_secret("k")))
        s.commit()
    published = []

    async def fake_publish(export, url, token, *, dry_run, message="", transport=None):
        published.append((export.name, url, token, dry_run))
        return publish_mod.Published(url, dry_run, True, [])

    monkeypatch.setattr(publish_mod, "publish", fake_publish)
    done = (await http.post(f"/handoffs/{h['id']}/publish")).json()
    assert done["status"] == "done", done
    assert published == [("qwen3-6", "http://catalog", "k", False)]
    again = await http.post(f"/handoffs/{h['id']}/publish")
    assert again.status_code == 409, "published once"


class FakeGitLab:
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.file = ('image:\n  repository: harbor/sglang\n  tag: "v0.5.20"  # pinned\n'
                     'model:\n  gpus: 2\n  extraArgs:\n    - "--tp-size=2"\n  env: []\n')

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode() if request.content else ""
        self.calls.append((request.method, request.url.path, body))
        assert request.headers["PRIVATE-TOKEN"] == "glpat"
        if request.method == "GET" and request.url.path.endswith("/raw"):
            return httpx.Response(200, text=self.file)
        if request.url.path.endswith("/repository/branches"):
            return httpx.Response(201, json={"name": request.url.params["branch"]})
        if request.url.path.endswith("/repository/commits"):
            return httpx.Response(201, json={"id": "c0ffee"})
        if request.url.path.endswith("/merge_requests"):
            return httpx.Response(201, json={"iid": 12, "web_url": "http://git/mr/12"})
        return httpx.Response(404)


async def test_a_merge_request_is_a_dry_run_until_published(stack, monkeypatch):  # noqa: F811
    http, sup, factory, configs = stack
    wid, best = await _final(http, sup, factory, configs)
    gitlab = FakeGitLab()
    monkeypatch.setattr(merge_request, "_transport",
                        lambda: httpx.MockTransport(gitlab.handler))
    to = {"merge_request": {"project": "infra/llm-serving-deploy",
                            "branch": "release/qwen-h100-sglang", "path": "config/model.yaml"}}
    evidence = {"workspace": {"id": wid, "result": best["id"]}}
    unset = await http.post("/handoffs", json={"config": best["config"]["id"],
                                               "evidence": evidence, "to": to})
    assert unset.json()["status"] == "failed", "no deploy repository server is set"
    put = await http.put("http://t/api/settings", json={"deploy_git_url": "http://git",
                                                        "deploy_git_token": "glpat"})
    assert put.status_code == 200 and put.json()["deploy_git_has_token"]
    r = await http.post("/handoffs", json={"config": best["config"]["id"], "evidence": evidence,
                                           "to": to})
    h = r.json()
    assert h["status"] == "preview", h
    diff = h["preview"]["diff"]
    assert '+    - "--mem-fraction-static=0.9"' in diff and '-  tag: "v0.5.20"  # pinned' in diff
    assert '+  tag: "1"  # pinned' in diff, "the tag line keeps its comment"
    assert [c[0] for c in gitlab.calls] == ["GET"], "a dry run writes nothing"
    done = (await http.post(f"/handoffs/{h['id']}/publish")).json()
    assert done["status"] == "done", done
    assert done["outcome"]["published"]["merge_request"] == "http://git/mr/12"
    assert [c[1].rsplit("/", 2)[-1] for c in gitlab.calls[1:]] == [
        "branches", "commits", "merge_requests"]
    assert "infra%2Fllm-serving-deploy" in gitlab.calls[1][1] or \
        "infra/llm-serving-deploy" in gitlab.calls[1][1]


async def test_a_best_declared_after_the_reserve_began_is_checked_at_once(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent, best = await _measured_best(http, sup, factory, configs)
    with factory() as s:
        ws = s.get(Workspace, int(wid))
        ws.deadline = core.now() + timedelta(minutes=20)  # inside the 30-minute reserve
        s.commit()
    _ticks(sup, 1)
    await http.post(f"/workspaces/{wid}/results/{best['id']}/declare", headers=agent,
                    json={"as": "best"})
    _ticks(sup, 1)
    checked = (await http.get(f"/workspaces/{wid}/results/{best['id']}", headers=agent)).json()
    assert checked["final_check"]["status"] == "running"
    inbox = (await http.get(f"/workspaces/{wid}/agent/inbox", headers=agent)).json()["items"]
    due = [m["notice"]["result"] for m in inbox if m["kind"] == "notice"
           and m["notice"]["type"] == "final_check_due"]
    assert due == [None, best["id"]]
    _ticks(sup, 8)
    checked = (await http.get(f"/workspaces/{wid}/results/{best['id']}", headers=agent)).json()
    assert checked["declared"] == "final" and checked["final_check"]["status"] == "passed"
