"""BFCL report data from the platform's comparison, with no point reselection."""

from __future__ import annotations

import math
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Any

from app.plugin_api import bfcl_protocol, bfcl_status

TTFT = {
    f"{key}_{stat}_ms": f"{phase} TTFT {stat}"
    for key, phase in (("ttft", "Answer"), ("first_token", "Generation"))
    for stat in ("mean", "p50", "p90", "p99")
}
SCAN_FIELDS = {"sweep_complete", "sweep_canceled", "sweep_timed_out", "sweep_stop_reason"}
COVERAGE = ("ttft_coverage", "input_usage_coverage", "output_usage_coverage",
            "cache_usage_coverage")


def effective_verdicts(results: dict, key: str, *, historical: bool) -> dict[str, dict]:
    # The platform appends confirmed floors after frozen benchmark redlines.
    roles = ("redline",) if historical else ("redline", "quality_floor")
    return {v["metric"]: v for v in results.get("verdicts", [])
            if v["module"] == key and v["role"] in roles}


def hub_ranking(run: dict) -> dict:
    origin = (run.get("launch") or {}).get("origin") or {}
    return (origin.get("extensions") or {}).get("bfcl_report_ranking") or {}


def flag(value: Any) -> bool | None:
    if value in (True, 1, "1", "true"):
        return True
    if value in (False, 0, "0", "false"):
        return False
    return None


def protocol_of(benchmark: dict, key: str) -> dict:
    module = next((m for m in benchmark.get("modules", []) if m["key"] == key), None)
    return bfcl_protocol(module.get("params") or {}) if module else {}


def _show_in_table(metric: str) -> bool:
    return not metric.endswith("_coverage")


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _count(value: Any) -> int | None:
    n = _number(value)
    return int(n) if n is not None and n.is_integer() else None


def _rate(value: Any, unit: str) -> str | None:
    n = _number(value)
    return f"{n:,.0f} {unit}" if n is not None else None


def _metric(name: str, value: Any) -> str | None:
    n = _number(value)
    if n is None:
        return None
    if name.startswith("accuracy"):
        return accuracy_score(n)
    if name == "uptime" or name.endswith("_coverage"):
        return f"{n:.2%}"
    if name in TTFT:
        return f"{n:,g} ms"
    if name == "request_output_tps":
        return f"{n:,.4g} tok/s"
    if name.endswith(("tpm", "tpm_card_norm")):
        return _rate(n, "TPM")
    if name == "passed_cases_per_hour":
        return _rate(n, "cases/hour")
    return f"{n:,g}"


def board_value(key: str, value: Any) -> str | None:
    return _metric(key.rsplit(".", 1)[-1], value)


