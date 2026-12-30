"""Agent API: the parts, documents and comparison an LLM writes a report from.

Seeds one track with five submissions — A (baseline), B, C, D, E — each a
run of its hidden campaign with an LLMBench result and a harvested
measurement. A report picks A as baseline and C and D as attempts; B and E
must not appear anywhere in that comparison.
"""

import base64
import copy
import json
from itertools import count

import httpx
import pytest
import pytest_asyncio
from app.core.auth import create_token
from app.db.base import get_async_session
from app.db.models import Campaign, Candidate, Cluster, Node, Pool, Result, Run, User
from app.evaluation.llmbench import _flatten_metrics, module_reports
from app.main import app
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from autotune_hub.benchmark_binding import Binding
from autotune_hub.models import BaselineMeasurement, BaselineSubmission, BaselineTrack
from tests.db import create_all

_counter = count()

IMAGE = "registry.corp.example.com/inference/sglang:v0.5.15-cu129"
SWEEP = "perf_guidellm_sweep"
SLUG = "bh-glm-h100"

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


REPLAY_PARAMS = {
    "concurrency": 8, "max_samples": 200, "dataset_source": "auto",
    "dataset_profile": "qwen36-autotune-triggered", "judge_enable": False,
}


def _replay_run(base_tps: float, *, concurrency: int = 8) -> dict:
    """A traffic replay: flat metrics, one concurrency, no levels. Each run
    replays its own pin file of the same build, as LLMBench does."""
    tpm = base_tps * 1000
    return {
        "module_name": "replay_tencent", "status": "done", "passed": True, "score": tpm,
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
        pool = Pool(id=1, name="h100-pool", cluster_id=cl.id, gpu_type="H100")
        s.add(pool)
        await s.flush()
        s.add(Node(id=1, name="gpu-5", pool_id=pool.id, host="10.0.0.5", gpu_count=8))
        s.add(BaselineTrack(
            id=1, slug="glm-h100", name="GLM · H100", status="open", model_name="GLM-5.2",
            served_model_name="glm-5.2", model_path="/mnt/models/GLM-5.2", precision="fp8",
            gpu_type="H100", images=[{"engine": "sglang", "image": IMAGE}],
            slo={"ttft_ms": 60000, "ttft_percentile": "p50", "min_request_output_tps": 15},
            template="sweep-quality-v1", benchmark_slug=SLUG, benchmark_id=64,
            benchmark_config_hash="abc12345", quality_floors={"opencompass.gsm8k": 0.9},
            ranking_metric=f"{SWEEP}.output_tpm_card_norm", reference={"measurement_id": 1},
        ))
        await s.commit()
        token = create_token(await s.get(User, 1))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        yield http, factory

    app.dependency_overrides.clear()
    await engine.dispose()


async def _seed_submission(
    factory, *, sid: int, name: str, engine_args: dict, base_tps: float,
    notes: str = "", supersedes: int | None = None, failed: bool = False,
    running: bool = False, params: dict | None = None, extra_env: dict | None = None,
    gsm8k: float = 0.93, replay_concurrency: int | None = None, machines: int = 1,
) -> int:
    """One submission = hidden campaign + candidate + run (+ result + measurement)."""
    run_id = 100 + sid
    async with factory() as s:
        s.add(Campaign(
            id=sid, owner_id=1, name=f"bh:{name}", engine="sglang", image=IMAGE,
            model_path="/mnt/models/GLM-5.2", served_model_name="glm-5.2",
            search_space={"base": engine_args}, benchmark_slug=SLUG,
            objective={"target_metric": f"{SWEEP}.output_tpm_card_norm"},
        ))
        s.add(Candidate(id=run_id, campaign_id=sid, config=engine_args, config_hash=f"h{sid}"))
        status = "launching" if running else ("failed" if failed else "succeeded")
        s.add(Run(
            id=run_id, campaign_id=sid, candidate_id=run_id, node_id=1, pool_id=1, status=status,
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
        s.add(BaselineSubmission(
            id=sid, name=name, served_model_name="glm-5.2", model_path="/mnt/models/GLM-5.2",
            engine="sglang", image=IMAGE, engine_args=engine_args, extra_env=extra_env or {},
            gpu_type="H100", gpu_count=2, benchmark_slug=SLUG, status="measured",
            campaign_id=sid, machine_name="gpu-5", track_id=1, supersedes_id=supersedes,
            created_by=1, created_by_name="admin", notes=notes,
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
            s.add(BaselineMeasurement(
                id=sid, submission_id=sid, campaign_id=sid, run_id=run_id, track_id=1,
                name=name, served_model_name="glm-5.2", engine="sglang", image=IMAGE,
                engine_args=engine_args, extra_env=extra_env or {}, gpu_type="H100",
                gpu_count=2, machine_count=machines, machine_name="gpu-5", benchmark_slug=SLUG,
                benchmark_config_hash="abc12345", target_metric=f"{SWEEP}.output_tpm_card_norm",
                dataset_build_id="20260830T145721Z" if replay_concurrency is not None else "",
                metrics=metrics, score=1.4,
                    objective_value=metrics[f"{SWEEP}.output_tpm_card_norm"],
                feasible=True, passed=raw["passed"], module_reports=module_reports(raw),
                env_snapshot={"engine_version": "0.5.15"}, engine_version="0.5.15",
            ))
        await s.commit()
    return run_id


async def _seed_five(factory) -> dict[str, int]:
    """A baseline, C and D, and the B and E a report leaves out."""
    return {
        "A": await _seed_submission(factory, sid=1, name="A default", engine_args={"tp": 2},
                                    base_tps=50.0, notes="cookbook default"),
        "B": await _seed_submission(factory, sid=2, name="B ignored", engine_args={"tp": 2,
            "chunked_prefill_size": 4096},
                                    base_tps=55.0),
        "C": await _seed_submission(factory, sid=3, name="C mem", engine_args={"tp": 2,
            "mem_fraction_static": 0.85},
                                    base_tps=60.0, notes="raise mem fraction", supersedes=1),
        "D": await _seed_submission(factory, sid=4, name="D kv fp8",
                                    engine_args={"tp": 2, "mem_fraction_static": 0.85,
                                        "kv_cache_dtype": "fp8_e4m3"},
                                    base_tps=75.0, notes="plus fp8 kv cache", supersedes=3,
                                    extra_env={"SGLANG_X": "1"}, gsm8k=0.95),
        "E": await _seed_submission(factory, sid=5, name="E ignored", engine_args={"tp": 4},
                                    base_tps=90.0, machines=2),
    }


# ------------------------------------------------------------------ run + parts


async def test_the_run_document_embeds_the_parts_unchanged(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    a = ids["A"]
    doc = (await http.get(f"/api/agent/v1/runs/{a}")).json()
    assert doc["kind"] == "run" and doc["schema_version"] == 1
    assert doc["group"] == {"kind": "track", "slug": "glm-h100", **{
        k: doc["group"][k] for k in doc["group"] if k not in ("kind", "slug")
    }}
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
    assert cfg["extra_env"] == {"SGLANG_X": "1"} and cfg["gpu_type"] == "H100"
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
    hub = origin["extensions"]
    assert origin["source"] == "baseline_hub" and hub["submission_id"] == 4
    assert hub["notes"] == "plus fp8 kv cache" and hub["supersedes_submission_id"] == 3
    assert hub["submitted_by"] == "admin"
    # What the model-catalog export records as this config's origin.
    assert hub["catalog_tool"] == "baseline-hub" and hub["page_path"] == "/baseline-hub/4"


async def test_environment_lifts_what_the_probe_recorded_and_nothing_else(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    env = (await http.get(f"/api/agent/v1/runs/{ids['A']}/environment")).json()
    assert env["machine"] == {"name": "gpu-5", "gpu_type": "H100", "gpu_count": 8,
        "driver": "ssh_docker"}
    assert env["engine_version"] == "0.5.15" and env["cuda_version"] == "12.9"
    assert env["image_digest"] == "sha256:feed" and env["gpu_indices"] == [0, 1]
    assert env["snapshot"]["gpu_name"] == "NVIDIA H100"


async def test_benchmark_keeps_frozen_params_and_the_platform_overlay_apart(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    bench = (await http.get(f"/api/agent/v1/runs/{ids['A']}/benchmark")).json()
    assert bench["llmbench"]["slug"] == SLUG and bench["llmbench"]["benchmark_id"] == 64
    assert bench["llmbench"]["config_hash_frozen"] == "abc12345"
    assert bench["llmbench"]["drifted"] is False
    sweep, quality = bench["modules"]
    assert sweep["key"] == SWEEP and sweep["is_scenario"] and sweep["label"] == "8k + 1k"
    assert sweep["params"]["concurrencies"] == "1,2,4,8"
    assert {c["key"]: c["role"] for c in sweep["metric_configs"]} == {
        "uptime": "redline", "ttft_p99_ms": "redline", "output_tps": "score",
    }
    assert quality["key"] == "opencompass" and not quality["is_scenario"]
    platform = bench["platform"]
    assert platform["extensions"]["track_slug"] == "glm-h100"
    assert platform["ranking_metric"] == f"{SWEEP}.output_tpm_card_norm"
    assert platform["gate_text"] == "TTFT p50 ≤ 60000 ms, ≥ 15 tok/s per request"
    assert platform["quality_floors"] == {"opencompass.gsm8k": 0.9}


async def test_report_uses_measured_cluster_size_even_if_config_omits_parallelism(stack):
    http, factory = stack
    run_id = await _seed_submission(factory, sid=9, name="two nodes", engine_args={},
                                    base_tps=50, machines=2)
    doc = (await http.get(f"/api/agent/v1/runs/{run_id}")).json()
    assert doc["launch"]["cards"] == 4
    results = doc["results"]
    assert results["headline"]["total_tpm_card_norm"] == 200 * 60 * 8 / 4
    assert results["scenarios"][0]["best_level"]["total_tps_per_gpu"] == 50


async def test_results_come_at_four_resolutions(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    res = (await http.get(f"/api/agent/v1/runs/{ids['A']}/results")).json()
    assert res["status"] == "measured" and res["passed"] is True
    head = res["headline"]
    assert head["ranking_metric"] == f"{SWEEP}.output_tpm_card_norm"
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
    failed = await _seed_submission(factory, sid=6, name="F crash", engine_args={"tp": 1},
                                    base_tps=0, failed=True)
    res = (await http.get(f"/api/agent/v1/runs/{failed}/results")).json()
    assert res["status"] == "failed" and res["scenarios"] == []
    assert res["failure"]["failure_class"] == "engine_crash"
    assert res["failure"]["error"] == "CUDA out of memory"
    assert res["failure"]["log"].endswith(f"/runs/{failed}/log")

    running = await _seed_submission(factory, sid=7, name="G running", engine_args={"tp": 1},
                                     base_tps=0, running=True)
    r = await http.get(f"/api/agent/v1/runs/{running}/results")
    assert r.status_code == 409
    assert r.json()["detail"]["error"] == "run_not_finished"
    assert r.json()["detail"]["wait"] is True

    assert (await http.get("/api/agent/v1/runs/999")).status_code == 404


# ------------------------------------------------------------------ tracks


async def test_the_track_document_names_every_run_a_comparison_can_pick(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    listed = (await http.get("/api/agent/v1/tracks")).json()
    assert [t["slug"] for t in listed] == ["glm-h100"]
    assert listed[0]["run_count"] == 5 and listed[0]["measured_count"] == 5

    doc = (await http.get("/api/agent/v1/tracks/glm-h100")).json()
    assert doc["kind"] == "track" and doc["reference_run_id"] == ids["A"]
    rows = {r["name"]: r for r in doc["runs"]}
    assert set(rows) == {"A default", "B ignored", "C mem", "D kv fp8", "E ignored"}
    assert rows["C mem"]["run_id"] == ids["C"] and rows["C mem"]["submission_id"] == 3
    assert rows["C mem"]["supersedes_submission_id"] == 1
    assert rows["C mem"]["notes"] == "raise mem fraction"
    assert rows["A default"]["is_reference"] is True
    assert rows["E ignored"]["cards"] == 4
    d_value = rows["D kv fp8"]["headline"]["ranking_value"]
    assert d_value > rows["A default"]["headline"]["ranking_value"]
    # The track's benchmark is the frozen document, with no run attached.
    assert doc["benchmark"]["run_id"] is None
    assert doc["benchmark"]["modules"][0]["params"]["input_tokens"] == 8000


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
    assert doc["baseline"]["run_id"] == ids["A"] and doc["baseline"]["label"] == "A default"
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
    assert d["diff_vs_previous"]["extra_env"]["added"] == {"SGLANG_X": "1"}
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
    assert [line["label"] for line in tps["lines"]] == ["A default", "C mem", "D kv fp8"]
    assert tps["lines"][0]["points"][0] == [1.0, 45.0]
    ttft = next(s for s in doc["series"] if s["metric"] == "ttft_p50_ms")
    assert ttft["better"] == "lower" and ttft["unit"] == "ms"
    assert doc["catalog"]["output_tpm_card_norm"]["better"] == "higher"
    assert doc["catalog"]["ttft_p50_ms"]["unit"] == "ms"
    assert doc["rendered"] is None


async def test_submission_selectors_and_markdown_rendering(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    r = await http.get(
        "/api/agent/v1/comparison",
        params={"baseline": "submission:1", "attempts": "s3,submission:4", "format": "markdown"},
    )
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["baseline"]["run_id"] == ids["A"]
    rendered = doc["rendered"]
    assert rendered["headline"].startswith("| Config | Engine | Cards |")
    assert "A default (baseline)" in rendered["headline"] and "+50.0% ✅" in rendered["headline"]
    assert SWEEP in rendered["scenarios"]
    assert "output_tps" in rendered["levels"][SWEEP]
    assert "| 1 | 45.0 | 54.0 | 67.5 |" in rendered["levels"][SWEEP]["output_tps"]
    assert "--mem-fraction-static" in rendered["diffs"][str(ids["C"])]
    # what a person runs, not how the platform ran it
    launch = rendered["launch"][str(ids["A"])]
    assert launch.startswith("```bash\nsglang serve \\\n  --model-path /mnt/models/GLM-5.2")
    assert "--tp-size 2" in launch and "docker" not in launch
    summary = rendered["summary"]
    assert summary.startswith("|  | A default | C mem | D kv fp8 |")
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
    failed = await _seed_submission(factory, sid=6, name="F crash", engine_args={"tp": 1},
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
    # gsm8k 0.5 is under the benchmark's own 0.6 redline AND the track's 0.9 floor.
    worse = await _seed_submission(factory, sid=6, name="F worse quality", engine_args={"tp": 2},
                                   base_tps=80.0, gsm8k=0.5)
    doc = (await http.get(
        "/api/agent/v1/comparison", params={"baseline": ids["A"], "attempts": str(worse)}
    )).json()
    (att,) = doc["attempts"]
    changes = {(c["metric"], c["role"]): (c["baseline_ok"],
        c["attempt_ok"]) for c in att["verdict_changes"]}
    assert changes[("gsm8k", "redline")] == (True, False)
    assert changes[("gsm8k", "quality_floor")] == (True, False)
    # Keep both readings, without claiming a ranking gain for a disqualified run.
    delta = att["deltas"]["headline"]["ranking_value"]
    assert delta["attempt"] > delta["baseline"]
    assert delta["pct"] is None and delta["improved"] is None
    assert doc["best"]["overall"]["run_id"] == ids["A"]


async def test_runs_that_measured_different_things_are_refused_unless_forced(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    other = await _seed_submission(factory, sid=8, name="H long ctx", engine_args={"tp": 2},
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

    running = await _seed_submission(factory, sid=9, name="I running", engine_args={"tp": 2},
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
    base = await _seed_submission(factory, sid=11, name="R base", engine_args={"tp": 2},
                                  base_tps=50.0, replay_concurrency=8)
    tuned = await _seed_submission(factory, sid=12, name="R fp8",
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
        m = await db.get(BaselineMeasurement, 11)
        res = (await db.execute(select(Result).where(Result.run_id == base))).scalar_one()
        res.metrics = {**res.metrics, "replay_tencent.derived_card_norm": 7.0}
        m.metrics = res.metrics
        await db.commit()
    doc = (await http.get(f"/api/agent/v1/runs/{base}")).json()
    replay = next(x for x in doc["results"]["scenarios"] if x["kind"] == "replay")
    assert replay["metrics"]["derived_card_norm"] == 7.0
    # a throughput scenario, not a quality suite: its floors are not quality floors
    assert [q["key"] for q in doc["results"]["quality"]] == ["opencompass"]
    module = next(m for m in doc["benchmark"]["modules"] if m["key"] == "replay_tencent")
    assert module["is_scenario"] is True and module["label"] == "replay"

    r = await http.get("/api/agent/v1/comparison", params={
        "baseline": base, "attempts": str(tuned), "format": "markdown"})
    assert r.status_code == 200, r.text
    cmp_doc = r.json()
    deltas = next(d for d in cmp_doc["attempts"][0]["deltas"]["scenarios"]
                  if d["key"] == "replay_tencent")
    assert deltas["levels"] == []
    assert deltas["best_level"]["total_tps_per_gpu"]["pct"] == 20.0
    assert deltas["metrics"]["score_card_norm"]["pct"] == 20.0
    assert deltas["metrics"]["score_card_norm"]["improved"] is True
    assert deltas["metrics"]["ttft_16k_32k_count"]["improved"] is None  # a count moves, neutrally
    assert "replay_tencent" not in {s["scenario"] for s in cmp_doc["series"]}
    table = cmp_doc["rendered"]["replay"]["replay_tencent"]
    assert "| score_card_norm |" in table and "+20.0% ✅" in table
    assert "ttft_ge_256k" not in table  # nobody landed in that bucket

    harder = await _seed_submission(factory, sid=13, name="R c16", engine_args={"tp": 2},
                                    base_tps=60.0, replay_concurrency=16)
    r = await http.get("/api/agent/v1/comparison", params={
        "baseline": base, "attempts": str(harder)})
    assert r.status_code == 422
    reasons = r.json()["detail"]["reasons"]
    assert {(x["module"], x["field"]) for x in reasons} == {("replay_tencent", "concurrency")}


# ------------------------------------------------------------------ reports


async def test_a_saved_report_freezes_the_comparison_and_serves_its_assets(stack):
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
    assert saved["url"] == f"/reports/{saved['id']}" and saved["group"]["slug"] == "glm-h100"
    assert saved["comparable"] is True and saved["asset_names"] == ["output_tps.png"]
    assert saved["comparison"]["baseline"]["run_id"] == ids["A"]
    assert [a["run_id"] for a in saved["comparison"]["attempts"]] == [ids["C"], ids["D"]]
    assert saved["created_by_name"] == "admin"

    listed = (await http.get("/api/agent/v1/reports", params={"track": "glm-h100"})).json()
    assert [x["id"] for x in listed] == [saved["id"]]
    detail = (await http.get(f"/api/agent/v1/reports/{saved['id']}")).json()
    assert detail["markdown"].startswith("# Report")
    asset = await http.get(f"/api/agent/v1/reports/{saved['id']}/assets/output_tps.png")
    assert asset.status_code == 200 and asset.headers["content-type"] == "image/png"
    assert asset.content.startswith(b"\x89PNG")
    missing = await http.get(f"/api/agent/v1/reports/{saved['id']}/assets/nope.png")
    assert missing.status_code == 404


@pytest.mark.parametrize("change", ["reference", "threshold", "batch"])
async def test_historical_report_keeps_provenance_but_cannot_publish_after_revision(stack, change):
    http, factory = stack
    ids = await _seed_five(factory)
    async with factory() as session:
        m = await session.get(BaselineMeasurement, 3)
        m.source = {"track_revision": "measured", "workspace": {
            "id": 17, "track_revision": "tuned", "start_config_id": 22,
        }}
        m.config_id = 23
        await session.commit()
    url = "/api/agent/v1/reports"
    saved = (await http.post(url, json={
        "baseline_run_id": ids["A"], "attempt_run_ids": [ids["C"]],
        "title": "Test revision", "markdown": "Frozen report",
    })).json()
    provenance = saved["comparison"]["attempts"][0]["launch"]["origin"]["extensions"][
        "track_evaluation"
    ]
    assert provenance["scoring_revision"] and provenance["measurement_revision"] == "measured"
    assert provenance["workspace_id"] == 17 and provenance["tuning_revision"] == "tuned"
    assert provenance["reference_measurement_id"] == 1
    assert provenance["measurement_id"] == 3 and provenance["config_id"] == 23
    assert provenance["start_config_id"] == 22 and provenance["points"][SWEEP] == "c4"
    assert provenance["evaluation_version"] == 1
    detail = f"{url}/{saved['id']}"
    pair = {"current_baseline": ids["A"], "current_attempt": ids["C"]}
    assert (await http.get(detail + "/compatibility")).json()["matches"]
    assert len((await http.get(url, params=pair)).json()) == 1
    async with factory() as session:
        track = await session.get(BaselineTrack, 1)
        if change == "reference":
            track.reference = {"measurement_id": 2}
        elif change == "batch":
            track.measurement_batch = 1
        else:
            track.quality_floors = {"opencompass.gsm8k": 0.89}
        await session.commit()
    status = (await http.get(detail + "/compatibility")).json()
    assert not status["matches"] and status["saved_revision"] != status["current_revision"]
    assert status["saved_reference"] == 1
    assert status["current_reference"] == (2 if change == "reference" else 1)
    assert not (await http.get(url, params=pair)).json()
    assert (await http.get(detail)).json()["comparison"] == saved["comparison"]
    assert len((await http.get(url)).json()) == 1
    if change == "batch":
        body = {
            "baseline_run_id": ids["A"], "attempt_run_ids": [ids["C"]],
            "title": "Archived batch", "markdown": "Diagnostic report",
        }
        assert (await http.post(url, json=body)).status_code == 422
        diagnostic = await http.post(url, json={**body, "comparable": False})
        assert diagnostic.is_success, diagnostic.text
        archived = diagnostic.json()
        assert not archived["comparable"]
        evidence = archived["comparison"]["baseline"]["launch"]["origin"]["extensions"]
        assert evidence["track_evaluation"]["scoring_revision"] is None
        check = await http.get(f"{url}/{archived['id']}/compatibility")
        assert check.json()["matches"] is False


async def test_a_report_over_incomparable_runs_must_say_so(stack):
    http, factory = stack
    ids = await _seed_five(factory)
    other = await _seed_submission(factory, sid=8, name="H long ctx", engine_args={"tp": 2},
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
    assert (await http.get("/api/agent/v1/tracks")).status_code == 200


def test_the_fixture_payload_is_what_the_harvest_would_freeze():
    raw = _raw(50.0)
    reports = module_reports(copy.deepcopy(raw))
    assert [r["module"] for r in reports] == [SWEEP, "opencompass"]
    assert reports[0]["params"]["input_tokens"] == 8000


async def test_a_scenario_the_raw_payload_lacks_is_rebuilt_from_the_harvested_metrics(stack):
    """A measurement can carry a scenario its run's raw LLMBench payload never had
    (a row completed from another run's sweep). The results part follows the
    harvest: the scenario appears, with its levels rebuilt from the flat metrics."""
    http, factory = stack
    run_id = await _seed_submission(factory, sid=1, name="A default", engine_args={"tp": 2},
                                    base_tps=50.0)
    async with factory() as s:
        m = (await s.execute(
            select(BaselineMeasurement).where(BaselineMeasurement.run_id == run_id)
        )).scalar_one()
        second = copy.deepcopy(m.module_reports[0])
        second["module"] = f"{SWEEP}#2"
        second["params"] = {
            **second.get("params", {}), "input_tokens": 50000, "output_tokens": 1500,
        }
        extra = {f"{SWEEP}#2.total_tpm_card_norm": 9000.0, f"{SWEEP}#2.reported_concurrency": 2}
        for c, tps in ((1, 10.0), (2, 18.0)):
            extra[f"{SWEEP}#2.c{c}.output_tps"] = tps
            extra[f"{SWEEP}#2.c{c}.ttft_p50_ms"] = 900.0 * c
            extra[f"{SWEEP}#2.c{c}.meets_slo"] = 1.0
        m.metrics = {**m.metrics, **extra}
        m.module_reports = [*m.module_reports, second]
        await s.commit()
    res = (await http.get(f"/api/agent/v1/runs/{run_id}/results")).json()
    keys = [sc["key"] for sc in res["scenarios"]]
    assert keys == [SWEEP, f"{SWEEP}#2"]
    rebuilt = res["scenarios"][1]
    assert rebuilt["label"] == "50k + 1.5k"
    assert [lv["concurrency"] for lv in rebuilt["levels"]] == [1, 2]
    assert rebuilt["levels"][1]["metrics"]["output_tps"] == 18.0
    # The old representative had no matching per-level total or uptime evidence.
    assert f"{SWEEP}#2.total_tpm_card_norm" not in res["metrics"]
    assert not rebuilt["best_level"]
    assert rebuilt["summary"]["selection_status"] == "insufficient_evidence"
    # The raw payload is untouched: still the one sweep LLMBench actually ran.
    raw = (await http.get(f"/api/agent/v1/runs/{run_id}/results/raw")).json()
    assert [r["module_name"] for r in raw["runs"]] == ["perf_guidellm_sweep", "opencompass"]



@pytest.mark.parametrize("batch, measured, wrong_slug", [
    (0, 0, False), (1, 1, False), (1, 0, False), (0, 1, False), (1, 1, True),
])
async def test_bfcl_board_and_agent_share_measurement_identity(stack, batch, measured, wrong_slug):
    http, factory = stack
    for sid in (1, 2):
        await _seed_submission(
            factory, sid=sid, name=f"BFCL {sid}", engine_args={"tp": 2}, base_tps=50.0,
        )
    async with factory() as session:
        track = await session.get(BaselineTrack, 1)
        track.benchmark_managed = True
        track.ranking_metric = "bfcl_v4.total_tpm"
        track.quality_floors = {}
        track.measurement_batch = batch
        for sid, tpm in ((1, 10000), (2, 12000)):
            row = await session.get(BaselineMeasurement, sid)
            row.source = {"measurement_batch": measured} if measured else {}
            if wrong_slug:
                row.benchmark_slug = "unrelated"
            row.target_metric = track.ranking_metric
            row.metrics = {"bfcl_v4.total_tpm": tpm, "bfcl_v4.accuracy": 0.85}
            row.module_reports = [{
                "module": "bfcl_v4", "module_name": "bfcl_v4", "status": "done",
                "passed": True, "params": {"task_set": "bfcl-v4-tool-use-v1"},
            }]
        await session.commit()

    eligible = batch == measured and not wrong_slug
    rows = (await http.get("/api/v1/hub/tracks/glm-h100/board")).json()["rows"]
    assert {r["run"]: r["rank"] for r in rows} == (
        {"101": 2, "102": 1} if eligible else {"101": None, "102": None}
    )
    for row in rows:
        launch = (await http.get(f"/api/agent/v1/runs/{row['run']}/launch")).json()
        evidence = launch["origin"]["extensions"]
        evaluation, ranking = evidence["track_evaluation"], evidence["bfcl_report_ranking"]
        assert (evaluation["current_batch"], evaluation["measurement_batch"]) == (batch, measured)
        assert evaluation["scoring_revision"] == row["scoring_revision"]
        assert evaluation["eligible"] == ranking["eligible"] == eligible
        assert evaluation["reason"] == ranking["reason"] == (row["unranked_reason"] or "")
        assert evaluation["stale_benchmark"] == ranking["stale_benchmark"] == row["stale_benchmark"]
        assert row["stale_benchmark"] != eligible
        assert row["judgement"]["status"] == ("qualified" if eligible else "incomparable")
        assert evaluation["unit"] == row["judgement"]["unit"] == "token/min"
        assert evaluation["direction"] == row["judgement"]["direction"] == "maximize"
        if batch != measured:
            assert f"batch {measured}" in evaluation["reason"]
            assert f"current batch {batch}" in evaluation["reason"]
    if wrong_slug:
        response = await http.post("/api/baseline-hub/tracks/glm-h100/reference", json={
            "measurement_id": 1, "dry_run": True, "floors": {"bfcl_v4.accuracy": 0.7},
        })
        assert response.status_code == 409, response.text


@pytest.mark.parametrize("variant", ["fixed", "grid", "incomplete"])
async def test_bfcl_sibling_comparison_matches_board_and_saved_report(stack, variant):
    http, factory = stack
    base, attempt = [
        await _seed_submission(
            factory, sid=sid, name=f"BFCL {sid}", engine_args={"tp": 2}, base_tps=50.0,
        )
        for sid in (1, 2)
    ]
    async with factory() as session:
        track = await session.get(BaselineTrack, 1)
        track.ranking_metric = "bfcl_v4.total_tpm"
        track.quality_floors = {}
        track.benchmark_origins = {"oldhash1": "earlier-bfcl"}
        track.benchmark_config_hashes = ["oldhash1"]
        track.measurement_batch = 1
        for sid, tpm in ((1, 10000), (2, 12000)):
            row = await session.get(BaselineMeasurement, sid)
            row.source = {"measurement_batch": 1}
            row.target_metric = track.ranking_metric
            row.metrics = {"bfcl_v4.total_tpm": tpm, "bfcl_v4.accuracy": 0.85}
            params = {
                "task_set": "bfcl-v4-tool-use-v1", "case_selection": "head",
                "cases_per_category": 20, "concurrency": sid * 2,
            }
            if sid == 1:
                row.benchmark_slug, row.benchmark_config_hash = "earlier-bfcl", "oldhash1"
            elif variant == "incomplete":
                params.pop("case_selection")
            elif variant == "grid":
                params["concurrency_grid"] = [2, 4]
                row.metrics.update({
                    "bfcl_v4.reported_concurrency": 4, "bfcl_v4.c4.valid": 1,
                    "bfcl_v4.c4.total_tpm": tpm, "bfcl_v4.c4.accuracy": 0.85,
                })
            row.module_reports = [{
                "module": "bfcl_v4", "module_name": "bfcl_v4", "status": "done",
                "passed": True, "params": params,
            }]
        await session.commit()

    rows = (await http.get("/api/v1/hub/tracks/glm-h100/board")).json()["rows"]
    candidate = next(row for row in rows if row["run"] == str(attempt))
    assert candidate["rank"] == 1 and not candidate["stale_benchmark"]
    comparison = candidate["comparison"]
    response = await http.get("/api/agent/v1/comparison", params={
        "baseline": base, "attempts": str(attempt),
    })
    body = {
        "baseline_run_id": base, "attempt_run_ids": [attempt],
        "title": "Sibling BFCL", "markdown": "Sibling comparison",
    }
    if variant == "fixed":
        assert comparison["gain"] == pytest.approx(0.2)
        assert response.status_code == 200, response.text
        doc = response.json()
        assert doc["best"]["overall"]["run_id"] == attempt
        assert doc["attempts"][0]["deltas"]["headline"]["ranking_value"]["pct"] == 20.0
        saved = await http.post("/api/agent/v1/reports", json=body)
        assert saved.status_code == 201 and saved.json()["comparison"] == doc
    else:
        assert comparison["gain"] is None and comparison["ratio"] is None
        assert response.status_code == 422, response.text
        reasons = response.json()["detail"]["reasons"]
        assert any(item["detail"] == comparison["reason"] for item in reasons)
        assert (await http.post("/api/agent/v1/reports", json=body)).status_code == 422


async def test_agent_and_board_require_every_managed_instance(stack):
    http, factory = stack
    run_id = await _seed_submission(
        factory, sid=1, name="Incomplete scan", engine_args={"tp": 2}, base_tps=50.0,
    )
    async with factory() as session:
        track = await session.get(BaselineTrack, 1)
        track.benchmark_snapshot = {
            "measurement_only": True,
            "modules": [{"module_name": "bfcl_v4", "order_index": i} for i in (1, 2)],
        }
        track.quality_floors = {}
        track.ranking_metric = "bfcl_v4.accuracy"
        track.metric_rules = {"bfcl_v4.accuracy": {"direction": "minimize", "unit": "ratio"}}
        m = await session.get(BaselineMeasurement, 1)
        m.module_reports = [{
            "module": "bfcl_v4", "module_name": "bfcl_v4", "status": "done",
            "measurement": {"version": 1, "points": [{
                "id": 1, "phase": "measure", "status": "completed",
                "axes": {"case_concurrency": 2}, "readings": [{"id": "accuracy", "value": 0.9}],
            }]},
        }]
        await session.commit()

    board = (await http.get("/api/v1/hub/tracks/glm-h100/board")).json()["rows"][0]
    launch = (await http.get(f"/api/agent/v1/runs/{run_id}/launch")).json()
    evaluation = launch["origin"]["extensions"]["track_evaluation"]
    assert board["rank"] is None and not evaluation["eligible"]
    assert board["judgement"]["missing"] == ["bfcl_v4#2.measurement"]
    assert board["judgement"]["direction"] == evaluation["direction"] == "minimize"
    assert board["judgement"]["unit"] == evaluation["unit"] == "ratio"
    assert board["unranked_reason"] == evaluation["reason"] == "missing structured measurement"
    assert not evaluation["stale_benchmark"]

    # A successful older workload with just one instance is diagnostic only.
    async with factory() as session:
        track = await session.get(BaselineTrack, 1)
        track.measurement_batch = 1
        await session.commit()
    archived = (await http.get(f"/api/agent/v1/runs/{run_id}")).json()
    evidence = archived["launch"]["origin"]["extensions"]["track_evaluation"]
    assert evidence["stale_benchmark"] and not evidence["eligible"]
    assert archived["results"]["passed"] is True
    old = (await http.get("/api/v1/hub/tracks/glm-h100/board")).json()["rows"][0]
    assert old["rank"] is None and old["judgement"]["status"] == "incomparable"


async def test_bfcl_agent_report_exposes_board_ranking_for_historical_measurements(
    stack, monkeypatch,
):
    from autotune_hub.api import tracks

    http, factory = stack
    run_id = await _seed_submission(factory, sid=1, name="Historical BFCL",
                                    engine_args={"tp": 2}, base_tps=50.0)
    async with factory() as session:
        m = (await session.execute(
            select(BaselineMeasurement).where(BaselineMeasurement.run_id == run_id)
        )).scalar_one()
        track = await session.get(BaselineTrack, m.track_id)
        track.benchmark_managed = True
        # This fixture replaces the OpenCompass suite with a BFCL-only benchmark.
        track.quality_floors = {}
        m.gpu_count = 2
        m.machine_count = 2
        m.metrics = {"bfcl_v4.total_tpm": 12000, "bfcl_v4.accuracy": 0.8,
                     "bfcl_v4.accuracy_parallel": 0.75}
        m.module_reports = [{
            "module": "bfcl_v4", "module_name": "bfcl_v4", "status": "done",
            "passed": True, "params": {"task_set": "bfcl-v4-tool-use-v1"},
        }]
        await session.commit()
    track_url = "/api/baseline-hub/tracks/glm-h100"
    patched = await http.patch(track_url, json={
        "ranking_metric": "bfcl_v4.total_tpm_card_norm",
        "board_columns": [
            {"key": "bfcl_v4.accuracy_parallel", "label": "Parallel tool accuracy"},
            {"key": "bfcl_v4.unknown_metric", "label": "Missing metric"},
        ],
    })
    assert patched.status_code == 200, patched.text
    doc = (await http.get(f"/api/agent/v1/runs/{run_id}/launch")).json()
    ranking = doc["origin"]["extensions"]["bfcl_report_ranking"]
    assert ranking["metric"] == "bfcl_v4.total_tpm_card_norm"
    assert (ranking["gpu_count"], ranking["machine_count"]) == (2, 2)
    assert ranking["value"] == 24000
    results = (await http.get(f"/api/agent/v1/runs/{run_id}/results")).json()
    assert results["headline"]["ranking_metric"] == ranking["metric"]
    assert results["headline"]["ranking_value"] == ranking["value"]
    assert ranking["eligible"] is True
    assert ranking["stale_benchmark"] is False
    assert [(column["label"], column["value"]) for column in ranking["columns"]] == [
        ("Parallel tool accuracy", 0.75), ("Missing metric", None),
    ]

    monkeypatch.setattr(tracks, "_regate", lambda _: {
        "ok": True, "config_hash": "rewritten-gate", "notes": [],
        "binding": Binding(64, SLUG, "rewritten-gate", True, "active", True),
    })
    regated = await http.post(f"{track_url}/gate", json={
        "gate": {"ttft_ms": 1500, "ttft_percentile": "p99", "min_request_output_tps": 30},
        "confirm": True,
    })
    assert regated.status_code == 200, regated.text
    patched = await http.patch(track_url, json={"ranking_metric": "bfcl_v4.accuracy_parallel"})
    assert patched.status_code == 200, patched.text
    saved = (await http.get(f"/api/agent/v1/runs/{run_id}/launch")).json()
    current = saved["origin"]["extensions"]["bfcl_report_ranking"]
    assert current["metric"] == "bfcl_v4.accuracy_parallel"
    assert current["value"] == 0.75
    assert current["eligible"] is False
    assert current["stale_benchmark"] is True

    async with factory() as session:
        measurement = (await session.execute(
            select(BaselineMeasurement).where(BaselineMeasurement.run_id == run_id)
        )).scalar_one()
        track = await session.get(BaselineTrack, measurement.track_id)
        # Simulate a new run after the SLO change, including its new batch.
        measurement.benchmark_slug = track.benchmark_slug
        measurement.benchmark_config_hash = track.benchmark_config_hash
        measurement.source = {"measurement_batch": track.measurement_batch}
        measurement.passed = False
        measurement.module_reports = [{
            **measurement.module_reports[0], "passed": False,
            "bounds": [{"metric": "ttft_p99_ms", "actual": 220, "max": 200, "ok": False}],
        }]
        await session.commit()
    saved = (await http.get(f"/api/agent/v1/runs/{run_id}/launch")).json()
    failed = saved["origin"]["extensions"]["bfcl_report_ranking"]
    assert failed["eligible"] is False
    assert failed["reason_details"] == {
        "code": "redline", "metric": "ttft_p99_ms", "actual": 220, "limit": 200, "operator": ">",
    }


@pytest.mark.parametrize("variant", [
    "calibrated", "copied", "unproven_copy", "protocol_changed", "unproven_lineage",
])
async def test_bfcl_report_compares_accuracy_calibrated_benchmark_versions(
    stack, monkeypatch, variant,
):
    from autotune_hub.api import tracks

    http, factory = stack
    baseline = await _seed_submission(factory, sid=1, name="Baseline",
                                      engine_args={"tp": 2}, base_tps=50.0)
    attempt = await _seed_submission(factory, sid=2, name="Candidate",
                                     engine_args={"tp": 2}, base_tps=60.0)
    key = "bfcl_v4"
    async with factory() as session:
        track = await session.get(BaselineTrack, 1)
        track.benchmark_managed = True
        track.quality_floors = {}
        track.ranking_metric = f"{key}.total_tpm"
        track.benchmark_config_hashes = ["unproven"]
        for rid, tpm in ((baseline, 10000), (attempt, 12000)):
            row = (await session.execute(select(BaselineMeasurement).where(
                BaselineMeasurement.run_id == rid
            ))).scalar_one()
            row.module_reports = [{
                "module": key, "module_name": key, "status": "done", "passed": True,
                "params": {"concurrency_grid": [2, 4], "case_selection": "head"},
                "bounds": [{"metric": "accuracy", "role": "redline", "min": 0.6,
                            "actual": 0.9, "ok": True}],
            }]
            row.metrics = {
                f"{key}.reported_concurrency": 4, f"{key}.accuracy": 0.9,
                f"{key}.total_tpm": tpm, f"{key}.c4.valid": 1, f"{key}.c4.accuracy": 0.9,
                f"{key}.c4.total_tpm": tpm,
            }
            if rid == baseline:
                measurement_id = row.id
        await session.commit()

    def calibrate(snapshot):
        assert snapshot["expected_config_hash"] == "abc12345"
        return {"ok": True, "config_hash": "calibrated", "notes": [],
                "binding": Binding(64, SLUG, "calibrated", True, "active", True)}

    monkeypatch.setattr(tracks, "_set_floors", calibrate)
    confirmed = await http.post("/api/baseline-hub/tracks/glm-h100/reference", json={
        "measurement_id": measurement_id, "floors": {f"{key}.accuracy": 0.85},
    })
    assert confirmed.status_code == 200, confirmed.text
    async with factory() as session:
        row = (await session.execute(select(BaselineMeasurement).where(
            BaselineMeasurement.run_id == attempt
        ))).scalar_one()
        row.benchmark_config_hash = "unproven" if variant == "unproven_lineage" else "calibrated"
        if variant in ("copied", "unproven_copy"):
            track = await session.get(BaselineTrack, 1)
            track.benchmark_origins = {"abc12345": SLUG, "calibrated": SLUG}
            track.benchmark_config_hashes = ["abc12345", "calibrated"]
            track.benchmark_slug = "new-benchmark"
            track.benchmark_config_hash = "current"
            if variant == "unproven_copy":
                ref = dict(track.reference)
                ref["bfcl_accuracy_calibration"] = {
                    **ref["bfcl_accuracy_calibration"], "benchmark_slug": "unrelated",
                }
                track.reference = ref
        if variant == "protocol_changed":
            row.module_reports = [{
                **row.module_reports[0],
                "params": {"concurrency_grid": [2, 4], "case_selection": "tail"},
            }]
        await session.commit()

    response = await http.get("/api/agent/v1/comparison", params={
        "baseline": baseline, "attempts": str(attempt),
    })
    if variant in ("calibrated", "copied"):
        assert response.status_code == 200, response.text
        doc = response.json()
        assert doc["best"]["overall"]["run_id"] == attempt
        for run in (doc["baseline"], doc["attempts"][0]):
            assert any(v["metric"] == "accuracy" and v["min"] == 0.85
                       for v in run["results"]["verdicts"])
        saved = await http.post("/api/agent/v1/reports", json={
            "title": "Calibrated BFCL", "baseline_run_id": baseline,
            "attempt_run_ids": [attempt], "markdown": "BFCL report",
            "comparison_digest": doc["snapshot_digest"],
        })
        assert saved.status_code == 201, saved.text
        assert saved.json()["comparison"] == doc
    else:
        assert response.status_code == 422, response.text
        fields = {r["field"] for r in response.json()["detail"]["reasons"]}
        wanted = "case_selection" if variant == "protocol_changed" else "config_hash_frozen"
        assert wanted in fields


@pytest.mark.parametrize("replace_slug", [False, True])
async def test_stale_bfcl_scan_keeps_recorded_accuracy_floor_and_point(stack, replace_slug):
    http, factory = stack
    run_id = await _seed_submission(factory, sid=1, name="BFCL scan",
                                    engine_args={"tp": 2}, base_tps=50.0)
    key = "bfcl_v4"
    async with factory() as session:
        measurement = (await session.execute(
            select(BaselineMeasurement).where(BaselineMeasurement.run_id == run_id)
        )).scalar_one()
        track = await session.get(BaselineTrack, measurement.track_id)
        track.quality_floors = {f"{key}.accuracy": 0.7}
        track.ranking_metric = f"{key}.total_tpm"
        track.board_columns = [{"key": f"{key}.accuracy", "label": "Accuracy"}]
        measurement.module_reports = [{
            "module": key, "module_name": key, "status": "done", "passed": True,
            "params": {"concurrency_grid": [2, 4]},
            "bounds": [{"metric": "accuracy", "role": "redline", "min": 0.8,
                        "actual": 0.85, "ok": True}],
        }]
        measurement.metrics = {
            f"{key}.reported_concurrency": 2, f"{key}.accuracy": 0.85,
            f"{key}.total_tpm": 100, f"{key}.c2.valid": 1, f"{key}.c2.accuracy": 0.85,
            f"{key}.c2.total_tpm": 100, f"{key}.c4.valid": 1, f"{key}.c4.accuracy": 0.75,
            f"{key}.c4.total_tpm": 200,
        }
        await session.commit()

    path = f"/api/agent/v1/runs/{run_id}"
    current = (await http.get(f"{path}/results")).json()
    assert current["scenarios"][0]["best_level"]["case_concurrency"] == 4
    async with factory() as session:
        track = (await session.execute(select(BaselineTrack))).scalar_one()
        if replace_slug:
            track.benchmark_slug = "replacement-benchmark"
            measurement = (await session.execute(select(BaselineMeasurement))).scalar_one()
            measurement.benchmark_config_hash = ""
        else:
            track.benchmark_config_hash = "rewritten-gate"
        await session.commit()

    results = (await http.get(f"{path}/results")).json()
    scenario = results["scenarios"][0]
    assert scenario["best_level"]["case_concurrency"] == 2
    assert scenario["metrics"]["accuracy"] == 0.85
    assert [level["metrics"]["eligible"] for level in scenario["levels"]] == [1, 0]
    verdict = next(v for v in results["verdicts"] if v["metric"] == "accuracy")
    assert (verdict["min"], verdict["actual"]) == (0.8, 0.85)
    launch = (await http.get(f"{path}/launch")).json()
    ranking = launch["origin"]["extensions"]["bfcl_report_ranking"]
    assert ranking["stale_benchmark"] and not ranking["eligible"]
    assert ranking["reason_details"] == {"code": "stale_benchmark"}
    assert ranking["value"] == 100
    assert (ranking["columns"][0]["value"], ranking["columns"][0]["min"]) == (0.85, 0.8)


def test_a_flag_stored_as_text_is_not_a_change():
    from app.agent.comparison import _dict_diff

    diff = _dict_diff({"tp": 2, "mem_fraction_static": 0.9, "fp8": True, "x": "a"},
                      {"tp": "2", "mem_fraction_static": "0.90", "fp8": "true", "x": "b"})
    assert diff["changed"] == {"x": {"from": "a", "to": "b"}}


async def test_job_overlay_does_not_publish_the_copied_launch_manifest(stack):
    from autotune_hub.agent import run_overlay

    _, factory = stack
    rid = await _seed_submission(factory, sid=1, name="A", engine_args={}, base_tps=50)
    async with factory() as session:
        measured = await session.scalar(select(BaselineMeasurement).filter_by(run_id=rid))
        measured.launch_command = "kubectl apply -f - < private-manifest"
        await session.flush()
        # Only the archived measurement still has the raw command.
        run = Run(id=rid, job_id=7, launch_command="")
        overlay = await session.run_sync(run_overlay, run, None)
        assert overlay.launch is not None and not overlay.launch_command
