"""Watch and Hand-off (plan P5): a run that reaches its deadline still ends
with a final result when it has a declared best; the final check runs the
target's final benchmark and holds its quality floors; the report; and the
platform's own hand-offs, to the catalog (preview, then publish) and to the
catalog's repository as a pull request (a dry run, then publish)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from app.api import catalog_export as catalog_route
from app.control.catalog_export import CatalogExport, CatalogFile
from app.control.catalog_export import publish as publish_mod
from app.core import platform_settings
from app.db.models import Job, PlatformSetting, Target, TargetRevision, Workspace, WorkspaceResult
from app.workspaces import core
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


@pytest.mark.parametrize("same", [False, True])
async def test_concurrent_final_declarations_share_one_check(stack, same):  # noqa: F811
    http, sup, factory, configs = stack
    wid, _, best = await _measured_best(http, sup, factory, configs)
    path = f"/workspaces/{wid}/results"
    rows = (await http.get(path)).json()["items"]
    other = next(r for r in rows if r["id"] != best["id"])

    async def declare(row):
        return await http.post(f"{path}/{row['id']}/declare", json={"as": "final"})

    replies = await asyncio.gather(declare(best), declare(best if same else other))
    assert sorted(r.status_code for r in replies) == ([200, 200] if same else [200, 409])
    with factory() as s:
        job = s.scalars(select(Job).where(Job.final.is_(True))).one()
        for reply in replies:
            if reply.is_success:
                assert reply.json()["final_check"]["job"] == str(job.id)
            else:
                assert reply.json()["error"]["code"] == "state_conflict"


async def test_owner_can_change_final_only_after_verification(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent, best = await _measured_best(http, sup, factory, configs)
    path = f"/workspaces/{wid}/results"
    rows = (await http.get(path)).json()["items"]
    slower = next(r for r in rows if r["config"]["id"] == configs[0])
    assert slower["objective"]["mean"] < best["objective"]["mean"]
    picked = f"{path}/{slower['id']}/declare"
    alternative = f"{path}/{best['id']}/declare"
    final = {"as": "final"}
    first = await http.post(picked, json=final)
    assert first.json()["final_check"]["status"] == "running"
    assert (await http.post(alternative, headers=agent, json=final)).status_code == 409
    _ticks(sup, 8)
    verified = (await http.post(picked, headers=agent, json=final)).json()
    assert verified["declared"] == "final"
    assert verified["final_check"]["job"] == first.json()["final_check"]["job"]

    second = await http.post(alternative, json=final)
    assert second.json()["final_check"]["status"] == "running"
    # A replay of the official result must still return its original check.
    original = (await http.post(picked, json=final)).json()
    assert original["declared"] == "final" and original["final_check"] == verified["final_check"]
    _ticks(sup, 8)
    rows = (await http.get(path)).json()["items"]
    assert [r["id"] for r in rows if r["declared"] == "final"] == [best["id"]]


async def test_reserve_rechecks_after_owner_starts_a_final(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent, best = await _measured_best(http, sup, factory, configs)
    path = f"/workspaces/{wid}/results"
    await http.post(f"{path}/{best['id']}/declare", headers=agent, json={"as": "best"})
    with factory.begin() as s:
        s.get(Workspace, int(wid)).deadline = core.now() + timedelta(minutes=15)
    with factory.begin() as s:
        ws = s.get(Workspace, int(wid))
        rows = s.scalars(select(WorkspaceResult).where(WorkspaceResult.workspace_id == ws.id)).all()
        # The worker cached both results before a separate API session committed.
        other = next(r for r in rows if r.id != int(best["id"]))
        reply = await http.post(f"{path}/{other.id}/declare", json={"as": "final"})
        assert reply.status_code == 200 and other.final_check_status != "running"
        core._final_check_due(s, ws, core.now())
        job = s.scalars(select(Job).where(Job.final.is_(True))).one()
        assert str(job.id) == reply.json()["final_check"]["job"]
        assert not core._told(s, ws, "final_check_due")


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
    assert "It measured" in report and "-0.0%" not in report
    assert "| Config | Runs |" in report and "final_check_passed" in report


async def test_failed_best_requires_explicit_retry_during_reserve(stack, monkeypatch):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent, best = await _measured_best(http, sup, factory, configs)
    path = f"/workspaces/{wid}/results/{best['id']}"
    await http.post(path + "/declare", headers=agent, json={"as": "best"})
    with factory() as s:
        ws = s.get(Workspace, int(wid))
        ws.deadline = core.now() + timedelta(minutes=15)
        s.commit()

    poll = sup.bench.poll

    def slow(ref):
        result = poll(ref)
        result.metrics["perf_guidellm_sweep.ttft_p99_ms"] = 700.0
        return result

    with monkeypatch.context() as patch:
        patch.setattr(sup.bench, "poll", slow)
        _ticks(sup, 12)
    failed = (await http.get(path, headers=agent)).json()["final_check"]
    assert failed["status"] == "failed"
    with factory() as s:
        assert len(s.scalars(select(Job).where(Job.final.is_(True))).all()) == 1

    # Recovering an agent can replay its best; it must not spend another job.
    await http.post(path + "/declare", headers=agent, json={"as": "best"})
    _ticks(sup, 2)
    assert (await http.get(path, headers=agent)).json()["final_check"] == failed

    retry = await http.post(path + "/declare", headers=agent, json={"as": "final"})
    assert retry.json()["final_check"]["job"] != failed["job"]
    _ticks(sup, 8)
    checked = (await http.get(path, headers=agent)).json()
    assert checked["declared"] == "final" and checked["final_check"]["status"] == "passed"


async def test_new_best_still_checked_after_failure_and_worker_recovery(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent, best = await _measured_best(http, sup, factory, configs)
    path = f"/workspaces/{wid}/results"
    with factory() as s:
        s.get(Workspace, int(wid)).deadline = core.now() + timedelta(minutes=15)
        s.commit()
    await http.post(f"{path}/{best['id']}/declare", headers=agent, json={"as": "best"})
    _ticks(sup, 1)
    failed_job = (await http.get(f"{path}/{best['id']}")).json()["final_check"]["job"]
    await http.post(f"/jobs/{failed_job}/cancel")
    _ticks(sup, 4)
    rows = (await http.get(path, headers=agent)).json()["items"]
    old = next(r for r in rows if r["id"] == best["id"])
    assert old["final_check"]["status"] == "failed"
    other = next(r for r in rows if r["config"]["id"] == configs[0])
    await http.post(f"{path}/{other['id']}/declare", headers=agent, json={"as": "best"})
    _ticks(sup, 2)
    # Infrastructure retries belong to the same final job.
    sup.driver._gone.add(sup.driver.launched[-1])
    _ticks(sup, 12)
    verified = (await http.get(f"{path}/{other['id']}")).json()
    assert verified["declared"] == "final"
    with factory() as s:
        jobs = s.scalars(select(Job).where(Job.final.is_(True)).order_by(Job.id)).all()
        assert len(jobs) == 2 and jobs[-1].attempts == 2
        assert jobs[-1].id == int(verified["final_check"]["job"])
        assert jobs[-1].config_id == int(configs[0])


async def test_deadline_closes_a_running_reserved_check(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent, best = await _measured_best(http, sup, factory, configs)
    path = f"/workspaces/{wid}/results/{best['id']}"
    await http.post(path + "/declare", headers=agent, json={"as": "best"})
    with factory() as s:
        s.get(Workspace, int(wid)).deadline = core.now() + timedelta(minutes=10)
        s.commit()
    _ticks(sup, 1)
    check = (await http.get(path)).json()["final_check"]
    assert check["status"] == "running"
    with factory() as s:
        s.get(Workspace, int(wid)).deadline = core.now() - timedelta(seconds=1)
        s.commit()
    _ticks(sup, 8)
    assert (await http.get(f"/workspaces/{wid}")).json()["outcome"] == "deadline"
    ended = (await http.get(path)).json()["final_check"]
    assert ended["job"] == check["job"] and ended["status"] == "failed"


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
        assert job.benchmark_pin["benchmark_hash"] == "f1"
        assert job.benchmark_pin["target_revision"] == ws.target_revision
        reserve = core.final_check_reserve(s, s.get(Workspace, int(wid)))
        # 30 + 40 for the quality tasks, held to half the 2-hour grant.
        assert reserve == timedelta(minutes=60), "the quality tasks are kept time for too"
    _ticks(sup, 8)
    checked = (await http.get(f"/workspaces/{wid}/results/{best['id']}", headers=agent)).json()
    assert checked["final_check"]["status"] == "failed"
    assert checked["final_check"]["problems"][0]["path"] == "accuracy[gpqa_diamond]"
    with factory() as s:
        ws = s.get(Workspace, int(wid))
        assert core.final_measurement(s, ws) is None
        ws.isolated = ws.hands_off = True
        measurement = core.final_measurement(s, ws)
        assert measurement["workspace_result_id"] == int(best["id"])
        assert measurement["job_id"] == int(checked["final_check"]["job"])
        row = s.get(WorkspaceResult, int(best["id"]))
        assert not row.declared and row.final_check_status == "failed"
        for path in ("accuracy[another_task]", ""):
            row.final_check_problems = [*checked["final_check"]["problems"], {"path": path}]
            assert core.final_measurement(s, ws) is None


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

    async def fake_export(request, session, *, with_report=True, index_url=None):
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


class FakeGitHub:
    """The catalog repository: raw reads (public) and the REST API (token)."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.files = {"models/qwen3-6/metadata.yaml": "name: qwen3-6\n"}

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append((request.method, url))
        if request.url.host == "modelsphere.github.io":
            return httpx.Response(200, json={
                "repo": "https://github.com/modelsphere/model-catalog",
                "raw": "https://raw.githubusercontent.com/modelsphere/model-catalog/",
                "commit": "c0mmit", "models": []})
        if request.url.host == "raw.githubusercontent.com":
            path = request.url.path.split("/c0mmit/", 1)[1]
            return (httpx.Response(200, text=self.files[path]) if path in self.files
                    else httpx.Response(404))
        assert request.headers["Authorization"] == "Bearer ghp", "writes carry the token"
        if url.endswith("/git/ref/heads/master"):
            return httpx.Response(200, json={"object": {"sha": "base0"}})
        if url.endswith("/git/refs"):
            return httpx.Response(201, json={})
        if "/contents/" in url:
            return httpx.Response(404) if request.method == "GET" else httpx.Response(
                201, json={})
        if url.endswith("/pulls"):
            return httpx.Response(201, json={"number": 7, "html_url": "https://gh/pull/7"})
        return httpx.Response(404)


