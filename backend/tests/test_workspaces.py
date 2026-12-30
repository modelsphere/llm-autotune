"""The main flow, thinnest (plan P2.5), through /api/v1 and the worker's
ticks: a target, a workspace on one machine, an external agent with its
workspace token measuring configs on the workspace's allocation, a result
declared and final-checked, the workspace stopped, and the result handed on."""

from __future__ import annotations

import itertools

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app import plugins
from app.api.v1 import jobs as jobs_api
from app.api.v1 import workspaces as route
from app.control.orchestrator.supervisor import Supervisor
from app.control.recipe.legacy import from_fields
from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import (
    AgentKindRow,
    Allocation,
    Cluster,
    ConfigRecord,
    Job,
    Node,
    NodeState,
    Pool,
    Run,
    User,
    Workspace,
    WorkspaceResult,
)
from app.evaluation.base import EvalOutcome, EvalStatus
from app.ledger import configs as ledger_configs
from app.main import app
from app.plugins import PLUGIN_API_VERSION, Plugin
from app.workspaces import core
from tests.fakes import CompletingDriver, StubEvaluator

_counter = itertools.count()
METRIC = "perf_guidellm_sweep.total_tpm_card_norm"


class ByConfig(StubEvaluator):
    """A benchmark whose number depends on the config's memory fraction."""

    better: str = ""  # the head of the config hash that measures higher

    def __init__(self):
        super().__init__()
        self.refs: dict[str, float] = {}
        self.benchmark_hashes: dict[str, str] = {}

    def start(self, endpoint_url, served_model_name, context) -> str:
        ref = f"b{len(self.refs)}"
        self.benchmark_hashes[ref] = context["extra_params"]["expected_benchmark_config_hash"]
        summary = context.get("description_summary", "")
        self.refs[ref] = 120.0 if self.better and self.better in summary else 100.0
        return ref

    def poll(self, ref) -> EvalOutcome:
        return EvalOutcome(status=EvalStatus.PASSED, metrics={
            METRIC: self.refs[ref], "perf_guidellm_sweep.ttft_p99_ms": 300.0},
            raw={"status": "done", "benchmark_config_hash": self.benchmark_hashes[ref]})


class FakeLLMBench:
    def __init__(self, *a, **k):
        pass

    def get_benchmark(self, slug):
        return {"is_locked": True, "config_hash": "abcd1234"} if slug == "bench" else None


@pytest_asyncio.fixture
async def stack(monkeypatch, tmp_path):
    monkeypatch.setattr(route, "LLMBenchClient", FakeLLMBench)
    path = tmp_path / f"ws{next(_counter)}.db"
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
        s.add(User(id=1, username="admin", password_hash="x", role="admin"))
        s.add(Cluster(id=1, name="test", driver="ssh_docker"))
        s.flush()
        s.add(Pool(id=1, name="test", cluster_id=1, gpu_type="H100"))
        s.flush()
        s.add(Node(id=1, name="node-1", host="10.0.0.1", gpu_count=8, pool_id=1,
                   state=NodeState.AVAILABLE.value))
        configs = []
        for fraction in (0.85, 0.9, 0.8):
            recipe = from_fields(engine="sglang", image="img:1", served_model_name="qwen",
                                 engine_args={"tp": 2, "mem-fraction-static": fraction})
            row = ledger_configs.record(s, recipe, model="qwen")
            configs.append(str(row.id))
            if fraction == 0.9:
                ByConfig.better = row.config_hash[:20]
        s.commit()
        token = create_token(s.get(User, 1))
    sup = Supervisor(session_factory=factory, health_evaluator=StubEvaluator(),
                     bench_evaluator=ByConfig())
    sup.driver = CompletingDriver()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://t/api/v1") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        yield http, sup, factory, configs
    app.dependency_overrides.clear()
    await engine.dispose()


async def test_workspace_label_filters_before_pagination(stack):
    http, _, factory, _ = stack
    label = "候选%_1"
    # Neither the non-matching rows above the first page nor the gap between
    # matches should terminate the scan. Repeated labels still count once.
    groups = [[label], [], ["other"], ["second", label, label], [label + "a"], ["候选xx1"], []]
    with factory() as session:
        for i, labels in enumerate(groups, start=1):
            session.add(Workspace(id=i, owner_id=1, labels=labels))
        session.commit()

    params = {"label": label, "limit": 1}
    first = (await http.get("/workspaces", params=params)).json()
    assert [w["id"] for w in first["items"]] == ["4"]
    assert first["next_cursor"] == "4"
    second = (await http.get("/workspaces", params={**params, "cursor": "4"})).json()
    assert [w["id"] for w in second["items"]] == ["1"]
    assert second["next_cursor"] is None


def _ticks(sup, n):
    for _ in range(n):
        sup.tick()


