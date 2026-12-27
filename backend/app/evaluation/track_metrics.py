"""One judgement for Hub, Arena and final checks. Inputs are never mutated."""

from __future__ import annotations

import math
import re
from copy import deepcopy

from app.evaluation.bfcl_sweep import BFCL_SCAN_METRIC_KEYS
from app.evaluation.point_values import BFCL, SWEEP, derived, finite, points_for, ref_key
from app.evaluation.track_rules import compile_limits, sweep_limits
from app.measures import Reader, RefError, is_measure_ref, main_scenario, parse
from app.measures.adapters import OPENCOMPASS_TASKS, sweep_point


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


def _implicit_ref(key):
    if not is_measure_ref(key):
        return None
    try:
        ref = parse(key)
    except RefError:
        return None
    return ref if ref.point is None else None


def _get(reader, key, rule=None, *, selected=None):
    # Keep exact typed readings and explicit :cN / :peak queries intact. An
    # implicit legacy measure must follow the judgement, not the diagnostic
    # adapter's independent choice of an operating point.
    if selected and not ("/" in key and key in reader.metrics):
        if ref := _implicit_ref(key):
            scenario = main_scenario(reader.scenarios, ref.scenario)
            if scenario and scenario.family == SWEEP and scenario.key in selected:
                level = selected[scenario.key]["concurrency"]
                value = scenario.points.get(f"c{level}", {}).get(ref.key)
                return value if finite(value) else None
    value = reader.metrics.get(key)
    if finite(value):
        module, _, task = key.partition(".")
        if (
            module.split("#")[0] == "opencompass"
            and task in OPENCOMPASS_TASKS
            and rule
            and 1 < value <= 100
            and max(rule.get("min", 0), rule.get("max", 0)) <= 1
        ):
            return value / 100
        return value
    if key in reader.metrics:
        return None
    return metric_value(reader, key)


def _miss(value, rule):
    if not finite(value):
        return "was not reported"
    lo, hi = rule.get("min"), rule.get("max")
    if lo is not None and (value < lo or value == lo and rule.get("min_strict")):
        return f"{value} is below its floor {lo}" if value < lo else f"must exceed {lo}"
    if hi is not None and (value > hi or value == hi and rule.get("max_strict")):
        return f"{value} exceeds {hi}" if value > hi else f"must be below {hi}"
    return ""


def comparison(value, reference, direction="maximize"):
    """Gain is signed relative change. Ratio is improvement-oriented for positive rates."""
    result = {"gain": None, "ratio": None}
    if not finite(value) or not finite(reference) or not reference:
        return result
    lower = direction == "minimize"
    gain = (reference - value if lower else value - reference) / abs(reference)
    ratio = (reference / value if value else None) if lower else value / reference
    return {"gain": gain if finite(gain) else None, "ratio": ratio if finite(ratio) else None}


