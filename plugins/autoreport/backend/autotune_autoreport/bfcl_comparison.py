"""Comparison policy shared with the standalone Hub perf-report skill.

The skill bundles this file so it can run outside the platform installation.
"""

from __future__ import annotations

from typing import Any

TTFT = {
    f"{key}_{stat}_ms": f"{phase} TTFT {stat}"
    for key, phase in (("ttft", "Answer"), ("first_token", "Generation"))
    for stat in ("mean", "p50", "p90", "p99")
}
PROTOCOL_FIELDS = (
    "task_set", "case_selection", "cases_per_category", "concurrency", "concurrency_grid",
    "request_timeout_seconds", "request_retries", "max_seconds", "max_total_seconds",
    "min_ttft_coverage", "min_usage_coverage", "min_cache_usage_coverage",
    "max_generation_tokens", "allow_request_failures", "probe_endpoint", "required_metrics",
    "bfcl_revision", "protocol_hash",
)
OPTIONAL_PROTOCOL_FIELDS = {"max_generation_tokens", "bfcl_revision", "protocol_hash"}
PROTOCOL_DEFAULTS: dict[str, Any] = {
    "task_set": "bfcl-v4-smoke-v1", "case_selection": "head", "cases_per_category": 1,
    "concurrency": 2, "max_seconds": 1800, "request_timeout_seconds": 120,
    "request_retries": 0, "allow_request_failures": False, "probe_endpoint": False,
    "required_metrics": ["accuracy"], "min_ttft_coverage": 0, "min_usage_coverage": 0,
    "min_cache_usage_coverage": 0,
}


def effective_verdicts(results: dict, key: str, *, historical: bool) -> dict[str, dict]:
    # The platform appends confirmed floors after frozen benchmark redlines.
    roles = ("redline",) if historical else ("redline", "quality_floor")
    return {v["metric"]: v for v in results.get("verdicts", [])
            if v["module"] == key and v["role"] in roles}


def hub_ranking(run: dict) -> dict:
    origin = (run.get("launch") or {}).get("origin") or {}
    return (origin.get("extensions") or {}).get("bfcl_report_ranking") or {}


def protocol_of(benchmark: dict, key: str, *, effective_budget: bool = True) -> dict:
    module = next((m for m in benchmark.get("modules", []) if m["key"] == key), None)
    if module is None:
        return {}
    params = module.get("params") or {}
    protocol = {k: params[k] if params.get(k) is not None else PROTOCOL_DEFAULTS.get(k)
                for k in PROTOCOL_FIELDS}
    protocol = {k: value for k, value in protocol.items() if value is not None}
    if grid := protocol.get("concurrency_grid"):
        protocol.pop("concurrency", None)
        if effective_budget:
            protocol.setdefault("max_total_seconds", protocol["max_seconds"] * len(grid))
    else:
        protocol.pop("max_total_seconds", None)
    return protocol


def _recorded_slo(run: dict, key: str) -> dict:
    verdicts = effective_verdicts(run["results"], key, historical=True)
    return {
        name: (v.get("min"), v.get("max")) for name, v in verdicts.items()
        if (name in TTFT or name in {"request_output_tps", "uptime"})
        and (v.get("min") is not None or v.get("max") is not None)
    }


def add_protocol_reasons(doc: dict, benchmarks: dict[int, dict], keys: list[str]) -> None:
    """Catch protocol differences the platform's generic comparison omits."""
    doc["_bfcl_benchmarks"] = benchmarks
    base = doc["baseline"]
    base_id = base["run_id"]
    base_keys = {s["key"] for s in base["results"].get("scenarios", []) if s["kind"] == "bfcl"}
    reasons = doc.setdefault("reasons", [])
    bfcl_only = all(
        scenario["kind"] == "bfcl"
        for run in [base, *doc["attempts"]] for scenario in run["results"].get("scenarios", [])
    ) and all(
        not module.get("is_scenario") or module["key"] in keys
        for benchmark in benchmarks.values() for module in benchmark.get("modules", [])
    )
    for run in [doc["baseline"], *doc["attempts"]]:
        if hub_ranking(run).get("stale_benchmark"):
            reasons.append({
                "code": "bfcl_stale_benchmark", "run_id": run["run_id"],
                "detail": "A configuration was measured under an earlier benchmark version",
            })
    for attempt in doc["attempts"]:
        rid = attempt["run_id"]
        attempt_keys = {s["key"] for s in attempt["results"].get("scenarios", [])
                        if s["kind"] == "bfcl"}
        for key in keys:
            a = protocol_of(benchmarks[base_id], key, effective_budget=not bfcl_only)
            b = protocol_of(benchmarks[rid], key, effective_budget=not bfcl_only)
            if (key in base_keys) != (key in attempt_keys) and (
                base["results"]["status"] == attempt["results"]["status"] == "measured"
            ):
                reasons.append({
                    "code": "bfcl_module_differs", "run_id": rid, "module": key,
                    "detail": "The configurations did not run the same BFCL modules",
                })
                continue
            base_slo, attempt_slo = _recorded_slo(base, key), _recorded_slo(attempt, key)
            if (key in base_keys and key in attempt_keys
                    and base["results"]["status"] == attempt["results"]["status"] == "measured"
                    and base_slo != attempt_slo):
                reasons.append({
                    "code": "bfcl_gate_differs", "run_id": rid, "module": key,
                    "detail": "The configurations were measured under different BFCL SLOs",
                })
            if not a or not b:
                continue
            fields = (a.keys() & b.keys()) | OPTIONAL_PROTOCOL_FIELDS
            differences = {k for k in fields if a.get(k) != b.get(k)}
            if bool(a.get("concurrency_grid")) != bool(b.get("concurrency_grid")):
                differences.add("concurrency_grid")
            elif bfcl_only and differences.intersection(("concurrency", "concurrency_grid")):
                differences.difference_update(("concurrency", "concurrency_grid"))
                # A legacy fingerprint can also contain settings absent from the report.
                # Keep a mismatch when the full protocol cannot be verified.
            if (bfcl_only and a.get("concurrency_grid") and b.get("concurrency_grid")
                    and a.get("max_total_seconds") != b.get("max_total_seconds")):
                differences.add("max_total_seconds")
            for field in sorted(differences):
                if not any(r.get("run_id") == rid and r.get("module") == key
                           and r.get("field") == field for r in reasons):
                    label = ("protocol fingerprint" if field == "protocol_hash"
                             else field.replace("_", " "))
                    reasons.append({
                        "code": "bfcl_protocol_differs", "run_id": rid, "module": key,
                        "field": field, "baseline": a.get(field), "attempt": b.get(field),
                        "detail": f"BFCL protocol differs in {label}",
                    })
    if doc.get("reasons"):
        doc["comparable"] = False


