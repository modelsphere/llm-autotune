"""Run the native job contract against the local ASGI mock, without a model or network."""

from copy import deepcopy
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.api.v1 import benchmarks, jobs
from app.core.config import get_settings
from app.evaluation import EvalStatus, EvaluatorRejected, LLMBenchClient, LLMBenchEvaluator
from app.evaluation.benchmark_pin import apply_pin, checked_outcome, expected_params, reference
from app.mocks import llmbench_mock as mock


@pytest.fixture
def client(monkeypatch):
    for name in ("BENCHMARKS", "_sealed", "_versions", "_locked", "_group_tags"):
        monkeypatch.setattr(mock, name, deepcopy(getattr(mock, name)))
    for name in ("_submissions", "_receipts", "_builds", "_current_build"):
        monkeypatch.setattr(mock, name, {})
    monkeypatch.setattr(mock, "_probe_endpoint", lambda _: None)
    monkeypatch.setattr(get_settings(), "llmbench_preflight", False)
    monkeypatch.setattr(get_settings(), "llmbench_legacy_submit", False)
    monkeypatch.delenv("MOCK_LLMBENCH_BUSY", raising=False)
    monkeypatch.delenv("MOCK_LLMBENCH_NOT_PASSED", raising=False)
    monkeypatch.setenv("MOCK_LLMBENCH_SECONDS", "1")
    with TestClient(mock.app) as http:
        client = LLMBenchClient(base_url="http://testserver", api_key="llmb_mock",
                                transport=http._transport, max_attempts=1)
        monkeypatch.setattr(jobs, "LLMBenchClient", lambda: client)
        yield client


def _submit(client, pin, key="job-1"):
    context = {"benchmark_slug": pin["id"], "submission_key": key}
    apply_pin(context, pin)
    evaluator = LLMBenchEvaluator(client=client, benchmark_slug=pin["id"])
    ref = evaluator.start("http://unused.invalid", "mock-model", context)
    run = SimpleNamespace(job=SimpleNamespace(benchmark_pin=pin), llmbench_submission_id=ref,
                          benchmark_receipt=context["receipt"])
    return run, evaluator


def _finish(run, evaluator):
    ref = run.llmbench_submission_id
    # The live endpoint probe is covered in test_mock_stack. Fast-forward its
    # completion here so both polls go through the actual HTTP adapter.
    assert evaluator.poll(ref).status == EvalStatus.RUNNING
    submission = mock._submissions[int(ref)]
    submission["probe_ok"] = True
    submission["created"] -= 5
    outcome = checked_outcome(run, evaluator.poll(ref))
    assert outcome.status == EvalStatus.PASSED, outcome.error
    assert outcome.raw["run_attempts"] == 1
    assert outcome.raw["extra_params"] == expected_params(run.job.benchmark_pin)
    return outcome


def test_native_job_accepts_pinned_catalog_and_replays_frozen_receipt(client):
    pin, held = jobs._locked("replay-suite-v1")
    catalog = {b["slug"]: b for b in client.list_benchmarks()}
    assert pin == reference(catalog[pin["id"]])
    original_build = {"build_id": "original", "sha256": "a" * 64}
    mock._current_build.update(original_build)
    pin["dataset_sha256"] = original_build["sha256"]
    run, evaluator = _submit(client, pin)
    assert run.benchmark_receipt["benchmark_digest"] == held["sealed_digest"]
    assert len(run.benchmark_receipt["execution_digest"]) == 64

    # A new rolling build and even in-place catalog drift must not rewrite
    # accepted work, including nested parameters and the native score rules.
    mock._current_build.update(build_id="new", sha256="b" * 64)
    sweep = mock.BENCHMARKS[pin["id"]][0]
    sweep["params_json"]["input_tokens"] = 9999
    sweep["metric_configs"][0]["baseline"] = 99
    assert client.get_benchmark(pin["id"])["config_hash"] != held["config_hash"]
    outcome = _finish(run, evaluator)
    first, replay = outcome.raw["runs"]
    assert first["params_json"] == held["modules"][0]["params_json"]
    assert first["metric_configs_json"] == held["modules"][0]["metric_configs"]
    assert replay["params_json"]["dataset_resolved"] == original_build
    assert replay["metrics_json"]["dataset_sha256"] == "a" * 16
    assert "perf_guidellm_sweep.output_tps" in outcome.metrics
    retry, _ = _submit(client, pin)
    assert retry.llmbench_submission_id == run.llmbench_submission_id
    assert retry.benchmark_receipt == run.benchmark_receipt
    with pytest.raises(EvaluatorRejected):
        _submit(client, pin, "new-job")
    assert len(mock._submissions) == 1


