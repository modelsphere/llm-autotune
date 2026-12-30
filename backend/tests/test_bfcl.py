"""BFCL specs and measures agree with the native LLMBench module contract."""
import hashlib
import json

import pytest

from app import quality
from app.agent.comparison import best_of, deltas_between
from app.agent.parts import best_level_of
from app.evaluation.benchmark_spec import BenchmarkSpec, BFCLSpec, QualitySpec, document
from app.evaluation.bfcl_comparison import bfcl_protocol_differences, bfcl_slo
from app.evaluation.llmbench import _flatten_metrics
from app.evaluation.scenarios import is_scenario, scenarios_of
from app.measures import measures_of, problem_with, value
from app.measures.workload import describe
from app.mocks.llmbench_mock import _bfcl_metrics
from app.schemas.agent import ComparisonRun, ResultsHeadline, ResultsPart, ScenarioOut


@pytest.mark.parametrize(("target", "direction", "winner", "value"), [
    ("bfcl_v4/total_tpm_per_gpu", "maximize", 2, 4500),
    ("bfcl_v4.total_tpm", "maximize", 1, 12000),
    ("bfcl_v4.total_tpm", "minimize", 2, 9000),
])
def test_standalone_bfcl_winner_uses_campaign_objective(target, direction, winner, value):
    def run(run_id, total_tpm, cards, passed=True):
        scenario = ScenarioOut(key="bfcl_v4", kind="bfcl", metrics={"total_tpm": total_tpm})
        scenario.best_level = best_level_of(
            scenario, cards=cards, ttft_percentile="p90", gate=None,
        )
        return ComparisonRun.model_construct(
            run_id=run_id, label=str(run_id),
            results=ResultsPart(
                run_id=run_id, status="measured", passed=passed, scenarios=[scenario],
                headline=ResultsHeadline(
                    ranking_metric=target,
                    ranking_value=total_tpm / cards if "/" in target else total_tpm,
                ),
            ),
        )

    baseline = run(1, 12000, 4)
    attempt = run(2, 9000, 2)
    failed_gate = run(3, 15000, 2, passed=False)
    best = best_of(baseline, [attempt, failed_gate], objective={
        "target_metric": target, "direction": direction,
    })
    assert best.overall == {
        "run_id": winner, "label": str(winner), "by": target,
        "value": value, "passed_only": True,
    }


def test_bfcl_document_and_protocol_identity():
    spec = BenchmarkSpec(kind="bfcl")
    doc = document(spec)
    assert doc["modules"][0]["module_name"] == spec.module == "bfcl_v4"
    assert doc["group_tags"] == ["llm-autotune/bfcl"]
    params = doc["modules"][0]["params"]
    assert params["cases_per_category"] == 20
    for key, v in {"task_set": "bfcl-v4-multi-turn-long-context-v1", "cases_per_category": 40,
                   "concurrency": 4, "max_seconds": 3600, "request_retries": 1,
                   "min_ttft_coverage": 0.8, "probe_endpoint": True}.items():
        assert BenchmarkSpec(kind="bfcl", bfcl={**params, key: v}).slug != spec.slug
    assert spec.slug == BenchmarkSpec(kind="bfcl", input_tokens=1).slug


def test_bfcl_quality_coexists_with_opencompass_and_preserves_old_slugs():
    q = QualitySpec()
    spec = BenchmarkSpec(kind="replay", quality=q)
    before = {"kind": "replay", "dataset_profile": "", "requests": 500, "concurrency": 16,
              "quality": {**q.model_dump(), "once": True}}
    digest = hashlib.sha256(json.dumps(before, sort_keys=True).encode()).hexdigest()[:8]
    assert spec.slug == f"autotune-replay-{digest}"
    checked = BenchmarkSpec(kind="replay", quality=q, bfcl_quality=BFCLSpec())
    modules = document(checked)["modules"]
    assert [m["module_name"] for m in modules] == ["replay", "opencompass", "bfcl_v4"]
    assert [m["order_index"] for m in modules] == [0, 1, 2]
    assert modules[-1]["weight"] == 0
    assert all(m["role"] == "display" for m in modules[-1]["metric_configs"])
    assert spec.slug != checked.slug


