"""Read a sealed submission through the same client used by the scheduler."""

import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from llm_metric_schema import MetricCatalog, registry

from app.evaluation.base import EvalStatus, EvaluatorRejected
from app.evaluation.benchmark_pin import apply_pin, checked_measurements, checked_outcome
from app.evaluation.llmbench import LLMBenchClient, LLMBenchEvaluator
from app.measures.measurements import read_measurements


def detail():
    catalog = MetricCatalog.model_validate(
        {
            "definitions": [registry()["ttft"]],
            "instances": [
                dict(
                    instance=key,
                    benchmark_module_id=i,
                    module_name="replay",
                    axes={"concurrency": "integer"} if i == 5 else {},
                    capabilities=[dict(id="ttft", statistics=["mean"])],
                )
                for i, key in enumerate(["replay", "replay#2"], start=5)
            ],
        }
    )
    bindings, runs = [], []
    for index, item in enumerate(catalog.instances):
        axes = {"concurrency": 8} if item.axes else {}
        bindings.append({"run_id": 71 + index, "axes": dict(axes)})
        runs.append(
            {
                "id": 71 + index,
                "instance": item.instance,
                "module_name": item.module_name,
                "benchmark_module_id": item.benchmark_module_id,
                "status": "done",
                "metrics_json": {"ttft_mean_ms": 1},
                "measurement": {
                    "version": 1,
                    "points": [
                        dict(
                            id=1,
                            axes=axes,
                            status="completed",
                            readings=[
                                dict(id="ttft", value=0, stat="mean")
                                if not index
                                else dict(
                                    id="ttft", value=None, stat="mean", reason="collection_failed"
                                )
                            ],
                        )
                    ],
                },
            }
        )
    manifest = dict(version=1, catalog=catalog.model_dump(mode="json"), bindings=bindings)
    data = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    return dict(
        id=9,
        measurement_manifest=manifest,
        measurement_digest=hashlib.sha256(data.encode()).hexdigest(),
        benchmark_id=17,
        benchmark_digest="a" * 64,
        execution_digest="b" * 64,
        status="done",
        passed=True,
        run_attempts=2,
        attempt=2,
        runs=runs,
    )


def poll(raw):
    def handler(request):
        if request.url.path == "/submissions/idempotency":
            return httpx.Response(200, json={"supported": True})
        if request.method in ("POST", "PUT"):
            raw["extra_params"] = json.loads(request.content)["extra_params"]
            return httpx.Response(202, json=raw)
        return httpx.Response(200, json=raw)

    client = LLMBenchClient(
        base_url="http://test", api_key="k", transport=httpx.MockTransport(handler)
    )
    pin = {"id": "sample", "benchmark_id": 17, "benchmark_digest": "a" * 64}
    context = {"benchmark_slug": "sample"}
    apply_pin(context, pin)
    ref = client.submit(endpoint_url="http://localhost/v1", model_name="m", **context)
    run = SimpleNamespace(
        job=SimpleNamespace(benchmark_pin=pin),
        llmbench_submission_id=ref,
        benchmark_receipt=context["receipt"],
    )
    return run, LLMBenchEvaluator(client)


def test_frozen_order_and_missing_value():
    raw = detail()
    raw["runs"].reverse()
    run, evaluator = poll(raw)
    outcome = checked_outcome(run, evaluator.poll("9"))
    assert outcome.status == EvalStatus.PASSED
    data = read_measurements(outcome.raw)
    assert data["replay"].points[0].readings[0].value == 0
    assert data["replay#2"].points[0].readings[0].reason == "collection_failed"
    raw.update(attempt=None, measurement_manifest=None, measurement_digest=None)
    for row in raw["runs"]:
        row.pop("measurement")
    assert read_measurements(raw) == {}
    assert checked_outcome(run, evaluator.poll("9")).raw["status"] == "rejected"


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda d, r, p: d.update(attempt=1),
        lambda d, r, p: d.update(measurement_digest=None),
        lambda d, r, p: d["measurement_manifest"]["bindings"].reverse(),
        lambda d, r, p: d["runs"].pop(),
        lambda d, r, p: r.update(id=72),
        lambda d, r, p: r.update(benchmark_module_id=6),
        lambda d, r, p: r.update(instance="replay#2"),
        lambda d, r, p: r.update(status="failed"),
        lambda d, r, p: r.pop("measurement"),
        lambda d, r, p: p.update(axes={"concurrency": 4}),
        lambda d, r, p: p.update(phase="probe"),
        lambda d, r, p: p.update(readings=[]),
        lambda d, r, p: p["readings"][0].update(id="unknown"),
        lambda d, r, p: p["readings"][0].update(value=None),
    ],
)
def test_invalid_evidence_never_falls_back_to_flat_metrics(corrupt):
    raw = detail()
    run, evaluator = poll(raw)
    first = raw["runs"][0]
    corrupt(raw, first, first["measurement"]["points"][0])
    result = checked_outcome(run, evaluator.poll("9"))
    assert result.status == EvalStatus.FAILED and result.raw["status"] == "rejected"
    assert not result.metrics


def test_failure_before_start_retains_other_evidence():
    raw = detail()
    raw["passed"] = False
    raw["runs"][0].update(status="failed", measurement=None)
    assert set(read_measurements(raw)) == {"replay#2"}


def test_unbound_module_in_a_mixed_submission():
    raw = detail()
    raw["measurement_manifest"]["bindings"][1]["axes"] = None
    encoded = json.dumps(raw["measurement_manifest"], sort_keys=True, separators=(",", ":"))
    raw["measurement_digest"] = hashlib.sha256(encoded.encode()).hexdigest()
    with pytest.raises(ValueError, match="unbound"):
        read_measurements(raw)
    raw["runs"][1]["measurement"] = None
    assert set(read_measurements(raw)) == {"replay"}