async def test_a_pull_request_to_the_catalog_is_a_dry_run_until_published(
        stack, monkeypatch):  # noqa: F811
    from app.workspaces import catalog_pr

    http, sup, factory, configs = stack
    wid, best = await _final(http, sup, factory, configs)
    github = FakeGitHub()
    monkeypatch.setattr(catalog_pr, "_transport", lambda: httpx.MockTransport(github.handler))

    async def fake_export(request, session, *, with_report=True, index_url=None):
        assert index_url == "https://modelsphere.github.io/model-catalog/index-v2.json", \
            "a pull request compares with the repository it goes to"
        return CatalogExport(name="qwen3-6", files=[
            CatalogFile("models/qwen3-6/sglang-tp2-h100-optimized.yaml", "variant", "id: x\n"),
            CatalogFile("models/qwen3-6/metadata.yaml", "metadata", "name: qwen3-6\n"),
            CatalogFile("models/qwen3-6/_validation.txt", "validation", "ok\n")])

    monkeypatch.setattr(catalog_route, "_export", fake_export)
    evidence = {"workspace": {"id": wid, "result": best["id"]}}
    r = await http.post("/handoffs", json={"config": best["config"]["id"], "evidence": evidence,
                                           "to": {"pull_request": {"model": "qwen3-6"}}})
    h = r.json()
    assert h["status"] == "preview", h
    p = h["preview"]
    assert p["repo"] == "modelsphere/model-catalog" and p["base"] == "master"
    assert p["files"] == [{"path": "models/qwen3-6/sglang-tp2-h100-optimized.yaml",
                           "kind": "variant", "action": "create"}], "unchanged files stay out"
    assert "+id: x" in p["diff"] and p["branch"].startswith("autotune/qwen3-6-")
    assert f"workspace {wid}" in p["body"]
    assert {m for m, _ in github.calls} == {"GET"}, "a dry run writes nothing"

    unset = (await http.post(f"/handoffs/{h['id']}/publish")).json()
    assert unset["status"] == "failed" and "catalog_repo_token" in unset["problems"][0]["message"]
    put = await http.put("http://t/api/settings", json={"catalog_repo_token": "ghp"})
    assert put.status_code == 200 and put.json()["catalog_repo_has_token"]
    r = await http.post("/handoffs", json={"config": best["config"]["id"], "evidence": evidence,
                                           "to": {"pull_request": {"model": "qwen3-6"}}})
    done = (await http.post(f"/handoffs/{r.json()['id']}/publish")).json()
    assert done["status"] == "done", done
    assert done["outcome"]["published"]["pull_request"] == "https://gh/pull/7"
    writes = [u.rsplit("/", 2)[-2:] for m, u in github.calls if m in ("POST", "PUT")]
    assert [w[-1] for w in writes] == ["refs", "sglang-tp2-h100-optimized.yaml", "pulls"]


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


