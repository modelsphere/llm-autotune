"""From a queued job to a verified, single LLMBench attempt."""

import json
from types import SimpleNamespace

import httpx
import pytest

from app.evaluation.base import EvalOutcome, EvalStatus, EvaluatorRejected
from app.evaluation.benchmark_pin import apply_pin, checked_outcome, reference, workspace_pin
from app.evaluation.llmbench import LLMBenchClient

PIN = reference({"slug": "original", "id": 44, "config_hash": "h1", "sealed_digest": "a" * 64})


def test_search_and_final_do_not_share_a_binding_and_plugin_cannot_replace_it():
    ws = SimpleNamespace(target_id=2, target_revision=4)
    doc = {"track_revision": "t7", "benchmark": dict(PIN),
           "final_benchmark": {"id": "final", "benchmark_id": 45, "benchmark_hash": "h2"}}
    search = workspace_pin(ws, doc, doc["benchmark"], "search-1")
    final = workspace_pin(ws, doc, doc["final_benchmark"], "validation", final=True)
    doc["benchmark"]["benchmark_hash"] = "changed"
    assert search["benchmark_hash"] == "h1" and final["benchmark_hash"] == "h2"
    assert search["target_revision"] == 4 and search["track_revision"] == "t7"
    with pytest.raises(EvaluatorRejected):
        apply_pin({"benchmark_slug": "original", "extra_body": {
            "extra_params": {"expected_benchmark_id": 45}}}, search)
    with pytest.raises(EvaluatorRejected):
        apply_pin({"benchmark_slug": "final"}, search)


@pytest.mark.parametrize("change", ["benchmark_id", "benchmark_digest", "benchmark_config_hash",
                                    "run_attempts", "id", "execution_digest", "extra_params", None])
def test_submit_and_collect_same_snapshot(change):
    raw = {"id": 19, "benchmark_id": 44, "benchmark_config_hash": "h1",
           "benchmark_digest": "a" * 64, "execution_digest": "b" * 64}

    def respond(request):
        params = json.loads(request.content)["extra_params"]
        assert params == {"expected_benchmark_config_hash": "h1", "expected_benchmark_id": 44,
                          "expected_benchmark_digest": "a" * 64}
        raw["extra_params"] = params
        return httpx.Response(202, json=raw)

    context = {"benchmark_slug": "original"}
    apply_pin(context, PIN)
    client = LLMBenchClient(base_url="http://test", api_key="k",
                            transport=httpx.MockTransport(respond))
    ref = client.submit(endpoint_url="http://test/v1", model_name="m", **context)
    run = SimpleNamespace(job=SimpleNamespace(benchmark_pin=PIN), llmbench_submission_id=ref,
                          benchmark_receipt=context["receipt"])
    raw.update(status="done", run_attempts=2)
    if change:
        raw[change] = None
    outcome = checked_outcome(run, EvalOutcome(status=EvalStatus.PASSED, metrics={"n": 2}, raw=raw))
    if change:
        assert outcome.status == EvalStatus.FAILED and outcome.raw["status"] == "rejected"
        assert outcome.metrics == {}
    else:
        assert outcome.status == EvalStatus.PASSED and outcome.metrics["n"] == 2


def test_conflict_does_not_retry_with_a_new_version():
    client = LLMBenchClient(base_url="http://test", api_key="k",
                            transport=httpx.MockTransport(lambda r: httpx.Response(409)))
    with pytest.raises(EvaluatorRejected):
        client.submit("original", "http://test/v1", "m", receipt={})


def test_only_a_split_quality_check_is_deferred_until_validation():
    ws = SimpleNamespace(target_id=2, target_revision=4)
    bench = {**PIN, "measurement_only": True}
    doc = {"quality": [{"task": "gpqa_diamond", "floor": None}],
           "objective": {"metric": "total_tpm_per_gpu"}, "benchmark": bench}
    single = workspace_pin(ws, doc, bench, "validation")
    doc["final_benchmark"] = {**bench, "id": "final", "benchmark_id": 45}
    search = workspace_pin(ws, doc, bench, "validation")
    final = workspace_pin(ws, doc, doc["final_benchmark"], "validation", final=True)
    assert search["evaluation"]["quality"] == []
    assert single["evaluation"]["quality"] == final["evaluation"]["quality"] == doc["quality"]
    assert final["evaluation"]["quality"][0]["task"] == "gpqa_diamond"


@pytest.mark.parametrize(
    "value, expected",
    [(0.7, "benchmark_not_passed"), (None, "benchmark")],
)
def test_managed_floor_failure_is_distinct_from_missing_evidence(monkeypatch, value, expected):
    from app.control.orchestrator.supervisor import _bench_failure_class
    from app.evaluation import benchmark_pin, llmbench

    pin = {
        "measurement_only": True,
        "evaluation": {
            "objective": {"metric": "replay.uptime"},
            "metric_rules": {"replay.uptime": {"min": 0.9}},
        },
    }
    raw = {"status": "done", "measurement_only": True, "passed": None}
    run = SimpleNamespace(job=SimpleNamespace(benchmark_pin=pin))
    point = {
        "id": 1, "axes": {"concurrency": 1}, "phase": "measure", "status": "completed",
        "readings": [{"id": "success_rate", "value": value}],
    }
    reports = [{"module": "replay", "status": "done", "measurement": {"points": [point]}}]
    monkeypatch.setattr(benchmark_pin, "checked_measurements", lambda *_: None)
    monkeypatch.setattr(llmbench, "module_reports", lambda _: reports)
    monkeypatch.setattr("app.control.orchestrator.jobs.cards_of", lambda _: 1)
    outcome = checked_outcome(run, EvalOutcome(EvalStatus.FAILED, raw=raw))
    assert outcome.status == EvalStatus.FAILED
    assert _bench_failure_class(outcome) == expected
    assert outcome.raw is raw and raw["passed"] is None