def scan():
    raw = detail()
    manifest = raw["measurement_manifest"]
    manifest["version"] = 2
    for index, (name, axis, plan) in enumerate(
        [
            ("perf_guidellm_sweep", "concurrency", {"auto_max_concurrency": 4}),
            (
                "bfcl_v4",
                "case_concurrency",
                {"grid": {"axis": "case_concurrency", "levels": [1, 3, 8]}},
            ),
        ]
    ):
        manifest["catalog"]["instances"][index].update(
            instance=name, module_name=name, axes={axis: "integer"}
        )
        row = raw["runs"][index]
        row.update(instance=name, module_name=name, native_report={"reported_point_id": 1})
        manifest["bindings"][index] = {"run_id": row["id"], **plan}
        m = row["measurement"]
        first = m["points"][0]
        first.update(axes={axis: 1}, phase="probe" if index == 0 else "measure")
        if index == 0:
            m.update(
                extension={
                    "final_confirmation_point_id": None,
                    "stop_reason": "confirmation_failed",
                }
            )
            m["points"].append(
                dict(
                    id=2,
                    axes={axis: 1},
                    phase="confirm",
                    status="failed",
                    reason="worker_error",
                    readings=[],
                )
            )
        else:
            m["points"].append(
                dict(
                    id=2,
                    axes={axis: 3},
                    phase="measure",
                    status="timed_out",
                    reason="timeout",
                    readings=[],
                )
            )
    encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    raw["measurement_digest"] = hashlib.sha256(encoded.encode()).hexdigest()
    return raw


def test_native_report_is_not_an_auto_confirmation():
    raw = scan()
    raw["runs"].reverse()
    evidence = read_measurements(raw)
    auto = evidence["perf_guidellm_sweep"]
    assert auto.extension.final_confirmation_point_id is None
    assert [p.status for p in evidence["bfcl_v4"].points] == ["completed", "timed_out"]


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda a, b: a["measurement"]["extension"].update(
            final_confirmation_point_id=1, stop_reason="converged"
        ),
        lambda a, b: a["measurement"]["extension"].update(
            final_confirmation_point_id=2, stop_reason="converged"
        ),
        lambda a, b: a["measurement"].pop("extension"),
        lambda a, b: a["measurement"]["points"][1].update(axes={"concurrency": 5}),
        lambda a, b: a.update(point_diagnostics={"99": {}}),
        lambda a, b: a.update(native_report={"reported_point_id": 2}),
        lambda a, b: b["measurement"]["points"][1].update(axes={"case_concurrency": 8}),
        lambda a, b: b["measurement"]["points"][1].update(status="canceled"),
        lambda a, b: b["measurement"]["points"][1].update(phase="probe"),
        lambda a, b: b["measurement"].update(extension={"final_confirmation_point_id": 1}),
    ],
)
def test_bad_scan_evidence_is_rejected_before_flattening(corrupt):
    raw = scan()
    run, evaluator = poll(raw)
    corrupt(*raw["runs"])
    result = checked_outcome(run, evaluator.poll("9"))
    assert result.raw["status"] == "rejected" and not result.metrics


def managed_detail():
    raw = detail()
    raw.update(measurement_only=True, passed=None, score_total=None)
    raw["measurement_manifest"]["measurement_only"] = True
    encoded = json.dumps(raw["measurement_manifest"], sort_keys=True, separators=(",", ":"))
    raw["measurement_digest"] = hashlib.sha256(encoded.encode()).hexdigest()
    return raw


def test_read_managed_evidence_without_a_native_verdict():
    raw = managed_detail()
    run, evaluator = poll(raw)
    assert run.benchmark_receipt["measurement_only"] is True
    assert len(checked_measurements(run, raw)) == 2
    outcome = evaluator.poll("9")
    assert outcome.status == EvalStatus.FAILED and outcome.raw["status"] == "rejected"
    assert not outcome.metrics and "rule evaluation" in outcome.error
    run.benchmark_receipt.pop("measurement_only")
    with pytest.raises(EvaluatorRejected):
        checked_measurements(run, raw)
    run.benchmark_receipt = None
    with pytest.raises(EvaluatorRejected):
        checked_measurements(run, raw)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(passed=False),
        lambda d: d.update(score_total=0.0),
        lambda d: d.update(measurement_only=False),
        lambda d: d.update(measurement_manifest=None, measurement_digest=None),
        lambda d: d["runs"][0].update(status="failed"),
        lambda d: d["runs"][0].update(native_report={"reported_point_id": 1}),
        lambda d: d["runs"][0].update(score=0.0),
        lambda d: d["runs"][0].update(passed=True),
        lambda d: d["runs"][0].update(metric_configs_json=[{"role": "score"}]),
    ],
)
def test_managed_mode_rejects_native_and_incomplete_results(mutate):
    raw = managed_detail()
    mutate(raw)
    with pytest.raises(ValueError):
        read_measurements(raw)


def test_managed_pin_requires_explicit_acknowledgement():
    from app.evaluation.benchmark_pin import expected_params, reference, selected, verify_response

    pin = selected(reference({"slug": "a", "measurement_only": True}))
    params = expected_params(pin)
    assert params == {"expected_measurement_only": True}
    verify_response({"measurement_only": True}, params)
    for reply in ({}, {"measurement_only": False}, {"measurement_only": 1}):
        with pytest.raises(EvaluatorRejected):
            verify_response(reply, params)