@pytest.mark.parametrize(("field", "bad"), [
    ("benchmark_id", 999), ("benchmark_hash", "stale"), ("benchmark_digest", "a" * 64),
    ("measurement_only", True), ("dataset_sha256", "e" * 64), ("bfcl_concurrency_grid", [1, 2]),
])
def test_mock_refuses_an_unverifiable_pin_before_queueing(client, field, bad):
    pin, _ = jobs._locked("perf-suite-v1")
    with pytest.raises(EvaluatorRejected):
        _submit(client, {**pin, field: bad})
    assert not mock._submissions and not mock._receipts


def test_v1_native_import_lock_seal_and_frozen_dataset(client):
    saved = benchmarks.lock({"spec": {"kind": "replay", "dataset_frozen": "mock-frozen"}}, client)
    pin, held = jobs._locked(saved["id"])
    assert held["is_locked"] and held["sealed_digest"] == saved["benchmark_digest"]
    assert client.set_group_tags(held["id"], ["group"])["config_hash"] == held["config_hash"]
    with pytest.raises(httpx.HTTPStatusError) as stale:
        client.seal_benchmark(held["id"], "stale")
    assert stale.value.response.status_code == 409
    with pytest.raises(httpx.HTTPStatusError) as unlock:
        client.lock_benchmark(held["id"])
    assert unlock.value.response.status_code == 409
    with pytest.raises(EvaluatorRejected):
        _submit(client, {**pin, "dataset_sha256": "e" * 64})
    run, evaluator = _submit(client, {**pin, "dataset_sha256": mock.FROZEN["sha256"]})
    dataset = _finish(run, evaluator).raw["runs"][0]["params_json"]["dataset_resolved"]
    assert dataset["sha256"] == mock.FROZEN["sha256"]


def test_mock_declines_managed_publishing(client):
    with pytest.raises(httpx.HTTPStatusError) as preview:
        client.preview_metrics([], measurement_only=True)
    assert preview.value.response.status_code == 422
    with pytest.raises(httpx.HTTPStatusError) as imported:
        client.import_benchmark("slug: managed\nmeasurement_only: true\nmodules: []")
    assert imported.value.response.status_code == 422
    assert client.get_benchmark("managed") is None


def test_native_post_without_expected_digest_still_uses_actual_catalog(client):
    pin, held = jobs._locked("perf-suite-v1")
    del pin["benchmark_digest"]
    run, evaluator = _submit(client, pin, key=None)
    raw = _finish(run, evaluator).raw
    assert raw["benchmark_digest"] == held["sealed_digest"]
    assert raw["benchmark_id"] == held["id"]
    assert raw["benchmark_config_hash"] == held["config_hash"]
    assert "expected_benchmark_digest" not in raw["extra_params"]


def test_mock_does_not_misreport_a_bfcl_scan_as_a_single_point(client):
    saved = benchmarks.lock({"spec": {"kind": "bfcl"}}, client)
    pin, _ = jobs._locked(saved["id"], grid=[1, 2])
    with pytest.raises(EvaluatorRejected):
        _submit(client, pin)
    assert not mock._submissions
    native, _ = jobs._locked(saved["id"])
    assert "bfcl_v4.accuracy" in _finish(*_submit(client, native)).metrics


def test_mock_enforces_key_contract_before_enqueueing(client):
    path = "/submissions/benchmarks/{slug}/submit"
    schema = mock.app.openapi()["paths"][path]
    for method in ("put", "post"):
        key = next(p for p in schema[method]["parameters"] if p["name"] == "Idempotency-Key")
        assert key["required"] == (method == "put")
    for headers in ([], [("Idempotency-Key", "a b")], [("Idempotency-Key", "x" * 129)],
                    [("Idempotency-Key", "one"), ("Idempotency-Key", "two")]):
        response = client.request("PUT", path.format(slug="perf-suite-v1"), headers=headers,
                                  json={"endpoint_url": "http://unused.invalid", "model": "m"})
        assert response.status_code == 422
    assert not mock._submissions
