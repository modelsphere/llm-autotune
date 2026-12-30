"""Compare frozen measurements after the caller has judged each under one objective."""

from __future__ import annotations

from dataclasses import dataclass

from app.datasets.pinning import dataset_of
from app.datasets.profiles import same_dataset
from app.evaluation.bfcl_comparison import bfcl_protocol_differences, bfcl_slo
from app.evaluation.point_values import finite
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
    dataset_sha256: str = ""
    dataset_label: str = ""
    metric: str = ""
    direction: str = ""
    unit: str = ""

    def instances(self) -> dict[str, dict]:
        return {r.get("module") or r.get("module_name") or "": r for r in self.reports}


def frozen_dataset(raw: dict, metrics: dict, pin: dict) -> tuple[str, str]:
    """Use evidence from this submission. A workspace label is not a dataset build."""
    build, sha = dataset_of(metrics) or ("", "")
    return (
        str(raw.get("dataset_build_id") or build),
        str(raw.get("dataset_sha256") or sha or pin.get("dataset_sha256") or ""),
    )


def _replay_dataset(report: dict, primary: str) -> str:
    if (report.get("module") or report.get("module_name")) == "replay":
        return primary
    return report.get("dataset_id") or report.get("dataset_sha256") or ""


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
        return bool(_replay_dataset(report, dataset) and params.get("schedule"))
    if is_sweep(report):
        return bool(params.get("input_tokens") and params.get("output_tokens")
                    and (params.get("concurrencies") or params.get("search_mode")
                         or params.get("concurrency")))
    return bool(params)


def _params(report: dict, dataset: str) -> dict:
    result = dict(report.get("params") or {})
    # The pin is copied per submission, even for the exact same dataset.
    if is_replay(report) and _replay_dataset(report, dataset):
        result.pop("dataset_path", None)
    return result


def _dataset_differences(
    a: str, b: str, sha: str, other_sha: str, measured: bool,
) -> list[dict]:
    reasons = []
    if a != b and (measured or (a and b)):
        reasons.append({
            "code": "dataset_differs", "field": "dataset_build_id", "baseline": a, "attempt": b,
            "detail": "Dataset builds differ or one build is missing",
        })
    if measured and (sha or other_sha) and not same_dataset(sha, other_sha):
        reasons.append({"code": "dataset_differs", "field": "dataset_sha256",
                        "detail": "Dataset content differs or a dataset digest is missing"})
    return reasons


def protocol_differences(base: MeasurementEvidence, other: MeasurementEvidence) -> list[dict]:
    """One protocol decision for a board row, a validation result or an Agent Run."""
    left, right = base.instances(), other.instances()
    measured = base.measured and other.measured
    a, b = base.dataset_build_id, other.dataset_build_id
    sha, other_sha = base.dataset_sha256, other.dataset_sha256
    reasons = _dataset_differences(a, b, sha, other_sha, measured)
    if measured and not (a or b or sha or other_sha) and base.dataset_label != other.dataset_label:
        reasons.append({"code": "dataset_differs", "field": "dataset",
                        "detail": "Workspace datasets differ"})
    # Only a frozen build or content digest can justify ignoring Replay's temporary path.
    a, b = a or sha, b or other_sha
    if base.metric and other.metric:
        if (base.metric, base.direction) != (other.metric, other.direction):
            reasons.append({
                "code": "ranking_objective_differs", "field": "ranking_objective",
                "baseline": {"target_metric": base.metric, "direction": base.direction},
                "attempt": {"target_metric": other.metric, "direction": other.direction},
                "detail": "Ranking metric or direction differs",
            })
        if measured and base.unit != other.unit:
            reasons.append({"code": "ranking_unit_differs", "field": "ranking_unit",
                            "baseline": base.unit, "attempt": other.unit,
                            "detail": "Ranking units differ or one unit is missing"})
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
        if key != "replay" and is_replay(first):
            issues = _dataset_differences(
                first.get("dataset_id", ""), second.get("dataset_id", ""),
                first.get("dataset_sha256", ""), second.get("dataset_sha256", ""), measured,
            )
            reasons.extend({**issue, "module": key} for issue in issues)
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
    reference: float | None, value: float | None, direction: str, include_reasons: bool = False,
) -> dict:
    """Pass qualified values only. A diagnostic comparison cannot produce a gain."""
    reasons = protocol_differences(base, other)
    reason = reasons[0]["detail"] if reasons else ""
    if not reason and any(item.direction and item.direction != direction for item in (base, other)):
        reason = "Ranking direction differs"
    result = comparison(None if reason else value, reference, direction)
    if not reason and result["gain"] is None:
        reason = ("Invalid reference value" if not finite(reference) or not reference
                  else "No qualified measurement")
    if include_reasons and reasons:
        result["reasons"] = reasons
    return {**result, "reason": reason}