async def _workspace(http, configs, *, card_type="H100", images=(), objective=METRIC,
                     max_candidates=None, **search):
    r = await http.post("/agents", json={"kind": "minimal", "version": "0.1",
                                         "contract": "1", "hosting": "external"})
    assert r.status_code == 201, r.text
    r = await http.post("/targets", json={
        "model": {"hf_id": "Qwen/Qwen3.6"}, "card_type": card_type, "benchmark": "bench",
        "objective": objective, "model_path": "/models/qwen", "images": list(images),
        "redlines": [{"metric": "perf_guidellm_sweep.ttft_p99_ms", "op": "<=", "value": 500}]})
    assert r.status_code == 201, r.text
    target = r.json()
    assert target["benchmark"] == {"id": "bench", "benchmark_hash": "abcd1234"}
    assert target["objective"] == (
        {"metric": METRIC, "direction": "maximize"} if objective == METRIC else objective
    )
    r = await http.post("/workspaces", json={
        "name": "thin", "target": {"id": target["id"]},
        "search": {"start": {"config": configs[0]}, **search},
        "grant": {"pool": "test", "nodes": ["node-1"], "cards_per_node": 4, "hours": 2,
                  **({"max_candidates": max_candidates} if max_candidates is not None else {})},
        "agent": {"kind": "minimal", "params": {"configs": configs[1:]}}})
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.parametrize(
    "direction,values,winner",
    [
        ("maximize", (0, 120, 120), 1),  # Zero start, tied qualified candidates.
        ("minimize", (800, 320, 220), 2),  # Start fails the latency ceiling.
    ],
)
async def test_summary_can_rank_qualified_means_without_gain(
    stack, monkeypatch, direction, values, winner
):
    http, sup, _, configs = stack
    latency = "perf_guidellm_sweep.ttft_p99_ms"
    metric = latency if direction == "minimize" else METRIC
    ws = await _workspace(http, configs, objective={"metric": metric, "direction": direction})
    path = f"/workspaces/{ws['id']}"
    await http.post(f"{path}/confirm")
    _ticks(sup, 1)
    poll = sup.bench.poll

    def measured(ref):
        out = poll(ref)
        out.metrics[metric] = values[int(ref[1:])]
        return out

    monkeypatch.setattr(sup.bench, "poll", measured)
    for config in configs:
        assert (await http.post(f"{path}/jobs", json={"config": config})).status_code == 202
    _ticks(sup, 14)
    rows = (await http.get(f"{path}/results")).json()["items"]
    assert [r["objective"]["mean"] for r in rows] == list(values)
    assert all(r["objective"]["gain"] is None for r in rows)
    assert all(r["objective"]["reason"] == "Invalid reference value" for r in rows)
    summary = (await http.get(f"{path}/summary")).json()
    assert summary["best"]["config"] == configs[winner]
    assert summary["best"]["gain"] is None
    assert not summary["best_declared"]
    report = (await http.get(f"{path}/report")).text
    assert "gain unavailable" in report
    table = report.split("## Configs measured")[1].splitlines()
    assert table[4].startswith(f"| {configs[winner]} |")

    # Explicit choice still takes precedence over the automatic leader.
    picked = rows[2 if winner == 1 else 1]
    response = await http.post(f"{path}/results/{picked['id']}/declare", json={"as": "best"})
    assert response.status_code == 200, response.text
    summary = (await http.get(f"{path}/summary")).json()
    assert summary["best"]["result"] == picked["id"]
    assert summary["best_declared"]


async def test_summary_never_compares_means_across_datasets_or_benchmarks(stack, monkeypatch):
    http, _, _, configs = stack
    ws = await _workspace(http, configs)
    path = f"/workspaces/{ws['id']}/summary"

    def row(i, mean, dataset="validation", benchmark="A"):
        return {
            "id": str(i), "dataset": dataset, "config": {"id": configs[i]},
            "benchmark_hash": benchmark, "runs": 1, "declared": None, "feasible": True,
            "objective": {"mean": mean, "gain": None},
        }

    rows = [row(2, 999, benchmark="B"), row(0, 0), row(1, 12), row(1, 888, dataset="other")]
    monkeypatch.setattr(core, "results", lambda session, ws: rows)
    best = (await http.get(path)).json()["best"]
    assert best["config"] == configs[1] and best["mean"] == 12
    rows.pop(1)  # With no start and incompatible measurements, no overall leader.
    assert (await http.get(path)).json()["best"] is None
    report_path = f"/workspaces/{ws['id']}/report"
    report = (await http.get(report_path)).text
    assert "different benchmarks" in report
    assert "| validation | B |" in report and "| other | A |" in report
    rows.pop(0)
    assert (await http.get(path)).json()["best"]["mean"] == 12

    rows[:] = [row(0, 100), row(1, 90)]
    rows[0]["objective"]["gain"] = 0
    rows[1]["objective"]["gain"] = -0.1
    report = (await http.get(report_path)).text
    assert report.index("+0.0% |") < report.index("-10.0% |")

    for r in rows:
        r["feasible"] = False
    report = (await http.get(report_path)).text
    assert "No configuration qualified" in report
    assert "Nothing was measured" not in report


