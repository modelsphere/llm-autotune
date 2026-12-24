"""One judgement for Hub, Arena and final checks. Inputs are never mutated."""

from __future__ import annotations

import math
from copy import deepcopy
from typing import Any

from app.evaluation.bfcl_sweep import bfcl_levels, select_bfcl_level
from app.measures import Reader


def quality_key(task: str) -> str:
    if "/" in task or "." in task:
        return task
    return f"opencompass/accuracy[{task}]"


def metric_value(reader: Reader, key: str) -> float | None:
    module, _, name = key.partition(".")
    if module.split("#")[0] == "opencompass" and name and not name.startswith("accuracy["):
        # Use the same fraction for historic percentage-valued task scores.
        normalized = reader.get(f"{module}/accuracy[{name}]")
        if normalized is not None:
            return normalized
    value = reader.get(key)
    if value is None and "." not in key and "/" not in key:
        for alias in (quality_key(key), f"{key}.accuracy", f"accuracy[{key}]"):
            value = reader.get(alias)
            if value is not None:
                break
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    if key.endswith(".total_tpm_card_norm") and reader._cards and reader._cards > 0:
        total = metric_value(reader, key.removesuffix("_card_norm"))
        if total is not None:
            return total * 8 / reader._cards
    return None


def evaluate_track(
    metrics: dict,
    reports: list,
    cards: float | None,
    objective: str,
    floors: dict,
    rules: dict | None = None,
    *,
    selector=select_bfcl_level,
) -> dict[str, Any]:
    """Apply per-instance bounds before selecting a BFCL point, including on references."""
    raw = dict(metrics)
    reports = deepcopy(reports)
    rules = rules or {}
    limits = {key: dict(rule) for key, rule in rules.items()}
    for key, floor in floors.items():
        rule = limits.setdefault(key, {})
        rule["min"] = max(floor, rule["min"]) if rule.get("min") is not None else floor
    failures: dict[str, str] = {}
    missing: list[str] = []
    checked: dict[str, float | None] = {}
    indexed = {str(r.get("module") or r.get("module_name")): r for r in reports}
    for module, report in indexed.items():
        status = str(report.get("status") or "").lower()
        if report.get("error") or status in {"failed", "canceled", "cancelled", "aborted"}:
            failures[module] = report.get("error") or status
    for key in raw:
        module = key.partition(".")[0]
        if module.split("#")[0] == "bfcl_v4" and module not in indexed:
            report = {"module": module, "bounds": [], "passed": True}
            indexed[module] = report
            reports.append(report)
    for module, report in indexed.items():
        if module.split("#")[0] != "bfcl_v4" or module in failures:
            continue
        if raw.get(f"{module}.sweep_canceled") in (1, True, "1", "true"):
            report.update(passed=False, error="cancelled scan")
            failures[module] = "cancelled scan"
            continue
        levels = bfcl_levels(metrics, module)
        if not levels:
            # Scalar-only BFCL runs are valid. A recorded scan without its levels
            # cannot be re-selected from the diagnostic representative.
            if raw.get(f"{module}.sweep_points_completed") and any(
                key.startswith(module + ".")
                and (r.get("min") is not None or r.get("max") is not None)
                for key, r in limits.items()
            ):
                missing.append(f"{module}.levels")
                failures[module] = "BFCL scan levels were not recorded"
                report.update(passed=False, error=failures[module])
            continue
        bounds = report.setdefault("bounds", [])
        for key, rule in limits.items():
            if not key.startswith(module + ".") or (
                rule.get("min") is None and rule.get("max") is None
            ):
                continue
            name = key[len(module) + 1 :]
            bound = next((b for b in bounds if b.get("metric") == name), None)
            if bound is None:
                bound = {"metric": name}
                bounds.append(bound)
            for side in ("min", "max"):
                if rule.get(side) is not None:
                    bound["role"] = "redline"
                    bound[side] = rule[side]
        # A derived eight-card limit must be checked on each point, before selection.
        points = metrics
        if cards and cards > 0 and f"{module}.total_tpm_card_norm" in limits:
            points = dict(metrics)
            for level in levels:
                total = level["metrics"].get("total_tpm")
                if isinstance(total, (float, int)) and not isinstance(total, bool):
                    key = f"{module}.c{level['concurrency']}.total_tpm_card_norm"
                    points[key] = total * 8 / cards
        best = selector(points, report)
        if best is None:
            report["passed"] = False
            report["error"] = report.get("error") or "No BFCL point meets the quality requirements"
            failures[module] = report["error"]
            continue
        for level in levels:
            for name in level["metrics"]:
                raw.pop(f"{module}.{name}", None)
        raw.pop(f"{module}.total_tpm_card_norm", None)
        raw.update({f"{module}.{k}": v for k, v in best["metrics"].items()})
        if cards and cards > 0:
            raw[f"{module}.total_tpm_card_norm"] = best["metrics"]["total_tpm"] * 8 / cards
        raw[f"{module}.reported_concurrency"] = best["concurrency"]
        report.update(passed=True, error="")
        for bound in bounds:
            v = raw.get(f"{module}.{bound['metric']}")
            bound.update(
                actual=v,
                ok=isinstance(v, (float, int))
                and not isinstance(v, bool)
                and math.isfinite(v)
                and (bound.get("min") is None or v >= bound["min"])
                and (bound.get("max") is None or v <= bound["max"]),
            )
    reader = Reader(raw, reports, cards)
    for key, rule in limits.items():
        low, high = rule.get("min"), rule.get("max")
        if low is None and high is None:
            continue
        n = metric_value(reader, key)
        if (
            key.startswith("opencompass")
            and "." in key
            and ((low is not None and low > 1) or (high is not None and high > 1))
        ):
            # Preserve raw performance units and historical percentage-valued limits.
            v = raw.get(key)
            n = (
                v
                if isinstance(v, (float, int)) and not isinstance(v, bool) and math.isfinite(v)
                else None
            )
        checked[key] = n
        if n is None:
            missing.append(key)
            failures[key] = f"{key} was not reported"
        elif low is not None and n < low:
            failures[key] = f"{key} {n} is below its floor {low}"
        elif high is not None and n > high:
            failures[key] = f"{key} {n} exceeds {high}"
    # Keep raw objective units. Only accuracy constraints use normalized task shares.
    value = reader.get(objective) if objective else None
    if not isinstance(value, (float, int)) or isinstance(value, bool) or not math.isfinite(value):
        value = None
    if value is None and objective.endswith(".total_tpm_card_norm") and cards and cards > 0:
        total = metric_value(reader, objective.removesuffix("_card_norm"))
        if total is not None:
            value = total * 8 / cards
    return {
        "metrics": raw,
        "reports": reports,
        "value": value,
        "failures": failures,
        "missing": missing,
        "checked": checked,
    }


def only_metric_rejection(doc: dict, reader: Reader) -> bool:
    """Require explicit failed redlines with measurements, and no execution failure."""
    controlled = {q["task"] for q in doc.get("quality") or [] if q.get("floor") is not None}
    controlled.update(
        k
        for k, rule in (doc.get("metric_rules") or {}).items()
        if rule.get("min") is not None or rule.get("max") is not None
    )
    found = False
    for report in reader._reports or []:
        module = str(report.get("module") or report.get("module_name"))
        if report.get("error") or report.get("status") not in ("done", "completed", "succeeded"):
            return False
        if report.get("passed") is True:
            continue
        failed = [
            b
            for b in report.get("bounds") or []
            if b.get("role") == "redline" and b.get("ok") is False
        ]
        if not failed or any(
            f"{module}.{b['metric']}" not in controlled or b.get("actual") is None for b in failed
        ):
            return False
        found = True
    return found


def target_verdict(doc: dict, reader: Reader) -> dict:
    return evaluate_track(
        reader.metrics,
        reader._reports or [],
        reader._cards,
        doc["objective"]["metric"],
        {q["task"]: q["floor"] for q in doc.get("quality") or [] if q.get("floor") is not None},
        doc.get("metric_rules"),
    )
