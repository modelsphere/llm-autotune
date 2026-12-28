"""Auto reports: outline, facts, checks and the whole job, against the platform.

Seeds one campaign whose benchmark is two guidellm sweeps and a quality score
(the shape of most Hub tracks), runs A (baseline) and B (a clear win), and a
second campaign whose benchmark is one fixed level (a quick check), with runs
P (baseline) and Q. The model is the mock, or a scripted stand-in.
"""

import asyncio
import base64
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from itertools import count

import httpx
import pytest
import pytest_asyncio
from app.core.auth import create_token
from app.db.base import get_async_session
from app.db.models import Campaign, Candidate, Cluster, Node, Pool, Result, Run, User
from app.evaluation.llmbench import _flatten_metrics
from app.main import app
from app.plugin_api import RunOverlay
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from autotune_autoreport import bfcl, bfcl_chart, checks, facts, jobs, llm, pipeline
from autotune_autoreport.shape import kind_of, shape_of
from tests.db import create_all

_counter = count()
IMAGE = "registry.example.com/sglang:v0.5.15-cu129"
SWEEP = "perf_guidellm_sweep"

LONG = {"input_tokens": 50000, "output_tokens": 1500, "concurrencies": "1,2,4,8",
        "report_level": "slo_best", "slo_max_ttft_ms": 60000, "slo_ttft_percentile": "p50"}
SHORT = {**LONG, "input_tokens": 8000, "output_tokens": 1000}
POINT = {**LONG, "concurrencies": "4", "report_level": "fixed", "fixed_level": 4}
OBJECTIVE = {
    "target_metric": f"{SWEEP}.output_tpm_card_norm",
    "redlines": [
        {"metric": f"{SWEEP}.ttft_p50_ms", "op": "<=", "value": 60000},
        {"metric": f"{SWEEP}.request_output_tps", "op": ">=", "value": 15},
    ],
}


def _levels(base: float, concurrencies=(1, 2, 4, 8)) -> dict:
    return {
        f"c{c}": {
            "total_tps_mean": round(base * c, 1), "output_tps": round(base * c * 0.9, 1),
            # The uptime floor is evaluated on each level before selecting the report point.
            "uptime": 1.0, "meets_slo": 1.0 if c <= 4 else 0.0,
            "request_output_tps": round(base * 0.9 / (1 + c / 8), 1),
            "ttft_p50_ms": 300 + 40 * c, "ttft_p99_ms": 500 + 80 * c,
        }
        for c in concurrencies
    }


def _sweep(rid: int, params: dict, base: float, order: int) -> dict:
    conc = (4,) if params.get("report_level") == "fixed" else (1, 2, 4, 8)
    levels = _levels(base, conc)
    top = levels[f"c{conc[-1]}"]
    return {
        "id": rid, "module_name": SWEEP, "status": "done", "passed": True, "score": 1.0,
        "order_index": order, "weight": 1.0, "params_json": params,
        "metrics_json": {
            "output_tps": top["output_tps"], "request_output_tps": top["request_output_tps"],
            "reported_concurrency": conc[-1], "reported_level_meets_slo": True,
            "ttft_p50_ms": top["ttft_p50_ms"], "uptime": 1.0,
            "total_tpm_card_norm": base * 240, "output_tpm_card_norm": base * 200, **levels,
        },
        "metric_configs_json": [{"key": "uptime", "role": "redline", "min_val": 0.99}],
    }


def _raw(base: float, *, point: bool, gpqa: float, extra: dict | None = None) -> dict:
    runs = ([_sweep(1, POINT, base, 0)] if point else
            [_sweep(1, LONG, base, 0), _sweep(2, SHORT, base * 2, 1),
             {"id": 3, "module_name": "opencompass", "status": "done", "passed": True,
              "score": gpqa, "order_index": 2, "weight": 0.0,
              "params_json": {"datasets": ["gpqa_diamond"]},
              "metrics_json": {"gpqa_diamond": gpqa, "elapsed_s": 2317.4},
              "metric_configs_json": [
                  {"key": "gpqa_diamond", "role": "redline", "min_val": 0.5}]}])
    if extra:
        runs.append(extra)
    return {"status": "done", "passed": True, "score_total": 1.0,
            "benchmark_config_hash": "abc", "runs": runs}