@pytest.mark.parametrize("params", [
    {"task_set": "unknown"}, {"cases_per_category": 201}, {"concurrency": 129},
    {"request_retries": 4}, {"min_ttft_coverage": 1.1}, {"max_seconds": 0},
    {"task_set": "bfcl-v4-smoke-v1", "cases_per_category": 2}, {"workers": 16},
])
def test_invalid_protocol_is_refused(params):
    with pytest.raises(ValueError):
        BFCLSpec(**params)


def test_protocol_parameters_cannot_be_ignored_or_duplicated():
    with pytest.raises(ValueError, match="kind=bfcl"):
        BenchmarkSpec(kind="sweep", bfcl=BFCLSpec())
    with pytest.raises(ValueError, match="already measures"):
        BenchmarkSpec(kind="bfcl", bfcl_quality=BFCLSpec())


def test_measures_preserve_missing_data_and_case_http_semantics():
    raw = {"accuracy": 0.8, "accuracy_multi_turn_long_context": 0.75,
           "ttft_p90_ms": 150, "request_e2e_p90_ms": 900, "ttft_p99_ms": None,
           "total_tpm": 12000, "input_tpm": 9000, "output_tpm": 3000,
           "passed_cases_per_hour": 60, "ttft_coverage": 0.9, "http_attempt_count": 20,
           "request_error_count": 2, "retry_count": 2, "active_http_peak": 3}
    sc = measures_of({f"bfcl_v4.{k}": v for k, v in raw.items()},
                     [{"module": "bfcl_v4", "params": {"concurrency": 8}}], cards=2)
    assert value("bfcl_v4/accuracy[overall]", sc) == 0.8
    assert value("bfcl_v4/accuracy[multi_turn_long_context]", sc) == 0.75
    assert value("bfcl_v4/total_tpm_per_gpu", sc) == 6000
    assert value("bfcl_v4/ttft_ms@p90", sc) == 150
    assert value("bfcl_v4/e2e_latency_ms@p90", sc) == 900
    assert value("bfcl_v4/ttft_ms@p99", sc) is None
    assert value("bfcl_v4/success_rate", sc) is None
    assert value("bfcl_v4/concurrency", sc) is None
    assert "concurrency" not in sc[0].supports
    assert problem_with("bfcl_v4/accuracy[overall]", ["bfcl_v4"]) is None
    assert problem_with("bfcl_v4/ttft_ms@mean", ["bfcl_v4"])
    assert problem_with("bfcl_v4/itl_ms@p99", ["bfcl_v4"])
    assert problem_with("bfcl_v4#2/accuracy[overall]", ["bfcl_v4", "bfcl_v4"]) is None


def test_quality_floor_accepts_bfcl_accuracy():
    metric = "bfcl_v4/accuracy[overall]"
    obj = quality.resolve({"redlines": quality.quality_floor([], 0.10, metrics=[metric])},
                          {metric: 0.8})
    assert obj["redlines"][0]["value"] == 0.7
    assert quality.quality_floor(["gpqa_diamond"], 0.1)[0]["metric"] == (
        "opencompass/accuracy[gpqa_diamond]")


def test_reports_and_workload_show_case_semantics_and_generation_rates():
    params = BFCLSpec().model_dump()
    raw = _bfcl_metrics(1, params)
    metrics = _flatten_metrics({"runs": [{"module_name": "bfcl_v4", "metrics_json": raw}]})
    report = {"module": "bfcl_v4", "module_name": "bfcl_v4", "params": params}
    assert is_scenario(report)
    summary = scenarios_of(metrics, [report], "p90")[0]
    assert summary["kind"] == "bfcl" and summary["case_concurrency"] == 2
    assert "concurrency" not in summary
    scenario = ScenarioOut(key="bfcl_v4", kind="bfcl", summary=summary, metrics=raw)
    best = best_level_of(scenario, cards=2, ttft_percentile="p90", gate=None)
    assert best["total_tps_per_gpu"] == raw["total_tpm"] / 120
    assert best["passed_cases_per_hour"] == raw["passed_cases_per_hour"]
    assert "concurrency" not in best
    result = ResultsPart(run_id=1, status="measured", scenarios=[scenario])
    assert "passed_cases_per_hour" in deltas_between(result, result).scenarios[0].metrics
    workload = describe([{"module_name": "bfcl_v4", "params": params}])[0]
    assert workload["params"]["cases_per_category"] == 20
    assert "active cases" in workload["reads_as"]


