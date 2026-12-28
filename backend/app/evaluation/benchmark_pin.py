"""Carry LLMBench identity through resource waits, submission and result collection."""

from copy import deepcopy
from typing import Any

from app.evaluation.base import EvalOutcome, EvalStatus, EvaluatorRejected


def reference(held: dict[str, Any]) -> dict[str, Any]:
    """Keep the public slug separate from LLMBench's numeric database ID."""
    ref = {"id": held.get("slug"), "benchmark_hash": held.get("config_hash") or ""}
    if held.get("id") is not None:
        ref["benchmark_id"] = held["id"]
    if held.get("measurement_only") is True:
        ref["measurement_only"] = True
    if held.get("sealed_digest"):
        ref["benchmark_digest"] = held["sealed_digest"]
    return ref


def selected(benchmark: dict[str, Any], dataset=None) -> dict[str, Any]:
    """Discard specs and exports, which can include private endpoint parameters."""
    keys = (
        "id", "benchmark_hash", "benchmark_id", "benchmark_digest", "dataset_sha256",
        "measurement_only",
    )
    ref = {k: benchmark[k] for k in keys if k in benchmark}
    if dataset and dataset.frozen_name and dataset.sha256:
        ref["dataset_sha256"] = dataset.sha256
    return ref


def evaluation_rules_missing(pin: dict | None) -> bool:
    """A sealed measurement has no native verdict to fall back to."""
    if not pin or not pin.get("measurement_only"):
        return False
    rules = pin.get("evaluation")
    objective = rules.get("objective") if isinstance(rules, dict) else None
    metric = objective.get("metric") if isinstance(objective, dict) else None
    return not isinstance(metric, str) or not metric.strip()


def rule_pin(doc):
    return {
        k: deepcopy(doc[k])
        for k in ("objective", "quality", "metric_rules", "redlines")
        if k in doc
    }


def workspace_rules(doc: dict, *, final: bool) -> dict:
    """A split target collects its quality tasks only on the final benchmark."""
    if doc.get("final_benchmark") and not final:
        return {**doc, "quality": []}
    return doc


def workspace_pin(ws, doc, benchmark, label, *, final=False):
    rules = workspace_rules(doc, final=final)
    return {
        **selected(benchmark),
        **({"evaluation": rule_pin(rules)} if benchmark.get("measurement_only") else {}),
        "target_id": ws.target_id,
        "target_revision": ws.target_revision,
        "track_revision": doc.get("track_revision"),
        "dataset": label,
    }


def expected_params(pin: dict[str, Any]) -> dict[str, Any]:
    fields = {
        "measurement_only": "expected_measurement_only",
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
    if ("expected_measurement_only" in params
            and raw.get("measurement_only") is not params["expected_measurement_only"]):
        raise EvaluatorRejected("LLMBench did not confirm the requested measurement mode")
    for field in ("benchmark_id", "benchmark_config_hash", "benchmark_digest"):
        key = f"expected_{field}"
        if key in params and raw.get(field) != params[key]:
            raise EvaluatorRejected(f"LLMBench returned a different {field}")


def _verify_result(run, raw, pin):
    params = expected_params(pin)
    verify_response(raw, params)
    receipt = run.benchmark_receipt or {}
    if receipt and (
        str(raw.get("id")) != run.llmbench_submission_id
        or raw.get("measurement_digest") != receipt.get("measurement_digest")
        or raw.get("measurement_only", False) is not receipt.get("measurement_only", False)
        or raw.get("execution_digest") != receipt["execution_digest"]
        or raw.get("benchmark_digest") != receipt["benchmark_digest"]
        or raw.get("extra_params") != receipt["extra_params"]
        or not isinstance(raw.get("run_attempts"), int)
        or raw["run_attempts"] < 1
    ):
        raise EvaluatorRejected("LLMBench result does not match the accepted submission")


def verify_measurement_identity(run, raw):
    """Match the accepted submission without applying today's measurement or target rules."""
    pin = run.job.benchmark_pin if run.job else None
    receipt = run.benchmark_receipt
    required = ("measurement_digest", "execution_digest", "benchmark_digest")
    if not pin or not receipt or "extra_params" not in receipt or not all(
        receipt.get(key) for key in required
    ):
        raise EvaluatorRejected("Missing accepted measurement identity")
    _verify_result(run, raw, pin)


def checked_measurements(run, raw):
    """Read pinned evidence for the rule engine without creating a native verdict."""
    from app.measures.measurements import read_measurements

    verify_measurement_identity(run, raw)
    return read_measurements(raw)


def checked_outcome(run, outcome: EvalOutcome) -> EvalOutcome:
    """A rejected response must not enter measurement_of via raw.status == done."""
    pin = run.job.benchmark_pin if run.job is not None else None
    if outcome.status == EvalStatus.RUNNING:
        return outcome
    raw = outcome.raw or {}
    if raw.get("status") != "done" and outcome.status != EvalStatus.PASSED:
        return outcome
    try:
        if raw.get("measurement_only"):
            from app.control.orchestrator.jobs import cards_of
            from app.evaluation.llmbench import module_reports
            from app.evaluation.track_metrics import target_verdict
            from app.measures import Reader

            doc = (pin or {}).get("evaluation") or {}
            if not (pin or {}).get("measurement_only") or evaluation_rules_missing(pin):
                raise EvaluatorRejected("No pinned evaluation rules for managed measurement")
            checked_measurements(run, raw)
            verdict = target_verdict(doc, Reader({}, module_reports(raw), cards_of(run.job)))
            return EvalOutcome(
                status=EvalStatus.FAILED if verdict["failures"] else EvalStatus.PASSED,
                metrics=verdict["metrics"],
                unqualified=verdict["status"] == "unqualified",
                raw=raw,
                error="; ".join(verdict["failures"].values()),
            )
        if pin:
            _verify_result(run, raw, pin)
    except (EvaluatorRejected, ValueError, TypeError, KeyError, OverflowError) as exc:
        return EvalOutcome(
            status=EvalStatus.FAILED, error=str(exc), raw={"status": "rejected", "error": str(exc)}
        )
    return outcome