def bfcl_keys(doc: dict) -> list[str]:
    return list(dict.fromkeys(
        scenario["key"] for run in [doc["baseline"], *doc["attempts"]]
        for scenario in run["results"]["scenarios"] if scenario["kind"] == "bfcl"
    ))


def flag(value: Any) -> bool | None:
    if value in (True, 1, "1", "true"):
        return True
    if value in (False, 0, "0", "false"):
        return False
    return None


def scenario_assessment(run: dict, scenario: dict, module: dict, verdicts: dict) -> tuple:
    summary = scenario.get("summary") or {}
    canceled = flag(summary.get("sweep_canceled"))
    scan = bool(scenario.get("levels") or summary.get("concurrency_grid") or canceled
                or summary.get("sweep_points_planned") is not None)
    best = None if canceled else (scenario.get("best_level") or {}).get("case_concurrency")
    passed = module.get("passed")
    if canceled or (scan and best is None) or any(v.get("ok") is False for v in verdicts.values()):
        passed = False
    elif hub_ranking(run).get("eligible") is True:
        passed = True
    if run["results"].get("status") != "measured":
        status = "unfinished"
    elif canceled:
        status = "canceled"
    elif passed is False:
        status = "ineligible"
    elif passed is True:
        status = "passed"
    else:
        status = "unknown"
    return status, scan, canceled, best


def hub_winner(doc: dict) -> dict | None:
    runs = [doc["baseline"], *doc["attempts"]]
    eligible = [run for run in runs if hub_ranking(run).get("eligible") is True]
    return min(eligible, key=lambda run: hub_ranking(run)["order"], default=None)


def _qualifies_for_report(run: dict, keys: list[str]) -> bool:
    results = run["results"]
    if (results.get("status") != "measured" or results.get("passed") is False
            or results.get("feasible") is False):
        return False
    modules = {m["key"]: m for m in results.get("modules", [])}
    scenarios = {s["key"]: s for s in results.get("scenarios", [])}
    for key in keys:
        verdicts = effective_verdicts(results, key, historical=False)
        status, *_ = scenario_assessment(
            run, scenarios.get(key, {}), modules.get(key, {}), verdicts)
        if status != "passed":
            return False
    return True


def _campaign_report_winner(doc: dict, runs: list[dict], keys: list[str]) -> dict | None:
    overall = (doc.get("best") or {}).get("overall")
    if not overall:
        return None
    eligible = [run for run in runs if _qualifies_for_report(run, keys)]
    if overall.get("passed_only") and any(run["run_id"] == overall["run_id"] for run in eligible):
        return overall

    metric = overall.get("by")
    if not metric:
        return None
    objective = (doc.get("benchmark", {}).get("platform") or {}).get("objective") or {}
    entry = doc.get("catalog", {}).get(metric.rsplit(".", 1)[-1]) or {}
    direction = objective.get("direction")
    minimize = direction == "minimize" or (not direction and entry.get("better") == "lower")
    ranked = []
    for run in eligible:
        headline = run["results"].get("headline") or {}
        value = headline.get("ranking_value")
        if headline.get("ranking_metric") == metric and isinstance(value, (int, float)):
            ranked.append((run, value))
    if not ranked:
        return None
    winner, value = (min if minimize else max)(ranked, key=lambda item: item[1])
    return {"run_id": winner["run_id"], "label": winner["label"], "by": metric,
            "value": value, "passed_only": True}


def apply_report_winner(doc: dict, keys: list[str]) -> None:
    """Replace the generic best when Hub ranks or BFCL qualification decides it."""
    if not doc["comparable"]:
        doc.setdefault("best", {})["overall"] = None
        return
    runs = [doc["baseline"], *doc["attempts"]]
    if not any(hub_ranking(run) for run in runs):
        doc.setdefault("best", {})["overall"] = _campaign_report_winner(doc, runs, keys)
        return
    winner = hub_winner(doc)
    overall = None
    if winner is not None:
        ranking = hub_ranking(winner)
        overall = {"run_id": winner["run_id"], "label": winner["label"],
                   "by": ranking["metric"], "value": ranking["value"], "passed_only": True}
    doc.setdefault("best", {})["overall"] = overall


def finalize_comparison(doc: dict, benchmarks: dict[int, dict]) -> None:
    keys = bfcl_keys(doc)
    if not keys:
        return
    add_protocol_reasons(doc, benchmarks, keys)
    apply_report_winner(doc, keys)
    # Compare and save both use these protocol inputs, including the attempts.
    doc.pop("_bfcl_benchmarks", None)
    doc["extensions"]["autoreport"] = {
        "bfcl_benchmarks": {str(run_id): benchmark for run_id, benchmark in benchmarks.items()},
    }