def accuracy_score(value: float | None) -> str | None:
    if value is None:
        return None
    score = (Decimal(str(value)) * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{score:.2f}%"


def accuracy_change(before: float | None, after: float | None,
                    points_unit: str) -> tuple[str | None, str | None]:
    if before is None or after is None:
        return None, None
    baseline = Decimal(str(before))
    difference = Decimal(str(after)) - baseline
    points = (difference * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    with localcontext(rounding=ROUND_HALF_UP):
        relative = f"{difference / abs(baseline):+.1%}" if baseline else None
    return f"{points:+.2f} {points_unit}", relative


def _change(before: Any, after: Any, name: str, lang: str) -> str | None:
    a, b = _number(before), _number(after)
    if a is None or b is None:
        return None
    if name == "accuracy":
        delta, _ = accuracy_change(a, b, "个百分点" if lang == "zh" else "percentage points")
    elif a:
        delta = f"{(b - a) / a:+.1%}"
    else:
        return None
    unit = "TPM" if name == "total_tpm" else "cases/hour"
    x, y = (_metric(name, a), _metric(name, b)) if name == "accuracy" else (
        _rate(a, unit), _rate(b, unit))
    return f"{x} → {y}" + (f"（{delta}）" if lang == "zh" else f" ({delta})")


def _normalized_tpm(metrics: dict, cards: int | None, machines: int | None) -> float | None:
    normalized = _number(metrics.get("total_tpm_card_norm"))
    if normalized is None:
        total = _number(metrics.get("total_tpm"))
        if total is None or cards is None or cards <= 0 or machines is None or machines <= 0:
            return None
        normalized = total * 8 / (cards * machines)
    return normalized


def _scenario_facts(run: dict, key: str, name: str, labels: dict) -> tuple[dict, dict]:
    results = run["results"]
    sc = next((s for s in results.get("scenarios", []) if s["key"] == key), {})
    module = next((m for m in results.get("modules", []) if m["key"] == key), {})
    summary = sc.get("summary") or {}
    metrics = sc.get("metrics") or {}
    levels = sc.get("levels") or []
    ranking = hub_ranking(run)
    cards = _count(ranking.get("gpu_count", (run.get("launch") or {}).get("cards")))
    machines = _count(ranking.get("machine_count", 1))
    verdicts = effective_verdicts(results, key, historical=bool(ranking.get("stale_benchmark")))
    canceled = flag(summary.get("sweep_canceled"))
    scan = bool(levels or summary.get("concurrency_grid") or canceled
                or summary.get("sweep_points_planned") is not None)
    best = (sc.get("best_level") or {}).get("case_concurrency")
    status = bfcl_status(
        measured=results.get("status") == "measured", scan=scan, cancelled=bool(canceled),
        selected=best is not None,
        passed=True if ranking.get("eligible") is True else module.get("passed"),
        verdicts={k: v.get("ok") for k, v in verdicts.items()},
    )
    ttft_keys = [name for name in verdicts if name in TTFT] or ["ttft_p90_ms"]
    if scan and "ttft_p50_ms" not in ttft_keys:
        ttft_keys.append("ttft_p50_ms")
    for stat in dict.fromkeys(["p90", *(k.split("_")[-2] for k in ttft_keys)]):
        for field in ("first_token", "ttft"):
            metric = f"{field}_{stat}_ms"
            if metric in metrics or any(metric in p["metrics"] for p in levels):
                ttft_keys.append(metric)
    check_keys = dict.fromkeys([*ttft_keys, "request_output_tps", "uptime", *COVERAGE, *verdicts])
    grid = summary.get("concurrency_grid") or []
    planned = _count(summary.get("sweep_points_planned"))

    point_rows = []
    point_checks = check_keys.keys() - (SCAN_FIELDS | {
        "accuracy", "total_tpm", "total_tpm_card_norm", "passed_cases_per_hour",
    })
    for level in levels:
        m = level["metrics"]
        valid = flag(m.get("valid"))
        eligible = flag(m.get("eligible"))
        normalized_tpm = _normalized_tpm(m, cards, machines)
        point_rows.append({
            "case_concurrency": level["concurrency"],
            "accuracy": _metric("accuracy", m.get("accuracy")),
            "total_tpm": _rate(m.get("total_tpm"), "TPM"),
            "total_tpm_card_norm": _rate(normalized_tpm, "TPM"),
            "normalized_tpm_value": normalized_tpm,
            "uptime_value": _number(m.get("uptime")),
            "passed_cases_per_hour": _rate(m.get("passed_cases_per_hour"), "cases/hour"),
            "valid": valid,
            "eligible": False if canceled else eligible,
            "selected": status == "passed" and level["concurrency"] == best,
            "failure": level.get("error") or m.get("error"),
            "checks": {k: _metric(k, m.get(k)) for k in check_keys if k in point_checks},
        })

    if scan and status != "passed":
        best = None
    headline = results.get("headline") or {}
    rank_metric = ranking.get("metric", headline.get("ranking_metric")) or ""
    rank_value = ranking.get("value", headline.get("ranking_value"))
    row = {
        "config": name, "status": status, "ranking_eligible": ranking.get("eligible"),
        "ranking_metric": rank_metric, "ranking_value": board_value(rank_metric, rank_value),
        "ranking_reason": _ranking_reason(ranking, labels),
        "case_concurrency": _count(best if scan else summary.get("case_concurrency")),
        "accuracy": _metric("accuracy", metrics.get("accuracy")),
        "total_tpm": _rate(metrics.get("total_tpm"), "TPM"),
        "total_tpm_card_norm": _rate(_normalized_tpm(metrics, cards, machines), "TPM"),
        "passed_cases_per_hour": _rate(metrics.get("passed_cases_per_hour"), "cases/hour"),
        "case_count": _count(metrics.get("case_count")),
        "scan_mode": scan, "scan_complete": flag(summary.get("sweep_complete")),
        "scan_canceled": canceled, "valid_points": _count(summary.get("sweep_points_completed")),
        "planned_points": planned if planned is not None else len(grid) or None,
        "stop_reason": summary.get("sweep_stop_reason") or module.get("error"),
        "levels": point_rows,
        "checks": {k: _metric(k, metrics.get(k))
                   for k in check_keys if k in point_checks},
        "verdicts": [{
            "metric": k, "min": _metric(k, v.get("min")), "max": _metric(k, v.get("max")),
            "actual": _metric(k, v.get("actual")), "ok": v.get("ok"),
            "min_value": _number(v.get("min")),
        } for k, v in verdicts.items()],
    }
    return row, metrics


def report_facts(doc: dict, key: str, names: dict[int, str], lang: str, labels: dict) -> dict:
    runs = [doc["baseline"], *doc["attempts"]]
    pairs = [_scenario_facts(r, key, names[r["run_id"]], labels) for r in runs]
    base, base_metrics = pairs[0]
    for row, metrics in pairs[1:]:
        if doc.get("comparable", True) and base["status"] == row["status"] == "passed":
            row["changes_vs_baseline"] = {
                k: _change(base_metrics.get(k), metrics.get(k), k, lang)
                for k in ("accuracy", "total_tpm", "passed_cases_per_hour")
            }

    autoreport = (doc.get("extensions") or {}).get("autoreport") or {}
    benchmarks = {int(rid): part for rid, part in autoreport.get("bfcl_benchmarks", {}).items()}
    benchmarks = benchmarks or {
        runs[0]["run_id"]: doc.get("benchmark", {}),
    }
    protocols = [(names[run["run_id"]], protocol_of(benchmarks.get(run["run_id"], {}), key))
                 for run in runs]
    return {"scenario": key, "protocols": protocols, "configs": [row for row, _ in pairs]}


def markdown_cell(value: Any) -> str:
    if value is None or value == "":
        return "—"
    # Escaped cells preserve pipes, markup, and newlines from labels and runner errors.
    text = " ".join(str(value).splitlines())
    return "".join("\\" + ch if ch in r"\|*_`<>[]&" else ch for ch in text)


def _table(headers: list[str], rows: list[list[Any]], *, numeric_from: int | None = None) -> str:
    if not rows:
        return ""
    separators = ["---:" if numeric_from is not None and i >= numeric_from else "---"
                  for i in range(len(headers))]
    return "\n".join(
        "| " + " | ".join(markdown_cell(cell) for cell in row) + " |"
        for row in [headers, separators, *rows]
    )


def metric_label(name: str, labels: dict) -> str:
    if name in TTFT:
        phase = "generation_ttft" if name.startswith("first_token_") else "answer_ttft"
        return f"{labels[phase]} {name.split('_')[-2]}" if phase in labels else TTFT[name]
    if name in labels:
        return labels[name]
    if name.startswith("accuracy_"):
        return f"{labels['accuracy']} ({name.removeprefix('accuracy_').replace('_', ' ')})"
    return name.replace("_", " ")


def _ranking_label(name: str, labels: dict) -> str:
    module, _, metric = name.rpartition(".")
    known = {
        "total_tpm_card_norm": "ranking_normalized_total",
        "output_tpm_card_norm": "ranking_normalized_output",
        "tpm_card_norm": "normalized_throughput",
    }
    if not name:
        return labels["ranking_metric"]
    module_kind = module.split("#", 1)[0]
    prefix = {"bfcl_v4": "BFCL", "perf_guidellm_sweep": labels["http_sweep"]}.get(module_kind)
    metric_name = metric_label(known.get(metric, metric), labels)
    return f"{prefix} · {metric_name}" if prefix else metric_name


def _ranking_reason(ranking: dict, labels: dict) -> str | None:
    if ranking.get("eligible") is not False:
        return None
    details = ranking.get("reason_details") or {}
    code = "stale_benchmark" if ranking.get("stale_benchmark") else details.get("code")
    metric = details.get("metric") or ""
    label = (metric_label(metric.rsplit(".", 1)[-1], labels)
             if metric else labels["ranking_metric"])
    if code == "missing_metric":
        return labels["ranking_missing_metric"].format(metric=_ranking_label(metric, labels))
    if code in ("redline", "quality_floor"):
        actual = board_value(metric, details.get("actual"))
        limit = board_value(metric, details.get("limit"))
        if actual is None:
            return labels["ranking_missing_metric"].format(metric=label)
        if limit is not None:
            bound = "above_max" if details.get("operator") == ">" else "below_min"
            return labels[f"ranking_{bound}"].format(metric=label, actual=actual, limit=limit)
    return labels.get(f"ranking_{code}", labels["ranking_unavailable_reason"])


def summary_table(scenarios: list[dict], labels: dict) -> str:
    rows = []
    multi = len(scenarios) > 1
    for scenario in scenarios:
        for row in scenario["configs"]:
            status = labels[row["status"]]
            rankable = row["ranking_eligible"]
            if rankable is not None:
                status += f" / {labels['rankable' if rankable else 'unranked']}"
            if reason := row["ranking_reason"]:
                status += f" / {reason}"
            rows.append(([f"{{scenario:{scenario['scenario']}}}"] if multi else []) + [
                row["config"], status, row["case_concurrency"], row["case_count"],
                row["accuracy"], (row.get("changes_vs_baseline") or {}).get("accuracy"),
                row["total_tpm"], row["passed_cases_per_hour"],
                _ranking_label(row["ranking_metric"], labels),
                row["ranking_value"],
            ])
    headers = ([labels["scenario"]] if multi else []) + [
        labels[k] for k in ("config", "status", "case_concurrency", "case_count", "accuracy",
                            "accuracy_change", "total_tpm", "passed_cases_per_hour",
                            "ranking_metric", "ranking_value")
    ]
    return _table(headers, rows)


def protocol_table(scenario: dict, labels: dict, *, multiple: bool,
                   diagnostic: bool) -> str:
    def visible(k: str, value: Any) -> Any:
        if k == "case_selection":
            return labels.get(str(value), value)
        if isinstance(value, list):
            return ", ".join(map(str, value))
        if isinstance(value, bool):
            return labels["enabled" if value else "disabled"]
        if k.endswith("_coverage") and (number := _number(value)) is not None:
            score = Decimal(str(number)) * 100
            places = max(2, -score.normalize().as_tuple().exponent)
            return f"{score:.{places}f}%"
        return value

    recorded = [(name, policy) for name, policy in scenario["protocols"] if policy]
    differing_coverage = {
        key for _, policy in recorded for key, value in policy.items()
        if diagnostic and not _show_in_table(key)
        and any(other.get(key) != value for _, other in recorded)
    }
    protocols = [
        (name, {k: v for k, v in policy.items() if _show_in_table(k) or k in differing_coverage})
        for name, policy in recorded
    ]
    if not protocols:
        return ""
    shared = (len(protocols) == len(scenario["protocols"])
              and all(policy == protocols[0][1] for _, policy in protocols))
    headers = [labels["parameter"], labels["recorded"]]
    rows = [[labels[k], visible(k, value)] for k, value in protocols[0][1].items()] if shared else [
        [name, labels[k], visible(k, value)] for name, policy in protocols
        for k, value in policy.items()
    ]
    result = _table(headers if shared else [labels["config"], *headers], rows)
    if multiple:
        name = markdown_cell(f"{{scenario:{scenario['scenario']}}}")
        return f"**{name}**\n\n{result}"
    return result


def scenarios_table(scenarios: list[dict], labels: dict) -> str:
    rows = []
    for scenario in scenarios:
        key = scenario["scenario"]
        protocol = scenario["protocols"][0][1]
        workload = labels["fixed_question_set"]
        if task_set := protocol.get("task_set"):
            workload += f" · {task_set}"
        if (count := protocol.get("cases_per_category")) is not None:
            workload += " · " + labels["cases_per_category_value"].format(count=count)
        rows.append([f"{{scenario:{key}}}", workload, f"{{description:{key}}}"])
    return _table([labels[k] for k in ("scenario", "workload", "scenario_description")], rows)


def results_table(scenario: dict, labels: dict) -> str:
    """The standalone report's result grid, with one row per measured point."""
    rows = []
    name = f"{{scenario:{scenario['scenario']}}}"
    configs = scenario["configs"]
    gates = {v["metric"] for row in configs for v in row["verdicts"]}
    scan = any(row["scan_mode"] for row in configs)
    show_failure = scan and any(p["failure"] for row in configs for p in row["levels"])
    if scan:
        gates.update(("request_output_tps", "uptime"))
    metrics = list(dict.fromkeys(k for row in configs for k in row["checks"]
                                 if _show_in_table(k) and (k in TTFT or k in gates)))
    for row in configs:
        points = row["levels"] if row["scan_mode"] else [row]
        for point in points:
            measured = {} if point.get("valid") is False else point
            checks = measured.get("checks") or {}
            values = [checks[k].removesuffix(" ms") if k in TTFT and checks.get(k)
                      else checks.get(k) for k in metrics]
            details = [measured.get("accuracy")]
            if show_failure:
                details.insert(0, point.get("failure"))
            if not scan:
                passed = measured.get("passed_cases_per_hour")
                details = [labels[row["status"]], point.get("failure") or row["stop_reason"],
                           *details, passed.removesuffix(" cases/hour") if passed else None]
            rows.append([
                name, row["config"], *details,
                *values, point.get("case_concurrency"),
                *((measured.get(k) or "").removesuffix(" TPM")
                  for k in ("total_tpm", "total_tpm_card_norm")),
            ])
    columns = (["accuracy"] if scan else
               ["status", "reason", "accuracy", "passed_cases_per_hour"])
    if show_failure:
        columns.insert(0, "reason")
    table = _table([
        labels["scenario"], labels["config"], *(labels[k] for k in columns),
        *(metric_label(k, labels) + (" (ms)" if k in TTFT else "") for k in metrics),
        labels["case_concurrency"], labels["total_tpm"], labels["ranking_normalized_total"],
    ], rows, numeric_from=2 + columns.index("accuracy"))
    if scan and table:
        caption = labels["scan_details"].format(count=len(rows))
        return f"#### {caption}\n\n{table}"
    return table


def selected_table(scenario: dict, labels: dict) -> str:
    selected = [(row["config"], point) for row in scenario["configs"]
                for point in row["levels"] if point["selected"]]
    if not selected:
        return ""
    headers = [labels["selected_metrics"], *(
        labels["selected_config"].format(config=name, concurrency=point["case_concurrency"])
        for name, point in selected
    )]
    rows = [[labels["passed_cases_per_hour"], *(
        (point["passed_cases_per_hour"] or "").removesuffix(" cases/hour")
        for _, point in selected
    )]]
    for metric in ("first_token_p50_ms", "ttft_p50_ms", "first_token_p90_ms", "ttft_p90_ms",
                   "request_output_tps", "uptime"):
        values = [point["checks"].get(metric) for _, point in selected]
        if any(value is not None for value in values):
            label = metric_label(metric, labels)
            if metric in TTFT:
                label += " (ms)"
                values = [value.removesuffix(" ms") if value else None for value in values]
            rows.append([label, *values])
    return _table(headers, rows, numeric_from=1)


def scan_uptime_note(scenario: dict, labels: dict) -> str:
    notes = []
    for row in scenario["configs"]:
        if row["scan_canceled"]:
            continue
        limit = next((v["min_value"] for v in row["verdicts"] if v["metric"] == "uptime"), None)
        if limit is None:
            continue
        for point in row["levels"]:
            actual = point["uptime_value"]
            if (point["valid"] is not False and point["eligible"] is False
                    and actual is not None and actual < limit):
                shown_actual, shown_limit = f"{actual:.2%}", f"{limit:.2%}"
                if shown_actual == shown_limit:
                    shown_actual = f"{(Decimal(str(actual)) * 100).normalize():f}%"
                    shown_limit = f"{(Decimal(str(limit)) * 100).normalize():f}%"
                config = labels["selected_config"].format(
                    config=row["config"], concurrency=point["case_concurrency"])
                miss = labels["ranking_below_min"].format(
                    metric=labels["uptime"], actual=shown_actual, limit=shown_limit)
                notes.append(f"× {markdown_cell(config)} · {markdown_cell(miss)}")
    return "\n\n".join(notes)


def _bounds(verdict: dict) -> list[str]:
    return [f"{symbol} {verdict[key]}" for key, symbol in (("min", "≥"), ("max", "≤"))
            if verdict[key] is not None]


def thresholds_note(scenario: dict, labels: dict) -> str:
    groups: dict[tuple[str, ...], list[str]] = {}
    for row in scenario["configs"]:
        limits = tuple(f"{metric_label(v['metric'], labels)} {bound}"
                       for v in row["verdicts"] if _show_in_table(v["metric"])
                       for bound in _bounds(v))
        groups.setdefault(limits, []).append(row["config"])
    lines = []
    for limits, configs in groups.items():
        if limits:
            configs_label = f" ({', '.join(configs)})" if len(groups) > 1 else ""
            title = markdown_cell(labels["threshold"] + configs_label)
            lines.append(f"**{title}** " + " · ".join(map(markdown_cell, limits)))
    return "\n\n".join(lines)


def quality_change_available(attempt: dict, key: str) -> bool:
    """Round the raw scores only for a comparison Core has actually made."""
    delta = (attempt.get("deltas") or {}).get("quality", {}).get(key) or {}
    return delta.get("pct") is not None or delta.get("improved") is not None


def quality_table(doc: dict, keys: list[str], names: dict[int, str], labels: dict,
                  points_unit: str) -> str:
    runs = [doc["baseline"], *doc["attempts"]]
    headers = [labels["metric"], *(names[run["run_id"]] for run in runs)]
    single_attempt = len(runs) == 2
    if single_attempt:
        headers.extend([labels["absolute_change"], labels["relative_change"]])
    rows = []
    for key in keys:
        scenario, _, metric = key.rpartition(".")
        values = [_number(((r["results"].get("headline") or {}).get("quality") or {}).get(key))
                  for r in runs]
        cells = [accuracy_score(value) for value in values]
        changes = [
            accuracy_change(values[0], value, points_unit)
            if quality_change_available(run, key) else (None, None)
            for run, value in zip(runs[1:], values[1:], strict=True)
        ]
        if single_attempt:
            cells.extend(changes[0])
        else:
            for index, (_, relative) in enumerate(changes, 1):
                if relative is not None:
                    cells[index] = f"{cells[index]} ({relative})"
        label = metric_label(metric, labels)
        if len(keys) > 1:
            label = f"{{scenario:{scenario}}} · {label}"
        rows.append([label, *cells])
    return _table(headers, rows, numeric_from=1)


def verdict_table(scenario: dict, labels: dict) -> str:
    rows = []
    for row in scenario["configs"]:
        for v in row["verdicts"]:
            if not _show_in_table(v["metric"]):
                continue
            limits = " / ".join(_bounds(v))
            ok = v["ok"]
            rows.append([row["config"], metric_label(v["metric"], labels), limits,
                         v["actual"], labels["unknown" if ok is None else
                                             "passed" if ok else "ineligible"]])
    headers = [labels[k] for k in ("config", "metric", "threshold", "recorded", "status")]
    return _table(headers, rows)


def _point_state(point: dict) -> str:
    if point["valid"] is False:
        return "failed"
    if point["selected"]:
        return "selected"
    return {False: "ineligible", True: "eligible", None: "measured"}[point["eligible"]]


def points_table(scenario: dict, labels: dict) -> str:
    points = [(row["config"], point) for row in scenario["configs"] for point in row["levels"]]
    metrics = list(dict.fromkeys(k for _, point in points for k in point["checks"]
                                 if _show_in_table(k)))
    rows = []
    for config, point in points:
        rows.append([config, point["case_concurrency"], labels[_point_state(point)],
                     point["accuracy"], point["total_tpm"], point["passed_cases_per_hour"],
                     *(point["checks"].get(k) for k in metrics),
                     point["failure"]])
    headers = [labels[k] for k in ("config", "case_concurrency", "status", "accuracy", "total_tpm",
                                    "passed_cases_per_hour")]
    return _table(headers + [metric_label(k, labels) for k in metrics] + [labels["reason"]], rows)


def scan_table(scenario: dict, labels: dict) -> str:
    rows = []
    for row in scenario["configs"]:
        if not row["scan_mode"]:
            continue
        status = ("canceled" if row["scan_canceled"] else "complete" if row["scan_complete"]
                  else "partial" if row["scan_complete"] is False else "unknown")
        valid = markdown_cell(row["valid_points"])
        planned = markdown_cell(row["planned_points"])
        rows.append([row["config"], labels[status], f"{valid} / {planned}", row["stop_reason"]])
    return _table([labels[k] for k in ("config", "status", "scan_progress", "reason")], rows)


def fixed_telemetry_table(scenario: dict, labels: dict) -> str:
    configs = [row for row in scenario["configs"] if not row["scan_mode"]]
    metrics = list(dict.fromkeys(k for row in configs for k in row["checks"]
                                 if _show_in_table(k)))
    headers = [labels["config"], *(metric_label(k, labels) for k in metrics)]
    rows = [[row["config"], *(row["checks"].get(k) for k in metrics)] for row in configs]
    return _table(headers, rows)


def performance_capacity_table(capacity: dict, labels: dict) -> str:
    headers = [
        labels[k] for k in ("scenario", "config", "best_concurrency", "normalized_throughput")
    ]
    rows = [[f"{{scenario:{scenario['scenario']}}}", row["config"],
             row.get("best_concurrency_within_slo"),
             row.get("change") or row.get("normalized_throughput")]
            for scenario in capacity["scenarios"] for row in scenario["configs"]]
    return _table(headers, rows)


def board_columns_table(doc: dict, names: dict[int, str], labels: dict) -> str:
    rows = []
    for run in [doc["baseline"], *doc["attempts"]]:
        for col in hub_ranking(run).get("columns", []):
            key = col["key"]
            if not _show_in_table(key):
                continue
            minimum, maximum = (board_value(key, col.get(k)) for k in ("min", "max"))
            threshold = " / ".join(f"{symbol} {value}" for symbol, value in (
                ("≥", minimum), ("≤", maximum),
            ) if value is not None)
            ok = col.get("ok")
            status = labels["passed" if ok is True else "ineligible"] if ok is not None else None
            rows.append([names[run["run_id"]], col["label"], board_value(key, col.get("value")),
                         threshold, status])
    headers = [labels[k] for k in ("config", "metric", "recorded", "threshold", "status")]
    table = _table(headers, rows)
    return f"**{labels['board_columns']}**\n\n{table}" if table else ""


def current_gate_table(doc: dict, labels: dict) -> str:
    runs = [doc["baseline"], *doc["attempts"]]
    if not any(hub_ranking(run).get("stale_benchmark") for run in runs):
        return ""
    gate = (doc["benchmark"].get("platform") or {}).get("slo") or {}
    rows = []
    if value := gate.get("ttft_ms"):
        metric = f"ttft_{gate.get('ttft_percentile') or 'p50'}_ms"
        rows.append([metric_label(metric, labels), f"≤ {_metric(metric, value)}"])
    if value := gate.get("min_request_output_tps"):
        metric = "request_output_tps"
        rows.append([metric_label(metric, labels), f"≥ {_metric(metric, value)}"])
    table = _table([labels["metric"], labels["threshold"]], rows)
    return f"**{labels['current_gate']}**\n\n{table}" if table else ""