async def test_the_catalog_export_publishes_a_workspace_jobs_measurement(
        stack, monkeypatch):  # noqa: F811
    """No fake export: the variant files come from the jobs' own runs."""
    http, sup, factory, configs = stack
    wid, best = await _final(http, sup, factory, configs)

    async def new_model(url, name, hf, transport=None):
        return None, ""

    monkeypatch.setattr(catalog_route, "lookup", new_model)
    r = await http.post("/handoffs", json={
        "config": best["config"]["id"], "evidence": {"workspace": {"id": wid,
                                                                   "result": best["id"]}},
        "to": {"catalog": {"model": "qwen3-6", "hf": "Qwen/Qwen3.6"}}})
    h = r.json()
    assert h["status"] == "preview", h
    variants = h["preview"]["variants"]
    assert h["preview"]["valid"] and not h["problems"], h["preview"]["errors"]
    assert [v["role"] for v in variants] == ["baseline", "optimized"], variants
    paths = [f["path"] for f in h["preview"]["files"]]
    assert "models/qwen3-6/metadata.yaml" in paths
    variant_files = [f for f in h["preview"]["files"] if f["kind"] == "variant"]
    assert len(variant_files) == 2 and all("kind: Variant" in f["text"] for f in variant_files)



async def test_a_workspace_hand_off_names_its_page_and_the_runs_that_measured_it(
        stack, monkeypatch):  # noqa: F811
    """origins: the found config links to its workspace, and each version names
    the run behind it (source), once the catalog's schema takes it."""
    import yaml

    from app.core.config import get_settings
    from tests.test_catalog_export import _with_source

    http, sup, factory, configs = stack
    wid, best = await _final(http, sup, factory, configs)

    async def new_model(url, name, hf, transport=None):
        return None, ""

    monkeypatch.setattr(catalog_route, "lookup", new_model)
    monkeypatch.setattr(get_settings(), "public_ui_url", "http://autotune.example")
    _with_source(monkeypatch)
    r = await http.post("/handoffs", json={
        "config": best["config"]["id"], "evidence": {"workspace": {"id": wid,
                                                                   "result": best["id"]}},
        "to": {"catalog": {"model": "qwen3-6", "hf": "Qwen/Qwen3.6"}}})
    files = {f["path"]: f["text"] for f in r.json()["preview"]["files"]}
    origins = yaml.safe_load(files["models/qwen3-6/metadata.yaml"])["origins"]
    found = next(o for o in origins if o["tool"] == "autotune")
    assert found["url"] == f"http://autotune.example/workspaces/{wid}"
    for o in origins:
        assert o["source"]["platform"] == "http://autotune.example"
        assert o["source"]["run"].isdigit()


