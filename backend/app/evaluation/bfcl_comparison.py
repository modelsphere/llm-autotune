"""BFCL workload identity shared by measurement comparisons and Run reports."""

from __future__ import annotations

_DEFAULTS = {
    "task_set": "bfcl-v4-smoke-v1", "case_selection": "head", "cases_per_category": 1,
    "concurrency": 2, "max_seconds": 1800, "request_timeout_seconds": 120,
    "request_retries": 0, "allow_request_failures": False, "probe_endpoint": False,
    "required_metrics": ["accuracy"], "min_ttft_coverage": 0, "min_usage_coverage": 0,
    "min_cache_usage_coverage": 0, "temperature": 0.001, "max_tokens": 65536,
    "stream_idle_timeout_seconds": 600, "max_infra_failure_rate": 0.02,
}
_FIELDS = (
    "task_set", "case_selection", "cases_per_category", "concurrency", "concurrency_grid",
    "request_timeout_seconds", "request_retries", "max_seconds", "max_total_seconds",
    "min_ttft_coverage", "min_usage_coverage", "min_cache_usage_coverage",
    "max_generation_tokens", "max_tokens", "temperature", "top_p",
    "stream_idle_timeout_seconds", "allow_request_failures", "max_infra_failure_rate",
    "probe_endpoint", "required_metrics",
    "bfcl_revision", "protocol_hash",
)


def bfcl_protocol(params: dict, *, effective_budget: bool = True) -> dict:
    """Expand historical defaults. A scan supersedes the fixed concurrency."""
    protocol = {}
    for key in _FIELDS:
        value = params.get(key)
        if value is None:
            value = _DEFAULTS.get(key)
        if value is not None:
            protocol[key] = value
    # LLMBench distinguishes an absent field (the schema default) from explicit
    # null (reuse the request deadline or disable the infrastructure limit).
    if "stream_idle_timeout_seconds" in params and params["stream_idle_timeout_seconds"] is None:
        protocol["stream_idle_timeout_seconds"] = protocol["request_timeout_seconds"]
    if not protocol["allow_request_failures"] or params.get("max_infra_failure_rate", 0.02) is None:
        protocol.pop("max_infra_failure_rate", None)
    if grid := protocol.get("concurrency_grid"):
        protocol.pop("concurrency", None)
        if effective_budget:
            protocol.setdefault("max_total_seconds", protocol["max_seconds"] * len(grid))
    else:
        protocol.pop("concurrency_grid", None)
        protocol.pop("max_total_seconds", None)
    return protocol


def bfcl_protocol_differences(
    baseline: dict[str, dict],
    attempt: dict[str, dict],
    *,
    bfcl_only: bool = True,
    baseline_slo: dict | None = None,
    attempt_slo: dict | None = None,
    measured: bool = True,
) -> list[dict]:
    """Compare per-instance parameters and frozen SLOs, excluding quality floors.

    Pure BFCL lets entries choose concurrency within a mode. An implicit scan
    budget scales with the grid, while an explicit cap remains part of the
    protocol. Mixed workloads compare the whole grid and effective budget.
    """
    reasons = []
    for key in sorted(baseline.keys() | attempt.keys()):
        if key not in baseline or key not in attempt:
            if measured:
                reasons.append({
                    "code": "bfcl_module_differs", "module": key,
                    "detail": "The configurations did not run the same BFCL modules",
                })
            continue
        if measured and (baseline_slo or {}).get(key, {}) != (attempt_slo or {}).get(key, {}):
            reasons.append({
                "code": "bfcl_gate_differs", "module": key,
                "detail": "The configurations were measured under different BFCL SLOs",
            })
        a = bfcl_protocol(baseline[key], effective_budget=not bfcl_only)
        b = bfcl_protocol(attempt[key], effective_budget=not bfcl_only)
        fields = a.keys() | b.keys()
        if bool(a.get("concurrency_grid")) != bool(b.get("concurrency_grid")):
            # Report the mode change once, without inferring a fixed value for the scan.
            fields -= {"concurrency", "max_total_seconds"}
        elif bfcl_only:
            fields -= {"concurrency", "concurrency_grid"}
        for field in sorted(fields):
            if a.get(field) != b.get(field):
                label = ("protocol fingerprint" if field == "protocol_hash"
                         else field.replace("_", " "))
                reasons.append({
                    "code": "module_params_differ", "module": key, "field": field,
                    "baseline": a.get(field), "attempt": b.get(field),
                    "detail": f"BFCL protocol differs in {label}",
                })
    return reasons


_SLO_METRICS = {
    "request_output_tps", "uptime",
    *(f"{family}_{stat}_ms" for family in ("ttft", "first_token")
      for stat in ("mean", "p50", "p90", "p99")),
}


def bfcl_slo(reports: list[dict]) -> dict[str, dict[str, tuple]]:
    """Read legacy native BFCL service bounds, excluding calibrated accuracy."""
    out: dict[str, dict[str, tuple]] = {}
    for report in reports:
        key = report.get("module") or report.get("module_name") or ""
        if key.split("#")[0] != "bfcl_v4":
            continue
        for bound in report.get("bounds") or ():
            if not isinstance(bound, dict) or bound.get("role", "redline") != "redline":
                continue
            metric = bound.get("metric")
            limits = (bound.get("min"), bound.get("max"))
            if metric in _SLO_METRICS and limits != (None, None):
                out.setdefault(key, {})[metric] = limits
    return out


def bfcl_status(
    *,
    measured: bool,
    passed: bool | None,
    scan: bool,
    cancelled: bool,
    selected: bool,
    verdicts: dict[str, bool | None],
) -> str:
    """The status of one BFCL module, independent of the overall report winner."""
    if not measured:
        return "unfinished"
    if cancelled:
        return "canceled"
    if passed is False or (scan and not selected) or False in verdicts.values():
        return "ineligible"
    return "passed" if passed else "unknown"