@pytest.mark.parametrize(("scan", "combined", "other_difference", "expected"), [
    (True, False, {}, set()),
    (False, False, {}, set()),
    (True, True, {}, {"concurrency_grid", "max_total_seconds", "protocol_hash"}),
    (True, False, {"case_selection": "tail"}, {"case_selection"}),
    (True, False, {"max_total_seconds": 1500}, {"max_total_seconds"}),
    (True, False, {"bfcl_revision": "new"}, {"bfcl_revision"}),
    (False, False, {"protocol_hash": "new-handler"}, {"protocol_hash"}),
])
def test_bfcl_concurrency_comparison(scan, combined, other_difference, expected):
    key = "bfcl_v4"
    params = {
        1: {"concurrency_grid": [1, 2]} if scan else {"concurrency": 2},
        2: {"concurrency_grid": [4, 8, 16]} if scan else {"concurrency": 8},
    }
    if combined:
        for rid in params:
            params[rid]["protocol_hash"] = str(rid)
    if "protocol_hash" in other_difference:
        params[1]["protocol_hash"] = "old-handler"
    params[2].update(other_difference)
    reasons = bfcl_protocol_differences(
        {key: params[1]}, {key: params[2]}, bfcl_only=not combined,
    )
    assert {reason["field"] for reason in reasons} == expected


@pytest.mark.parametrize("difference", ["slo", "added_gate", "removed_gate", "module", "uptime"])
def test_bfcl_rejects_incompatible_measured_inputs_without_hub_metadata(difference):
    key = "bfcl_v4#2"
    base = {"metric": "ttft_p50_ms", "max": 500}
    attempt = {"metric": "ttft_p99_ms", "max": 500}
    if difference == "added_gate":
        base = {}
    elif difference == "removed_gate":
        attempt = {}
    elif difference == "uptime":
        base = {"metric": "uptime", "min": 0.99}
        attempt = {"metric": "uptime", "min": 0.995}

    def slo(bound):
        return bfcl_slo([{"module": key, "bounds": [{"role": "redline", **bound}]}])

    reasons = bfcl_protocol_differences(
        {key: {}}, {} if difference == "module" else {key: {}},
        baseline_slo=slo(base), attempt_slo=slo(attempt),
    )
    assert len(reasons) == 1
    assert reasons[0]["code"] == (
        "bfcl_module_differs" if difference == "module" else "bfcl_gate_differs"
    )
    assert reasons[0]["module"] == key


def test_bfcl_thresholds_exclude_accuracy_and_ignore_missing_module_on_failed_attempt():
    assert not bfcl_slo([{"module": "bfcl_v4", "bounds": [
        {"role": "redline", "metric": "accuracy", "min": 0.8},
        {"role": "display", "metric": "uptime", "min": 0.95},
    ]}])
    assert not bfcl_protocol_differences({"bfcl_v4": {}}, {}, measured=False)


@pytest.mark.parametrize(("field", "different"), [
    ("max_tokens", 8192), ("stream_idle_timeout_seconds", 90),
    ("max_infra_failure_rate", 0.05), ("max_infra_failure_rate", None),
    ("temperature", "model"), ("temperature", 0.0), ("top_p", 0.8),
])
def test_bfcl_compares_effective_request_and_sampling_protocol(field, different):
    defaults = {
        "temperature": 0.001, "max_tokens": 65536, "stream_idle_timeout_seconds": 600,
        "top_p": None, "max_infra_failure_rate": 0.02, "allow_request_failures": True,
    }
    base = {"bfcl_v4": {"allow_request_failures": True}}
    assert not bfcl_protocol_differences(base, {"bfcl_v4": defaults})
    diff = bfcl_protocol_differences(base, {"bfcl_v4": {**defaults, field: different}})
    assert [r["field"] for r in diff] == [field]


def test_bfcl_idle_timeout_explicit_null_and_disabled_infrastructure_limit():
    base = {"bfcl_v4": {"stream_idle_timeout_seconds": None, "max_infra_failure_rate": 0.01}}
    same = {"bfcl_v4": {"stream_idle_timeout_seconds": 120, "max_infra_failure_rate": 0.25}}
    assert not bfcl_protocol_differences(base, same)
    diff = bfcl_protocol_differences(base, {"bfcl_v4": {}})
    assert [(r["baseline"], r["attempt"]) for r in diff] == [(120, 600)]