async def test_a_pull_request_preview_says_so_when_github_is_out_of_reach(
        stack, monkeypatch):  # noqa: F811
    from app.workspaces import catalog_pr

    http, sup, factory, configs = stack
    wid, best = await _final(http, sup, factory, configs)

    def unreachable(request):
        raise httpx.ConnectError("no route", request=request)

    monkeypatch.setattr(catalog_pr, "_transport", lambda: httpx.MockTransport(unreachable))

    async def fake_export(request, session, *, with_report=True, index_url=None):
        return CatalogExport(name="qwen3-6", files=[
            CatalogFile("models/qwen3-6/metadata.yaml", "metadata", "name: qwen3-6\n")])

    monkeypatch.setattr(catalog_route, "_export", fake_export)
    r = await http.post("/handoffs", json={
        "config": best["config"]["id"], "evidence": {"workspace": {"id": wid,
                                                                   "result": best["id"]}},
        "to": {"pull_request": {"model": "qwen3-6"}}})
    assert r.status_code == 202
    h = r.json()
    assert h["status"] == "failed" and "may not reach GitHub" in h["problems"][0]["message"]


async def test_declaring_a_final_result_best_keeps_it_final(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, best = await _final(http, sup, factory, configs)
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    before = (await http.get(f"/workspaces/{wid}/results/{best['id']}", headers=agent)).json()
    assert before["declared"] == "final"
    await http.post(f"/workspaces/{wid}/results/{best['id']}/declare", headers=agent,
                    json={"as": "best"})
    after = (await http.get(f"/workspaces/{wid}/results/{best['id']}", headers=agent)).json()
    assert after["declared"] == "final", "an agent's round digest must not demote the final"


async def test_a_catalog_hand_off_exports_the_baseline_and_the_variant_apart(
        stack, monkeypatch):  # noqa: F811
    """include picks what is exported; published_baseline names the start as a
    variant the catalog has, which is then not written again."""
    import yaml

    from app.control.catalog_export import CatalogModel

    http, sup, factory, configs = stack
    wid, best = await _final(http, sup, factory, configs)
    catalog: dict = {"model": None}

    async def lookup(url, name, hf, transport=None):
        return catalog["model"], ""

    monkeypatch.setattr(catalog_route, "lookup", lookup)
    evidence = {"workspace": {"id": wid, "result": best["id"]}}

    async def hand(**to):
        r = await http.post("/handoffs", json={
            "config": best["config"]["id"], "evidence": evidence,
            "to": {"catalog": {"model": "qwen3-6", "hf": "Qwen/Qwen3.6", **to}}})
        assert r.status_code == 202, r.text
        return r.json()

    alone = await hand(include=["optimized"])
    assert [v["role"] for v in alone["preview"]["variants"]] == ["optimized"]
    assert alone["preview"]["variants"][0]["tuning"] == "no_baseline"

    start = await hand(include=["baseline"], baseline_variant="sglang-tp2-h100-prod")
    assert [(v["role"], v["id"]) for v in start["preview"]["variants"]] == [
        ("baseline", "sglang-tp2-h100-prod")]
    text = next(f["text"] for f in start["preview"]["files"] if f["kind"] == "variant")

    doc = yaml.safe_load(text)
    doc["version"] = "1.2.0"
    catalog["model"] = CatalogModel(
        name="qwen3-6", metadata={"apiVersion": "catalog.swiss/v2", "name": "qwen3-6"},
        variants={"sglang-tp2-h100-prod": {"version": "1.2.0", "document": doc}})
    over = await hand(published_baseline="sglang-tp2-h100-prod")
    assert over["status"] == "preview", over["problems"]
    variants = {v["role"]: v for v in over["preview"]["variants"]}
    assert variants["baseline"]["status"] == "unchanged"
    assert variants["baseline"]["version"] == "1.2.0"
    files = [f["path"] for f in over["preview"]["files"] if f["kind"] == "variant"]
    assert files == [variants["optimized"]["path"]], "the published baseline is not written"
    meta = yaml.safe_load(next(f["text"] for f in over["preview"]["files"]
                               if f["kind"] == "metadata"))
    assert [t["baseline"] for t in meta["tuning"]] == ["sglang-tp2-h100-prod@1.2.0"]

    unknown = await hand(published_baseline="nope")
    assert any("nope: the catalog publishes no such variant" in e
               for e in unknown["preview"]["errors"]), unknown["preview"]["errors"]
    both = await hand(include=["baseline", "optimized"], published_baseline="x")
    assert both["status"] == "failed" and "published_baseline" in both["problems"][0]["message"]
    bad = await hand(include=["start"])
    assert bad["status"] == "failed" and "include" in bad["problems"][0]["message"]