@pytest.mark.parametrize("value", [-1, True, 2.5, "3"])
async def test_candidate_limit_requires_a_nonnegative_integer(stack, value):
    _, _, factory, _ = stack
    with factory() as db, pytest.raises(core.WorkspaceRefused) as denied:
        core._grant({"pool": "test", "hours": 1, "max_candidates": value}, db)
    assert denied.value.problems[0]["path"] == "/grant/max_candidates"


@pytest.mark.parametrize(("patch", "path"), [
    ({"cards": [{"type": "H100", "count": 8}]}, "cards"),
    ({"cards": 8, "cards_per_node": 1}, "cards"),
    ({"machine_id": 1}, "machine_id"),
    ({"pool_id": 1}, "pool_id"),
    ({"node_ids": [1], "nodes": ["node-1"]}, "node_ids"),
    ({"cards_per_node": 2, "cards_per_run": 3}, "cards_per_run"),
    ({"hours": True}, "hours"),
    ({"hours": 1e306}, "hours"),
    ({"llm_tokens": 120}, "llm_tokens"),
    ({"hours": float("inf")}, "hours"),
    ({"llm": [5]}, "llm"),
    ({"llm": {"tokens": -1}}, "llm/tokens"),
    ({"llm": {"tokens": 2.5}}, "llm/tokens"),
    ({"llm": {"cost_usd": "20"}}, "llm/cost_usd"),
    ({"llm": {"cost_usd": float("nan")}}, "llm/cost_usd"),
    ({"llm": {"token": 4000}}, "llm/token"),
])
async def test_grant_never_silently_changes_gpu_or_budget_requests(stack, patch, path):
    _, _, factory, _ = stack
    with factory() as db, pytest.raises(core.WorkspaceRefused) as denied:
        core._grant({"pool": "test", "hours": 1, **patch}, db)
    assert denied.value.problems[0]["path"] == f"/grant/{path}"


async def test_confirmation_rejects_edits_it_cannot_apply_before_enqueue(stack):
    http, _, factory, configs = stack
    ws = await _workspace(http, configs)
    path = f"/workspaces/{ws['id']}"
    legacy = await http.post("/workspaces", json={
        "name": "older-client", "agent": {"kind": "minimal"},
        "target": {"id": ws["target"]["id"]}, "search": {"start": {"config": configs[0]}},
        "grant": {"pool": "test", "hours": 1, "cards": [{"type": "H100", "count": 8}]},
    })
    assert legacy.status_code == 422
    assert legacy.json()["error"]["problems"][0]["path"] == "/grant/cards"
    for body in ({"patch": {"grant": {"cards_per_node": 1}}}, {"plan": ["new"]}):
        refused = await http.post(path + "/confirm", json=body)
        assert refused.status_code == 422
        assert refused.json()["error"]["problems"][0]["path"] == "/" + next(iter(body))
        assert (await http.get(path)).json()["status"] == "ready"
    with factory() as db:
        assert not db.scalar(select(Allocation))
    valid = await http.post(path + "/confirm", json={"plan": "Keep the original limits."})
    assert valid.json()["status"] == "waiting"
    assert valid.json()["grant"]["cards_per_node"] == 4


async def _capped(stack, limit):
    http, sup, _, configs = stack
    ws = await _workspace(http, configs, max_candidates=limit)
    assert ws["grant"]["max_candidates"] == limit
    assert ws["grant"]["used"]["candidates"] == 0
    root = "/workspaces/" + ws["id"]
    assert (await http.post(root + "/confirm")).json()["status"] == "waiting"
    _ticks(sup, 1)
    token = (await http.post(root + "/agent/token")).json()["token"]
    return root, {"Authorization": f"Bearer {token}"}


async def test_zero_candidates_allows_the_start_and_its_independent_final(stack):
    http, sup, _, configs = stack
    root, agent = await _capped(stack, 0)
    denied = await http.post(root + "/jobs", json={"config": configs[1]}, headers=agent)
    assert denied.status_code == 409
    job = await http.post(root + "/jobs", json={"config": configs[0]}, headers=agent)
    assert job.status_code == 202, job.text
    _ticks(sup, 10)
    results = (await http.get(root + "/results", headers=agent)).json()["items"]
    assert len(results) == 1
    declared = await http.post(root + f"/results/{results[0]['id']}/declare",
                               json={"as": "final"}, headers=agent)
    assert declared.status_code == 200, declared.text
    assert declared.json()["final_check"]["job"] != job.json()["id"]
    _ticks(sup, 10)
    final = (await http.get(root + "/results", headers=agent)).json()["items"][0]
    assert final["final_check"]["status"] == "passed"
    assert (await http.get(root)).json()["grant"]["used"]["candidates"] == 0