@pytest_asyncio.fixture
async def stack():
    name = f"ar_{next(_counter)}"
    engine = create_async_engine(f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true")
    async with engine.begin() as conn:
        await conn.run_sync(create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_session] = _session
    async with factory() as s:
        s.add(User(id=1, username="admin", password_hash="x", role="admin"))
        cl = Cluster(id=1, name="ssh-default", driver="ssh_docker")
        s.add(cl)
        await s.flush()
        pool = Pool(id=1, name="pool-h800", cluster_id=cl.id, gpu_type="H800")
        s.add(pool)
        await s.flush()
        s.add(Node(id=1, name="node-5", pool_id=pool.id, host="10.0.0.5", gpu_count=8))
        for cid in (1, 2):
            s.add(Campaign(
                id=cid, owner_id=1, name=f"c{cid}", engine="sglang", image=IMAGE,
                model_path="/models/Qwen3.5-35B-A3B", served_model_name="qwen3.5-35b-a3b",
                search_space={"base": {"tp": 4}}, benchmark_slug="b", objective=OBJECTIVE,
            ))
        await s.commit()
        token = create_token(await s.get(User, 1))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        yield http, factory
    app.dependency_overrides.clear()
    await engine.dispose()


async def _seed(factory, rid: int, campaign: int, args: dict, base: float, *,
                point: bool = False, gpqa: float = 0.70, extra: dict | None = None) -> int:
    async with factory() as s:
        s.add(Candidate(id=rid, campaign_id=campaign, config=args, config_hash=f"h{rid}",
                        is_baseline=rid in (101, 201)))
        s.add(Run(id=rid, campaign_id=campaign, candidate_id=rid, node_id=1, pool_id=1,
                  status="succeeded", gpu_indices=[0, 1, 2, 3], service_port=28200,
                  launch_command=f"docker run {IMAGE}",
                  env_snapshot={"card_type": "H800", "gpu_name": "NVIDIA H800"}))
        raw = _raw(base, point=point, gpqa=gpqa, extra=extra)
        metrics = _flatten_metrics(raw)
        s.add(Result(run_id=rid, source="llmbench", passed=True, score=1.0, metrics=metrics,
                     raw=raw, objective_value=metrics.get(f"{SWEEP}.output_tpm_card_norm"),
                     feasible=True))
        await s.commit()
    return rid


async def _three_module(factory) -> tuple[int, int]:
    a = await _seed(factory, 101, 1, {"tp": 4}, 100.0, gpqa=0.70)
    b = await _seed(factory, 102, 1, {"tp": 4, "kv_cache_dtype": "fp8_e4m3"}, 140.0, gpqa=0.71)
    return a, b


async def _point(factory) -> tuple[int, int]:
    p = await _seed(factory, 201, 2, {"tp": 4}, 100.0, point=True)
    q = await _seed(factory, 202, 2, {"tp": 4, "kv_cache_dtype": "fp8_e4m3"}, 130.0, point=True)
    return p, q


async def _use_mock(http) -> None:
    r = await http.put("/api/autoreport/settings", json={"base_url": "mock", "model": "none"})
    assert r.status_code == 200, r.text


async def _finish(http, job_id: int) -> dict:
    while jobs._tasks:
        await asyncio.gather(*list(jobs._tasks))
    return (await http.get(f"/api/autoreport/jobs/{job_id}")).json()


# -- shape and facts ------------------------------------------------------------------


def test_a_fixed_level_is_a_point_whatever_was_measured():
    assert kind_of(SWEEP, LONG) == "sweep"
    assert kind_of(SWEEP, POINT) == "point"
    assert kind_of(SWEEP, {**LONG, "concurrencies": "4"}) == "point"
    assert kind_of("replay", {}) == "replay"
    assert kind_of("agentic", {}) is None


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_timed_replay_report_does_not_inherit_closed_concurrency(lang):
    metrics = {"equivalent_tpm": 8123, "schedule_lag_p99_s": 0.25, "fell_behind": False}
    scenario = {"key": "replay", "kind": "replay", "metrics": metrics,
                "summary": {**metrics, "schedule": "timed", "concurrency": None}}
    doc = {
        "benchmark": {"platform": {}, "modules": [{"key": "replay", "module_name": "replay",
                       "params": {"concurrency": 4, "schedule": "timed"}}]},
        "baseline": {"run_id": 1, "launch": {"cards": 2, "config": {}},
                     "results": {"status": "measured", "scenarios": [scenario]}},
        "attempts": [],
    }
    shape = shape_of(doc)
    assert shape.scenarios[0].concurrency is None
    outline, data, *_ = pipeline.request_for(doc, shape, lang, [])
    assert "timestamp" in outline.skeleton() or "时间戳" in outline.skeleton()
    assert "concurrency 4" not in outline.skeleton() and "并发 4" not in outline.skeleton()
    slot = data["slots"]["replay:replay"]
    assert "concurrency" not in slot and slot["schedule"] == "timed"
    assert slot["configs"][0]["equivalent_tpm"] == 8123
    assert slot["configs"][0]["fell_behind"] is False
    assert slot["configs"][0]["schedule_lag_p99_s"] == 0.25


def test_report_facts_cannot_substitute_a_probe_or_the_first_level():
    params = dict(POINT)
    summary = {"selection_status": "insufficient_evidence"}
    scenario = {
        "key": SWEEP, "summary": summary, "metrics": {"total_tpm": 999},
        "levels": [{"concurrency": 1, "metrics": {"total_tps_mean": 20, "meets_slo": 1}}],
    }
    doc = {
        "benchmark": {"modules": [{"key": SWEEP, "module_name": SWEEP, "params": params}]},
        "baseline": {
            "run_id": 1, "launch": {"cards": 2, "config": {}},
            "results": {"status": "measured", "scenarios": [scenario]},
        },
    }

    def row(kind):
        data = facts.build(doc, shape_of(doc), {1: "reference"}, {}, "en", {})
        return data["slots"][f"{kind}:{SWEEP}"]["configs"][0]

    assert row("point") == {"config": "reference", "status": "fixed concurrency unavailable"}
    params["search_mode"] = summary["search_mode"] = "auto"
    assert row("sweep") == {
        "config": "reference", "note": "no usable final confirmation",
        "best_concurrency_within_slo": None,
    }
    summary.clear()
    params.pop("search_mode")
    summary.update(selected_point_id=2, concurrency=4, meets_gate=False)
    scenario["metrics"] = {"total_tpm": 3000, "output_tpm": 0}
    selected = row("point")
    assert selected["concurrency"] == 4 and selected["meets_slo"] is False
    assert selected["normalized_throughput"] == facts.tput(200)
    assert selected["normalized_output_throughput"] == facts.tput(0)


def test_numbers_are_formatted_the_way_the_report_prints_them():
    assert facts.sig3(65012) == "65,000"
    assert facts.sig3(93712.4) == "93,700"
    assert facts.sig3(812.34) == "812"
    assert facts.pct(44.15) == "+44.2%"
    assert facts.pct(-4.44) == "−4.4%"
    assert facts.latency(4811.4) == "4,811 ms"
    assert facts.latency(12345) == "12.3 s"
    assert facts.change(facts.tput(65012), facts.tput(93712), "+44.2%") == (
        "65,000 → 93,700 tok/s (+44.2%)")


def test_the_prose_checks_catch_what_a_reader_would():
    allowed = checks.numbers_in({"t": "65,000 → 93,700 tok/s (+44.2%)", "c": 4})
    ok = "Normalized throughput rises **65,000 → 93,700 tok/s (+44.2%)** at concurrency 4."
    assert checks.check_prose(ok, "en", allowed, fixed_level=False) == []
    bad = checks.check_prose("Throughput rises by 45% per GPU.", "en", allowed, False)
    assert any("not in the facts: 45" in p for p in bad)
    assert any("per GPU" in p for p in bad)
    point = checks.check_prose("The best concurrency is 4.", "en", allowed, fixed_level=True)
    assert any("fixed level" in p for p in point)
    assert any("not in Chinese" in p for p in checks.check_prose(ok, "zh", allowed, False))
    listy = checks.check_prose("- one\n- two", "en", allowed, False)
    assert any("list" in p for p in listy)


# -- outlines --------------------------------------------------------------------------


async def test_the_three_module_outline_has_sweeps_and_quality(stack):
    http, factory = stack
    a, b = await _three_module(factory)
    r = await http.post("/api/autoreport/preview",
                        json={"baseline_run_id": a, "attempt_run_ids": [b]})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["shape"]["unsupported"] == []
    assert [s["kind"] for s in out["shape"]["scenarios"]] == ["sweep", "sweep"]
    # Only the held score: not the module's elapsed time.
    assert [k.split(".")[-1] for k in out["shape"]["quality"]] == ["gpqa_diamond"]
    en, zh = out["languages"]
    assert "2.1 Serving capacity under the SLO" in en["skeleton"]
    assert "2.2 Concurrency scaling" in en["skeleton"]
    assert "2.3 Answer quality" in en["skeleton"]
    assert "2.1 SLO 约束下的服务容量" in zh["skeleton"]
    # Each language is its own prompt, in its own words, not a translation.
    assert "归一化吞吐" in zh["messages"][0]["content"]


async def test_a_point_outline_never_reads_as_a_capacity(stack):
    http, factory = stack
    p, q = await _point(factory)
    out = (await http.post("/api/autoreport/preview",
                           json={"baseline_run_id": p, "attempt_run_ids": [q]})).json()
    assert [s["kind"] for s in out["shape"]["scenarios"]] == ["point"]
    en = out["languages"][0]["skeleton"]
    assert "Serving capacity" not in en and "Concurrency scaling" not in en
    assert "at concurrency 4" in en
    assert "Answer quality" not in en
    facts_text = out["languages"][0]["messages"][1]["content"]
    assert '"meets_slo": true' in facts_text


async def test_a_module_no_outline_covers_is_refused(stack):
    http, factory = stack
    extra = {"id": 9, "module_name": "tool_call_success", "status": "done", "passed": True,
             "score": 1.0, "order_index": 3, "weight": 0.0, "params_json": {},
             "metrics_json": {"success_rate": 1.0}, "metric_configs_json": []}
    a = await _seed(factory, 101, 1, {"tp": 4}, 100.0, extra=extra)
    b = await _seed(factory, 102, 1, {"tp": 8}, 120.0, extra=extra)
    await _use_mock(http)
    job = (await http.post("/api/autoreport/jobs",
                           json={"baseline_run_id": a, "attempt_run_ids": [b]})).json()
    done = await _finish(http, job["id"])
    assert done["status"] == "failed"
    assert "tool_call_success" in done["error"]


# -- the whole job -----------------------------------------------------------------------


@pytest.mark.parametrize("seed", [_three_module, _point])
async def test_the_mock_writes_and_saves_both_languages(stack, seed):
    http, factory = stack
    base, attempt = await seed(factory)
    await _use_mock(http)
    body = {"baseline_run_id": base, "attempt_run_ids": [attempt], "labels": ["Reference"]}
    preview = await http.post("/api/autoreport/preview", json=body)
    assert preview.status_code == 200, preview.text
    r = await http.post("/api/autoreport/jobs", json=body)
    assert r.status_code == 201, r.text
    done = await _finish(http, r.json()["id"])
    assert done["status"] == "done", done["error"]
    en_id, zh_id = done["report_ids"]["en"], done["report_ids"]["zh"]
    en = (await http.get(f"/api/agent/v1/reports/{en_id}")).json()
    zh = (await http.get(f"/api/agent/v1/reports/{zh_id}")).json()
    assert en["title"].startswith("[mock] Optimizing qwen3.5-35b-a3b")
    assert zh["translation_of"] == en_id and zh["lang"] == "zh"
    assert en["generator"]["kind"] == "autoreport"
    assert en["comparison"]["snapshot_digest"] == zh["comparison"]["snapshot_digest"]
    assert en["labels"] == ["Reference", "Optimized"]
    assert zh["labels"] == ["Reference", "优化配置"]
    assert "```chart" in en["markdown"] and "[[slot" not in en["markdown"]
    steps = [e["step"] for e in done["log"]]
    assert steps.count("prompt") == 2 and steps.count("saved") == 2


async def test_job_rejects_a_snapshot_changed_while_the_model_writes(stack, monkeypatch):
    http, factory = stack
    baseline, attempt = await _three_module(factory)
    comparison = await http.get("/api/agent/v1/comparison",
                                params={"baseline": baseline, "attempts": str(attempt)})
    assert comparison.status_code == 200, comparison.text
    assert comparison.json()["attempts"][0]["results"]["feasible"] is True
    await http.put("/api/autoreport/settings",
                   json={"base_url": "http://llm.test/v1", "model": "m"})
    calls = 0

    async def scripted(cfg, messages, mock=None):
        nonlocal calls
        calls += 1
        async with factory() as session:
            result = (await session.execute(
                select(Result).where(Result.run_id == attempt))).scalar_one()
            result.feasible = False
            await session.commit()
        return llm.Reply(json.dumps(llm.mock_answer(mock or {}), ensure_ascii=False))

    monkeypatch.setattr(llm, "chat", scripted)
    job = await http.post("/api/autoreport/jobs", json={
        "baseline_run_id": baseline, "attempt_run_ids": [attempt],
    })
    done = await _finish(http, job.json()["id"])
    assert done["status"] == "failed"
    assert "regenerate the report from the new snapshot" in done["error"]
    assert calls == 1
    assert not done["report_ids"]


async def test_bfcl_report_saves_and_exports_the_hub_winner(stack, monkeypatch):
    http, factory = stack
    baseline, attempt = 101, 102
    for rid, total in ((baseline, 12000), (attempt, 9000)):
        await _seed(factory, rid, 1, {"tp": 4}, 100.0)
        async with factory() as session:
            campaign = await session.get(Campaign, 1)
            campaign.objective = {"target_metric": "bfcl_v4.total_tpm"}
            result = (await session.execute(
                select(Result).where(Result.run_id == rid))).scalar_one()
            raw = {"runs": [{
                "module_name": "bfcl_v4", "passed": True, "status": "done",
                "params_json": {"task_set": "bfcl-v4-tool-use-v1", "concurrency": 2},
                "metrics_json": {"total_tpm": total, "accuracy": 0.8},
            }]}
            result.raw = raw
            result.metrics = _flatten_metrics(raw)
            await session.commit()

    query = {"baseline": baseline, "attempts": str(attempt)}
    original = (await http.get("/api/agent/v1/comparison", params=query)).json()
    assert original["best"]["overall"]["run_id"] == baseline

    def hub_overlay(session, run, campaign):
        return RunOverlay(origin={"bfcl_report_ranking": {
            "eligible": run.id == attempt, "order": -18000,
            "metric": "bfcl_v4.total_tpm_card_norm", "value": 18000,
        }})

    monkeypatch.setattr("app.plugins.run_overlay", hub_overlay)
    finalized = (await http.get("/api/agent/v1/comparison", params=query)).json()
    assert finalized["best"]["overall"]["run_id"] == attempt
    await _use_mock(http)
    job = await http.post("/api/autoreport/jobs", json={
        "baseline_run_id": baseline, "attempt_run_ids": [attempt],
    })
    done = await _finish(http, job.json()["id"])
    assert done["status"] == "done", done["error"]
    report_id = done["report_ids"]["en"]
    saved = (await http.get(f"/api/agent/v1/reports/{report_id}")).json()
    assert "config: 1" in saved["markdown"]
    assert saved["comparison"] == finalized
    bundle = await http.get(f"/api/agent/v1/reports/{report_id}/bundle.zip")
    assert bundle.status_code == 200, bundle.text
    with zipfile.ZipFile(io.BytesIO(bundle.content)) as archive:
        comparison, = [name for name in archive.namelist() if name.endswith("/comparison.json")]
        assert json.loads(archive.read(comparison)) == finalized


@pytest.mark.parametrize(("bad_field", "feedback"), [
    ("conclusion", "99.9"), ("scenarios", "scenarios"),
    ("name", "name must be a string"), ("description", "description must be a string"),
    ("multiline_name", "name must be a single line"),
])
async def test_problems_go_back_to_the_model_until_it_fixes_them(
    stack, monkeypatch, bad_field, feedback,
):
    http, factory = stack
    a, b = await _three_module(factory)
    await http.put("/api/autoreport/settings",
                   json={"base_url": "http://llm.test/v1", "model": "m"})
    calls: list[list[dict]] = []

    async def scripted(cfg, messages, mock=None):
        calls.append(messages)
        good = llm.mock_answer(mock or {})
        if len(calls) == 1:
            if bad_field == "conclusion":
                good["slots"]["conclusion"] = "Normalized throughput rose by 99.9%."
            elif bad_field == "scenarios":
                good["scenarios"] = ["unexpected"]
            else:
                scenario = next(iter(good["scenarios"].values()))
                if bad_field == "multiline_name":
                    scenario["name"] = "Workload\nAnother line"
                else:
                    scenario[bad_field] = True
        return llm.Reply(json.dumps(good, ensure_ascii=False))

    monkeypatch.setattr(llm, "chat", scripted)
    job = (await http.post("/api/autoreport/jobs",
                           json={"baseline_run_id": a, "attempt_run_ids": [b]})).json()
    done = await _finish(http, job["id"])
    assert done["status"] == "done", done["error"]
    assert len(calls) == 3  # en twice, zh once
    assert feedback in calls[1][-1]["content"]
    answers = [e for e in done["log"] if e["step"] == "answer"]
    assert answers[0]["problems"] and not answers[1]["problems"]


@pytest.mark.parametrize("source", [
    {"baseline_run_id": 1, "attempt_run_ids": [2]}, {"track": "example"},
])
async def test_surplus_labels_are_rejected_by_preview_and_job(stack, source):
    http, _ = stack
    body = {**source, "labels": ["Baseline", "Candidate", "Extra"]}
    for endpoint in ("preview", "jobs"):
        response = await http.post(f"/api/autoreport/{endpoint}", json=body)
        assert response.status_code == 422
        assert "at most 2 configuration labels" in response.text


async def test_duplicate_attempts_are_rejected_by_preview_and_job(stack):
    http, factory = stack
    base, attempt = await _point(factory)
    body = {"baseline_run_id": base, "attempt_run_ids": [attempt, attempt],
            "labels": ["Base", "Before", "After"]}
    for endpoint in ("preview", "jobs"):
        response = await http.post(f"/api/autoreport/{endpoint}", json=body)
        assert response.status_code == 422
        assert "attempt run IDs must be unique" in response.text


async def test_retry_rejects_surplus_labels_in_a_saved_job(stack):
    from autotune_autoreport.models import ReportJob

    http, factory = stack
    async with factory() as session:
        session.add(ReportJob(id=1, status="failed", source={"kind": "runs"},
                              baseline_run_id=1, attempt_run_ids=[2],
                              labels=["Baseline", "Candidate", "Extra"]))
        await session.commit()
    response = await http.post("/api/autoreport/jobs/1/retry")
    assert response.status_code == 422
    assert "at most 2 configuration labels" in response.text


async def test_a_job_without_a_model_says_so(stack):
    http, factory = stack
    a, b = await _three_module(factory)
    job = (await http.post("/api/autoreport/jobs",
                           json={"baseline_run_id": a, "attempt_run_ids": [b]})).json()
    done = await _finish(http, job["id"])
    assert done["status"] == "failed" and "no model is set" in done["error"]


async def test_the_key_is_stored_encrypted_and_never_shown(stack):
    http, _ = stack
    r = await http.put("/api/autoreport/settings",
                       json={"base_url": "https://llm.example.com/v1", "model": "m",
                             "api_key": "sk-secret"})
    assert r.status_code == 200
    assert r.json()["has_api_key"] is True and "sk-secret" not in r.text
    r = await http.put("/api/autoreport/settings",
                       json={"base_url": "https://llm.example.com/v1", "model": "m2"})
    assert r.json()["has_api_key"] is True  # left out = kept


async def test_the_endpoint_chosen_in_settings_is_where_the_model_is(stack):
    http, factory = stack
    await http.put("/api/autoreport/settings",
                   json={"base_url": "https://old.example/v1", "model": "old", "api_key": "sk-old",
                         "max_tokens": 32000})
    endpoint = (await http.post("/api/llm-endpoints", json={
        "name": "glm", "base_url": "https://llm.example/v1", "model": "glm-5",
        "api_key": "sk-central"})).json()
    await http.put("/api/settings", json={"reports_llm_endpoint_id": endpoint["id"]})
    async with factory() as s:
        cfg = await jobs.llm_config(s)
    central = ("https://llm.example/v1", "glm-5", "sk-central")
    assert (cfg.base_url, cfg.model, cfg.api_key) == central
    assert cfg.max_tokens == 32000, "the knobs stay this plugin's"
    out = (await http.get("/api/autoreport/settings")).json()
    assert out["endpoint_name"] == "glm" and out["endpoint_model"] == "glm-5"
    await http.put("/api/settings", json={"clear_reports_llm_endpoint": True})
    async with factory() as s:
        assert (await jobs.llm_config(s)).model == "old", "its own fields again"


def test_a_track_compares_its_confirmed_baseline_with_its_best_passing_entry():
    from autotune_autoreport.pipeline import JobFailed, pick_from_track

    def row(rid, value, status="measured", passed=True):
        return {"run_id": rid, "status": status, "passed": passed, "name": f"r{rid}",
                "headline": {"ranking_metric": "total_tpm_card_norm", "ranking_value": value}}

    track = {"reference_run_id": 1, "runs": [
        row(1, 100), row(2, 180), row(3, 250, passed=False), row(4, 300, status="failed"),
        row(5, 150)]}
    base, attempts, why = pick_from_track(track)
    assert (base, attempts) == (1, [2]) and "run 2" in why
    named = {"reference_run_id": None, "runs": [
        {**row(7, 90), "name": "Qwen baseline"}, row(8, 120),
        {**row(9, 500), "name": "baseline 2"}]}
    base, attempts, why = pick_from_track(named)
    assert (base, attempts) == (9, [8]) and "named as the baseline" in why
    with pytest.raises(JobFailed, match="no confirmed baseline"):
        pick_from_track({**track, "reference_run_id": None})
    with pytest.raises(JobFailed, match="besides its baseline"):
        pick_from_track({"reference_run_id": 1, "runs": [row(1, 100)]})
    # A Hub that names the pair is taken at its word: the catalog export looks
    # for a report on exactly those runs.
    hub = {**track, "baseline_run_id": 5, "optimized_run_id": 2, "pair_why": "by the board"}
    assert pick_from_track(hub) == (5, [2], "by the board")
    with pytest.raises(JobFailed, match="no entry to compare"):
        pick_from_track({**hub, "optimized_run_id": None})


async def test_a_failed_job_says_which_section_broke_which_rule(stack, monkeypatch):
    """Job #4 on the demo: a sentence naming a run, reported as "run 7" under a
    slot id. The error now names the section and the whole number."""
    http, factory = stack
    a, b = await _three_module(factory)
    await _use_mock(http)
    real = llm.mock_answer

    def leaky(request):
        out = real(request)
        if "variables" in out["slots"]:
            out["slots"]["variables"] += " Copied from source run 76."
        return out

    monkeypatch.setattr(llm, "mock_answer", leaky)
    job = (await http.post("/api/autoreport/jobs",
                           json={"baseline_run_id": a, "attempt_run_ids": [b]})).json()
    done = await _finish(http, job["id"])
    assert done["status"] == "failed"
    assert 'In "1.2 Optimization variables"' in done["error"]
    assert '"run 76"' in done["error"] and "cannot fix" in done["error"]
    assert sum(e["step"] == "answer" for e in done["log"]) == 1  # no pointless rounds


def test_temperature_and_max_tokens_are_sent_only_when_set():
    cfg = llm.LLMConfig(base_url="http://x/v1", model="m")
    body = llm.request_body(cfg, [])
    assert "temperature" not in body and body["max_tokens"] == 64000
    cfg = llm.LLMConfig(base_url="http://x/v1", model="m", temperature=0.6, max_tokens=0)
    body = llm.request_body(cfg, [])
    assert body["temperature"] == 0.6 and "max_tokens" not in body


async def test_only_an_admin_sees_or_sets_the_model(stack):
    http, factory = stack
    from app.core.auth import create_token
    async with factory() as s:
        s.add(User(id=2, username="bob", password_hash="x", role="user"))
        await s.commit()
        bob = {"Authorization": f"Bearer {create_token(await s.get(User, 2))}"}
    assert (await http.get("/api/autoreport/settings", headers=bob)).status_code == 403
    r = await http.put("/api/autoreport/settings", headers=bob,
                       json={"base_url": "http://evil/v1", "api_key": "k"})
    assert r.status_code == 403
    assert (await http.post("/api/autoreport/settings/test", headers=bob)).status_code == 403
    # Anyone may start a report: it saves through the agent API as them.
    a, b = await _three_module(factory)
    r = await http.post("/api/autoreport/jobs", headers=bob,
                        json={"baseline_run_id": a, "attempt_run_ids": [b]})
    assert r.status_code == 201
    await _finish(http, r.json()["id"])


def test_punctuation_fits_each_language():
    zh_change = facts.change(facts.tput(13600), facts.tput(40200), "+195.3%", "zh")
    assert zh_change == "13,600 → 40,200 tok/s（+195.3%）"
    allowed = checks.numbers_in({"c": zh_change, "x": "--tp-size 8 → 4", "fig": "图 2"})
    good = f"归一化吞吐从 **{zh_change}**，--tp-size 8 → 4，见图 2。"
    assert checks.check_prose(good, "zh", allowed, False) == []
    bad = checks.check_prose("归一化吞吐提升,见(图 2):", "zh", allowed, False)
    assert any(p.startswith("uses half-width punctuation (( ) , :)") for p in bad), bad
    answer = {"slots": {"a": "Baseline’s “best” level"}, "scenarios": {}}
    checks.normalize(answer, "en")
    assert answer["slots"]["a"] == 'Baseline\'s "best" level'


def test_a_value_from_the_facts_is_not_a_field_name():
    words = {"chat_template"}
    text = "It removes --chat-template chat_template and sets best_level."
    problems = checks.check_prose(text, "en", checks.numbers_in(text), False, words)
    assert problems == ['uses a field name ("best_level"); write it in plain words']


def test_a_latency_read_against_a_limit_is_in_the_limit_unit():
    met, missed = facts._miss({"ttft_p50_ms": 12400, "meets_slo": 0},
                              {"ttft_ms": 8000, "ttft_percentile": "p50"})
    assert not met and missed[0]["value"] == "12,400 ms" and missed[0]["limit"] == "≤ 8,000 ms"


async def test_a_gateway_hiccup_is_retried(monkeypatch):
    calls = []

    async def no_wait(_):
        return None

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(502, text="<html>502 Bad Gateway</html>")
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"},
                                                      "finish_reason": "stop"}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(llm.asyncio, "sleep", no_wait)
    monkeypatch.setattr(llm.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    reply = await llm.chat(llm.LLMConfig(base_url="http://llm.test/v1", model="m"), [])
    assert reply.text == "{}" and len(calls) == 3


def test_ascii_stand_ins_get_the_facts_symbols_back():
    answer = {"slots": {"a": "rises **13,600 -> 40,200 tok/s (+195.3%)**, speed **56.4 -> 18.2 "
                              "tok/s (-67.7%)** under TTFT p50 <= 8,000 ms and >= 15.0 tok/s; "
                              "--tp-size 8 -> 4"}, "scenarios": {}}
    checks.normalize(answer, "en")
    assert answer["slots"]["a"] == (
        "rises **13,600 → 40,200 tok/s (+195.3%)**, speed **56.4 → 18.2 tok/s (−67.7%)** "
        "under TTFT p50 ≤ 8,000 ms and ≥ 15.0 tok/s; --tp-size 8 → 4")


def test_english_punctuation_is_ascii_but_symbols_stay():
    text = "Throughput rises **13,600 → 40,200 tok/s (+195.3%)** — a big change… under ≤ 8,000 ms."
    problems = checks.check_prose(text, "en", checks.numbers_in(text), False)
    assert problems == ["uses non-ASCII punctuation (— …); English punctuation is ASCII: a comma, "
                        "colon or parentheses instead of a dash, ... instead of …"]


@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("scan", [
    False, True, "partial", "canceled", "ineligible", "empty", "mismatch", "different_budget",
    "fingerprint", "different_grid",
])
async def test_bfcl_preview_and_bilingual_report_use_case_metrics(stack, combined, scan):
    http, factory = stack
    diagnostic = scan in ("mismatch", "different_budget", "fingerprint") or (
        scan == "different_grid" and combined
    )
    no_candidate = diagnostic or scan in ("canceled", "ineligible", "empty")
    for rid, accuracy, rate in [(101, 0.8, 12000), (102, 0.85, 15000)]:
        tp = 2 if scan == "different_grid" and rid == 102 else 4
        await _seed(factory, rid, 1, {"tp": tp}, 100.0)
        mod = {
            "id": 4, "module_name": "bfcl_v4", "status": "done", "passed": True,
            "score": accuracy, "order_index": 3, "weight": 0.0,
            "params_json": {"task_set": "bfcl-v4-tool-use-v1", "cases_per_category": 20,
                            "concurrency": 2, "request_timeout_seconds": 120,
                            "request_retries": 0, "max_seconds": 1800},
            "metrics_json": {"accuracy": accuracy, "total_tpm": rate,
                             "accuracy_multi_turn_long_context": 0.72,
                             "passed_cases_per_hour": 100, "case_concurrency": 2,
                             "ttft_p90_ms": 120, "ttft_p99_ms": 180, "first_token_p90_ms": 30,
                             "request_output_tps": 18, "uptime": 0.995, "ttft_coverage": 1.0,
                             "input_usage_coverage": 1.0, "output_usage_coverage": 1.0},
            "metric_configs_json": [
                {"key": "accuracy", "role": "redline", "min_val": 0.6},
                {"key": "accuracy_multi_turn_long_context", "role": "display"},
                {"key": "ttft_p99_ms", "role": "redline", "max_val": 200},
                {"key": "ttft_coverage", "role": "redline", "min_val": 0.5},
                {"key": "request_output_tps", "role": "redline", "min_val": 15},
                {"key": "uptime", "role": "redline", "min_val": 0.99},
            ],
        }
        if scan == "fingerprint":
            mod["params_json"]["protocol_hash"] = f"fingerprint-{rid}"
        if scan == "mismatch" and rid == 102:
            mod["params_json"]["case_selection"] = "tail"
        if scan:
            grid = [1, 3, 5, 6, 8]
            if scan == "different_grid" and rid == 102:
                grid = [2, 4, 8, 12]
            mod["params_json"]["concurrency_grid"] = grid
            if scan == "different_budget" and rid == 102:
                mod["params_json"]["max_total_seconds"] = 1500
            mod["metrics_json"].update(
                sweep_complete=int(scan not in ("partial", "canceled")),
                sweep_canceled=int(scan == "canceled" and rid == 102),
                sweep_points_completed=len(grid) - (scan == "partial"),
                sweep_points_planned=len(grid), reported_concurrency=grid[-1],
                **{f"c{c}": {"accuracy": accuracy, "total_tpm": rate * c / grid[-1],
                             "accuracy_multi_turn_long_context": 0.72,
                             "ttft_p90_ms": 120, "ttft_p99_ms": 180, "first_token_p90_ms": 30,
                             "request_output_tps": 18, "uptime": 0.995, "ttft_coverage": 1.0,
                             "valid": 1, "eligible": 1}
                   for c in grid})
            if scan == "ineligible" and rid == 102:
                for c in grid:
                    mod["metrics_json"][f"c{c}"]["ttft_p99_ms"] = 220
            if scan == "empty" and rid == 102:
                mod["metrics_json"] = {}
            if scan == "partial":
                mod["metrics_json"]["c3"] = {
                    "valid": 0, "eligible": 0, "error": "Point timeout"}
        async with factory() as session:
            if tp == 2:
                run = await session.get(Run, rid)
                run.gpu_indices = [0, 1]
            result = (await session.execute(
                select(Result).where(Result.run_id == rid)
            )).scalar_one()
            raw = _raw(100, point=False, gpqa=0.7, extra=mod)
            if not combined:
                raw["runs"] = [mod]
                campaign = await session.get(Campaign, 1)
                campaign.objective = {"target_metric": "bfcl_v4.total_tpm"}
            result.raw = raw
            result.metrics = _flatten_metrics(raw)
            await session.commit()
    body = {"baseline_run_id": 101, "attempt_run_ids": [102]}
    if scan is False and not combined:
        body["labels"] = ["Reference"]
    if diagnostic:
        rejected = await http.post("/api/autoreport/preview", json=body)
        assert rejected.status_code == 422
        body["force"] = True
    response = await http.post("/api/autoreport/preview", json=body)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["shape"]["unsupported"] == []
    assert "bfcl" in [s["kind"] for s in preview["shape"]["scenarios"]]
    for language in preview["languages"]:
        skeleton = language["skeleton"]
        assert "```table\ntype: bfcl" not in skeleton
        assert all("覆盖率" not in line and "coverage" not in line.lower()
                   for line in skeleton.splitlines() if line.startswith("|"))
        has_plot = not diagnostic
        assert bool(re.search(r"!\[[^\n]+\]\(bfcl-\d+-(en|zh)\.svg\)", skeleton)) == has_plot
        assert "type: bfcl" not in skeleton
        assert ("TTFT p99 (ms)" in skeleton) == (not combined and not diagnostic)
        if combined and not diagnostic:
            assert ("Best concurrency within SLO" if language["lang"] == "en"
                    else "SLO 内最佳并发") in skeleton
        if not combined:
            assert "type: slo" not in skeleton
            if not diagnostic:
                headings = (
                    ("### 1.3 场景定义", "### 2.2 回答质量") if language["lang"] == "zh" else
                    ("### 1.3 Scenario definitions", "### 2.2 Answer quality")
                )
                assert all(heading in skeleton for heading in headings)
                assert "type: quality" not in skeleton
                assert ("绝对变化" if language["lang"] == "zh" else "Absolute change") in skeleton
                assert "TTFT p99 ≤ 200 ms" in skeleton
                if scan:
                    caption = ("全部并发点明细" if language["lang"] == "zh"
                               else "All concurrency points")
                    assert f"#### {caption}" in skeleton
                    assert "(#bfcl-scan-details)" not in skeleton
                    assert "TTFT p50 (ms)" in skeleton
                assert "bfcl-v4-tool-use-v1" in skeleton
                header = next(line for line in skeleton.splitlines() if "TTFT p99 (ms)" in line)
                generation = "生成" if language["lang"] == "zh" else "Generation"
                answer = "回答" if language["lang"] == "zh" else "Answer"
                assert f"{generation} TTFT p90" in header
                assert f"{answer} TTFT p90" in header
                expected_telemetry = "| 180 | — | 30 | 120 | 18 tok/s | 99.50% |" if scan else (
                    "| 180 | 30 | 120 | 18 tok/s | 99.50% |")
                assert expected_telemetry in skeleton
                assert "TTFT coverage ≥" not in skeleton and "TTFT 覆盖率 ≥" not in skeleton
                if language["lang"] == "zh":
                    assert "| 实测总 TPM | 8 卡归一化总 TPM |" in header
                    assert ("| 状态 |" in header) == (not scan)
                else:
                    assert "| Measured total TPM | Total TPM normalized to 8 GPUs |" in header
                    assert ("| Status |" in header) == (not scan)
                assert ("| 1,500 | 3,000 |" if scan else "| 12,000 | 24,000 |") in skeleton
            title = skeleton.splitlines()[0]
            if diagnostic:
                assert "BFCL V4" in title
            elif language["lang"] == "zh":
                assert title == "# qwen3.5-35b-a3b 在 H800 上的推理优化：实验评估"
            else:
                assert title == (
                    "# Optimizing qwen3.5-35b-a3b Inference on H800: Experimental Evaluation"
                )
        prompt = language["messages"][1]["content"]
        assert not re.search(r'"config": "(?:ttft|first_token)_p\d+_ms"', prompt)
        for field in ("normalized_tpm_value", "uptime_value", "min_value"):
            assert f'"{field}"' not in prompt
        assert '"ttft_coverage"' in prompt
        if no_candidate:
            conclusion = skeleton.split("## 1.", 1)[0]
            assert "config: 1" not in conclusion
            assert '"recommended_configuration": null' in prompt
        if not combined and scan in ("canceled", "ineligible"):
            slot_text = prompt.split("## Facts for each slot\n\n```json\n", 1)[1]
            slot_json = slot_text.split("\n```", 1)[0]
            configs = json.loads(slot_json)["quality"]["scores"][0]["configs"]
            assert all("change" not in config for config in configs)
        if scan == "fingerprint":
            reason = ("BFCL protocol fingerprints differ" if language["lang"] == "en"
                      else "BFCL 评测协议标识不同")
            assert reason in prompt
        if diagnostic:
            assert '"changes_vs_baseline"' not in prompt
            assert "diagnosis only" in skeleton or "仅并列展示实测结果" in skeleton
        if scan == "mismatch":
            assert "Last cases in dataset order" in skeleton or "按数据集顺序取后段" in skeleton
        if scan == "different_budget":
            assert "| 1500 |" in skeleton and "| 9000 |" in skeleton
        assert "180 ms" in (skeleton if combined or diagnostic else prompt)
        assert "99.50%" in (skeleton if combined or diagnostic else prompt)
        assert "12,000 TPM" in language["messages"][1]["content"]
        assert "80.00%" in language["messages"][1]["content"]
        if not no_candidate:
            assert "+5.00" in prompt
            if not combined:
                assert '"recommended_configuration": null' not in prompt
        if scan == "partial":
            assert "Point timeout" in language["messages"][1]["content"]
            assert '"valid_points": 4' in language["messages"][1]["content"]
    await _use_mock(http)
    response = await http.post("/api/autoreport/jobs", json=body)
    assert response.status_code == 201, response.text
    done = await _finish(http, response.json()["id"])
    assert done["status"] == "done", done["error"]
    assert set(done["report_ids"]) == {"en", "zh"}
    chart_names = {}
    for language, report_id in done["report_ids"].items():
        saved = (await http.get(f"/api/agent/v1/reports/{report_id}")).json()
        assert "{scenario:" not in saved["markdown"]
        if scan == "different_grid" and not combined:
            assert saved["comparable"] is True
            assert "| 8 | 12,000 | 24,000 |" in saved["markdown"]
            assert "| 12 | 15,000 | 60,000 |" in saved["markdown"]
        if scan == "partial" and not combined:
            failed_rows = [line for line in saved["markdown"].splitlines()
                           if line.startswith("|") and "Point timeout" in line]
            assert len(failed_rows) == 2
            assert all("| 3 |" in line for line in failed_rows)
        if not diagnostic:
            chart_name, = [name for name in saved["asset_names"]
                           if re.fullmatch(r"bfcl-\d+-(en|zh)\.svg", name)]
            assert chart_name.endswith(f"-{language}.svg")
            assert f"]({chart_name})" in saved["markdown"]
            chart_names[language] = chart_name
            asset = await http.get(f"/api/agent/v1/reports/{report_id}/assets/{chart_name}")
            assert asset.headers["content-type"] == "image/svg+xml"
            svg = ET.fromstring(asset.content)
            ns = {"s": "http://www.w3.org/2000/svg"}
            assert int(svg.attrib["width"]) > int(svg.attrib["height"])
            caption = "Figure" if language == "en" else "图"
            assert any(re.fullmatch(rf"{caption} \d+ · BFCL V4", node.text or "")
                       for node in svg.findall("s:text", ns))
            if scan:
                assert svg.findall(".//s:circle", ns)
                assert svg.findall(".//s:polyline", ns)
                summary_names = [name for name in saved["asset_names"]
                                 if name.startswith("bfcl-normalized-tpm-")]
                assert bool(summary_names) == (not combined and not no_candidate)
                if summary_names:
                    assert saved["markdown"].index(summary_names[0]) < saved["markdown"].index(
                        chart_name)
                if scan == "partial":
                    points = svg.findall(".//s:circle/s:title", ns)
                    assert all(not point.text.startswith("3 · ") for point in points)
            else:
                assert len(svg.findall(".//s:rect/s:title", ns)) == 4
        else:
            assert saved["asset_names"] == []
        if combined:
            name = "**Mock scenario**" if language == "en" else "**模拟场景**"
            assert name in saved["markdown"]
        if not combined:
            expected = ("Candidate" if no_candidate else "Optimized") if language == "en" else (
                "候选配置" if no_candidate else "优化配置"
            )
            baseline = "Baseline" if language == "en" else "基线"
            assert saved["labels"] == [baseline if scan else "Reference", expected]
            if not diagnostic:
                assert "{description:" not in saved["markdown"]
                assert "TTFT p99 (ms)" in saved["markdown"]
                assert "bfcl_v4.accuracy_multi_turn_long_context" in (
                    saved["comparison"]["baseline"]["results"]["headline"]["quality"]
                )
                quality = saved["markdown"].split("### 2.2 ", 1)[1].split("\n## ", 1)[0]
                assert "长上下文多轮调用准确率" not in quality
                assert "Long-context multi-turn accuracy" not in quality
                assert len(re.findall(r"^\|", quality, re.M)) == 3
                if scan in ("canceled", "ineligible"):
                    row = next(line for line in quality.splitlines() if "80.00%" in line)
                    assert row.endswith("| — | — |")
                if language == "zh":
                    assert "**表 1 固定题集上的回答质量。**" in quality
        if combined or diagnostic:
            assert "TTFT p99" in saved["markdown"]
        if not combined and scan is False and language == "en":
            exported = await http.get(f"/api/agent/v1/reports/{report_id}/export.html")
            assert exported.status_code == 200
            assert "TTFT p99 (ms)" in exported.text
            assert "qwen3.5-35b-a3b 在 H800 上的推理优化：实验评估" in exported.text
        if diagnostic:
            assert saved["comparable"] is False
            assert saved["comparison"]["comparable"] is False
            assert saved["comparison"]["best"]["overall"] is None
            field = {"mismatch": "case_selection", "different_budget": "max_total_seconds",
                     "fingerprint": "protocol_hash", "different_grid": "concurrency_grid"}[scan]
            assert saved["comparison"]["reasons"][0]["field"] == field
            assert saved["generator"]["comparison_mode"] == "diagnostic"
            reasons = saved["generator"]["comparison_reasons"]
            assert reasons[0]["field"] == field
            assert "type: bfcl" not in saved["markdown"]
            assert ("diagnosis only" if language == "en" else "仅并列展示实测结果") in (
                saved["markdown"]
            )
    if not combined and scan is True:
        report_id = done["report_ids"]["zh"]
        response = await http.get(f"/api/agent/v1/reports/{report_id}/bundle.zip")
        assert response.status_code == 200
        with zipfile.ZipFile(io.BytesIO(response.content)) as bundle:
            for language, chart_name in chart_names.items():
                markdown, = [name for name in bundle.namelist()
                             if name.endswith(f"/report.{language}.md")]
                source = bundle.read(markdown).decode()
                caption = "全部并发点明细" if language == "zh" else "All concurrency points"
                assert f"#### {caption}" in source
                assert "(#bfcl-scan-details)" not in source
                assert f"]({chart_name})" in source
                asset = markdown.rsplit("/", 1)[0] + "/" + chart_name
                assert ET.fromstring(bundle.read(asset)).tag.endswith("}svg")


def test_bfcl_scan_labels_leave_space_on_uneven_concurrency_grids():
    from autotune_autoreport import bfcl_chart, pipeline

    grid = [1, 2, 3, 4, 5, 128]
    scenario = {"key": "bfcl_v4", "levels": [
        {"concurrency": point, "metrics": {"accuracy": 0.78125}} for point in grid
    ]}
    run = {"run_id": 1, "results": {"scenarios": [scenario]}}
    doc = {"baseline": run, "attempts": []}
    asset = bfcl_chart.asset(doc, "bfcl_v4", {1: "Baseline"}, pipeline.texts("en")["bfcl_labels"],
                             scan=True, filename="bfcl.svg", title="BFCL V4")
    assert asset is not None
    svg = ET.fromstring(base64.b64decode(asset["data_base64"]))
    ns = {"s": "http://www.w3.org/2000/svg"}
    ticks = svg.findall(".//s:text[@font-size='11'][@text-anchor='middle']", ns)
    assert [tick.text for tick in ticks] == ["1", "128"]
    points = svg.findall(".//s:circle/s:title", ns)
    assert [point.text for point in points] == [f"{point} · 78.13%" for point in grid]


@pytest.mark.parametrize("middle_difference", [False, True])
def test_bfcl_scan_legend_distinguishes_curves_when_colors_repeat(middle_difference):
    from autotune_autoreport import bfcl_chart, pipeline

    runs = [
        {"run_id": rid, "results": {"scenarios": [{"key": "bfcl_v4", "levels": [
            {"concurrency": point, "metrics": {"accuracy": rid / 10}} for point in (1, 2)
        ]}]}}
        for rid in range(1, 8)
    ]
    doc = {"baseline": runs[0], "attempts": runs[1:]}
    names = {run["run_id"]: f"Experiment with settings {run['run_id']}" for run in runs}
    if middle_difference:
        names = {rid: f"{name} on the same server" for rid, name in names.items()}
    labels = pipeline.texts("en")["bfcl_labels"]
    asset = bfcl_chart.asset(doc, "bfcl_v4", names, labels, scan=True,
                             filename="bfcl.svg", title="BFCL V4")
    assert asset is not None
    svg = ET.fromstring(base64.b64decode(asset["data_base64"]))
    ns = {"s": "http://www.w3.org/2000/svg"}

    curves = [(line.get("stroke"), line.get("stroke-dasharray"))
              for line in svg.findall("s:polyline", ns)]
    legend = [(line.get("stroke"), line.get("stroke-dasharray"))
              for line in svg.findall("s:g/s:line", ns)]
    assert len(set(curves)) == len(runs)
    assert legend == curves
    legend_labels = [node for node in svg.findall("s:text", ns)
                     if node.find("s:title", ns) is not None]
    assert len({node.text for node in legend_labels}) == len(runs)
    full_labels = [node.findtext("s:title", namespaces=ns) for node in legend_labels]
    assert full_labels == list(names.values())
    if not middle_difference:
        assert all(node.text.endswith(str(rid)) for rid, node in enumerate(legend_labels, 1))


def test_bfcl_scan_legend_leaves_room_for_long_chinese_labels():
    from autotune_autoreport import bfcl_chart, pipeline

    scenario = {"key": "bfcl_v4", "levels": [
        {"concurrency": point, "metrics": {"accuracy": 0.75}} for point in (1, 2)
    ]}
    baseline, attempt = (
        {"run_id": rid, "results": {"scenarios": [scenario]}} for rid in (1, 2)
    )
    names = {1: "基线配置使用默认参数进行固定题集评测作为服务对照组",
             2: "候选配置使用优化参数进行固定题集评测用于服务验证组"}
    asset = bfcl_chart.asset(
        {"baseline": baseline, "attempts": [attempt]}, "bfcl_v4", names,
        pipeline.texts("zh")["bfcl_labels"], scan=True, filename="bfcl.svg", title="图 1",
    )
    assert asset is not None
    svg = ET.fromstring(base64.b64decode(asset["data_base64"]))
    ns = {"s": "http://www.w3.org/2000/svg"}
    first, second = [node for node in svg.findall("s:text", ns)
                     if node.find("s:title", ns) is not None]
    _, second_swatch = svg.findall("s:g/s:line", ns)

    # Each character in these shortened labels takes up to one em.
    def right_edge(node):
        return float(node.attrib["x"]) + len(node.text) * float(node.attrib["font-size"])

    assert right_edge(first) < float(second_swatch.attrib["x1"])
    assert right_edge(second) < float(svg.attrib["width"])


def test_bfcl_report_preserves_frozen_gate_and_reads_hub_columns():
    from autotune_autoreport import pipeline
    from autotune_autoreport.bfcl_comparison import add_protocol_reasons

    key = "bfcl_v4#2"
    scenario = {
        "key": key, "kind": "bfcl", "summary": {"case_concurrency": 2},
        "metrics": {"accuracy": 0.8, "ttft_p50_ms": 120, "total_tpm": 12345},
    }
    launch = {"config": {"served_model_name": "test"}, "origin": {"extensions": {
        "bfcl_report_ranking": {
            "metric": f"{key}.accuracy_parallel", "value": 0.75, "stale_benchmark": True,
            "eligible": False, "columns": [
                {"key": f"{key}.accuracy_parallel", "label": "Parallel accuracy", "value": 0.75},
                {"key": f"{key}.unknown", "label": "Missing metric", "value": None},
            ],
        },
    }}}
    results = {"scenarios": [scenario], "status": "measured",
               "verdicts": [{"module": key, "role": "redline", "metric": "ttft_p50_ms",
                             "actual": 120, "max": 200, "ok": True}]}
    base = {"run_id": 1, "launch": launch, "results": results}
    attempt = {"run_id": 2, "position": 1, "results": results, "launch": {"config": {}}}
    benchmark = {"modules": [{"key": key, "module_name": key, "is_scenario": True}],
                 "platform": {"slo": {"ttft_percentile": "p99", "ttft_ms": 1500,
                                      "min_request_output_tps": 30}}}
    doc = {"baseline": base, "attempts": [attempt], "benchmark": benchmark, "comparable": True}
    add_protocol_reasons(doc, {1: benchmark, 2: benchmark}, [key])
    assert doc["comparable"] is False
    assert doc["reasons"][0]["code"] == "bfcl_stale_benchmark"
    shape = pipeline.shape_of(doc)
    assert shape.bfcl_only
    text, *_ = pipeline.request_for(doc, shape, "en", [])
    skeleton = text.skeleton()
    assert "| Answer TTFT p50 | ≤ 200 ms | 120 ms | Passed |" in skeleton
    assert "TTFT p99" in skeleton and "1,500 ms" in skeleton
    assert "| Parallel accuracy | 75.00% |" in skeleton
    assert "| Missing metric | — |" in skeleton


def test_bfcl_diagnostic_protocol_displays_differing_coverage():
    from autotune_autoreport import pipeline
    from autotune_autoreport.bfcl_comparison import add_protocol_reasons

    key = "bfcl_v4"
    scenario = {"key": key, "kind": "bfcl"}
    results = {"status": "measured", "scenarios": [scenario]}
    base = {"run_id": 1, "results": results, "launch": {"config": {}}}
    attempt = {**base, "run_id": 2, "position": 1}
    benchmarks = {
        rid: {"modules": [{"key": key, "module_name": key, "is_scenario": True,
                           "params": {"min_ttft_coverage": limit, "min_usage_coverage": 0.8}}]}
        for rid, limit in ((1, 0.9), (2, 0.99))
    }
    doc = {"baseline": base, "attempts": [attempt], "benchmark": benchmarks[1],
           "comparable": True}
    add_protocol_reasons(doc, benchmarks, [key])
    assert doc["reasons"][0]["field"] == "min_ttft_coverage"
    outline, *_ = pipeline.request_for(doc, pipeline.shape_of(doc), "en", [])
    label = pipeline.texts("en")["bfcl_labels"]["min_ttft_coverage"]
    skeleton = outline.skeleton()
    assert f"| Baseline | {label} | 90.00% |" in skeleton
    assert f"| Candidate | {label} | 99.00% |" in skeleton
    assert pipeline.texts("en")["bfcl_labels"]["min_usage_coverage"] not in skeleton


def test_bfcl_quality_uses_scenario_names_and_rounds_like_prose():
    from autotune_autoreport import pipeline

    keys = ("bfcl_v4", "bfcl_v4#2")

    def run(rid, scores):
        return {"run_id": rid, "launch": {"config": {}}, "results": {
            "status": "measured",
            "scenarios": [{"key": key, "kind": "bfcl", "metrics": {"accuracy": score}}
                          for key, score in zip(keys, scores, strict=True)],
            "headline": {"quality": {f"{key}.accuracy": score
                                     for key, score in zip(keys, scores, strict=True)}},
        }}

    doc = {"baseline": run(1, (0.75, 0.5)),
           "attempts": [{**run(2, (0.78125, 0.875)), "position": 1}]}
    outline, report_facts, *_ = pipeline.request_for(doc, pipeline.shape_of(doc), "en", [])
    markdown = outline.assemble({}, dict(zip(keys, ("Parallel", "Multi-turn"), strict=True)))
    assert "| Parallel · Accuracy | 75.00% | 78.13% | +3.13 percentage points | +4.2% |" in markdown
    assert "| Multi-turn · Accuracy | 50.00% | 87.50% | +37.50 percentage points | +75.0% |" in (
        markdown
    )
    attempt = report_facts["slots"]["quality"]["scores"][0]["configs"][1]
    assert attempt["config"] == "Candidate"
    assert attempt["score"] == "78.13%"
    assert attempt["change"] == "+3.13 percentage points (+4.2%)"


@pytest.mark.parametrize("baseline_score", [None, 0.75])
def test_bfcl_quality_keeps_scores_for_duplicate_labels_and_missing_baseline(baseline_score):
    from autotune_autoreport import pipeline

    def run(rid, score):
        quality = {"bfcl_v4.accuracy_parallel": 0.5}
        if score is not None:
            quality["bfcl_v4.accuracy"] = score
        return {"run_id": rid, "launch": {"config": {}}, "results": {
            "status": "measured", "scenarios": [{"key": "bfcl_v4", "kind": "bfcl"}],
            "headline": {"quality": quality},
        }}

    doc = {"baseline": run(1, baseline_score), "attempts": [{**run(2, 0.875), "position": 1}]}
    shape = pipeline.shape_of(doc)
    assert shape.quality == ["bfcl_v4.accuracy"]
    outline, report_facts, *_ = pipeline.request_for(doc, shape, "en", ["A", "A"])
    [quality] = report_facts["slots"]["quality"]["scores"]
    baseline, attempt = quality["configs"]
    assert baseline == {
        "config": "A", "role": "baseline",
        "score": None if baseline_score is None else "75.00%",
    }
    assert attempt["config"] == "A" and attempt["role"] == "attempt"
    assert attempt["score"] == "87.50%"
    if baseline_score is None:
        assert "change" not in attempt
        assert "| Accuracy | — | 87.50% | — | — |" in outline.skeleton()
    assert len(re.findall(r"^\| Accuracy \|", outline.skeleton(), re.M)) == 1


async def test_bfcl_report_disambiguates_repeated_model_scenario_names(monkeypatch):
    from unittest.mock import AsyncMock

    from autotune_autoreport import pipeline

    keys = ("bfcl_v4", "bfcl_v4#2")
    tasks = ("bfcl-v4-tool-use-v1", "bfcl-v4-multi-turn-long-context-v1")

    def run(rid, scores):
        return {"run_id": rid, "launch": {"config": {}}, "results": {
            "status": "measured",
            "scenarios": [{"key": key, "kind": "bfcl", "metrics": {"accuracy": score}}
                          for key, score in zip(keys, scores, strict=True)],
            "headline": {"quality": {f"{key}.accuracy": score
                                     for key, score in zip(keys, scores, strict=True)}},
        }}

    doc = {
        "baseline": run(1, (0.75, 0.5)),
        "attempts": [{**run(2, (0.78125, 0.875)), "position": 1}],
        "benchmark": {"modules": [
            {"key": key, "module_name": "bfcl_v4", "is_scenario": True,
             "params": {"task_set": task}} for key, task in zip(keys, tasks, strict=True)
        ]},
    }
    shape = pipeline.shape_of(doc)
    _, _, messages, _ = pipeline.request_for(doc, shape, "en", [])
    assert all(task in messages[1]["content"] for task in tasks)
    body = await pipeline.write_language(
        doc, shape, "en", [], llm.LLMConfig("mock", "none"), AsyncMock(), AsyncMock(), {}, {},
    )
    names = [body["scenario_labels"][key]["name"] for key in keys]
    assert len(set(names)) == 2
    assert all(f"| {name} · Accuracy |" in body["markdown"] for name in names)
    svg = ET.fromstring(base64.b64decode(body["assets"][0]["data_base64"]))
    assert "78.13%" in {element.text for element in svg.iter()}

    async def reversed_answer(cfg, messages, mock):
        answer = llm.mock_answer(mock)
        answer["scenarios"] = dict(reversed(list(answer["scenarios"].items())))
        return llm.Reply(json.dumps(answer, ensure_ascii=False))

    monkeypatch.setattr(llm, "chat", reversed_answer)
    translated = await pipeline.write_language(
        doc, shape, "zh", [], llm.LLMConfig("mock", "none"), AsyncMock(), AsyncMock(), {}, {},
    )
    for index, key in enumerate(keys, 1):
        assert body["scenario_labels"][key]["name"].endswith(f"({index})")
        assert translated["scenario_labels"][key]["name"].endswith(f"（{index}）场景")


@pytest.mark.parametrize("difference", ["slo", "added_gate", "removed_gate", "module", "uptime"])
def test_bfcl_report_rejects_incompatible_measured_inputs_without_hub_metadata(difference):
    from autotune_autoreport.bfcl_comparison import add_protocol_reasons

    key = "bfcl_v4"
    scenario = {"key": key, "kind": "bfcl"}
    module = {"key": key, "module_name": key, "is_scenario": True}

    def measured(run_id, metric):
        return {"run_id": run_id, "results": {
            "status": "measured", "scenarios": [scenario],
            "verdicts": [{"role": "redline", "module": key, "metric": metric, "max": 500}],
        }}

    base = measured(1, "ttft_p50_ms")
    attempt = measured(2, "ttft_p99_ms")
    if difference == "added_gate":
        base["results"]["verdicts"] = []
    elif difference == "removed_gate":
        attempt["results"]["verdicts"] = []
    if difference == "uptime":
        for run, limit in ((base, 0.99), (attempt, 0.995)):
            run["results"]["verdicts"] = [
                {"role": "redline", "module": key, "metric": "uptime", "min": limit},
            ]
    if difference == "module":
        attempt["results"]["scenarios"] = []
        attempt["results"]["verdicts"] = []
    doc = {"baseline": base, "attempts": [attempt], "comparable": True}
    parts = {1: {"modules": [module]}, 2: {"modules": [] if difference == "module" else [module]}}
    add_protocol_reasons(doc, parts, [key])
    assert doc["comparable"] is False
    assert doc["reasons"][0]["code"] == (
        "bfcl_module_differs" if difference == "module" else "bfcl_gate_differs"
    )


def test_bfcl_normalization_uses_recorded_machine_size_and_preserves_frozen_values():
    from autotune_autoreport import bfcl

    metrics = {"total_tpm": 12000}
    levels = [{"concurrency": 1, "metrics": {**metrics, "total_tpm_card_norm": 0}}]
    scenario = {"key": "bfcl_v4", "metrics": metrics, "levels": levels}
    ranking = {"gpu_count": 2, "machine_count": 2}
    run = {"launch": {"cards": 8, "origin": {"extensions": {"bfcl_report_ranking": ranking}}},
           "results": {"scenarios": [scenario]}}
    facts, _ = bfcl._scenario_facts(run, "bfcl_v4", "Reference", {})
    assert facts["total_tpm_card_norm"] == "24,000 TPM"
    assert facts["levels"][0]["total_tpm_card_norm"] == "0 TPM"


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_report_localizes_hub_ranking_reason_and_metric(lang):
    from autotune_autoreport import bfcl, outline, pipeline

    key = "bfcl_v4"
    labels = pipeline.texts(lang)["bfcl_labels"]
    ranking = {
        "eligible": False, "metric": f"{key}.accuracy_parallel",
        "reason": "did not pass: ttft_p99_ms 220 > 200",
        "reason_details": {"code": "redline", "metric": "ttft_p99_ms",
                           "actual": 220, "limit": 200, "operator": ">"},
    }
    run = {"run_id": 1, "launch": {"origin": {"extensions": {"bfcl_report_ranking": ranking}}},
           "results": {"status": "measured"}}
    doc = {"baseline": run, "attempts": []}
    scenario = bfcl.report_facts(doc, key, {1: "Baseline"}, lang, labels)
    reason = scenario["configs"][0]["ranking_reason"]
    assert ("TTFT p99 220 ms > 200 ms" in reason
            if lang == "en" else "TTFT p99 实测 220 ms，高于上限 200 ms" in reason)
    answer = llm.mock_answer({"lang": lang, "slots": {"bfcl": {"reason": reason}}})
    verdict = answer["slots"]["bfcl"]
    assert reason in verdict
    assert not checks.check_prose(verdict, lang, checks.numbers_in(reason), False)
    table = bfcl.summary_table([scenario, {**scenario, "scenario": f"{key}#2"}], labels)
    layout = outline.Outline(lang, "BFCL", [outline.Item("table", table)])
    report = layout.assemble({}, {key: "Tools | fixed", f"{key}#2": "Tools | scan"})
    for name in ("Tools | fixed", "Tools | scan"):
        assert bfcl.markdown_cell(name) in report
    assert "{scenario:" not in report
    assert ("Parallel accuracy" if lang == "en" else "并行调用准确率") in table
    assert "accuracy_parallel" not in table
    assert bfcl._ranking_label("total_tpm", labels) == labels["total_tpm"]
    assert labels["normalized_throughput"] in bfcl._ranking_label(
        "perf_guidellm_sweep.tpm_card_norm", labels,
    )
    for details in ({"code": "missing_metric", "metric": f"{key}.total_tpm_card_norm"},
                    {"code": "stale_benchmark"}, {}):
        ranking["reason_details"] = details
        reason = bfcl.report_facts(doc, key, {1: "Baseline"}, lang, labels)["configs"][0][
            "ranking_reason"
        ]
        assert reason
        assert not checks.check_prose(reason, lang, checks.numbers_in(reason), False)


def test_bfcl_scan_uses_raw_metrics_for_uptime_and_normalized_tpm():
    labels = pipeline.texts("en")["bfcl_labels"]
    baseline, candidate = [
        {
            "config": name,
            "scan_canceled": False,
            "verdicts": [{"metric": "uptime", "min": "99.00%", "min_value": 0.99}],
            "levels": [{
                "selected": True, "case_concurrency": 1,
                "valid": True, "eligible": True, "uptime_value": 1.0,
                "normalized_tpm_value": tpm,
            }],
        }
        for name, tpm in (("Baseline", 100.49), ("Candidate", 100.51))
    ]
    candidate["levels"].append({
        "selected": False, "case_concurrency": 3, "valid": True, "eligible": False,
        "uptime_value": 0.98996,
    })
    scenario = {"configs": [baseline, candidate]}
    assert r"98.996% \< 99%" in bfcl.scan_uptime_note(scenario, labels)
    chart = bfcl_chart.normalized_tpm_asset(scenario, labels, "chart.svg")
    assert b"101 (+0.0%)" in base64.b64decode(chart["data_base64"])
    svg = ET.fromstring(base64.b64decode(chart["data_base64"]))
    category_labels = [
        node.text for node in svg.findall("{*}text")
        if node.get("text-anchor") == "middle" and float(node.attrib["y"]) > 215
    ]
    assert category_labels == ["Baseline", "Candidate"]
    bars = svg.findall("{*}rect")[1:]
    assert len(bars) == 2
    assert all(float(bar.attrib["height"]) > 75 for bar in bars)


def test_bfcl_scan_selected_labels_do_not_overlap():
    svg = ET.Element("svg")
    bfcl_chart._panel(
        svg, "ttft_p50_ms", "TTFT p50 (ms)",
        [{8: 100}, {8: 100.05}, {8: 100.1}], 80, [8], "Case concurrency", 68, 868,
        [{8: "selected"}] * 3,
    )
    labels = svg.findall("g/text")
    assert labels
    positions = sorted(float(label.attrib["y"]) for label in labels)
    pairs = zip(positions, positions[1:], strict=False)
    assert all(second - first >= 13 for first, second in pairs)
    assert len(svg.findall("circle/title")) == 3
