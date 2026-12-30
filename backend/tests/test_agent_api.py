"""Agent API: the parts, documents and comparison an LLM writes a report from.

Seeds one campaign with five runs — A (the baseline config), B, C, D, E —
each with a benchmark result. A report picks A as baseline and C and D as
attempts; B and E must not appear anywhere in that comparison.
"""

import base64
import copy
import json
from itertools import count

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import agent as agent_api
from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import (
    Campaign,
    Candidate,
    ConfigRecord,
    Job,
    Node,
    Result,
    Run,
    Target,
    TargetRevision,
    User,
    Workspace,
)
from app.evaluation.llmbench import _flatten_metrics, module_reports
from app.main import app
from tests.resources import resource_pool

_counter = count()

IMAGE = "registry.example.com/sglang:v0.5.15-cu129"
SWEEP = "perf_guidellm_sweep"
SLUG = "glm-h100-screen"

SWEEP_PARAMS = {
    "input_tokens": 8000, "output_tokens": 1000, "concurrencies": "1,2,4,8",
    "requests_per_concurrency": 20, "slo_max_ttft_ms": 60000, "slo_ttft_percentile": "p50",
    "slo_min_request_output_tps": 15,
}


def _levels(base_tps: float) -> dict:
    """A sweep that scales with concurrency, TTFT climbing with it."""
    out = {}
    for c in (1, 2, 4, 8):
        out[f"c{c}"] = {
            "total_tps_mean": round(base_tps * c, 1),
            # c8 misses the SLO: the best level is c4, not the reported c8
            "meets_slo": 1.0 if c <= 4 else 0.0,
            "output_tps": round(base_tps * c * 0.9, 1),
            "request_output_tps": round(base_tps * 0.9, 1),
            "ttft_p50_ms": 300 + 40 * c,
            "ttft_p99_ms": 500 + 80 * c,
            "tpot_p50_ms": 15.0,
            "http_status_200": 20,
            "uptime": 1.0,
        }
    return out


OBJECTIVE = {
    "target_metric": f"{SWEEP}.output_tpm_card_norm",
    "redlines": [
        {"metric": f"{SWEEP}.ttft_p50_ms", "op": "<=", "value": 60000},
        {"metric": f"{SWEEP}.request_output_tps", "op": ">=", "value": 15},
        {"metric": "opencompass.gsm8k", "op": ">=", "value": 0.9},
    ],
}

REPLAY_PARAMS = {
    "concurrency": 8, "max_samples": 200, "dataset_source": "auto",
    "dataset_profile": "prod-traffic-sample", "judge_enable": False,
}


def _replay_run(base_tps: float, *, concurrency: int = 8) -> dict:
    """A traffic replay: flat metrics, one concurrency, no levels. Each run
    replays its own pin file of the same build, as LLMBench does."""
    tpm = base_tps * 1000
    return {
        "module_name": "replay", "status": "done", "passed": True, "score": tpm,
        "order_index": 1, "weight": 1.0,
        "params_json": {
            **REPLAY_PARAMS, "concurrency": concurrency,
            "dataset_path": f"/pins/s{int(base_tps)}-c{concurrency}__20260830T145721Z.jsonl.gz",
        },
        "metrics_json": {
            "score_card_norm": tpm * 4, "total_tpm_card_norm": tpm * 40,
            "output_tpm_card_norm": tpm * 2, "cached_tpm": tpm * 5, "cache_hit_rate": 0.4,
            "output_tps_mean": base_tps / 2, "ttft_p50_ms": 900.0, "ttft_p99_ms": 4000.0,
            "ttft_16k_32k_p50_ms": 1200.0, "ttft_16k_32k_count": 150,
            "ttft_ge_256k_p50_ms": None, "ttft_ge_256k_count": 0,
            "uptime": 1.0, "unfinished_rate": 0.0, "total_requests": 200,
            "dataset_id": "20260830T145721Z",
            "finish_marker_counts": {"openai_finish_reason_stop": 190},
        },
        "metric_configs_json": [
            {"key": "uptime", "role": "redline", "min_val": 0.99, "max_val": None},
            {"key": "cache_hit_rate", "role": "redline", "min_val": 0.3, "max_val": None},
            {"key": "score_card_norm", "role": "display"},
        ],
    }


def _raw(base_tps: float, *, passed: bool = True, gsm8k: float = 0.93) -> dict:
    levels = _levels(base_tps)
    quality_ok = gsm8k >= 0.6  # the benchmark's own redline on gsm8k
    return {
        "status": "done", "passed": passed and quality_ok, "score_total": 1.4,
        "benchmark_config_hash": "abc12345",
        "runs": [
            {
                "module_name": SWEEP, "status": "done", "passed": passed, "score": 1.4,
                "order_index": 0, "weight": 1.0,
                "params_json": SWEEP_PARAMS,
                "metrics_json": {
                    "output_tps": levels["c8"]["output_tps"],
                    "request_output_tps": levels["c8"]["request_output_tps"],
                    "reported_concurrency": 8,
                    "reported_level_meets_slo": passed,
                    "peak_concurrency": 8,
                    "ttft_p50_ms": levels["c8"]["ttft_p50_ms"],
                    "ttft_p99_ms": levels["c8"]["ttft_p99_ms"],
                    "total_tpm_card_norm": round(base_tps * 8 * 60 / 2, 1),
                    "output_tpm_card_norm": round(base_tps * 8 * 0.9 * 60 / 2, 1),
                    "uptime": 1.0,
                    **levels,
                },
                "metric_configs_json": [
                    {"key": "uptime", "role": "redline", "min_val": 0.99, "max_val": None},
                    {"key": "ttft_p99_ms", "role": "redline", "min_val": None, "max_val": 120000},
                    {"key": "output_tps", "role": "score", "weight": 1},
                ],
            },
            {
                "module_name": "opencompass", "status": "done", "passed": quality_ok,
                "score": 0.9,
                "order_index": 1, "weight": 0.0,
                "params_json": {"datasets": ["gsm8k"]},
                "metrics_json": {"gsm8k": gsm8k},
                "metric_configs_json": [
                    {"key": "gsm8k", "role": "redline", "min_val": 0.6, "max_val": None},
                ],
            },
        ],
    }


@pytest_asyncio.fixture
async def stack():
    name = f"ag_{next(_counter)}"
    db = f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true"
    engine = create_async_engine(db)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_session] = _session
    app.dependency_overrides[agent_api._enabled] = lambda: None
    async with factory() as s:
        s.add(User(id=1, username="admin", password_hash="x", role="admin"))
        s.add(Node(pool=resource_pool(), id=1, name="node-5", host="10.0.0.5",  gpu_count=8))
        s.add(Campaign(
            id=1, owner_id=1, name="GLM · H100", engine="sglang", image=IMAGE,
            model_path="/mnt/models/GLM-5.2", served_model_name="glm-5.2",
            search_space={"base": {"tp": 2}}, benchmark_slug=SLUG,
            objective=OBJECTIVE, policy_id=None,
        ))
        await s.commit()
        token = create_token(await s.get(User, 1))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        yield http, factory

    app.dependency_overrides.clear()
    await engine.dispose()


async def _seed_run(
    factory, *, sid: int, name: str, engine_args: dict, base_tps: float,
    notes: str = "", baseline: bool = False, failed: bool = False,
    running: bool = False, params: dict | None = None,
    gsm8k: float = 0.93, replay_concurrency: int | None = None,
) -> int:
    """One run of the campaign: a candidate, a run, and its result."""
    run_id = 100 + sid
    async with factory() as s:
        s.add(Candidate(
            id=run_id, campaign_id=1, config=engine_args, config_hash=f"h{sid}",
            is_baseline=baseline,
        ))
        status = "launching" if running else ("failed" if failed else "succeeded")
        s.add(Run(
            id=run_id, campaign_id=1, candidate_id=run_id, node_id=1, status=status,
            gpu_indices=[0, 1], service_port=28200,
            launch_command=(
                "" if running else f"docker run -d --name autotune-run-{run_id} {IMAGE} …"
            ),
            env_snapshot={} if running else {
                "engine_version": "0.5.15", "torch_version": "2.9.0", "cuda_version": "12.9",
                "gpu_name": "NVIDIA H100", "card_type": "H100", "image_digest": "sha256:feed",
            },
            failure_class="engine_crash" if failed else "",
            error="CUDA out of memory\nmore lines" if failed else "",
        ))
        if not failed and not running:
            raw = _raw(base_tps, gsm8k=gsm8k)
            if params:
                raw["runs"][0]["params_json"] = {**SWEEP_PARAMS, **params}
            if replay_concurrency is not None:
                raw["runs"].insert(1, _replay_run(base_tps, concurrency=replay_concurrency))
                raw["runs"][2]["order_index"] = 2
            metrics = _flatten_metrics(raw)
            s.add(Result(
                run_id=run_id, source="llmbench", passed=raw["passed"], score=1.4, metrics=metrics,
                raw=raw, objective_value=metrics[f"{SWEEP}.output_tpm_card_norm"], feasible=True,
            ))
        await s.commit()
    return run_id


async def _seed_five(factory) -> dict[str, int]:
    """A baseline, C and D, and the B and E a report leaves out."""
    return {
        "A": await _seed_run(factory, sid=1, name="A default", engine_args={"tp": 2},
                             base_tps=50.0, notes="cookbook default", baseline=True),
        "B": await _seed_run(factory, sid=2, name="B ignored", engine_args={"tp": 2,
            "chunked_prefill_size": 4096},
                                    base_tps=55.0),
        "C": await _seed_run(factory, sid=3, name="C mem", engine_args={"tp": 2,
            "mem_fraction_static": 0.85},
                                    base_tps=60.0, notes="raise mem fraction", ),
        "D": await _seed_run(factory, sid=4, name="D kv fp8",
                                    engine_args={"tp": 2, "mem_fraction_static": 0.85,
                                        "kv_cache_dtype": "fp8_e4m3"},
                                    base_tps=75.0, notes="plus fp8 kv cache", gsm8k=0.95),
        "E": await _seed_run(factory, sid=5, name="E ignored", engine_args={"tp": 4},
                                    base_tps=90.0),
    }


# ------------------------------------------------------------------ run + parts