@pytest.mark.parametrize("mode", ["jobs", "deployments"])
async def test_one_candidate_budget_shared_by_jobs_and_deployments(stack, mode):
    http, _, factory, configs = stack
    root, agent = await _capped(stack, 1)
    same = {"from": configs[1], "changes": {}}
    preview = root + "/configs/check"
    body = {"config": configs[1]}
    assert (await http.post(preview, json=body, headers=agent)).json()["ok"]
    assert (await http.get(root)).json()["grant"]["used"]["candidates"] == 0
    headers = {**agent, "Idempotency-Key": "a"}
    made = await http.post(root + "/" + mode, json=body, headers=headers)
    assert made.status_code == 202, made.text
    again = await http.post(root + "/" + mode, json=body, headers=headers)
    assert again.json()["id"] == made.json()["id"]
    cancelled = await http.post("/jobs/" + made.json()["id"] + "/cancel")
    assert cancelled.status_code == 202, cancelled.text
    assert cancelled.json()["attempts"] == 0
    assert (await http.get(root, headers=agent)).json()["grant"]["used"]["candidates"] == 1
    check = await http.post(preview, json={"config": configs[2]}, headers=agent)
    assert check.json()["ok"] is False
    assert check.json()["problems"][0]["path"] == "/grant/max_candidates"
    allowed = await http.post(preview, json={"config": same}, headers=agent)
    assert allowed.json()["ok"], allowed.text
    for endpoint in ("jobs", "deployments"):
        denied = await http.post(root + "/" + endpoint, json={"config": configs[2]}, headers=agent)
        assert denied.status_code == 409, denied.text
        assert denied.json()["error"]["code"] == "grant_exceeded"
    with factory() as db:
        assert len(db.scalars(select(Job)).all()) == 1
    for config in (same, configs[0]):
        r = await http.post(root + "/jobs", json={"config": config}, headers=agent)
        assert r.status_code == 202, r.text
    assert (await http.get(root)).json()["grant"]["used"]["candidates"] == 1


@pytest.mark.parametrize("mode", ["jobs", "deployments"])
async def test_keyed_retry_checks_effective_workspace_config_without_recording_edits(stack, mode):
    http, _, factory, configs = stack
    root, agent = await _capped(stack, 1)
    path = f"{root}/{mode}"
    headers = {**agent, "Idempotency-Key": "trial"}

    def change(value):
        return {"from": configs[0], "changes": {"mem-fraction-static": value}}

    first = await http.post(path, json={"config": change(0.9)}, headers=headers)
    assert first.status_code == 202, first.text
    equivalent = {"config": {"id": configs[1]}}
    if mode == "deployments":
        equivalent["cards"] = 2
    else:
        equivalent["dataset"] = "validation"
    again = await http.post(path, json=equivalent, headers=headers)
    assert again.status_code == 202 and again.json()["id"] == first.json()["id"]
    changed = "cards" if mode == "deployments" else "dataset"
    for patch, field in [
        ({"config": configs[0]}, "config"),
        ({"config": change(0.8)}, "config"),
        ({"config": change(0.77)}, "config"),
        ({"config": {"from": configs[1], "files": {"data.txt": "new"}}}, "config"),
        ({changed: 1 if mode == "deployments" else "other"}, changed),
    ]:
        response = await http.post(path, json={**equivalent, **patch}, headers=headers)
        assert response.status_code == 409, response.text
        error = response.json()["error"]
        assert error["code"] == "state_conflict"
        assert error["problems"][0]["path"] == f"/{field}"
        assert "Idempotency-Key" in error["message"]
    assert (await http.get(root)).json()["grant"]["used"]["candidates"] == 1
    with factory() as db:
        assert len(db.scalars(select(ConfigRecord)).all()) == len(configs)
        assert len(db.scalars(select(Job)).all()) == 1


async def test_workspace_retry_still_checks_isolation_and_works_after_cancellation(stack):
    from app.db.models import Workspace

    http, _, factory, configs = stack
    root, agent = await _capped(stack, 0)
    headers = {**agent, "Idempotency-Key": "baseline"}
    with factory.begin() as db:
        db.scalar(select(Workspace)).isolated = True
    first = await http.post(root + "/jobs", json={"config": configs[0]}, headers=headers)
    assert first.status_code == 202, first.text
    cancelled = await http.post("/jobs/" + first.json()["id"] + "/cancel")
    assert cancelled.status_code == 202
    hidden = await http.post(root + "/jobs", json={"config": configs[2]}, headers=headers)
    assert hidden.status_code == 404
    ref = {"config_hash": first.json()["config"]["config_hash"]}
    retry = await http.post(root + "/jobs", json={"config": ref}, headers=headers)
    assert retry.status_code == 202 and retry.json()["id"] == first.json()["id"]
    assert retry.json()["status"] == "cancelled"


