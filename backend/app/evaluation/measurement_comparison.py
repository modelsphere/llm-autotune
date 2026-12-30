"""Compare frozen measurements after the caller has judged each under one objective."""

from __future__ import annotations

from dataclasses import dataclass

from app.evaluation.bfcl_comparison import bfcl_protocol_differences, bfcl_slo
from app.evaluation.scenarios import is_bfcl, is_replay, is_scenario, is_sweep
from app.evaluation.track_metrics import comparison


@dataclass(frozen=True)
class MeasurementEvidence:
    reports: list[dict]
    slug: str = ""
    config_hash: str = ""
    dataset_build_id: str = ""
    # Only the owner of a Track can establish these from its accepted origins.
    track_id: int | None = None
    batch: int = 0
    calibrated_hashes: tuple[str, ...] = ()
    measured: bool = True

    def instances(self) -> dict[str, dict]:
        return {r.get("module") or r.get("module_name") or "": r for r in self.reports}


def _has_protocol(report: dict, dataset: str) -> bool:
    """Cross-definition comparisons require positive evidence, not inferred defaults."""
    params = report.get("params") or {}
    if is_bfcl(report):
        return bool(
            params.get("task_set") and params.get("case_selection")
            and params.get("cases_per_category")
            and (params.get("concurrency_grid") or params.get("concurrency"))
        )
    if is_replay(report):
        return bool(dataset and params.get("schedule"))
    if is_sweep(report):
        return bool(params.get("input_tokens") and params.get("output_tokens")
                    and (params.get("concurrencies") or params.get("search_mode")
                         or params.get("concurrency")))
    return bool(params)


def _params(report: dict, dataset: str) -> dict:
    result = dict(report.get("params") or {})
    # The pin is copied per submission, even for the exact same dataset.
    if is_replay(report) and dataset:
        result.pop("dataset_path", None)
    return result


def protocol_differences(base: MeasurementEvidence, other: MeasurementEvidence) -> list[dict]:
    """One protocol decision for a board row, a validation result or an Agent Run."""
    left, right = base.instances(), other.instances()
    measured = base.measured and other.measured
    a, b = base.dataset_build_id, other.dataset_build_id
    reasons = []
    if a != b and (measured or (a and b)):
        reasons.append({
            "code": "dataset_differs", "field": "dataset_build_id", "baseline": a, "attempt": b,
            "detail": "Dataset builds differ or one build is missing",
        })
    same_track = base.track_id is not None and base.track_id == other.track_id
    if same_track and base.batch != other.batch:
        reasons.append({"code": "batch_differs", "field": "measurement_batch",
                        "detail": "Measurements belong to different Track batches"})
    hashes = {base.config_hash, other.config_hash}
    changed = base.slug != other.slug
    same_source = not changed and len(hashes) == 1
    if not same_source and (measured or changed or "" not in hashes):
        calibrated = (
            not changed and same_track and any(is_bfcl(r) for r in base.reports)
            and hashes.issubset(base.calibrated_hashes) and hashes.issubset(other.calibrated_hashes)
        )
        verified = (
            changed and same_track and measured and base.slug and other.slug and "" not in hashes
            and left and right and all(_has_protocol(r, a) for r in base.reports)
            and all(_has_protocol(r, b) for r in other.reports)
        )
        if not (verified or calibrated):
            reasons.append({
                "code": "benchmark_differs",
                "field": "benchmark_slug" if changed else "config_hash_frozen",
                "baseline": base.slug if changed else base.config_hash,
                "attempt": other.slug if changed else other.config_hash,
                "detail": "Insufficient evidence of matching Benchmark definitions",
            })

    def bfcl(instances):
        return {k: r.get("params") or {} for k, r in instances.items() if is_bfcl(r)}

    if measured and any(len(keys) != len(e.reports) or "" in keys
                        for keys, e in ((left, base), (right, other))):
        reasons.append({"code": "module_identity_missing",
                        "detail": "A module lacks a unique instance key"})
    reasons.extend(bfcl_protocol_differences(
        bfcl(left), bfcl(right), bfcl_only=all(is_bfcl(r) for r in [*base.reports, *other.reports]),
        baseline_slo=bfcl_slo(base.reports), attempt_slo=bfcl_slo(other.reports), measured=measured,
    ))
    for key in sorted(left.keys() | right.keys()):
        first, second = left.get(key), right.get(key)
        if is_bfcl(first or {}) or is_bfcl(second or {}):
            continue
        if (not first or not second or
                (first.get("module_name") or key.split("#")[0]) !=
                (second.get("module_name") or key.split("#")[0])):
            if measured:
                reasons.append({"code": "module_differs", "module": key,
                                "detail": "The same module instance was not measured"})
            continue
        p, q = _params(first, a), _params(second, b)
        for field in sorted(p.keys() | q.keys()):
            x, y = p.get(field), q.get(field)
            if x == y or (not measured and None in (x, y)):
                continue
            # Never echo arbitrary module config (e.g. judge credentials) to clients.
            issue = {"code": "module_params_differ", "module": key, "field": field,
                     "detail": f"{key} differs in {field}"}
            if is_scenario(first) and all(type(n) in (float, int) for n in (x, y)):
                issue.update(baseline=x, attempt=y)
            reasons.append(issue)
    return reasons


def compare_measurements(
    base: MeasurementEvidence, other: MeasurementEvidence, *,
    reference: float | None, value: float | None, direction: str,
) -> dict:
    """Pass qualified values only. A diagnostic comparison cannot produce a gain."""
    reasons = protocol_differences(base, other)
    result = comparison(None if reasons else value, reference, direction)
    reason = reasons[0]["detail"] if reasons else ""
    if not reason and result["gain"] is None:
        reason = "Invalid reference value" if not reference else "No qualified measurement"
    return {**result, "reason": reason}