async def test_the_run_document_embeds_the_parts_unchanged(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    a = ids["A"]
    doc = (await http.get(f"/api/agent/v1/runs/{a}")).json()
    assert doc["kind"] == "run" and doc["schema_version"] == 1
    for part in ("launch", "environment", "benchmark", "results"):
        alone = (await http.get(f"/api/agent/v1/runs/{a}/{part}")).json()
        assert alone == doc[part], part
    assert doc["links"]["raw"].endswith(f"/runs/{a}/results/raw")


async def test_launch_is_structured_and_rendered_side_by_side(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    launch = (await http.get(f"/api/agent/v1/runs/{ids['D']}/launch")).json()
    cfg = launch["config"]
    assert cfg["engine"] == "sglang" and cfg["image"] == IMAGE
    assert cfg["engine_args"] == {"tp": 2, "mem_fraction_static": 0.85,
        "kv_cache_dtype": "fp8_e4m3"}
    assert cfg["gpu_type"] == "H100"
    assert launch["cards"] == 2
    rendered = launch["rendered"]
    assert rendered["docker_command"].startswith("docker run -d")
    assert "--tp-size 2" in rendered["engine_command"]
    assert "--kv-cache-dtype fp8_e4m3" in rendered["engine_command"]
    assert rendered["engine_flags"] == {
        "kv_cache_dtype": "--kv-cache-dtype", "mem_fraction_static": "--mem-fraction-static",
        "tp": "--tp-size",
    }
    origin = launch["origin"]
    assert origin["source"] == "campaign" and origin["campaign_id"] == 1
    assert origin["campaign_name"] == "GLM · H100"
    assert origin["candidate_id"] == ids["D"]


async def test_environment_lifts_what_the_probe_recorded_and_nothing_else(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    env = (await http.get(f"/api/agent/v1/runs/{ids['A']}/environment")).json()
    assert env["machine"] == {"name": "node-5", "gpu_type": "H100", "gpu_count": 8,
        "driver": "ssh_docker"}
    assert env["engine_version"] == "0.5.15" and env["cuda_version"] == "12.9"
    assert env["image_digest"] == "sha256:feed" and env["gpu_indices"] == [0, 1]
    assert env["snapshot"]["gpu_name"] == "NVIDIA H100"


async def test_benchmark_keeps_frozen_params_and_the_platform_overlay_apart(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    bench = (await http.get(f"/api/agent/v1/runs/{ids['A']}/benchmark")).json()
    assert bench["llmbench"]["slug"] == SLUG
    assert bench["llmbench"]["config_hash_frozen"] == "abc12345"
    sweep, quality = bench["modules"]
    assert sweep["key"] == SWEEP and sweep["is_scenario"] and sweep["label"] == "8k + 1k"
    assert sweep["params"]["concurrencies"] == "1,2,4,8"
    assert {c["key"]: c["role"] for c in sweep["metric_configs"]} == {
        "uptime": "redline", "ttft_p99_ms": "redline", "output_tps": "score",
    }
    assert quality["key"] == "opencompass" and not quality["is_scenario"]
    platform = bench["platform"]
    assert platform["ranking_metric"] == f"{SWEEP}.output_tpm_card_norm"
    # the gate is read off the campaign's own redlines, not a second declaration
    assert platform["gate_text"] == "TTFT p50 ≤ 60000 ms, ≥ 15 tok/s per request"
    assert platform["objective"] == OBJECTIVE


async def test_results_come_at_four_resolutions(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    res = (await http.get(f"/api/agent/v1/runs/{ids['A']}/results")).json()
    assert res["status"] == "measured" and res["passed"] is True
    head = res["headline"]
    assert head["ranking_metric"] == f"{SWEEP}.output_tpm_card_norm"
    assert res["objective_value"] == head["ranking_value"]
    assert head["ranking_value"] == res["metrics"][f"{SWEEP}.output_tpm_card_norm"]
    assert head["peak_concurrency"] == 8 and head["meets_gate"] is True
    assert head["quality"] == {"opencompass.gsm8k": 0.93}
    (scenario,) = res["scenarios"]
    assert scenario["label"] == "8k + 1k" and scenario["input_tokens"] == 8000
    assert scenario["summary"]["concurrency"] == 4 and scenario["summary"]["meets_gate"] is True
    assert head["reported_concurrency"] == scenario["best_level"]["concurrency"] == 4
    assert [lv["concurrency"] for lv in scenario["levels"]] == [1, 2, 4, 8]
    assert scenario["levels"][0]["metrics"]["ttft_p50_ms"] == 340
    assert scenario["metrics"]["reported_concurrency"] == 4
    assert res["quality"][0]["scores"] == {"gsm8k": 0.93}
    # The same results in measures, which name a number the same in every module.
    sweep = next(m for m in res["measures"] if m["scenario"] == SWEEP)
    # All views use the selected c4. The original c8 is preserved in raw evidence.
    assert sweep["kind"] == "sweep" and sweep["operating_level"] == "c4"
    assert sweep["points"]["c1"]["ttft_ms@p50"] == 340
    assert next(m for m in res["measures"] if m["scenario"] == "opencompass")["kind"] == "quality"
    roles = {(v["module"], v["metric"]): v for v in res["verdicts"]}
    assert roles[(SWEEP, "uptime")]["ok"] is True and roles[(SWEEP, "uptime")]["min"] == 0.99
    assert roles[("opencompass", "gsm8k")]["role"] == "quality_floor"
    assert roles[("opencompass", "gsm8k")]["ok"] is True
    assert res["failure"] is None
    raw = (await http.get(f"/api/agent/v1/runs/{ids['A']}/results/raw")).json()
    assert raw["runs"][0]["metrics_json"]["reported_concurrency"] == 8
    assert raw["runs"][0]["metrics_json"]["c1"]["output_tps"] == 45.0


async def test_a_failed_run_answers_with_a_failure_block_and_a_running_one_says_wait(stack):
    http, factory = stack
    await _seed_five(factory)
    failed = await _seed_run(factory, sid=6, name="F crash", engine_args={"tp": 1},
                                    base_tps=0, failed=True)
    res = (await http.get(f"/api/agent/v1/runs/{failed}/results")).json()
    assert res["status"] == "failed" and res["scenarios"] == []
    assert res["failure"]["failure_class"] == "engine_crash"
    assert res["failure"]["error"] == "CUDA out of memory"
    assert res["failure"]["log"].endswith(f"/runs/{failed}/log")

    running = await _seed_run(factory, sid=7, name="G running", engine_args={"tp": 1},
                                     base_tps=0, running=True)
    r = await http.get(f"/api/agent/v1/runs/{running}/results")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "run_not_finished"
    assert r.json()["detail"]["wait"] is True

    assert (await http.get("/api/agent/v1/runs/999")).status_code == 404


# ------------------------------------------------------------------ campaigns


# ------------------------------------------------------------------ comparison


async def test_the_comparison_holds_only_the_chosen_runs(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    r = await http.get(
        "/api/agent/v1/comparison", params={"baseline": ids["A"],
            "attempts": f"{ids['C']},{ids['D']}"}
    )
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["comparable"] is True and doc["reasons"] == []
    assert doc["baseline"]["run_id"] == ids["A"]
    assert doc["baseline"]["label"] == f"GLM · H100 · run {ids['A']}"
    assert [a["run_id"] for a in doc["attempts"]] == [ids["C"], ids["D"]]
    assert [a["position"] for a in doc["attempts"]] == [1, 2]
    text = r.text
    assert "B ignored" not in text and "E ignored" not in text
    assert str(ids["B"]) not in [str(x["run_id"]) for x in doc["attempts"]]
    for line in (line for s in doc["series"] for line in s["lines"]):
        assert line["run_id"] in (ids["A"], ids["C"], ids["D"])


async def test_deltas_and_diffs_are_computed_by_the_platform(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    doc = (await http.get(
        "/api/agent/v1/comparison", params={"baseline": ids["A"],
            "attempts": f"{ids['C']},{ids['D']}"}
    )).json()
    c, d = doc["attempts"]
    # C adds one knob to the baseline.
    assert c["diff_vs_baseline"]["engine_args"] == {
        "added": {"mem_fraction_static": 0.85}, "removed": {}, "changed": {},
    }
    assert c["diff_vs_baseline"]["changed"] is True and c["diff_vs_baseline"]["cards"] is None
    # D adds the kv dtype on top of C: the ablation step is one knob.
    assert d["diff_vs_previous"]["engine_args"]["added"] == {"kv_cache_dtype": "fp8_e4m3"}
    assert set(d["diff_vs_baseline"]["engine_args"]["added"]) == {"mem_fraction_static",
        "kv_cache_dtype"}
    # Signed percentages with a direction: throughput up is good, TTFT the same is neutral.
    rank = d["deltas"]["headline"]["ranking_value"]
    assert rank["baseline"] < rank["attempt"] and rank["pct"] == 50.0 and rank["improved"] is True
    assert rank["better"] == "higher"
    (scenario,) = d["deltas"]["scenarios"]
    assert scenario["key"] == SWEEP
    c1 = next(lv for lv in scenario["levels"] if lv["concurrency"] == 1)["metrics"]
    assert c1["output_tps"]["pct"] == 50.0
    assert c1["ttft_p50_ms"]["better"] == "lower" and c1["ttft_p50_ms"]["improved"] is None
    assert d["deltas"]["quality"]["opencompass.gsm8k"]["pct"] == 2.15
    prev = d["deltas_vs_previous"]["headline"]["ranking_value"]
    assert prev["pct"] == 25.0
    assert doc["best"]["overall"]["run_id"] == ids["D"]
    assert doc["best"]["per_scenario"][0]["run_id"] == ids["D"]
    # Chart-ready: one series per (scenario, metric), one line per run.
    tps = next(s for s in doc["series"] if s["metric"] == "output_tps")
    assert tps["scenario"] == SWEEP and tps["better"] == "higher" and tps["unit"] == "tok/s"
    assert [line["label"] for line in tps["lines"]] == [
        f"GLM · H100 · run {ids[k]}" for k in ("A", "C", "D")
    ]
    assert tps["lines"][0]["points"][0] == [1.0, 45.0]
    ttft = next(s for s in doc["series"] if s["metric"] == "ttft_p50_ms")
    assert ttft["better"] == "lower" and ttft["unit"] == "ms"
    assert doc["catalog"]["output_tpm_card_norm"]["better"] == "higher"
    assert doc["catalog"]["ttft_p50_ms"]["unit"] == "ms"
    assert doc["rendered"] is None


async def test_markdown_rendering(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    r = await http.get(
        "/api/agent/v1/comparison",
        params={"baseline": ids["A"], "attempts": f"{ids['C']},{ids['D']}",
                "format": "markdown"},
    )
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["baseline"]["run_id"] == ids["A"]
    rendered = doc["rendered"]
    assert rendered["headline"].startswith("| Config | Engine | Cards |")
    assert "(baseline)" in rendered["headline"] and "+50.0% ✅" in rendered["headline"]
    assert SWEEP in rendered["scenarios"]
    assert "output_tps" in rendered["levels"][SWEEP]
    assert "| 1 | 45.0 | 54.0 | 67.5 |" in rendered["levels"][SWEEP]["output_tps"]
    assert "--mem-fraction-static" in rendered["diffs"][str(ids["C"])]
    # what a person runs, not how the platform ran it
    launch = rendered["launch"][str(ids["A"])]
    assert launch.startswith("```bash\nsglang serve \\\n  --model-path /mnt/models/GLM-5.2")
    assert "--tp-size 2" in launch and "docker" not in launch
    summary = rendered["summary"]
    assert summary.startswith(
        f"|  | GLM · H100 · run {ids['A']} | GLM · H100 · run {ids['C']} "
        f"| GLM · H100 · run {ids['D']} |"
    )
    assert "| 8k + 1k throughput |" in summary and "tok/s/GPU @ c4" in summary
    assert "(+50.0%)" in summary and "| quality: gsm8k |" in summary
    assert "| ranked by: " in summary

    # the best level is the highest throughput that met the SLO, per GPU (2 cards)
    best = doc["baseline"]["results"]["scenarios"][0]["best_level"]
    assert best["concurrency"] == 4 and best["total_tps_per_gpu"] == 100.0
    assert best["output_tps_per_gpu"] == 90.0 and best["input_tps_per_gpu"] == 10.0
    d_best = next(a for a in doc["attempts"] if a["run_id"] == ids["D"])
    assert d_best["deltas"]["scenarios"][0]["best_level"]["total_tps_per_gpu"]["pct"] == 50.0
    # ...and the same rate on one 8-GPU machine, whatever cards the config used
    assert best["total_tps_per_machine"] == 800.0 and best["output_tps_per_machine"] == 720.0
    machine = d_best["deltas"]["scenarios"][0]["best_level"]["total_tps_per_machine"]
    assert machine["pct"] == 50.0 and machine["improved"] is True


async def test_failed_attempts_stay_in_the_comparison(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    failed = await _seed_run(factory, sid=6, name="F crash", engine_args={"tp": 1},
                                    base_tps=0, failed=True)
    doc = (await http.get(
        "/api/agent/v1/comparison", params={"baseline": ids["A"],
            "attempts": f"{ids['C']},{failed}"}
    )).json()
    assert doc["comparable"] is True
    f = doc["attempts"][1]
    assert f["results"]["status"] == "failed"
    assert f["results"]["failure"]["failure_class"] == "engine_crash"
    assert f["deltas"]["headline"]["ranking_value"]["attempt"] is None
    assert f["diff_vs_baseline"]["engine_args"]["changed"] == {"tp": {"from": 2, "to": 1}}
    assert f["diff_vs_baseline"]["cards"] == {"from": 2, "to": 1}


async def test_a_quality_redline_that_flips_is_a_verdict_change_even_with_a_floor_on_it(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    # gsm8k 0.5 is under the benchmark's own 0.6 redline AND the objective's 0.9 floor.
    worse = await _seed_run(factory, sid=6, name="F worse quality", engine_args={"tp": 2},
                                   base_tps=80.0, gsm8k=0.5)
    doc = (await http.get(
        "/api/agent/v1/comparison", params={"baseline": ids["A"], "attempts": str(worse)}
    )).json()
    (att,) = doc["attempts"]
    changes = {(c["metric"], c["role"]): (c["baseline_ok"],
        c["attempt_ok"]) for c in att["verdict_changes"]}
    assert changes[("gsm8k", "redline")] == (True, False)
    assert changes[("gsm8k", "quality_floor")] == (True, False)
    # Faster, but it no longer passes: best overall stays with a passing run.
    for key in ("deltas", "deltas_vs_previous"):
        rank = att[key]["headline"]["ranking_value"]
        assert rank["baseline"] < rank["attempt"]
        assert rank["improved"] is None and rank["pct"] is None
        points = att[key]["scenarios"][0]["levels"]
        assert all(metric["pct"] is None for p in points for metric in p["metrics"].values())
    assert doc["best"]["overall"]["run_id"] == ids["A"]


async def test_runs_that_measured_different_things_are_refused_unless_forced(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    other = await _seed_run(factory, sid=8, name="H long ctx", engine_args={"tp": 2},
                                   base_tps=30.0, params={"input_tokens": 32000,
                                       "output_tokens": 100})
    r = await http.get("/api/agent/v1/comparison", params={"baseline": ids["A"],
        "attempts": str(other)})
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["error"] == "not_comparable"
    codes = {(x["code"], x["field"]) for x in detail["reasons"]}
    assert ("module_params_differ", "input_tokens") in codes
    assert ("module_params_differ", "output_tokens") in codes

    forced = await http.get(
        "/api/agent/v1/comparison", params={"baseline": ids["A"], "attempts": str(other),
            "force": "true"}
    )
    assert forced.status_code == 200
    assert forced.json()["comparable"] is False and len(forced.json()["reasons"]) == 2

    running = await _seed_run(factory, sid=9, name="I running", engine_args={"tp": 2},
                                     base_tps=0, running=True)
    r = await http.get("/api/agent/v1/comparison", params={"baseline": ids["A"],
        "attempts": str(running)})
    assert r.status_code == 422
    assert r.json()["detail"]["reasons"][0]["code"] == "run_not_finished"

    same = await http.get("/api/agent/v1/comparison", params={"baseline": ids["A"],
        "attempts": str(ids["A"])})
    assert same.status_code == 422 and same.json()["detail"]["error"] == "baseline_is_an_attempt"


async def test_a_replay_is_a_scenario_with_metrics_instead_of_levels(stack):
    http, factory = stack
    async with factory() as session:
        (await session.get(Campaign, 1)).dataset_build_id = "20260830T145721Z"
        await session.commit()
    base = await _seed_run(factory, sid=11, name="R base", engine_args={"tp": 2},
                                  base_tps=50.0, replay_concurrency=8)
    tuned = await _seed_run(factory, sid=12, name="R fp8",
                                   engine_args={"tp": 2, "quantization": "fp8"},
                                   base_tps=60.0, replay_concurrency=8)
    doc = (await http.get(f"/api/agent/v1/runs/{base}")).json()
    replay = next(x for x in doc["results"]["scenarios"] if x["kind"] == "replay")
    assert replay["label"] == "replay" and replay["levels"] == []
    assert replay["input_tokens"] is None
    assert replay["summary"]["concurrency"] == 8
    assert replay["summary"]["request_output_tps"] == 25.0
    assert replay["metrics"]["score_card_norm"] == 200000.0
    # derived at harvest, so only in the flat metrics — still part of the scenario
    async with factory() as db:
        res = (await db.execute(select(Result).where(Result.run_id == base))).scalar_one()
        res.metrics = {**res.metrics, "replay.derived_card_norm": 7.0}
        await db.commit()
    doc = (await http.get(f"/api/agent/v1/runs/{base}")).json()
    replay = next(x for x in doc["results"]["scenarios"] if x["kind"] == "replay")
    assert replay["metrics"]["derived_card_norm"] == 7.0
    # a throughput scenario, not a quality suite: its floors are not quality floors
    assert [q["key"] for q in doc["results"]["quality"]] == ["opencompass"]
    module = next(m for m in doc["benchmark"]["modules"] if m["key"] == "replay")
    assert module["is_scenario"] is True and module["label"] == "replay"

    r = await http.get("/api/agent/v1/comparison", params={
        "baseline": base, "attempts": str(tuned), "format": "markdown"})
    assert r.status_code == 200, r.text
    cmp_doc = r.json()
    deltas = next(d for d in cmp_doc["attempts"][0]["deltas"]["scenarios"]
                  if d["key"] == "replay")
    assert deltas["levels"] == []
    assert deltas["best_level"]["total_tps_per_gpu"]["pct"] == 20.0
    assert deltas["metrics"]["score_card_norm"]["pct"] == 20.0
    assert deltas["metrics"]["score_card_norm"]["improved"] is True
    assert deltas["metrics"]["ttft_16k_32k_count"]["improved"] is None  # a count moves, neutrally
    assert "replay" not in {s["scenario"] for s in cmp_doc["series"]}
    table = cmp_doc["rendered"]["replay"]["replay"]
    assert "| score_card_norm |" in table and "+20.0% ✅" in table
    assert "ttft_ge_256k" not in table  # nobody landed in that bucket

    harder = await _seed_run(factory, sid=13, name="R c16", engine_args={"tp": 2},
                                    base_tps=60.0, replay_concurrency=16)
    r = await http.get("/api/agent/v1/comparison", params={
        "baseline": base, "attempts": str(harder)})
    assert r.status_code == 422
    reasons = r.json()["detail"]["reasons"]
    assert {(x["module"], x["field"]) for x in reasons} == {("replay", "concurrency")}


# ------------------------------------------------------------------ reports


async def test_report_handles_job_backed_runs_and_lost_history(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    base, opt = ids["A"], ids["C"]
    async with factory() as session:
        config = ConfigRecord(config_hash="report-config")
        session.add(config)
        await session.flush()
        run = await session.get(Run, opt)
        run.job = Job(config_id=config.id, benchmark_slug=SLUG, benchmark_pin=None)
        await session.commit()
    url = "/api/agent/v1/reports"
    created = await http.post(url, json={
        "baseline_run_id": base, "attempt_run_ids": [opt],
        "title": "Original", "markdown": "Saved text",
    })
    assert created.status_code == 201, created.text
    saved = created.json()
    detail = f"{url}/{saved['id']}"
    assert (await http.get(detail + "/compatibility")).json()["matches"]
    async with factory() as session:
        await session.delete(await session.get(Run, opt))
        await session.commit()
    check = await http.get(detail + "/compatibility")
    assert check.status_code == 200 and check.json()["matches"] is False
    assert check.json()["missing_run_id"] == opt
    assert (await http.get(detail)).json()["comparison"] == saved["comparison"]
    pair = {"current_baseline": base, "current_attempt": opt}
    assert (await http.get(url, params=pair)).json() == []
    assert (await http.get(detail + "/export.html")).status_code == 200


async def test_a_saved_report_freezes_the_comparison_and_serves_its_assets(stack, monkeypatch):
    http, factory = stack
    ids = await _seed_five(factory)
    png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode()
    r = await http.post("/api/agent/v1/reports", json={
        "title": "Optimizing GLM-5.2 on H100",
        "baseline_run_id": ids["A"], "attempt_run_ids": [ids["C"], ids["D"]],
        "markdown": "# Report\n\n![tps](output_tps.png)\n",
        "assets": [{"name": "output_tps.png", "content_type": "image/png", "data_base64": png}],
        "generator": {"agent": "claude-code", "model": "claude-opus-5"},
    })
    assert r.status_code == 201, r.text
    saved = r.json()
    assert saved["url"] == f"/reports/{saved['id']}" and saved["campaign_id"] == 1
    assert saved["comparable"] is True and saved["asset_names"] == ["output_tps.png"]
    assert saved["comparison"]["baseline"]["run_id"] == ids["A"]
    assert [a["run_id"] for a in saved["comparison"]["attempts"]] == [ids["C"], ids["D"]]
    assert saved["created_by_name"] == "admin"

    def must_not_rejudge(*args, **kwargs):
        pytest.fail("opening a saved report must not invoke the current judge")

    monkeypatch.setattr("app.agent.parts.evaluate_track", must_not_rejudge)
    listed = (await http.get("/api/agent/v1/reports", params={"campaign_id": 1})).json()
    assert [x["id"] for x in listed] == [saved["id"]]
    detail = (await http.get(f"/api/agent/v1/reports/{saved['id']}")).json()
    assert detail["comparison"] == saved["comparison"]
    assert detail["markdown"] == saved["markdown"]
    asset = await http.get(f"/api/agent/v1/reports/{saved['id']}/assets/output_tps.png")
    assert asset.status_code == 200 and asset.headers["content-type"] == "image/png"
    assert asset.content.startswith(b"\x89PNG")
    missing = await http.get(f"/api/agent/v1/reports/{saved['id']}/assets/nope.png")
    assert missing.status_code == 404


async def test_report_survives_machine_capacity_refresh(stack):
    from app.agent.comparison import comparison_digest
    from app.api.catalog_export import _matches_snapshot
    from app.db.models import AgentReport
    from app.schemas.agent import ComparisonDocument

    http, factory = stack
    ids = await _seed_five(factory)
    query = {"baseline": ids["A"], "attempts": f"{ids['C']},{ids['D']}"}
    path = "/api/agent/v1/comparison"
    original = (await http.get(path, params=query)).json()
    async with factory() as session:
        machine = await session.get(Node, 1)
        machine.gpu_count = 15
        await session.commit()

    current = (await http.get(path, params=query)).json()
    for run in [current["baseline"], *current["attempts"]]:
        assert run["environment"]["machine"]["gpu_count"] == 15
    assert current["snapshot_digest"] == original["snapshot_digest"]
    body = {
        "title": "Capacity refresh", "baseline_run_id": ids["A"],
        "attempt_run_ids": [ids["C"], ids["D"]], "markdown": "Report body",
        "comparison_digest": original["snapshot_digest"],
    }
    for suffix, expected in [("?dry_run=true", 200), ("", 201)]:
        response = await http.post(f"/api/agent/v1/reports{suffix}", json=body)
        assert response.status_code == expected, response.text

    # Existing reports carry the pre-fix digest. Export rehashes their frozen data.
    original["snapshot_digest"] = "0" * 64
    report = AgentReport(comparison=original)
    assert _matches_snapshot(report, current["snapshot_digest"])
    changed = ComparisonDocument.model_validate(current)
    changed.attempts[1].launch.cards += 1
    assert comparison_digest(changed) != current["snapshot_digest"]


async def test_comparison_digest_ignores_volatile_live_and_presentation_fields(stack, monkeypatch):
    from app.agent.comparison import comparison_digest
    from app.core.config import get_settings
    from app.schemas.agent import ComparisonDocument

    http, factory = stack
    ids = await _seed_five(factory)
    query = {"baseline": ids["A"], "attempts": f"{ids['C']},{ids['D']}"}
    original = (await http.get("/api/agent/v1/comparison", params=query)).json()
    digest = original["snapshot_digest"]

    # Live settings (LLMBench URL), Node row, and Campaign title can change
    # after measurement without invalidating an existing report.
    settings = get_settings()
    monkeypatch.setattr(settings, "llmbench_web_url", "https://renamed-bench.example.com")
    async with factory() as session:
        machine = await session.get(Node, 1)
        machine.name = "renamed-host"
        machine.gpu_count = 15
        machine.pool.cluster.driver = "k8s"
        campaign = await session.get(Campaign, 1)
        campaign.name = "Renamed Campaign"
        await session.commit()

    refreshed = (await http.get("/api/agent/v1/comparison", params=query)).json()
    assert refreshed["benchmark"]["llmbench"]["url"].startswith("https://renamed-bench.example.com")
    assert refreshed["baseline"]["environment"]["machine"]["name"] == "renamed-host"
    assert refreshed["baseline"]["launch"]["origin"]["campaign_name"] == "Renamed Campaign"
    assert refreshed["snapshot_digest"] == digest

    # Mutate every Tier 1 (live admin/metadata) and Tier 2 (display/rendered)
    # field on a document copy; the digest must stay identical.
    mutated = copy.deepcopy(original)
    mutated["links"]["self"] = "/api/agent/v1/comparison?changed=1"
    mutated["catalog"] = {
        "throughput": {"key": "throughput", "label": "Reworded", "unit": "tok/s", "help": "New"}
    }
    mutated["group"] = {
        "kind": "track", "slug": "demo-track", "name": "Original Title",
        "model_name": "m", "served_model_name": "m", "precision": "fp8",
        "gpu_type": "H800", "page_path": "/baseline-hub/tracks/demo-track",
    }
    mutated["benchmark"]["platform"]["extensions"] = {
        "track_slug": "demo-track", "template": "tpl-a",
        "reference": {"submission_id": 1}, "board_columns": [{"key": "a"}],
    }
    mutated["extensions"]["autoreport"] = {
        "bfcl_benchmarks": {"1": copy.deepcopy(mutated["benchmark"])}
    }
    mutated["baseline"]["launch"]["origin"]["extensions"] = {
        "submission_name": "base", "notes": "note-a", "submitted_by": "alice",
        "page_path": "/baseline-hub/1",
        "bfcl_report_ranking": {"metric": "tpm", "value": 10.0, "eligible": True, "columns": ["a"]},
    }
    base_doc = ComparisonDocument.model_validate(mutated)
    base_digest = comparison_digest(base_doc)

    drifted = copy.deepcopy(mutated)
    drifted["group"]["name"] = "Updated Title"
    drifted["group"]["page_path"] = "/tracks/demo-track"
    for bench in (
        drifted["benchmark"],
        drifted["extensions"]["autoreport"]["bfcl_benchmarks"]["1"],
    ):
        bench["llmbench"]["url"] = "https://other.example/benchmarks/x"
        bench["llmbench"]["submission_url"] = "https://other.example/submissions/x"
        bench["llmbench"]["config_hash_recorded"] = "deadbeef"
        bench["llmbench"]["drifted"] = True
        bench["llmbench"]["benchmark_id"] = 999
        for mod in bench["modules"]:
            mod["label"] = "Reformatted module label"
        bench["platform"]["gate_text"] = "Reworded SLO gate"
        bench["platform"]["max_run_minutes"] = 999
        bench["platform"]["extensions"]["board_columns"] = [{"key": "b"}]
        bench["platform"]["extensions"]["reference"] = {"submission_id": 42}
        bench["platform"]["extensions"]["template"] = "tpl-b"
    if drifted["best"]["overall"]:
        drifted["best"]["overall"]["label"] = "Different winner label"
    for row in drifted["best"]["per_scenario"]:
        row["label"] = "Different scenario winner label"
    for s in drifted["series"]:
        s["scenario_label"] = "Reworded series scenario"
        for line in s["lines"]:
            line["label"] = "Different line label"
    for run in [drifted["baseline"], *drifted["attempts"]]:
        run["label"] = "Different run label"
        run["environment"]["machine"] = {
            "name": "deleted", "gpu_type": "", "gpu_count": 0, "driver": "ssh_docker",
        }
        run["launch"]["rendered"]["engine_command"] = "sglang serve --reformatted"
        run["launch"]["rendered"]["serve_command"] = "sglang serve \\\n  --reformatted"
        run["launch"]["rendered"]["engine_flags"] = {"tp": "--tp-size"}
        run["launch"]["origin"]["campaign_name"] = "Other Campaign"
        orig_ext = run["launch"]["origin"]["extensions"]
        orig_ext["submission_name"] = "renamed"
        orig_ext["notes"] = "edited notes"
        orig_ext["submitted_by"] = "bob"
        orig_ext["page_path"] = "/other/1"
        if "bfcl_report_ranking" in orig_ext:
            orig_ext["bfcl_report_ranking"]["columns"] = ["b", "c"]
        run["results"]["links"] = {"self": "/other"}
        for sc in run["results"]["scenarios"]:
            sc["label"] = "Reformatted scenario label"
        for dk in ("deltas", "deltas_vs_previous"):
            if dk in run:
                for sc in run[dk]["scenarios"]:
                    sc["label"] = "Reformatted delta label"
    assert comparison_digest(ComparisonDocument.model_validate(drifted)) == base_digest

    # Substantive changes MUST still invalidate the digest.
    def changed_copy():
        return ComparisonDocument.model_validate(copy.deepcopy(mutated))

    c = changed_copy()
    c.benchmark.llmbench.config_hash_frozen = "changed-frozen"
    assert comparison_digest(c) != base_digest

    c = changed_copy()
    c.benchmark.platform.quality_floors = {"gpqa": 0.9}
    assert comparison_digest(c) != base_digest

    c = changed_copy()
    c.benchmark.platform.slo = {"ttft_ms": 500}
    assert comparison_digest(c) != base_digest

    c = changed_copy()
    c.baseline.launch.rendered.docker_command = "docker run different"
    assert comparison_digest(c) != base_digest

    c = changed_copy()
    c.baseline.environment.gpu_indices = [0, 1, 2, 3]
    assert comparison_digest(c) != base_digest

    c = changed_copy()
    c.baseline.launch.origin.extensions["bfcl_report_ranking"]["eligible"] = False
    assert comparison_digest(c) != base_digest

    c = changed_copy()
    c.attempts[0].results.headline.ranking_value = 999999.0
    assert comparison_digest(c) != base_digest


async def test_report_save_requires_matching_comparison_snapshot_when_provided(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    query = {"baseline": ids["A"], "attempts": str(ids["C"])}
    response = await http.get("/api/agent/v1/comparison", params=query)
    assert response.status_code == 200
    original = response.json()
    body = {
        "title": "Snapshot report", "baseline_run_id": ids["A"],
        "attempt_run_ids": [ids["C"]], "markdown": "Report body",
        "comparison_digest": original["snapshot_digest"],
    }
    response = await http.post("/api/agent/v1/reports?dry_run=true", json=body)
    assert response.status_code == 200, response.text
    async with factory() as session:
        result = (await session.execute(
            select(Result).where(Result.run_id == ids["C"]))).scalar_one()
        result.feasible = False
        await session.commit()
    for suffix in ("?dry_run=true", ""):
        response = await http.post(f"/api/agent/v1/reports{suffix}", json=body)
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["error"] == "comparison_snapshot_changed"
    refreshed = (await http.get("/api/agent/v1/comparison", params=query)).json()
    assert original["snapshot_digest"] != refreshed["snapshot_digest"]
    body["comparison_digest"] = refreshed["snapshot_digest"]
    saved = await http.post("/api/agent/v1/reports", json=body)
    assert saved.status_code == 201, saved.text
    assert saved.json()["comparison"] == refreshed


@pytest.mark.parametrize("comparison_flag", [{}, {"comparable": True}], ids=["default", "explicit"])
async def test_a_comparable_report_cannot_include_comparison_reasons(stack, comparison_flag):
    http, factory = stack
    ids = await _seed_five(factory)
    body = {
        "title": "Diagnostic", "baseline_run_id": ids["A"], "attempt_run_ids": [ids["C"]],
        "markdown": "Diagnostic comparison", **comparison_flag,
        "comparison_reasons": [{"code": "protocol_differs", "run_id": ids["C"]}],
    }
    refused = await http.post("/api/agent/v1/reports", json=body)
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["error"] == "unexpected_comparison_reasons"
    dry = await http.post("/api/agent/v1/reports?dry_run=true", json=body)
    assert dry.status_code == 422, dry.text
    assert (await http.get("/api/agent/v1/reports")).json() == []


async def test_a_writer_can_record_an_additional_comparability_check(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    reason = {"code": "protocol_differs", "run_id": ids["C"], "field": "revision"}
    body = {
        "title": "Diagnostic", "baseline_run_id": ids["A"], "attempt_run_ids": [ids["C"]],
        "markdown": "Diagnostic comparison", "comparable": False, "comparison_reasons": [reason],
    }
    dry = await http.post("/api/agent/v1/reports?dry_run=true", json=body)
    assert dry.status_code == 200 and dry.json()["comparable"] is False
    saved = await http.post("/api/agent/v1/reports", json=body)
    assert saved.status_code == 201, saved.text
    report = (await http.get(f"/api/agent/v1/reports/{saved.json()['id']}")).json()
    assert report["comparable"] is False
    assert report["comparison"]["comparable"] is False
    assert [r["code"] for r in report["comparison"]["reasons"]] == ["protocol_differs"]


async def test_a_report_over_incomparable_runs_must_say_so(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    other = await _seed_run(factory, sid=8, name="H long ctx", engine_args={"tp": 2},
                                   base_tps=30.0, params={"input_tokens": 32000})
    body = {
        "title": "t", "baseline_run_id": ids["A"], "attempt_run_ids": [other], "markdown": "x",
    }
    refused = await http.post("/api/agent/v1/reports", json=body)
    assert refused.status_code == 422 and refused.json()["detail"]["error"] == "not_comparable"
    allowed = await http.post("/api/agent/v1/reports", json={**body, "comparable": False})
    assert allowed.status_code == 201 and allowed.json()["comparable"] is False

    bad = await http.post("/api/agent/v1/reports", json={
        **body, "attempt_run_ids": [ids["C"]],
        "assets": [{"name": "x.png", "data_base64": "not base64!"}],
    })
    assert bad.status_code == 422 and bad.json()["detail"]["error"] == "bad_asset"


BLOCKED_REPORT = """# Optimizing GLM-5.2 on H100

```chart
type: summary
```

```table
type: summary
```

```chart
type: sweep
scenario: perf_guidellm_sweep
```

```table
type: diff
attempt: 2
```

```command
config: 2
```

```bash
echo a plain code block is not a block
```
"""


async def test_report_blocks_are_listed_checked_and_saved(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    listed = await http.get("/api/agent/v1/report-blocks", params={
        "baseline": ids["A"], "attempts": f"{ids['C']},{ids['D']}"})
    assert listed.status_code == 200, listed.text
    snippets = {b["markdown"] for b in listed.json()}
    assert "```chart\ntype: summary\n```" in snippets
    assert "```chart\ntype: sweep\nscenario: perf_guidellm_sweep\n```" in snippets
    assert "```table\ntype: diff\nattempt: 2\n```" in snippets
    assert "```command\nconfig: baseline\n```" in snippets
    assert not any("agentic" in x for x in snippets)  # no replay in this benchmark

    body = {"title": "t", "baseline_run_id": ids["A"],
            "attempt_run_ids": [ids["C"], ids["D"]], "markdown": BLOCKED_REPORT}
    dry = await http.post("/api/agent/v1/reports", params={"dry_run": "true"}, json=body)
    assert dry.status_code == 200 and dry.json() == {"ok": True, "blocks": 5, "comparable": True}
    assert (await http.get("/api/agent/v1/reports")).json() == []  # a dry run saves nothing

    wrong = BLOCKED_REPORT.replace("scenario: perf_guidellm_sweep", "scenario: nope") \
        .replace("attempt: 2", "attempt: 7").replace("type: summary\n```\n\n```table",
                                                    "type: pie\n```\n\n```table")
    bad = await http.post("/api/agent/v1/reports", json={**body, "markdown": wrong})
    assert bad.status_code == 422
    detail = bad.json()["detail"]
    assert detail["error"] == "bad_blocks"
    problems = [x["problem"] for x in detail["reasons"]]
    assert any("chart type must be one of" in x for x in problems)
    assert any("no scenario 'nope'" in x for x in problems)
    assert any("no attempt '7'" in x for x in problems)

    captioned = BLOCKED_REPORT + "\n**Figure 1. Throughput on 8 × H100.** Read it left to right.\n"
    bad = await http.post("/api/agent/v1/reports", json={**body, "markdown": captioned})
    assert bad.status_code == 422
    assert [x["block"] for x in bad.json()["detail"]["reasons"]] == ["caption"]
    zh_caption = BLOCKED_REPORT + "\n**图 2 · 吞吐随并发的变化。**\n"
    bad = await http.post("/api/agent/v1/reports", json={**body, "markdown": zh_caption})
    assert bad.status_code == 422

    labels = await http.post("/api/agent/v1/reports", json={**body, "labels": ["only one"]})
    assert labels.status_code == 422 and labels.json()["detail"]["error"] == "bad_labels"

    en = await http.post("/api/agent/v1/reports", json={
        **body, "labels": ["Baseline", "mem", "mem + fp8 kv"]})
    assert en.status_code == 201, en.text
    en = en.json()
    assert en["lang"] == "en" and en["labels"] == ["Baseline", "mem", "mem + fp8 kv"]
    zh = await http.post("/api/agent/v1/reports", json={
        **body, "title": "在 H100 上优化 GLM-5.2", "lang": "zh", "translation_of": en["id"]})
    assert zh.status_code == 201, zh.text
    zh = zh.json()
    assert zh["translation_of"] == en["id"]
    assert [(x["id"], x["lang"]) for x in zh["translations"]] == [
        (en["id"], "en"), (zh["id"], "zh")]
    again = await http.post("/api/agent/v1/reports", json={
        **body, "lang": "zh", "translation_of": zh["id"]})
    assert again.status_code == 409 and again.json()["detail"]["error"] == "language_exists"
    other_runs = await http.post("/api/agent/v1/reports", json={
        **body, "attempt_run_ids": [ids["C"]], "lang": "zh", "translation_of": en["id"]})
    assert other_runs.status_code == 422

    detail = (await http.get(f"/api/agent/v1/reports/{en['id']}")).json()
    assert [x["lang"] for x in detail["translations"]] == ["en", "zh"]


async def test_a_report_may_name_its_scenarios(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    body = {"title": "t", "baseline_run_id": ids["A"],
            "attempt_run_ids": [ids["C"], ids["D"]], "markdown": BLOCKED_REPORT}
    named = {"perf_guidellm_sweep": {
        "name": "Agent long-context", "description": "One call carrying a long task context."}}
    saved = await http.post("/api/agent/v1/reports", json={**body, "scenario_labels": named})
    assert saved.status_code == 201, saved.text
    assert saved.json()["scenario_labels"] == named

    unknown = await http.post("/api/agent/v1/reports", json={
        **body, "scenario_labels": {"not_a_scenario": {"name": "x"}}})
    assert unknown.status_code == 422
    assert unknown.json()["detail"]["error"] == "bad_scenario_labels"


async def test_a_report_exports_as_one_self_contained_html_file(stack, tmp_path, monkeypatch):
    from app.agent import export

    http, factory = stack
    ids = await _seed_five(factory)
    body = {"title": "Optimizing GLM-5.2 on H100", "baseline_run_id": ids["A"],
            "attempt_run_ids": [ids["C"], ids["D"]],
            "markdown": BLOCKED_REPORT + "\n</script><script>alert(1)</script>\n",
            "assets": [{"name": "a.png", "data_base64": base64.b64encode(b"png").decode()}]}
    en = (await http.post("/api/agent/v1/reports", json=body)).json()
    zh = (await http.post("/api/agent/v1/reports", json={
        **body, "title": "中文标题", "lang": "zh", "translation_of": en["id"]})).json()

    monkeypatch.setattr(export, "RENDERER", tmp_path / "missing.js")
    r = await http.get(f"/api/agent/v1/reports/{en['id']}/export.html")
    assert r.status_code == 503 and r.json()["detail"]["error"] == "renderer_not_built"

    bundle = tmp_path / "report-renderer.js"
    bundle.write_text("var AutotuneReport={mountStandalone:function(){}};", encoding="utf-8")
    monkeypatch.setattr(export, "RENDERER", bundle)
    r = await http.get(f"/api/agent/v1/reports/{zh['id']}/export.html", params={"download": "true"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert "attachment" in r.headers["content-disposition"]
    html = r.text
    assert '<html lang="zh-CN">' in html and "<title>中文标题</title>" in html
    assert "var AutotuneReport=" in html  # the renderer rides inside
    assert "data:image/png;base64," in html  # assets inlined
    # the agent's text cannot close the data element and run script of its own
    assert "</script><script>alert(1)" not in html
    data = html.split('id="autotune-report-data">', 1)[1].split("</script>", 1)[0]
    payload = json.loads(data.replace("<\\/", "</"))
    assert payload["initial"] == "zh"
    assert [x["lang"] for x in payload["reports"]] == ["en", "zh"]
    assert payload["reports"][0]["comparison"]["baseline"]["run_id"] == ids["A"]


async def test_a_report_downloads_as_a_zip_of_its_sources(stack, tmp_path, monkeypatch):
    import io
    import zipfile

    from app.agent import export

    http, factory = stack
    ids = await _seed_five(factory)
    body = {"title": "Optimizing GLM-5.2 on H100", "baseline_run_id": ids["A"],
            "attempt_run_ids": [ids["C"], ids["D"]], "markdown": BLOCKED_REPORT,
            "labels": ["Prod", "Tuned", "Tuned 2"],
            "assets": [{"name": "a.png", "data_base64": base64.b64encode(b"png").decode()}]}
    en = (await http.post("/api/agent/v1/reports", json=body)).json()
    zh = (await http.post("/api/agent/v1/reports", json={
        **body, "title": "中文标题", "lang": "zh", "translation_of": en["id"]})).json()
    bundle = tmp_path / "report-renderer.js"
    bundle.write_text("var AutotuneReport={mountStandalone:function(){}};", encoding="utf-8")
    monkeypatch.setattr(export, "RENDERER", bundle)

    r = await http.get(f"/api/agent/v1/reports/{zh['id']}/bundle.zip")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert "attachment" in r.headers["content-disposition"]
    z = zipfile.ZipFile(io.BytesIO(r.content))
    root = z.namelist()[0].split("/")[0]
    names = {n.split("/", 1)[1] for n in z.namelist()}
    assert names == {"README.md", "report.json", "report.en.md", "report.zh.md",
                     "comparison.json", "a.png", "report.html", "report-renderer.js"}
    manifest = json.loads(z.read(f"{root}/report.json"))
    assert manifest["initial"] == "zh"
    assert [(x["lang"], x["markdown"], x["comparison"]) for x in manifest["reports"]] == [
        ("en", "report.en.md", "comparison.json"), ("zh", "report.zh.md", "comparison.json")]
    assert manifest["reports"][0]["labels"] == ["Prod", "Tuned", "Tuned 2"]
    assert z.read(f"{root}/report.en.md").decode() == BLOCKED_REPORT
    assert json.loads(z.read(f"{root}/comparison.json"))["baseline"]["run_id"] == ids["A"]
    assert z.read(f"{root}/a.png") == b"png"

    # without a built renderer the sources still download
    monkeypatch.setattr(export, "RENDERER", tmp_path / "missing.js")
    z = zipfile.ZipFile(io.BytesIO(
        (await http.get(f"/api/agent/v1/reports/{en['id']}/bundle.zip")).content))
    assert not any(n.endswith(("report.html", "report-renderer.js")) for n in z.namelist())
    assert (await http.get("/api/agent/v1/reports/9999/bundle.zip")).status_code == 404


def test_the_committed_renderer_bundle_is_there():
    """The export inlines frontend/src/report built by `npm run build:report`."""
    from app.agent import export

    assert export.RENDERER.is_file(), "run `npm run build:report` in frontend/ and commit it"
    assert "mountStandalone" in export.RENDERER.read_text(encoding="utf-8")


async def test_the_entry_point_lists_where_everything_is(stack):
    http, _ = stack
    index = (await http.get("/api/agent/v1/")).json()
    assert index["kind"] == "agent_api"
    assert index["links"]["campaigns"] == "/api/agent/v1/campaigns"
    assert set(index["legacy_links"]) == {"campaigns", "campaign"}
    assert index["links"]["run"] == "/api/agent/v1/runs/{run_id}"


def test_the_fixture_payload_is_what_the_harvest_would_freeze():
    raw = _raw(50.0)
    reports = module_reports(copy.deepcopy(raw))
    assert [r["module"] for r in reports] == [SWEEP, "opencompass"]
    assert reports[0]["params"]["input_tokens"] == 8000




def test_a_flag_stored_as_text_is_not_a_change():
    from app.agent.comparison import _dict_diff

    diff = _dict_diff({"tp": 2, "mem_fraction_static": 0.9, "fp8": True, "x": "a"},
                      {"tp": "2", "mem_fraction_static": "0.90", "fp8": "true", "x": "b"})
    assert diff["changed"] == {"x": {"from": "a", "to": "b"}}


async def test_the_agent_api_is_off_unless_enabled(stack):
    http, _ = stack
    del app.dependency_overrides[agent_api._enabled]
    assert (await http.get("/api/agent/v1/reports")).status_code == 404


async def test_bfcl_report_separates_accuracy_from_telemetry_and_compares_protocols(stack):
    from app.evaluation.benchmark_spec import BFCLSpec
    from app.mocks.llmbench_mock import _bfcl_metrics

    http, factory = stack
    baseline = await _seed_run(factory, sid=1, name="base", engine_args={"tp": 2},
                               base_tps=50, baseline=True)
    attempt = await _seed_run(factory, sid=2, name="try", engine_args={"tp": 2}, base_tps=55)
    async with factory() as session:
        campaign = await session.get(Campaign, 1)
        campaign.objective = {
            "target_metric": "bfcl_v4.passed_cases_per_hour", "redlines": [{
                "metric": "bfcl_v4/accuracy[overall]", "op": ">=",
                "relative_to": "production", "value": -0.1,
            }],
        }
        for rid, count in ((baseline, 20), (attempt, 40)):
            params = BFCLSpec(cases_per_category=count).model_dump()
            raw = {"status": "done", "passed": True, "runs": [{
                "module_name": "bfcl_v4", "status": "done", "passed": True,
                "params_json": params, "metrics_json": _bfcl_metrics(1, params),
            }]}
            result = (await session.execute(
                select(Result).where(Result.run_id == rid))).scalar_one()
            result.constraints = [-0.01]
            result.raw = raw
            result.metrics = _flatten_metrics(raw)
        await session.commit()
    response = await http.get(f"/api/agent/v1/runs/{baseline}/results")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["scenarios"][0]["kind"] == "bfcl"
    assert result["scenarios"][0]["best_level"]["case_concurrency"] == 2
    assert set(result["quality"][0]["scores"]) == {
        "accuracy", "accuracy_simple_python", "accuracy_multiple", "accuracy_parallel",
        "accuracy_irrelevance", "accuracy_multi_turn_base",
    }
    assert "bfcl_v4.ttft_coverage" not in result["headline"]["quality"]
    floor = next(v for v in result["verdicts"] if v["role"] == "quality_floor")
    assert round(floor["min"], 4) == 0.7
    assert floor["ok"] is True
    response = await http.get("/api/agent/v1/comparison", params={
        "baseline": baseline, "attempts": str(attempt),
    })
    assert response.status_code == 422, response.text
    assert "cases_per_category" in response.text


@pytest.mark.parametrize("variant", [
    "fixed", "minimize", "scan", "different_objective", "same_threshold",
    "max_total_seconds", "max_generation_tokens",
    "infeasible_attempt", "none_feasible", "different_protocol", "different_hash",
    "stale", "missing_module", "different_gate", "track_direction", "track_eligibility",
])
async def test_independent_bfcl_comparison_uses_configured_objective(stack, variant, monkeypatch):
    http, factory = stack
    baseline = await _seed_run(factory, sid=1, name="base", engine_args={"tp": 4},
                               base_tps=50, baseline=True)
    attempt = await _seed_run(factory, sid=2, name="try", engine_args={"tp": 2}, base_tps=55)
    ranking_metric = "bfcl_v4/total_tpm_per_gpu"
    if variant in {"stale", "track_direction", "track_eligibility"}:
        from app.agent.overlay import RunOverlay

        def track_overlay(session, run, campaign):
            stale = variant == "stale" and run.id == attempt
            eligible = variant != "track_eligibility" or run.id == baseline
            return RunOverlay(ranking_metric=ranking_metric, origin={
                "track_evaluation": {
                    "stale_benchmark": stale,
                    "direction": "minimize" if variant == "track_direction" else "maximize",
                    "eligible": not stale and eligible,
                },
            })

        monkeypatch.setattr("app.plugins.run_overlay", track_overlay)
    async with factory() as session:
        campaign = await session.get(Campaign, 1)
        campaign.objective = {
            "target_metric": ranking_metric,
            "direction": "minimize" if variant == "minimize" else "maximize",
        }
        if variant == "different_objective":
            campaign.verify_benchmark_slug = campaign.benchmark_slug
            campaign.verify_objective = {"target_metric": ranking_metric, "direction": "minimize"}
            candidate = await session.get(Candidate, attempt)
            candidate.kind = "verification"
        for rid, tpm in ((baseline, 12000), (attempt, 9000)):
            params = {"concurrency": 2 if rid == baseline or variant == "scan" else 8}
            if variant == "same_threshold":
                params["min_cache_usage_coverage"] = 0.0 if rid == baseline else 0
            if rid == attempt and variant == "scan":
                params["concurrency_grid"] = [1, 4]
            if variant == "max_total_seconds":
                params["concurrency_grid"] = [1, 4]
                if rid == baseline:
                    params["max_total_seconds"] = 300
            if variant == "max_generation_tokens" and rid == attempt:
                params["max_generation_tokens"] = 512
            if variant == "different_protocol":
                params["case_selection"] = "head" if rid == baseline else "tail"
            raw = {"status": "done", "passed": True, "runs": [{
                "module_name": "bfcl_v4", "status": "done", "passed": True,
                "params_json": params, "metrics_json": {"total_tpm": tpm},
            }]}
            result = (await session.execute(
                select(Result).where(Result.run_id == rid))).scalar_one()
            if variant == "missing_module" and rid == attempt:
                raw["runs"] = []
            if variant == "different_gate" and rid == attempt:
                raw["runs"][0]["metric_configs_json"] = [
                    {"key": "uptime", "role": "redline", "min_val": 0.99},
                ]
            if variant == "different_hash":
                raw["benchmark_config_hash"] = "hash1" if rid == baseline else "hash2"
            if variant == "none_feasible" or (rid == attempt and variant == "infeasible_attempt"):
                result.feasible = False
            result.raw = raw
            result.metrics = _flatten_metrics(raw)
        await session.commit()

    response = await http.get("/api/agent/v1/comparison", params={
        "baseline": baseline, "attempts": str(attempt),
    })
    if variant == "scan":
        assert response.status_code == 422, response.text
        assert "concurrency_grid" in response.text
        forced = await http.get("/api/agent/v1/comparison", params={
            "baseline": baseline, "attempts": str(attempt), "force": True,
        })
        assert forced.status_code == 200, forced.text
        assert forced.json()["best"]["overall"] is None
        row = forced.json()["attempts"][0]
        for changes in (row["deltas"], row["deltas_vs_previous"]):
            assert "ranking_value" not in changes["headline"]
            speed = changes["scenarios"][0]["metrics"]["total_tpm"]
            assert (speed["baseline"], speed["attempt"]) == (12000, 9000)
            assert speed["improved"] is None and speed["pct"] is None
    elif variant in ("stale", "missing_module", "different_gate"):
        assert response.status_code == 422, response.text
        code = {"stale": "bfcl_stale_benchmark", "missing_module": "bfcl_module_differs",
                "different_gate": "bfcl_gate_differs"}[variant]
        assert code in {r["code"] for r in response.json()["detail"]["reasons"]}
    elif variant in ("max_total_seconds", "max_generation_tokens"):
        assert response.status_code == 422, response.text
        reasons = response.json()["detail"]["reasons"]
        assert [(r["code"], r["field"], r["baseline"], r["attempt"]) for r in reasons] == [
            ("module_params_differ", variant, 300, None) if variant == "max_total_seconds"
            else ("module_params_differ", variant, None, 512)
        ]
    elif variant == "different_objective":
        assert response.status_code == 422, response.text
        assert "ranking_objective_differs" in response.text
    elif variant in ("different_protocol", "different_hash"):
        assert response.status_code == 422, response.text
        field = "case_selection" if variant == "different_protocol" else "config_hash_frozen"
        assert field in response.text
    else:
        assert response.status_code == 200, response.text
        doc = response.json()
        assert doc["baseline"]["results"]["headline"]["ranking_value"] == 3000
        if variant == "none_feasible":
            assert doc["best"]["overall"] is None
        else:
            preferred = baseline if variant in (
                "minimize", "infeasible_attempt", "track_direction", "track_eligibility",
            ) else attempt
            assert doc["best"]["overall"]["run_id"] == preferred
            assert doc["best"]["overall"]["by"] == ranking_metric
            assert doc["best"]["overall"]["value"] == (3000 if preferred == baseline else 4500)
        ranking_delta = doc["attempts"][0]["deltas"]["headline"]["ranking_value"]
        if variant in ("infeasible_attempt", "none_feasible", "track_eligibility"):
            assert ranking_delta["improved"] is None and ranking_delta["pct"] is None
        else:
            assert ranking_delta["improved"] is (variant not in ("minimize", "track_direction"))
        snapshots = doc["extensions"]["autoreport"]["bfcl_benchmarks"]
        assert set(snapshots) == {str(baseline), str(attempt)}


async def test_verify_report_resolves_an_absolute_bfcl_accuracy_floor(stack):
    http, factory = stack
    rid = await _seed_run(factory, sid=1, name="verify", engine_args={}, base_tps=50)
    async with factory() as session:
        campaign = await session.get(Campaign, 1)
        campaign.verify_benchmark_slug = "bfcl-verify"
        campaign.verify_max_run_minutes = 75
        campaign.verify_objective = {"target_metric": "bfcl_v4.total_tpm", "redlines": [
            {"metric": "bfcl_v4/accuracy[overall]", "op": ">=", "value": 0.9}]}
        run = await session.get(Run, rid)
        candidate = await session.get(Candidate, run.candidate_id)
        candidate.kind = "verification"
        result = (await session.execute(select(Result).where(Result.run_id == rid))).scalar_one()
        result.raw = {"runs": [{"module_name": "bfcl_v4", "metrics_json": {"accuracy": 0.71}}]}
        result.metrics = _flatten_metrics(result.raw)
        await session.commit()
    response = await http.get(f"/api/agent/v1/runs/{rid}/results")
    assert response.status_code == 200, response.text
    floors = [v for v in response.json()["verdicts"] if v["role"] == "quality_floor"]
    assert floors == [{"module": "bfcl_v4", "metric": "accuracy[overall]", "min": 0.9,
                       "actual": 0.71, "max": None, "role": "quality_floor", "ok": False}]
    benchmark = await http.get(f"/api/agent/v1/runs/{rid}/benchmark")
    assert benchmark.status_code == 200, benchmark.text
    assert benchmark.json()["llmbench"]["slug"] == "bfcl-verify"
    assert benchmark.json()["platform"]["ranking_metric"] == "bfcl_v4.total_tpm"
    assert benchmark.json()["platform"]["max_run_minutes"] == 75

async def test_job_report_uses_the_actual_recipe_and_pinned_objective(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    async with factory() as s:
        s.add(Workspace(id=8, owner_id=1))
        for n, name in enumerate(("A", "B", "C"), start=1):
            model = "other" if n == 3 else "glm-5.2"
            run = await s.get(Run, ids[name])
            run.candidate_id = run.campaign_id = None
            run.launch_command = "env: [{name: PRIVATE, value: unrelated-value}]"
            run.job = Job(
                id=n, benchmark_slug=SLUG, model_path="/weights/model", final=n == 2,
                workspace_id=8 if n == 2 else None,
                benchmark_pin={
                    "benchmark_id": 17, "benchmark_hash": "abcd1234", "target_revision": 2,
                    "evaluation": {"objective": {
                        "metric": f"{SWEEP}.output_tps", "direction": "maximize",
                    }},
                },
                config=ConfigRecord(
                    id=n, config_hash=f"cfg-{n}", gpu_type="H800", engine="vllm",
                    recipe={
                        "engine": "vllm",
                        "values": {
                            "model": {"name": model, "gpus": 2},
                            "image": {"repository": "example/vllm", "tag": "v1"},
                            "extraArgs": [
                                "--tensor-parallel-size=2", f"--max-num-seqs={n}",
                                "--api-key=unrelated-value", "--token=unrelated-value",
                            ],
                            "env": [{"name": "PRIVATE", "value": "unrelated-value"}],
                        },
                    },
                ),
            )
        await s.commit()
    path = "/api/agent/v1"
    doc = (await http.get(f"{path}/runs/{ids['B']}")).json()
    launch = doc["launch"]
    assert launch["config"]["engine"] == "vllm"
    assert launch["config"]["served_model_name"] == "glm-5.2"
    assert launch["config"]["engine_args"]["max_num_seqs"] == 2
    assert launch["config"]["service_port"] == 28200
    assert launch["config"]["image"] == "example/vllm:v1"
    assert "vllm serve /weights/model" in launch["rendered"]["serve_command"]
    assert "unrelated-value" not in json.dumps(doc)
    assert launch["cards"] == 2
    assert not launch["rendered"]["docker_command"]
    assert launch["origin"]["source"] == "workspace_job"
    assert launch["origin"]["extensions"]["workspace_id"] == 8
    assert launch["origin"]["extensions"]["job_id"] == 2
    assert launch["origin"]["extensions"]["config_id"] == 2
    assert launch["origin"]["extensions"]["final"] is True
    assert doc["benchmark"]["llmbench"]["benchmark_id"] == 17
    assert doc["benchmark"]["platform"]["ranking_metric"] == f"{SWEEP}.output_tps"
    pair = {"baseline": ids["A"], "attempts": ids["B"]}
    valid = await http.get(f"{path}/comparison", params=pair)
    assert valid.status_code == 200
    invalid = await http.get(f"{path}/comparison", params={**pair, "attempts": ids["C"]})
    assert invalid.status_code == 422
    assert [r["code"] for r in invalid.json()["detail"]["reasons"]] == ["model_differs"]

    async with factory() as s:
        job = await s.get(Job, 2)
        job.benchmark_pin = {
            "evaluation": {"objective": {
                "metric": f"{SWEEP}.output_tps", "direction": "minimize",
            }},
        }
        await s.commit()
    conflict = await http.get(f"{path}/comparison", params=pair)
    assert conflict.status_code == 422
    assert conflict.json()["detail"]["reasons"][0]["code"] == "ranking_objective_differs"
    diagnostic = (await http.get(f"{path}/comparison", params={**pair, "force": True})).json()
    assert diagnostic["best"]["overall"] is None
    assert "ranking_value" not in diagnostic["attempts"][0]["deltas"]["headline"]


async def test_report_counts_grouped_workers_and_keeps_legacy_jobs_inspectable(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    async with factory() as session:
        for i, name in enumerate(("A", "B", "C")):
            run = await session.get(Run, ids[name])
            run.candidate_id = run.campaign_id = None
            values = {
                "model": {"gpus": 2},
                "lws": {"enabled": True, "size": 4},
                "extraArgs": ["--tensor-parallel-size=2"],
            }
            run.job = Job(
                benchmark_slug=SLUG,
                model_path="/data/revisions/test-model" if i == 0 else "",
                config=ConfigRecord(
                    config_hash=f"legacy-{i}",
                    recipe={"engine": "vllm", "values": values if i != 1 else None},
                ),
            )
        await session.commit()

    launch = (await http.get(f"/api/agent/v1/runs/{ids['A']}/launch")).json()
    assert launch["origin"]["source"] == "job"
    assert launch["config"]["served_model_name"] == "test-model"
    assert launch["cards"] == 8
    old = (await http.get(f"/api/agent/v1/runs/{ids['B']}")).json()
    assert old["launch"]["config"]["engine"] == "unknown"
    assert old["launch"]["rendered"]["engine_command"] == ""
    result = await http.get("/api/agent/v1/comparison", params={
        "baseline": ids["B"], "attempts": ids["C"], "force": True,
    })
    assert result.status_code == 200
    assert "model_unknown" in {item["code"] for item in result.json()["reasons"]}
    assert result.json()["best"]["overall"] is None


async def _seed_workspace_pair(factory, *, split=False, standalone=False):
    from app.evaluation.benchmark_pin import workspace_pin

    benchmark = {"id": SLUG, "benchmark_hash": "abc12345", "benchmark_id": 31}
    doc = {
        "benchmark": benchmark,
        "objective": {"metric": f"{SWEEP}.output_tps", "direction": "maximize"},
        "quality": [{"task": "opencompass.gsm8k", "floor": 0.92}],
        "model": {"served_name": "from-target"},
    }
    if split:
        doc["final_benchmark"] = {**benchmark, "id": "verify", "benchmark_id": 32}
        doc["quality"][0]["floor"] = 0.99
    speeds = (50, 60, 45) if standalone else (50, 60)
    track = None if standalone else "v1"
    for sid, speed in enumerate(speeds, 1):
        await _seed_run(factory, sid=sid, name=str(sid), engine_args={}, base_tps=speed)
    async with factory() as s:
        ws = Workspace(id=8, owner_id=1, target_id=7, target_revision=1, track_revision_id=track)
        if standalone:
            ws.search = {"start": "1"}
        s.add_all([ws, Target(id=7, latest_revision=2),
                   TargetRevision(target_id=7, revision=1, document=doc),
                   TargetRevision(target_id=7, revision=2, document={
                       **doc, "objective": {**doc["objective"], "direction": "minimize"},
                   })])
        for i in range(1, len(speeds) + 1):
            rid = 100 + i
            run = await s.get(Run, rid)
            run.candidate_id = run.campaign_id = None
            final = not standalone and i == 2
            bench = doc["final_benchmark"] if split and final else benchmark
            run.benchmark_slug = bench["id"]
            run.job = Job(
                id=i, workspace_id=8, final=final, status="done", benchmark_slug=bench["id"],
                benchmark_hash=bench["benchmark_hash"],
                benchmark_pin=workspace_pin(ws, {**doc, "track_revision": track},
                                            bench, "validation", final=final),
                config=ConfigRecord(id=i, config_hash=f"ws-{i}", recipe={
                    "engine": "vllm", "values": {
                        "model": {"gpus": 2}, "extraArgs": ["--tensor-parallel-size=2"],
                    },
                }),
            )
            result = await s.scalar(select(Result).where(Result.run_id == rid))
            result.raw = {**result.raw, "benchmark_id": bench["benchmark_id"]}
            result.config_id = i
            result.benchmark_hash = bench["benchmark_hash"]
        await s.commit()
    return {"baseline": 101, "attempts": 102}


async def test_workspace_report_uses_exact_revision_and_keeps_saved_copy(stack):
    http, factory = stack
    query = await _seed_workspace_pair(factory)
    path = "/api/agent/v1"
    response = await http.get(f"{path}/comparison", params=query)
    assert response.status_code == 200, response.text
    doc = response.json()
    metric = f"{SWEEP}.output_tps"
    assert doc["benchmark"]["platform"]["ranking_metric"] == metric
    assert doc["best"]["overall"]["run_id"] == 102
    assert doc["best"]["overall"]["passed_only"]
    attempt = doc["attempts"][0]
    assert attempt["results"]["headline"]["ranking_metric"] == metric
    assert attempt["results"]["headline"]["ranking_value"] == doc["best"]["overall"]["value"]
    assert attempt["deltas"]["headline"]["ranking_value"]["pct"] == pytest.approx(20)
    saved = await http.post(f"{path}/reports", json={
        "baseline_run_id": 101, "attempt_run_ids": [102], "title": "Validation",
        "markdown": "Validation report", "comparison_digest": doc["snapshot_digest"],
    })
    assert saved.status_code == 201, saved.text
    async with factory() as s:
        old = await s.scalar(select(TargetRevision).where(TargetRevision.revision == 1))
        await s.delete(old)
        assert "evaluation" not in (await s.get(Job, 2)).benchmark_pin
        await s.commit()
    assert (await http.get(f"{path}/comparison", params=query)).status_code == 422
    original = await http.get(f"{path}/reports/{saved.json()['id']}")
    assert original.status_code == 200
    assert original.json()["comparison"] == doc


@pytest.mark.parametrize("change", [
    "missing_revision", "latest", "track", "hash", "result_hash", "missing_hash", "id",
    "config", "dataset", "slug", "incomplete", "measurement_only", "direction", "rules",
    "missing_target", "wrong_revision", "digest", "failed_raw", "no_pin", "null_rules",
])
async def test_unproven_workspace_rankings_are_diagnostics_only(stack, change):
    http, factory = stack
    pair = await _seed_workspace_pair(factory)
    async with factory() as s:
        job = await s.get(Job, 2)
        result = await s.scalar(select(Result).where(Result.run_id == 102))
        rev = await s.scalar(select(TargetRevision).where(TargetRevision.revision == 1))
        if change == "missing_revision":
            await s.delete(rev)
        elif change == "missing_target":
            await s.delete(await s.get(Target, 7))
        elif change == "wrong_revision":
            job.benchmark_pin = {**job.benchmark_pin, "target_revision": 2}
        elif change == "digest":
            rev.document = {**rev.document, "benchmark": {
                **rev.document["benchmark"], "benchmark_digest": "a",
            }}
            job.benchmark_pin = {**job.benchmark_pin, "benchmark_digest": "a"}
            result.raw = {**result.raw, "benchmark_digest": "b"}
        elif change == "failed_raw":
            result.raw = {**result.raw, "status": "rejected"}
        elif change == "no_pin":
            job.benchmark_pin = None
        elif change == "null_rules":
            job.benchmark_pin = {**job.benchmark_pin, "evaluation": None}
        elif change == "latest":
            job.benchmark_pin = {**job.benchmark_pin, "target_revision": 0}
        elif change == "track":
            job.benchmark_pin = {**job.benchmark_pin, "track_revision": "v2"}
        elif change == "hash":
            job.benchmark_pin = {**job.benchmark_pin, "benchmark_hash": "other"}
        elif change == "result_hash":
            result.benchmark_hash = "other"
        elif change == "missing_hash":
            result.raw = {**result.raw, "benchmark_config_hash": ""}
            result.benchmark_hash = ""
        elif change == "id":
            result.raw = {**result.raw, "benchmark_id": 99}
        elif change == "config":
            result.config_id = 1
        elif change == "dataset":
            job.dataset = "held-out"
        elif change == "slug":
            job.benchmark_slug = "other"
        elif change == "incomplete":
            job.benchmark_pin = {**job.benchmark_pin, "evaluation": {}}
        elif change == "measurement_only":
            job.benchmark_pin = {**job.benchmark_pin, "measurement_only": True}
        elif change == "direction":
            rev.document = {**rev.document, "objective": {"metric": f"{SWEEP}.output_tps"}}
        elif change == "rules":
            rev.document = {**rev.document, "quality": [{"task": "x", "floor": "bad"}]}
        await s.commit()
    path = "/api/agent/v1"
    run = await http.get(f"{path}/runs/102")
    assert run.status_code == 200
    assert run.json()["results"]["headline"]["ranking_value"] is None
    refused = await http.get(f"{path}/comparison", params=pair)
    assert refused.status_code == 422
    assert "ranking_objective_unknown" in {r["code"] for r in refused.json()["detail"]["reasons"]}
    forced = await http.get(f"{path}/comparison", params={**pair, "force": True})
    assert forced.status_code == 200
    assert forced.json()["best"] == {"overall": None, "per_scenario": []}
    assert "ranking_value" not in forced.json()["attempts"][0]["deltas"]["headline"]


async def test_workspace_report_uses_final_only_quality_and_real_benchmark(stack):
    http, factory = stack
    await _seed_workspace_pair(factory, split=True)
    for rid, expected in ((101, True), (102, False)):
        response = await http.get(f"/api/agent/v1/runs/{rid}/results")
        assert response.status_code == 200
        assert response.json()["headline"]["ranking_metric"] == f"{SWEEP}.output_tps"
        assert response.json()["feasible"] is expected


async def test_workspace_report_has_no_winner_if_every_config_failed(stack):
    http, factory = stack
    pair = await _seed_workspace_pair(factory)
    async with factory() as s:
        rev = await s.scalar(select(TargetRevision).where(TargetRevision.revision == 1))
        rev.document = {**rev.document, "quality": [{"task": "opencompass.gsm8k", "floor": 1.0}]}
        await s.commit()
    doc = (await http.get("/api/agent/v1/comparison", params=pair)).json()
    assert doc["comparable"]
    assert doc["baseline"]["results"]["feasible"] is False
    assert doc["best"] == {"overall": None, "per_scenario": []}


@pytest.mark.parametrize("pinned", [False, True])
async def test_workspace_reports_reject_distinct_evidence_behind_the_same_slug(stack, pinned):
    http, factory = stack
    pair = await _seed_workspace_pair(factory)
    async with factory() as s:
        s.add(Workspace(id=9, owner_id=1, target_id=7, target_revision=2, track_revision_id="v2"))
        first = await s.scalar(select(TargetRevision).where(TargetRevision.revision == 1))
        second = await s.scalar(select(TargetRevision).where(TargetRevision.revision == 2))
        second.document = {**first.document, "benchmark": {
            **first.document["benchmark"], "benchmark_hash": "new-hash",
        }}
        job = await s.get(Job, 2)
        job.workspace_id, job.benchmark_hash = 9, "new-hash"
        job.benchmark_pin = {**job.benchmark_pin, "target_revision": 2,
                             "track_revision": "v2", "benchmark_hash": job.benchmark_hash}
        result = await s.scalar(select(Result).where(Result.run_id == 102))
        result.benchmark_hash = job.benchmark_hash
        result.raw = {**result.raw, "benchmark_config_hash": job.benchmark_hash}
        if pinned:
            for job_id in (1, 2):
                row = await s.get(Job, job_id)
                row.benchmark_pin = {
                    **row.benchmark_pin, "measurement_only": True,
                    "evaluation": {"objective": first.document["objective"]},
                }
        await s.commit()
    diagnostic = await http.get("/api/agent/v1/comparison", params={**pair, "force": True})
    assert diagnostic.status_code == 200
    doc = diagnostic.json()
    assert [r["code"] for r in doc["reasons"]] == ["benchmark_differs"]
    assert doc["best"]["overall"] is None


def test_job_report_can_use_a_separate_plugin_launch_description():
    from app.agent.loader import RunBundle
    from app.agent.overlay import RunOverlay
    from app.agent.parts import launch_part
    from app.control.launch_config import LaunchConfig

    run = Run(id=9, job_id=7, launch_command="raw job manifest")
    extra = RunOverlay(launch=LaunchConfig(engine="vllm"), launch_command="safe description")
    bundle = RunBundle(run, None, None, None, None, overlay=extra)
    assert launch_part(bundle).rendered.docker_command == "safe description"
    extra.launch_command = run.launch_command
    assert not launch_part(bundle).rendered.docker_command
    extra.launch_command = ""
    assert not launch_part(bundle).rendered.docker_command


@pytest.mark.parametrize("change,code", [
    ("unit", "ranking_unit_differs"),
    ("dataset_build_id", "dataset_differs"),
    ("dataset_sha256", "dataset_differs"),
    ("dataset", "dataset_differs"),
])
async def test_workspace_job_comparison_uses_frozen_dataset_and_unit(stack, change, code):
    http, factory = stack
    pair = await _seed_workspace_pair(factory)
    async with factory() as db:
        for i in (1, 2):
            job = await db.get(Job, i)
            objective = {"metric": f"{SWEEP}.output_tps", "direction": "minimize", "unit": "tok/s"}
            if change == "unit" and i == 2:
                objective["unit"] = "tok/min"
            pin = {**job.benchmark_pin, "evaluation": {"objective": objective}}
            if change == "dataset_sha256":
                pin["dataset_sha256"] = str(i) * 64
            if change == "dataset_build_id":
                result = await db.scalar(select(Result).where(Result.run_id == 100 + i))
                result.raw = {**result.raw, "dataset_build_id": f"build-{i}"}
            if change == "dataset":
                job.dataset = pin["dataset"] = str(i)
            job.benchmark_pin = pin
        await db.commit()
    path = "/api/agent/v1/comparison"
    conflict = await http.get(path, params=pair)
    assert conflict.status_code == 422
    assert conflict.json()["detail"]["reasons"][0]["code"] == code
    forced = (await http.get(path, params={**pair, "force": True})).json()
    assert forced["best"]["overall"] is None
    result = forced["attempts"][0]["deltas"]["comparison"]
    assert result["reason"] and result["gain"] is result["ratio"] is None
    if change == "dataset_build_id":
        assert forced["benchmark"]["llmbench"]["dataset_build_id"] == "build-1"


async def test_agent_directional_gain_preserves_signed_movement_and_zero_start_reason(stack):
    http, factory = stack
    pair = await _seed_workspace_pair(factory)
    async with factory() as db:
        for i in (1, 2):
            job = await db.get(Job, i)
            job.benchmark_pin = {**job.benchmark_pin, "evaluation": {"objective": {
                "metric": f"{SWEEP}.output_tps", "direction": "minimize", "unit": "tok/s",
            }}}
        await db.commit()
    path = "/api/agent/v1/comparison"
    result = (await http.get(path, params=pair)).json()
    changes = result["attempts"][0]["deltas"]
    assert changes["headline"]["ranking_value"]["pct"] == 20
    assert changes["comparison"] == {
        "direction": "minimize", "unit": "tok/s", "gain": pytest.approx(-0.2),
        "ratio": pytest.approx(1 / 1.2), "reason": "",
    }
    async with factory() as db:
        old = await db.scalar(select(Result).where(Result.run_id == 101))
        old.raw = {**old.raw, **_raw(0)}
        old.metrics = _flatten_metrics(old.raw)
        await db.commit()
    result = (await http.get(path, params=pair)).json()
    changes = result["attempts"][0]["deltas"]
    assert result["comparable"] and changes["comparison"]["reason"] == "Invalid reference value"
    assert changes["comparison"]["gain"] is changes["headline"]["ranking_value"]["pct"] is None


async def test_standalone_workspace_and_report_use_same_selected_instance_and_reference(stack):
    http, factory = stack
    await _seed_workspace_pair(factory, standalone=True)
    key = f"{SWEEP}#2"
    metric = f"{key}/output_tpm"
    async with factory() as db:
        rev = await db.scalar(select(TargetRevision).where(TargetRevision.revision == 1))
        rev.document = {**rev.document, "objective": {"metric": metric, "direction": "maximize"}}
        for rid, speed in ((101, 80), (102, 75), (103, 100)):
            result = await db.scalar(select(Result).where(Result.run_id == rid))
            second, quality = result.raw["runs"]
            first = _raw(speed)["runs"][0]  # The first sweep would pick a different winner.
            second.update(order_index=1, params_json={**SWEEP_PARAMS, "search_mode": "grid",
                                                     "slo_max_ttft_ms": 500})
            for c in (1, 2, 4, 8):
                point = second["metrics_json"][f"c{c}"]
                point["output_tps_mean"] = point["output_tps"]
            quality["order_index"] = 2
            result.raw = {**result.raw, "runs": [first, second, quality]}
            result.metrics = _flatten_metrics(result.raw)
        await db.commit()

    report = await http.get("/api/agent/v1/comparison?baseline=101&attempts=102,103")
    assert report.status_code == 200, report.text
    doc = report.json()
    assert doc["best"]["overall"]["run_id"] == 102
    runs = [doc["baseline"], *doc["attempts"]]
    path = "/api/v1/workspaces/8"
    summaries = (await http.get(f"{path}/results")).json()["items"]
    compared = (await http.get(f"{path}/compare?jobs=1,2,3")).json()["jobs"]
    jobs = {j["id"]: j for j in (await http.get(f"{path}/jobs")).json()["items"]}
    for i, (value, gain) in enumerate(((10800, 0), (12960, 0.2), (9720, -0.1))):
        head = runs[i]["results"]["headline"]
        assert head["ranking_metric"] == metric and head["ranking_value"] == value
        row = next(r for r in summaries if r["config"]["id"] == str(i + 1))
        assert row["decisions"][0]["selected"][key]["concurrency"] == 4
        obj = row["objective"]
        assert obj["mean"] == compared[i]["objective_value"] == value
        assert jobs[str(i + 1)]["objective"] == {"metric": metric, "value": value}
        assert obj["gain"] == compared[i]["comparison"]["gain"] == pytest.approx(gain)
        if i:
            assert runs[i]["deltas"]["comparison"] == compared[i]["comparison"]
            assert obj["unit"] == compared[i]["comparison"]["unit"] == "token/min"
    assert runs[2]["deltas_vs_previous"]["comparison"]["gain"] == pytest.approx(-0.25)


async def test_forced_comparison_explains_each_pair_without_publishing_a_gain(stack):
    http, factory = stack
    for i, limit in enumerate((500, 700, 700, 500), 1):
        await _seed_run(factory, sid=i, name=str(i), engine_args={}, base_tps=50 + i,
                        params={"slo_max_ttft_ms": limit})
    doc = (await http.get(
        "/api/agent/v1/comparison?baseline=101&attempts=102,103,104&force=true"
    )).json()
    assert not doc["comparable"] and doc["best"]["overall"] is None
    for attempt in doc["attempts"]:
        for field in ("deltas", "deltas_vs_previous"):
            comp = attempt[field]["comparison"]
            assert comp["gain"] is comp["ratio"] is None and comp["reason"]
            conflict = attempt["run_id"] != (104 if field == "deltas" else 103)
            assert ("slo_max_ttft_ms" in comp["reason"]) is conflict