async def test_the_main_flow_end_to_end(stack, monkeypatch):
    http, sup, factory, configs = stack
    ws = await _workspace(http, configs, images=["img:1"])
    assert ws["status"] == "ready" and ws["agent"]["hosting"] == "external"
    wid = ws["id"]
    assert (await http.post(f"/workspaces/{wid}/confirm")).json()["status"] == "waiting"
    with factory() as s:
        allocation = s.scalar(select(Allocation))
        assert allocation.annotations["image"] == "img:1"
    _ticks(sup, 1)
    running = (await http.get(f"/workspaces/{wid}")).json()
    assert running["status"] == "running" and running["grant"]["deadline"]
    assert running["allocation"]["cards"] == {"node-1": [0, 1, 2, 3]}

    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    beat = await http.post(f"/workspaces/{wid}/agent/heartbeat", json={"doing": "start"},
                           headers=agent)
    assert beat.json()["unread"] == 1 and not beat.json()["stop_requested"]
    inbox = (await http.get(f"/workspaces/{wid}/agent/inbox", headers=agent)).json()
    assert "started" in inbox["items"][0]["body"]

    jobs = []
    for i, config in enumerate(configs):
        r = await http.post(f"/workspaces/{wid}/jobs", json={"config": config},
                            headers={**agent, "Idempotency-Key": f"m{i}"})
        assert r.status_code == 202, r.text
        jobs.append(r.json()["id"])
    again = await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[0]},
                            headers={**agent, "Idempotency-Key": "m0"})
    assert again.json()["id"] == jobs[0], "a retried POST gets the job it made"
    _ticks(sup, 2)
    with factory() as s:
        live = s.scalars(select(Run).where(Run.job_id.is_not(None))).all()
        assert sorted(i for r in live for i in r.gpu_indices) == [0, 1, 2, 3], (
            "two jobs at a time, on the allocation's four cards only")
    _ticks(sup, 12)
    for job in jobs:
        item = (await http.get(f"/jobs/{job}", headers=agent)).json()
        assert item["status"] == "done"
        assert item["target_revision"] == running["target"]["revision"] == 1
        assert item["measurements"]
        assert all(m["target_revision"] == 1 for m in item["measurements"])
        with factory() as session:
            managed = jobs_api.out(session, session.get(Job, int(job)), managed=True)
            assert not {"pool_id", "nodes", "pinned_node_ids", "runs"} & managed.keys()

    results = (await http.get(f"/workspaces/{wid}/results", headers=agent)).json()["items"]
    by_config = {r["config"]["id"]: r for r in results}
    best = by_config[configs[1]]
    assert best["runs"] == 1 and best["objective"]["mean"] == 120.0
    assert best["objective"]["gain"] == pytest.approx(0.2)
    assert by_config[configs[0]]["objective"]["gain"] == 0
    assert best["feasible"] and best["redline_margins"][0]["margin"] == pytest.approx(0.4)

    r = await http.post(f"/workspaces/{wid}/results/{best['id']}/declare", json={"as": "final"},
                        headers=agent)
    assert r.json()["final_check"]["status"] == "running"
    check_id = r.json()["final_check"]["job"]
    retried = await http.post(f"/workspaces/{wid}/results/{best['id']}/declare",
                              json={"as": "final"}, headers=agent)
    assert retried.json()["final_check"]["job"] == check_id
    _ticks(sup, 8)
    checked = (await http.get(f"/workspaces/{wid}/results/{best['id']}", headers=agent)).json()
    assert checked["declared"] == "final" and checked["final_check"]["status"] == "passed"
    assert checked["final_check"]["value"] == 120.0
    late = await http.post(f"/workspaces/{wid}/results/{best['id']}/declare",
                           json={"as": "final"}, headers=agent)
    assert late.json()["final_check"] == checked["final_check"]
    assert late.json()["final_check"]["job"] == check_id
    assert checked["runs"] == 1, "the final check is not one of the search's runs"

    await http.post(f"/workspaces/{wid}/stop", headers=agent)
    _ticks(sup, 2)
    done = (await http.get(f"/workspaces/{wid}")).json()
    assert (done["status"], done["outcome"]) == ("stopped", "completed")
    assert done["allocation"]["status"] == "released"
    revoked = await http.post(f"/workspaces/{wid}/agent/heartbeat", json={}, headers=agent)
    assert revoked.status_code == 401, "the token dies with the workspace"

    # Handed on to a track (a destination a plugin gives).
    handed = []

    async def to_track(session, principal, config, evidence, settings):
        if settings["slug"] == "refused":
            session.add(Cluster(id=2, name="uncommitted", driver="ssh_docker"))
            await session.flush()
            raise ValueError("cannot create entry")
        handed.append((config.id, evidence, settings))
        return {"entry": "7", "track": settings["slug"]}

    fake = Plugin(name="fakehub", api_version=PLUGIN_API_VERSION,
                  handoff_destinations={"track": to_track})
    monkeypatch.setattr(plugins, "enabled", lambda: [fake])
    request = {
        "config": best["config"]["id"],
        "evidence": {"workspace": {"id": wid, "result": best["id"]}},
        "to": {"track": "qwen-h100"},
    }
    headers = {"Idempotency-Key": "send-final"}
    r = await http.post("/handoffs", json=request, headers=headers)
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "done" and r.json()["outcome"]["entry"] == "7"
    assert r.json()["to"] == {"track": {"slug": "qwen-h100"}}
    assert handed[0][1] == {"workspace": {"id": wid, "result": best["id"]}}
    replay = await http.post("/handoffs", json=request, headers=headers)
    assert replay.json()["id"] == r.json()["id"] and len(handed) == 1
    refused_body = {**request, "to": {"track": "refused"}}
    assert (await http.post("/handoffs", json=refused_body, headers=headers)).status_code == 409
    failed = (await http.post("/handoffs", json=refused_body)).json()
    assert (failed["status"], failed["problems"][0]["message"]) == ("failed", "cannot create entry")
    with factory() as session:
        assert session.get(Cluster, 2) is None, "destination writes must be rolled back"
        session.get(WorkspaceResult, int(best["id"])).final_check_status = "running"
        session.commit()
    assert (await http.post("/handoffs", json=request)).status_code == 409
    page = (await http.get(f"/handoffs?workspace={wid}&limit=1")).json()
    assert page["items"] == [failed]
    page = (await http.get(f"/handoffs?workspace={wid}&cursor={page['next_cursor']}")).json()
    assert page["items"] == [r.json()] and page["next_cursor"] is None
    assert (await http.get("/handoffs?workspace=123456")).status_code == 404
    not_final = by_config[configs[2]]
    refused = await http.post("/handoffs", json={
        "config": not_final["config"]["id"],
        "evidence": {"workspace": {"id": wid, "result": not_final["id"]}},
        "to": {"track": "qwen-h100"}})
    assert refused.status_code == 409