def evaluate_track(
    metrics,
    reports,
    cards,
    objective,
    floors,
    rules=None,
    *,
    direction=None,
    redlines=(),
    unit=None,
    required_instances=(),
):
    """Choose once per instance. The input evidence remains reusable under later revisions."""
    objective = ref_key(objective)
    rules = rules or {}
    limits = compile_limits(floors, rules, redlines)
    managed = any(r.get("measurement") is not None for r in reports)
    raw = {} if managed or required_instances else dict(metrics)
    reports = deepcopy(reports)
    indexed = {str(r.get("module") or r.get("module_name")): r for r in reports}
    if len(indexed) != len(reports):
        raise ValueError("duplicate measurement instance")
    for key in raw:
        module = key.partition(".")[0]
        if module.split("#")[0] in (BFCL, SWEEP) and module not in indexed and "/" not in module:
            report = {"module": module, "bounds": [], "passed": True}
            indexed[module] = report
            reports.append(report)
    failures, missing, checked, selected, reasons = {}, [], {}, {}, {}
    status = ""
    for name in required_instances:
        if indexed.get(name, {}).get("measurement") is None:
            missing.append(name + ".measurement")
            failures[name] = "missing structured measurement"
    for module, report in indexed.items():
        family = module.split("#")[0]
        state = str(report.get("status") or "").lower()
        params = report.get("params") or {}
        structured = report.get("measurement") is not None
        canceled = state in {"canceled", "cancelled", "aborted"} or (
            not structured and raw.get(module + ".sweep_canceled") in (1, True, "1", "true")
        )
        if canceled or report.get("error") or state in {"failed", "skipped", "aborted"}:
            status = "cancelled" if canceled else "failed"
            failures[module] = report.get("error") or ("cancelled scan" if canceled else state)
            report.update(passed=False, error=failures[module])
            continue
        if not structured and family not in (BFCL, SWEEP):
            continue
        if (
            family == SWEEP
            and not structured
            and not params.get("search_mode")
            and not params.get("report_level")
            and not raw.get(module + ".search_probes")
        ):
            # Pre-grid records don't establish whether a level was a probe. Keep the
            # original published scalars for archival display only.
            continue
        points = list(points_for(module, report, raw, cards))
        if not points and not structured:
            if raw.get(module + ".sweep_points_completed") or (
                family == SWEEP and params.get("search_mode") == "auto"
            ):
                missing.append(module + ".levels")
                failures[module] = "scan levels were not recorded"
                report.update(passed=False, error=failures[module])
            else:
                derived(raw, module, cards)
            continue
        # Never mix a prior representative or a previous judgement with the selected point.
        prefix = module + "."
        for key in list(raw):
            if (
                key.startswith(module + "/")
                or key.startswith(prefix)
                and not (
                    key[len(prefix) :] in BFCL_SCAN_METRIC_KEYS
                    and key != prefix + "reported_concurrency"
                    or re.match(r"c\d+\.", key[len(prefix) :])
                    and not structured
                )
            ):
                raw.pop(key)
        if not structured:
            for b in report.get("bounds") or []:
                key = prefix + b["metric"]
                if b.get("role") == "redline" and key not in limits:
                    limits[key] = {s: b[s] for s in ("min", "max") if b.get(s) is not None}
        if family == SWEEP:
            for key, rule in sweep_limits(params, defaults=structured, recorded=True).items():
                for side, bound in rule.items():
                    current = limits.setdefault(prefix + key, {})
                    if current.get(side) is not None and current[side] != bound:
                        failures[module] = f"{prefix}{key} differs from measured Sweep SLO"
                        status = "incomparable"
                    current[side] = bound
        if family == "replay" and params.get("schedule") == "timed":
            limits[prefix + "fell_behind"] = {"max": 0}
        local = {
            k: r
            for k, r in limits.items()
            if k.startswith((prefix, module + "/"))
            and k.removeprefix(prefix) not in BFCL_SCAN_METRIC_KEYS - {"reported_concurrency"}
        }
        sweep_refs = {}
        if family == SWEEP:
            for k in local:
                if k.startswith(module + "/") and (ref := _implicit_ref(k)):
                    sweep_refs[k] = ref.key
        mode = params.get("report_level", "slo_best") if family == SWEEP else "slo_best"
        if params.get("search_mode") == "auto":
            mode = "auto"
        eligible, rejected = [], []
        is_scan = family in (BFCL, SWEEP) and (
            family == SWEEP or len(points) > 1 or params.get("concurrency_grid") or not structured
        )
        for pid, level, values, unavailable, issue in points:
            if level is not None:
                values[prefix + "reported_concurrency"] = level
            if is_scan and level is not None and (not structured or mode != "auto" or not issue):
                for key, v in values.items():
                    if key.startswith(prefix) and key != prefix + "reported_concurrency":
                        raw[f"{prefix}c{level}.{key[len(prefix) :]}"] = v
                raw[f"{prefix}c{level}.valid"] = int(not issue)
            if mode == "fixed" and level != params.get("fixed_level"):
                continue
            # The candidate has scalar readings, without the scan's cN groups.
            # Project legacy constraints locally and keep projected aliases out
            # of the evidence and the published metrics.
            candidate = values
            if sweep_refs and level is not None:
                fields = {k[len(prefix):]: v for k, v in values.items() if k.startswith(prefix)}
                point = sweep_point(fields, level, cards, params)
                candidate = {k: point.get(name) for k, name in sweep_refs.items()}
                candidate.update(values)
            reader = Reader(candidate, [report], cards)
            bad = {
                k: unavailable.get(k) or msg
                for k, r in local.items()
                if (msg := _miss(_get(reader, k, r), r))
            }
            weight = values.get(prefix + "total_tpm") if is_scan else 0
            if not finite(weight):
                bad[prefix + "total_tpm"] = "was not reported"
            if issue or not finite(weight) or is_scan and mode == "slo_best" and bad:
                rejected.append({"point_id": pid, "level": level, "error": issue, "limits": bad})
                continue
            eligible.append((weight, -(level or 0), pid, level, values, unavailable))
        reasons[module] = rejected
        if not eligible:
            failures[module] = f"No {family} point meets the requirements"
            if not rejected or all(
                r["error"]
                or any(
                    msg
                    in (
                        "was not reported",
                        "collection_failed",
                        "no_samples",
                        "insufficient_coverage",
                        "no_stream_timing",
                        "no_steady_window",
                    )
                    for msg in r["limits"].values()
                )
                for r in rejected
            ):
                missing.append(module + ".point")
            report.update(passed=False, error=failures[module])
            continue
        _, _, pid, level, values, unavailable = max(eligible, key=lambda e: e[:2])
        raw.update(values)
        selected[module] = {"point_id": pid, "concurrency": level, "missing": unavailable}
        report.update(passed=True, error="")
        for b in report.get("bounds") or []:
            key = prefix + b["metric"]
            rule = limits.get(key, b)
            v = values.get(key)
            b.update(actual=v, ok=not _miss(v, rule), min=rule.get("min"), max=rule.get("max"))
    reader = Reader(raw, reports, cards)
    for key, rule in limits.items():
        if any(key.startswith((m + ".", m + "/")) for m in indexed if m in failures):
            continue
        n = _get(reader, key, rule, selected=selected)
        checked[key] = n
        if msg := _miss(n, rule):
            if n is None:
                missing.append(key)
            failures[key] = f"{key} {msg}"
    value = _get(reader, objective, selected=selected) if objective else None
    for report in reports:
        if report.get("measurement") is None:
            continue
        name = report.get("module") or report["module_name"]
        prefix = name + "."
        bounds = [
            {
                "role": "redline",
                "metric": k.removeprefix(prefix),
                "min": r.get("min"),
                "max": r.get("max"),
                "actual": checked.get(k),
                "ok": k in checked and k not in failures,
            }
            for k, r in limits.items()
            if k.startswith((prefix, name + "/"))
        ]
        report["bounds"] = bounds
        report["passed"] = not any(
            k == name or k.startswith((prefix, name + "/")) for k in failures
        )
    if objective and value is None and not failures:
        failures[objective] = "ranking metric missing"
        missing.append(objective)
    if status or any(m in failures for m in indexed):
        value = None
    if not status:
        status = "insufficient_evidence" if missing else "unqualified" if failures else "qualified"
    return {
        "metrics": raw,
        "reports": reports,
        "value": value,
        "failures": failures,
        "missing": missing,
        "checked": checked,
        "status": status,
        "selected": selected,
        "rejected": reasons,
        "limits": limits,
        "version": 1,
        "direction": direction or rules.get(objective, {}).get("direction") or "maximize",
        "unit": unit
        or rules.get(objective, {}).get("unit")
        or ("token/min" if "_tpm" in objective else None),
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
    result = evaluate_track(
        reader.metrics,
        reader._reports or [],
        reader._cards,
        doc["objective"]["metric"],
        {q["task"]: q["floor"] for q in doc.get("quality") or [] if q.get("floor") is not None},
        doc.get("metric_rules"),
        direction=doc["objective"].get("direction"),
        unit=doc["objective"].get("unit"),
        redlines=doc.get("redlines") or [],
    )

    for q in doc.get("quality") or []:
        if q.get("floor") is None:
            key = q["task"]
            if (
                metric_value(Reader(result["metrics"], result["reports"], reader._cards), key)
                is None
            ):
                result["missing"].append(key)
                result["failures"][key] = "quality measurement unavailable"
                if result["status"] == "qualified":
                    result["status"] = "insufficient_evidence"
    return result
