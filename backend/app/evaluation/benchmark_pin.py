"""Carry LLMBench identity through resource waits, submission and result collection."""

from copy import deepcopy
from typing import Any

from app.evaluation.base import EvalOutcome, EvalStatus, EvaluatorRejected


def reference(held: dict[str, Any]) -> dict[str, Any]:
    """Keep the public slug separate from LLMBench's numeric database ID."""
    ref = {"id": held.get("slug"), "benchmark_hash": held.get("config_hash") or ""}
    if held.get("id") is not None:
        ref["benchmark_id"] = held["id"]
    if held.get("sealed_digest"):
        ref["benchmark_digest"] = held["sealed_digest"]
    return ref


def selected(benchmark: dict[str, Any], dataset=None) -> dict[str, Any]:
    """Discard specs and exports, which can include private endpoint parameters."""
    keys = ("id", "benchmark_hash", "benchmark_id", "benchmark_digest", "dataset_sha256")
    ref = {k: benchmark[k] for k in keys if k in benchmark}
    if dataset and dataset.frozen_name and dataset.sha256:
        ref["dataset_sha256"] = dataset.sha256
    return ref


def workspace_pin(ws, doc, benchmark, label):
    return {
        **selected(benchmark),
        "target_id": ws.target_id,
        "target_revision": ws.target_revision,
        "track_revision": doc.get("track_revision"),
        "dataset": label,
    }


def expected_params(pin: dict[str, Any]) -> dict[str, Any]:
    fields = {
        "benchmark_hash": "expected_benchmark_config_hash",
        "benchmark_id": "expected_benchmark_id",
        "benchmark_digest": "expected_benchmark_digest",
        "dataset_sha256": "expected_dataset_sha256",
        "bfcl_concurrency_grid": "bfcl_concurrency_grid",
    }
    return {key: deepcopy(pin[field]) for field, key in fields.items() if pin.get(field)}


def apply_pin(context: dict, pin: dict) -> None:
    """Plugins may add attribution. They may not change the execution plan."""
    if not pin:
        return
    if pin.get("id") != context["benchmark_slug"]:
        raise EvaluatorRejected("Queued benchmark slug does not match the job")
    params = expected_params(pin)
    supplied = context.get("extra_body", {}).pop("extra_params", {}) or {}
    if any(params.get(k) != v for k, v in supplied.items()):
        raise EvaluatorRejected("Submission extras conflict with the queued benchmark")
    context["extra_params"] = params
    context["receipt"] = {}


def verify_response(raw: dict, params: dict) -> None:
    for field in ("benchmark_id", "benchmark_config_hash", "benchmark_digest"):
        key = f"expected_{field}"
        if key in params and raw.get(field) != params[key]:
            raise EvaluatorRejected(f"LLMBench returned a different {field}")


def checked_outcome(run, outcome: EvalOutcome) -> EvalOutcome:
    """A rejected response must not enter measurement_of via raw.status == done."""
    pin = run.job.benchmark_pin if run.job is not None else None
    if not pin or outcome.status == EvalStatus.RUNNING:
        return outcome
    raw = outcome.raw or {}
    if raw.get("status") != "done" and outcome.status != EvalStatus.PASSED:
        return outcome
    try:
        params = expected_params(pin)
        verify_response(raw, params)
        receipt = run.benchmark_receipt or {}
        if receipt and (
            str(raw.get("id")) != run.llmbench_submission_id
            or raw.get("execution_digest") != receipt["execution_digest"]
            or raw.get("benchmark_digest") != receipt["benchmark_digest"]
            or raw.get("extra_params") != receipt["extra_params"]
            or not isinstance(raw.get("run_attempts"), int)
            or raw["run_attempts"] < 1
        ):
            raise EvaluatorRejected("LLMBench result does not match the accepted submission")
    except EvaluatorRejected as exc:
        return EvalOutcome(status=EvalStatus.FAILED, error=str(exc),
                           raw={"status": "rejected", "error": str(exc)})
    return outcome