async def test_a_workspace_token_reaches_its_own_workspace_only(stack):
    http, sup, factory, configs = stack
    ws = await _workspace(http, configs)
    other = await _workspace(http, configs)
    token = (await http.post(f"/workspaces/{ws['id']}/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    assert (await http.get(f"/workspaces/{ws['id']}", headers=agent)).status_code == 200
    assert (await http.get(f"/workspaces/{other['id']}", headers=agent)).status_code == 403
    assert (await http.get("/configs", headers=agent)).status_code == 200, "reads the ledger"
    assert (await http.post("/jobs", json={}, headers=agent)).status_code == 403
    assert (await http.post(f"/workspaces/{ws['id']}/confirm",
                            headers=agent)).status_code == 403, "a person starts it"
    for path in ("/api/runs", "/api/v1/nodes", "/api/auth/me"):
        outside = await http.get(f"http://t{path}", headers=agent)
        assert outside.status_code in (401, 403), (path, "never the owner anywhere else")
    person = await http.post(f"/workspaces/{ws['id']}/agent/heartbeat", json={})
    assert person.status_code == 403, "the agent's channel takes the token"


async def test_only_the_owner_can_rotate_an_external_workspace_token(stack):
    from app.db.models import Workspace

    http, _, factory, configs = stack
    wid = (await _workspace(http, configs))["id"]
    path = f"/workspaces/{wid}"
    issue = path + "/agent/token"
    initial = await http.post(issue)
    assert initial.status_code == 201
    original = {"Authorization": "Bearer " + initial.json()["token"]}
    with factory.begin() as session:
        another_admin = User(id=2, username="other", password_hash="x", role="admin")
        session.add(another_admin)
        admin = {"Authorization": f"Bearer {create_token(another_admin)}"}
    assert (await http.get(path, headers=admin)).status_code == 200
    assert (await http.post(issue, headers=admin)).status_code == 403
    assert (await http.get(path, headers=original)).status_code == 200
    assert (await http.post(issue, headers=original)).status_code == 403
    replacement = await http.post(issue)
    assert replacement.status_code == 201 and replacement.headers["cache-control"] == "no-store"
    assert (await http.get(path, headers=original)).status_code == 401
    current = {"Authorization": "Bearer " + replacement.json()["token"]}
    with factory.begin() as session:
        ws = session.get(Workspace, int(wid))
        ws.status = "stopping"
    assert (await http.post(issue)).status_code == 409
    assert (await http.get(path, headers=current)).status_code == 200


async def test_manual_token_issue_cannot_disconnect_a_hosted_agent(stack):
    from app.db.models import Workspace
    from app.workspaces import core

    http, _, factory, configs = stack
    wid = (await _workspace(http, configs))["id"]
    with factory.begin() as session:
        ws = session.get(Workspace, int(wid))
        ws.agent = {**ws.agent, "hosting": "hosted"}
        hosted = {"Authorization": "Bearer " + core.issue_token(session, ws)}
    path = f"/workspaces/{wid}"
    denied = await http.post(path + "/agent/token")
    assert denied.status_code == 403 and "token" not in denied.json()
    assert (await http.get(path, headers=hosted)).status_code == 200


async def test_stop_gives_the_agent_its_grace_then_releases_what_is_left(stack, monkeypatch):
    http, sup, factory, configs = stack
    from app.workspaces import core

    ws = await _workspace(http, configs)
    wid = ws["id"]
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 1)
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[0]}, headers=agent)
    _ticks(sup, 1)
    await http.post(f"/workspaces/{wid}/stop")  # the user's stop
    beat = (await http.post(f"/workspaces/{wid}/agent/heartbeat", json={},
                            headers=agent)).json()
    assert beat["stop_requested"]
    _ticks(sup, 1)
    assert (await http.get(f"/workspaces/{wid}")).json()["status"] == "stopping", (
        "the agent has its grace period")
    monkeypatch.setattr(core, "STOP_GRACE", core.timedelta(0))
    _ticks(sup, 4)
    done = (await http.get(f"/workspaces/{wid}")).json()
    assert (done["status"], done["outcome"]) == ("stopped", "stopped")
    with factory() as s:
        assert s.get(Allocation, int(done["allocation"]["id"])).status == "released"
        assert s.get(Node, 1).state == NodeState.AVAILABLE.value, \
            "the machine the allocation reserved is offered again"


async def test_what_v1_does_not_take_is_refused_by_name(stack):
    http, sup, factory, configs = stack
    await _workspace(http, configs)
    for body, code, path in (
        ({"target": {"model": {"hf_id": "x"}}}, "invalid", "/target/workload"),
        ({"target": {"id": "1"}, "search": {"start": {"live": {}}}}, "invalid",
         "/search/start/live/endpoint"),
        ({"target": {"id": "1"}, "search": {"start": {"config": configs[0]}},
          "grant": {"pool":"test","nodes":["node-1"],"cards_per_node":2, "hours": 1},
          "agent": {"kind": "nope"}}, "invalid", "/agent/kind"),
    ):
        r = await http.post("/workspaces", json={
            "grant": {"pool":"test","nodes":["node-1"],"cards_per_node":2, "hours": 1},
            "agent": {"kind": "minimal"}, **body})
        assert r.status_code == 422 and r.json()["error"]["code"] == code, r.text
        assert r.json()["error"]["problems"][0]["path"] == path


async def test_a_quarantined_machine_takes_no_new_job_of_the_allocation(stack):
    http, sup, factory, configs = stack
    ws = await _workspace(http, configs)
    wid = ws["id"]
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 1)
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    with factory() as s:
        s.get(Node, 1).needs_attention = True
        s.commit()
    job = (await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[0]},
                           headers=agent)).json()
    _ticks(sup, 2)
    assert (await http.get(f"/jobs/{job['id']}")).json()["status"] == "queued"
    with factory() as s:
        s.get(Node, 1).needs_attention = False
        s.commit()
    _ticks(sup, 1)
    assert (await http.get(f"/jobs/{job['id']}")).json()["status"] != "queued"


async def test_a_grant_larger_than_its_machine_is_refused_or_given_up(stack):
    """Refused at confirm; a machine found smaller while waiting stops the
    workspace instead of holding the queue for good."""
    http, sup, factory, configs = stack
    ws = await _workspace(http, configs)
    wid = ws["id"]
    with factory() as s:
        s.get(Node, 1).gpu_count = 2
        s.commit()
    r = await http.post(f"/workspaces/{wid}/confirm")
    assert r.status_code == 422, r.text
    assert r.json()["error"]["problems"][0]["path"] == "/grant/cards_per_node"
    with factory() as s:
        s.get(Node, 1).gpu_count = 8
        s.commit()
    assert (await http.post(f"/workspaces/{wid}/confirm")).status_code < 300
    with factory() as s:
        s.get(Node, 1).gpu_count = 2  # probed again while waiting
        s.commit()
    _ticks(sup, 2)
    done = (await http.get(f"/workspaces/{wid}")).json()
    assert (done["status"], done["outcome"]) == ("stopped", "unplaceable"), done
    with factory() as s:
        row = s.get(Allocation, int(done["allocation"]["id"]))
        assert row.status == "released" and "no pool node has 4 cards" in row.release_reason


async def test_an_allocation_waits_for_a_policy_session_on_its_machine(stack, monkeypatch):
    from app.control.orchestrator import supervisor as supervisor_mod

    http, sup, factory, configs = stack
    held = {"session": True}
    monkeypatch.setattr(supervisor_mod, "node_has_live_session",
                        lambda session, machine: held["session"])
    ws = await _workspace(http, configs)
    wid = ws["id"]
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 2)
    assert (await http.get(f"/workspaces/{wid}")).json()["status"] == "waiting", \
        "a session between launches still holds the machine"
    held["session"] = False
    _ticks(sup, 2)
    assert (await http.get(f"/workspaces/{wid}")).json()["status"] == "running"


async def test_workspace_uses_the_selected_active_agent_and_parameter_values(stack):
    http, _, factory, configs = stack
    original = await _workspace(http, configs)
    for version in ("1", "2"):
        registered = await http.post("/agents", json={
            "kind": "custom", "version": version, "contract": "1", "hosting": "external",
            "params": {"plan": True, "rounds": 3, "mode": "normal"},
        })
        assert registered.status_code == 201, registered.text
    agent = {"kind": "custom", "version": "1", "params": {"plan": False, "rounds": 0}}
    body = {
        "target": {"id": original["target"]["id"]}, "agent": agent,
        "search": {"start": {"config": configs[0]}},
        "grant": {"pool": "test", "cards_per_node": 2, "hours": 1},
    }
    headers = {"Idempotency-Key": "new-run"}
    ws = (await http.post("/workspaces", json=body, headers=headers)).json()
    assert ws["agent"]["version"] == "1"
    assert ws["agent"]["params"] == {"plan": False, "rounds": 0, "mode": "normal"}
    invalid = await http.post("/workspaces", json={**body, "agent": {**agent, "params": {"x": 1}}})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["problems"][0]["path"] == "/agent/params"
    with factory() as session:
        session.query(AgentKindRow).filter_by(kind="custom", version="1").one().status = "archived"
        session.commit()
    replay = await http.post("/workspaces", json=body, headers=headers)
    assert replay.json()["id"] == ws["id"]
    missing = await http.post("/workspaces", json=body)
    assert missing.status_code == 422
    assert missing.json()["error"]["problems"][0]["path"] == "/agent/version"


@pytest.mark.parametrize("case", ["different_build", "failed_candidate", "same_build"])
async def test_workspace_comparison_uses_frozen_dataset_and_qualification(stack, monkeypatch, case):
    http, sup, _, configs = stack
    ws = await _workspace(http, configs, objective={
        "metric": METRIC, "direction": "maximize", "unit": "token/min",
    })
    path = f"/workspaces/{ws['id']}"
    await http.post(f"{path}/confirm")
    _ticks(sup, 1)
    poll = sup.bench.poll

    def measured(ref):
        out = poll(ref)
        out.raw["dataset_build_id"] = "b" if case == "different_build" and ref == "b1" else "a"
        if ref == "b1" and case == "failed_candidate":
            out.metrics["perf_guidellm_sweep.ttft_p99_ms"] = 800.0
        return out

    monkeypatch.setattr(sup.bench, "poll", measured)
    for config in configs[:2]:
        assert (await http.post(f"{path}/jobs", json={"config": config})).status_code == 202
    _ticks(sup, 12)
    rows = (await http.get(f"{path}/results")).json()["items"]
    start, candidate = rows
    obj = candidate["objective"]
    assert obj["direction"] == "maximize" and obj["unit"] == "token/min"
    assert start["objective"]["gain"] == 0
    jobs = ",".join(r["jobs"][0] for r in rows)
    side = (await http.get(f"{path}/compare", params={"jobs": jobs})).json()
    other = side["jobs"][1]
    assert other["feasible"] == candidate["feasible"]
    assert other["comparison"] == {
        k: obj[k] for k in ("gain", "ratio", "reason", "direction", "unit")
    }
    if case == "same_build":
        assert obj["gain"] == pytest.approx(0.2) and obj["ratio"] == pytest.approx(1.2)
        assert not obj["reason"]
    else:
        assert obj["gain"] is obj["ratio"] is None
        assert other["objective_change_pct"] is None
        assert all(r["change_pct"] == [None] for r in side["metrics"])
        if case == "failed_candidate":
            assert not candidate["feasible"] and obj["reason"] == "No qualified measurement"
        else:
            assert candidate["feasible"] and "Dataset builds differ" in obj["reason"]
            assert obj["reasons"][0]["code"] == "dataset_differs"
            summary = (await http.get(f"{path}/summary")).json()
            assert summary["best"]["config"] == configs[0]
