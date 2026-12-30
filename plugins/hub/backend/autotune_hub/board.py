"""Judge each Hub measurement once for the board, Agent and reference.

The Track identifies the eligible measurement batch and Benchmark origins.
Core selects the operating point and evaluates the current objective. Legacy
rows can carry additional recorded execution failures and native bounds.
Rows outside the current batch remain visible with their recorded bounds.

Ranking and comparison are separate decisions. A ranked entry needs a
compatible reference before the board can display a gain.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Any

from app.plugin_api import (
    Gate,
    MeasurementEvidence,
    MeasureReader,
    bfcl_levels,
    compare_measurements,
    evaluate_track,
    normalized_tpm,
    scenarios,
    sort_key,
)

from autotune_hub.provenance import warnings_for

# The board's names for the platform's scenario helpers.
GATE_FLAG = scenarios.GATE_FLAG
as_flag = scenarios.as_flag
as_number = scenarios.as_number
is_replay = scenarios.is_replay
is_scenario = scenarios.is_scenario
is_sweep = scenarios.is_sweep
scenario_label = scenarios.scenario_label


def is_bfcl(report: dict) -> bool:
    return str(report.get("module_name") or report.get("module") or "").split("#")[0] == "bfcl_v4"


def is_quality_metric(report: dict, metric: str) -> bool:
    """BFCL is both a workload and a source of accuracy floors."""
    if is_bfcl(report):
        return metric == "accuracy" or metric.startswith("accuracy_")
    return not is_scenario(report)


def scenarios_of(
    metrics: dict, reports: list, percentile: str, *, measurement: Any = None,
) -> list[dict]:
    out = scenarios.scenarios_of(metrics, reports, percentile)
    for scenario in out:
        if scenario.get("kind") != "bfcl":
            continue
        key = scenario["key"]
        scenario["levels"] = bfcl_levels(metrics, key)
        for name in ("total_tpm", "request_output_tps", "uptime",
                     "ttft_coverage", "input_usage_coverage",
                     "output_usage_coverage", "cache_usage_coverage"):
            scenario[name] = as_number(metrics.get(f"{key}.{name}"))
        if measurement is not None:
            scenario["tpm_card_norm"] = value_of(measurement, f"{key}.total_tpm_card_norm")
            for level in scenario["levels"]:
                point = level["metrics"]
                if as_number(point.get("total_tpm_card_norm")) is None:
                    point["total_tpm_card_norm"] = normalized_tpm(
                        as_number(point.get("total_tpm")), measurement_cards(measurement),
                    )
    return out


def identity_rules(track: Any) -> dict[str, Any]:
    return {
        "benchmark_slug": track.benchmark_slug,
        "benchmark_config_hash": track.benchmark_config_hash,
        "accepted_hashes": list(track.benchmark_config_hashes or []),
        "origins": track.benchmark_origins,
        "measurement_batch": track.measurement_batch or 0,
    }


def evaluation_options(track: Any) -> dict[str, Any]:
    objective = track.evaluation_target()["objective"]
    return {
        "direction": objective["direction"],
        "unit": objective["unit"],
        "required_instances": track.required_instances,
    }


def measurement_rules(track: Any) -> dict[str, Any]:
    """The board, Agent and reference must read the same published rules."""
    return {
        **identity_rules(track),
        **evaluation_options(track),
        "ranking_metric": track.ranking_metric or "",
        "ttft_percentile": Gate.from_dict(track.slo or {}).ttft_percentile,
        "quality_floors": dict(track.quality_floors or {}),
        "metric_rules": track.metric_rules,
    }


def bfcl_accuracy_calibration_hashes(track: Any, *, for_update: bool = False) -> set[str]:
    """An accuracy-only proof belongs to its original definition, even after a copy."""
    proof = (track.reference or {}).get("bfcl_accuracy_calibration") or {}
    slug, anchor = proof.get("benchmark_slug"), proof.get("current_hash")
    if not slug or not anchor:
        return set()
    lineage = set(track.benchmark_config_hashes or [])
    previous = set(proof.get("previous_hashes") or []) & lineage
    if slug == track.benchmark_slug:
        return previous | {anchor} if anchor == track.benchmark_config_hash else set()
    # Read old pairs only. Never carry an old proof forward into a different slug.
    origins = track.benchmark_origins or {}
    if for_update or anchor not in lineage or origins.get(anchor) != slug:
        return set()
    return {anchor} | {h for h in previous if origins.get(h) == slug}


def below_floor(m: Any, quality_floors: dict[str, float] | None) -> str:
    """The first confirmed quality floor this row's own scores fall under, in
    the words of the number — or "" when every floor holds (or was never
    measured: an unreported score is the benchmark's verdict to give).

    Re-judged here, not read off the frozen verdict, because the floors were
    written after the first rows were measured — that is what confirming a
    baseline means — and a row that passed the placeholder floor with a
    degraded score must not lead a board whose point is comparing speed among
    configs that are all still correct."""
    miss = _quality_floor_miss(m, quality_floors)
    if miss is None:
        return ""
    return _quality_floor_message(*miss)


def _quality_floor_message(key: str, value: float | None, limit: float) -> str:
    if value is None:
        return f"{key}: missing accuracy"
    return f"{key.split('.')[-1]} {value:g} < {limit:g}"


def _quality_floor_miss(
    m: Any, quality_floors: dict[str, float] | None,
) -> tuple[str, float | None, float] | None:
    metrics = m.metrics or {}
    for key, floor in (quality_floors or {}).items():
        limit = as_number(floor)
        value = as_number(metrics.get(key))
        if limit is None:
            continue
        if value is None:
            if key.split(".")[0].split("#")[0] == "bfcl_v4":
                return key, None, limit
            continue
        if value < limit:
            return key, value, limit
    return None



def quality_only_failures(m: Any) -> list[str]:
    """The `<module>.<metric>` keys a row failed on, when every redline it
    missed is a minimum in a quality module (not a throughput scenario).
    Empty when it missed a scenario's redline, or failed for a reason no
    redline records (the benchmark itself did not finish)."""
    keys: list[str] = []
    for report in m.module_reports or []:
        if not isinstance(report, dict):
            continue
        failed = [b for b in report.get("bounds") or []
                  if isinstance(b, dict) and b.get("ok") is False]
        if is_bfcl(report) and (
            report.get("error") or report.get("status") == "failed"
            or (report.get("passed") is False and not failed)
        ):
            return []  # Accuracy floors cannot rescue an incomplete/invalid BFCL run.
        if not failed:
            continue
        if any(b.get("min") is None or not is_quality_metric(report, str(b.get("metric")))
               for b in failed):
            return []
        module = str(report.get("module") or report.get("module_name") or "")
        keys.extend(f"{module}.{b.get('metric')}" for b in failed)
    return keys


def passes_confirmed_floors(m: Any, quality_floors: dict[str, float] | None) -> bool:
    """A row the benchmark failed only on quality minimums that the track has
    since confirmed (from its baseline) and that it clears: the confirmed
    floor replaced the template's placeholder, so the frozen verdict no longer
    decides. `below_floor` has already checked every confirmed floor."""
    keys = quality_only_failures(m)
    return bool(keys) and all(k in (quality_floors or {}) for k in keys)


def _crossed(report: dict) -> str:
    """The first redline this module missed, in the words of the number."""
    for bound in report.get("bounds") or []:
        if not isinstance(bound, dict) or bound.get("ok") is not False:
            continue
        actual = as_number(bound.get("actual"))
        shown = f"{actual:g}" if actual is not None else "missing"
        if bound.get("min") is not None:
            return f"{bound.get('metric')} {shown} < {bound['min']:g}"
        if bound.get("max") is not None:
            return f"{bound.get('metric')} {shown} > {bound['max']:g}"
        return f"{bound.get('metric')} {shown}"
    return ""


def quality_of(
    metrics: dict[str, Any],
    module_reports: list,
    columns: list[dict] | None = None,
    quality_floors: dict[str, float] | None = None,
    metric_rules: dict | None = None,
    checked: dict | None = None,
) -> list[dict]:
    """The board's non-throughput cells.

    Automatic: one verdict per module that is not a throughput scenario — did
    the suite pass, and if not, which number missed. Explicit (`columns`): the
    named metrics, with their values and the gate each was held to. Either
    way the verdict is the benchmark's own, frozen at harvest — with one
    overlay: the track's confirmed quality floors (`quality_floors`), which
    may postdate the row. A row whose score falls under a floor confirmed
    after it ran shows the floor it now misses, not the placeholder it once
    cleared, so the cell agrees with why the row is not ranked.
    """
    gates: dict[str, dict] = {}
    verdicts: list[dict] = []
    floors = quality_floors or {}
    for report in module_reports or []:
        if not isinstance(report, dict) or (is_scenario(report) and not is_bfcl(report)):
            continue
        module = str(report.get("module") or report.get("module_name") or "")
        for bound in report.get("bounds") or []:
            if isinstance(bound, dict):
                gates[f"{module}.{bound.get('metric')}"] = bound
        missed_floor = ""
        for key, floor in floors.items():
            if key.split(".")[0] != module:
                continue
            limit, value = as_number(floor), as_number(metrics.get(key))
            gates[key] = {**gates.get(key, {}), "metric": key.split(".")[-1],
                          "min": limit, "max": None, "actual": value,
                          "ok": None if value is None or limit is None else value >= limit}
            if value is not None and limit is not None and value < limit and not missed_floor:
                missed_floor = f"{key.split('.')[-1]} {value:g} < {limit:g} (confirmed floor)"
        passed = report.get("passed")
        ok = passed if isinstance(passed, bool) else None
        detail = _crossed(report)
        if is_bfcl(report):
            accuracy = as_number(metrics.get(f"{module}.accuracy"))
            bounds = [b for k, b in gates.items() if k.startswith(f"{module}.")
                      and is_quality_metric(report, str(b.get("metric")))]
            ok = None if accuracy is None else all(b.get("ok") is True for b in bounds)
            detail = "" if accuracy is None else f"accuracy {accuracy:.2%}"
        if missed_floor:
            ok = False
        verdicts.append({
            "kind": "module",
            "key": module,
            "label": module,
            "module": module,
            "value": None,
            "min": None,
            "max": None,
            "ok": ok,
            "detail": missed_floor or detail,
        })

    if not columns:
        return verdicts

    checked = checked or {}
    out = []
    for column in columns:
        key = str(column.get("key") or "")
        if not key:
            continue
        bound = gates.get(key) or {}
        value = as_number(metrics.get(key))
        if value is None:
            value = as_number(bound.get("actual"))
        rule = (metric_rules or {}).get(key, {})
        if rule.get("min") is not None or rule.get("max") is not None:
            low, high = rule.get("min"), rule.get("max")
            value = checked.get(key, value)
            bound = {"min": low, "max": high, "ok": value is not None
                     and (low is None or value >= low) and (high is None or value <= high)}
        out.append({
            "kind": "metric",
            "key": key,
            "label": str(column.get("label") or "") or key.split(".")[-1],
            "module": key.split(".")[0],
            "value": value,
            "min": as_number(bound.get("min")),
            "max": as_number(bound.get("max")),
            "ok": bound.get("ok") if isinstance(bound.get("ok"), bool) else None,
            "detail": "",
        })
    return out


def measurement_cards(m: Any) -> int | None:
    """The measurement records GPUs per machine. A missing machine count predates clusters."""
    gpu = as_number(getattr(m, "gpu_count", None))
    count = getattr(m, "machine_count", None)
    machines = 1 if count is None else as_number(count)
    if not all(n and n > 0 and isfinite(n) and int(n) == n for n in (gpu, machines)):
        return None
    return int(gpu) * int(machines)


def value_of(m: Any, ranking_metric: str) -> float | None:
    """What the row ranks by: the track's metric off the frozen metrics, else
    the objective's value, else the benchmark's own score."""
    metrics = m.metrics or {}
    if ranking_metric:
        # A raw LLMBench key reads straight off the metrics, exactly as
        # before; a measure name (total_tpm_per_gpu, ttft_ms@p90) is read
        # through the platform's measures, per card of what the row ran.
        cards = measurement_cards(m)
        reader = MeasureReader(metrics, list(getattr(m, "module_reports", None) or []) or None,
                               cards or None)
        value = as_number(reader.get(ranking_metric))
        if value is not None:
            return value
        module, _, metric = ranking_metric.partition(".")
        if module.split("#")[0] == "bfcl_v4":
            if metric == "total_tpm_card_norm":
                return normalized_tpm(as_number(metrics.get(f"{module}.total_tpm")), cards)
            return None  # Missing telemetry must not silently rank by accuracy/score.
    if m.objective_value is not None:
        return float(m.objective_value)
    return float(m.score) if m.score is not None else None


@dataclass
class RankingFailure:
    message: str
    details: dict[str, Any]


def identity_failure(
    m: Any, *, benchmark_slug: str = "", benchmark_config_hash: str = "",
    accepted_hashes: list[str] | None = None, origins: dict | None = None,
    measurement_batch: int = 0,
) -> RankingFailure | None:
    """Older flat rows can lack a hash, but cannot cross workloads or batches."""
    row_hash = getattr(m, "benchmark_config_hash", "") or ""
    expected_slug = (origins or {}).get(row_hash) or benchmark_slug
    if benchmark_slug and (m.benchmark_slug or "") != expected_slug:
        return RankingFailure(
            f"measured under {m.benchmark_slug or 'no benchmark'}, "
            f"not the track's {expected_slug}", {"code": "stale_benchmark"},
        )
    if (benchmark_config_hash and row_hash and row_hash != benchmark_config_hash
            and row_hash not in (accepted_hashes or [])):
        return RankingFailure(
            f"measured under {m.benchmark_slug or 'the benchmark'} @ {row_hash}; "
            f"it now reads {benchmark_config_hash}", {"code": "stale_benchmark"},
        )
    batch = (getattr(m, "source", None) or {}).get("measurement_batch", 0)
    if batch != measurement_batch:
        return RankingFailure(
            f"measured in batch {batch}, not the track's current batch {measurement_batch}",
            {"code": "stale_benchmark"},
        )
    if benchmark_config_hash and not row_hash and any(
        r.get("measurement") is not None for r in m.module_reports or []
    ):
        return RankingFailure("Missing measurement identity", {"code": "stale_benchmark"})
    return None


def unranked_reason(
    m: Any,
    scenarios: list[dict],
    value: float | None,
    ranking_metric: str,
    benchmark_slug: str = "",
    benchmark_config_hash: str = "",
    accepted_hashes: list[str] | None = None,
    quality_floors: dict[str, float] | None = None,
) -> str:
    failure = identity_failure(
        m, benchmark_slug=benchmark_slug, benchmark_config_hash=benchmark_config_hash,
        accepted_hashes=accepted_hashes,
    ) or _ranking_failure(m, scenarios, value, ranking_metric, quality_floors)
    return failure.message if failure else ""


def _ranking_failure(
    m: Any,
    scenarios: list[dict],
    value: float | None,
    ranking_metric: str,
    quality_floors: dict[str, float] | None,
    verdict: dict | None = None,
) -> RankingFailure | None:
    if verdict is not None and any(
        r.get("measurement") is not None for r in m.module_reports or []
    ):
        if verdict["failures"]:
            key, message = next(iter(verdict["failures"].items()))
            return RankingFailure(message, {"code": "metric_limit", "metric": key})
        if value is None:
            return RankingFailure("Missing ranking metric", {"code": "missing_metric"})
        return None
    if miss := _quality_floor_miss(m, quality_floors):
        key, actual, limit = miss
        missed = _quality_floor_message(key, actual, limit)
        return RankingFailure(f"below the confirmed quality floor: {missed}", {
            "code": "quality_floor", "metric": key, "actual": actual,
            "operator": "<", "limit": limit,
        })
    # Failed only on quality minimums the track has since confirmed and that
    # it clears: judged by the confirmed floors, not the frozen verdict.
    rejudged = not m.passed and passes_confirmed_floors(m, quality_floors)
    if not m.passed and not rejudged:
        for report in m.module_reports or []:
            for bound in (report.get("bounds") or []) if isinstance(report, dict) else []:
                if bound.get("ok") is False:
                    operator, limit = (">", bound["max"]) if bound.get("max") is not None else (
                        "<", bound.get("min"),
                    )
                    actual = bound.get("actual")
                    shown = f"{actual:g}" if isinstance(actual, int | float) else "missing"
                    metric = bound.get("metric")
                    limit_text = f" {operator} {limit:g}" if limit is not None else ""
                    return RankingFailure(f"did not pass: {metric} {shown}{limit_text}", {
                        "code": "redline", "metric": metric, "actual": actual,
                        "operator": operator, "limit": limit,
                    })
        return RankingFailure("benchmark did not pass", {"code": "benchmark_failed"})
    for s in scenarios:
        if s.get("meets_gate") is False:
            level = f"c{s['concurrency']:g}" if s["concurrency"] is not None else "reported level"
            tps = s["request_output_tps"]
            detail = f"{tps:.1f} tok/s per request" if tps is not None else "gate not met"
            return RankingFailure(f"gate missed in {s['label']} ({level}: {detail})", {
                "code": "gate_missed",
            })
    if value is None:
        return RankingFailure(f"no value for {ranking_metric or 'the benchmark score'}", {
            "code": "missing_metric", "metric": ranking_metric,
        })
    if m.feasible is False and not rejudged:
        return RankingFailure("not feasible", {"code": "not_feasible"})
    return None


def decision(m, metric, floors, rules, direction=None, unit=None, required_instances=()):
    cards = measurement_cards(m)
    return evaluate_track(
        m.metrics or {},
        m.module_reports or [],
        cards,
        metric,
        floors or {},
        rules,
        direction=direction,
        unit=unit,
        required_instances=required_instances,
    )


def rejudge_bfcl(
    m: Any, floors: dict | None = None, rules: dict | None = None, *, verdict: dict | None = None,
) -> Any:
    from types import SimpleNamespace

    structured = any(r.get("measurement") is not None for r in m.module_reports or [])
    if not structured and not any(
        is_bfcl(r) and bfcl_levels(m.metrics or {}, r.get("module") or r.get("module_name"))
        for r in m.module_reports or []
    ) and not (verdict and verdict["rejected"]):
        return m
    if any(
        is_bfcl(r) and (r.get("error") or r.get("status") == "failed")
        for r in m.module_reports or []
    ):
        return m
    cards = measurement_cards(m)
    verdict = verdict or evaluate_track(
        m.metrics or {}, m.module_reports or [], cards, "", floors or {}, rules,
    )
    clone = SimpleNamespace(**{k: v for k, v in vars(m).items() if not k.startswith("_")})
    clone.metrics, clone.module_reports = verdict["metrics"], verdict["reports"]
    clone.passed = all(r.get("passed") is True and not r.get("error") for r in clone.module_reports)
    if structured:
        clone.passed = not verdict["failures"]
    clone.feasible = clone.passed
    return clone


@dataclass
class Ranking:
    measurement: Any
    scenarios: list[dict]
    verdict: dict
    value: float | None
    failure: RankingFailure | None

    @property
    def stale(self) -> bool:
        return bool(self.failure and self.failure.details["code"] == "stale_benchmark")

    @property
    def reason(self) -> str:
        return self.failure.message if self.failure else ""


def ranking_for(
    measurement: Any, *, ranking_metric: str, ttft_percentile: str,
    benchmark_slug: str = "", benchmark_config_hash: str = "",
    accepted_hashes: list[str] | None = None, quality_floors: dict[str, float] | None = None,
    metric_rules: dict | None = None, origins: dict | None = None,
    measurement_batch: int = 0, direction: str | None = None, unit: str | None = None,
    required_instances: tuple[str, ...] = (),
) -> Ranking:
    """Read one operating point for display and decide its current eligibility."""
    failure = identity_failure(
        measurement, benchmark_slug=benchmark_slug, benchmark_config_hash=benchmark_config_hash,
        accepted_hashes=accepted_hashes, origins=origins, measurement_batch=measurement_batch,
    )
    if failure:
        # Diagnostics for an old scan use its recorded bounds, never today's floors.
        quality_floors, metric_rules, required_instances = {}, {}, ()
    verdict = decision(
        measurement, ranking_metric, quality_floors, metric_rules,
        direction, unit, required_instances,
    )
    m = rejudge_bfcl(measurement, verdict=verdict)
    scenarios = scenarios_of(
        m.metrics or {}, m.module_reports or [], ttft_percentile, measurement=m,
    )
    value = verdict["value"] if ranking_metric else value_of(m, ranking_metric)
    failure = failure or _ranking_failure(
        m, scenarios, value, ranking_metric, quality_floors, verdict,
    )
    if not failure and verdict["failures"]:
        key, message = next(iter(verdict["failures"].items()))
        failure = RankingFailure(message, {"code": "metric_limit", "metric": key})
    if failure and failure.details["code"] != "stale_benchmark":
        if verdict["status"] == "qualified":
            verdict["status"] = "unqualified"
        if not verdict["failures"]:
            verdict["failures"][failure.details["code"]] = failure.message
    return Ranking(m, scenarios, verdict, value, failure)


def measurement_evidence(m, calibrated_hashes: tuple[str, ...]) -> MeasurementEvidence:
    return MeasurementEvidence(
        reports=m.module_reports or [],
        slug=m.benchmark_slug or "",
        config_hash=getattr(m, "benchmark_config_hash", "") or "",
        dataset_build_id=getattr(m, "dataset_build_id", "") or "",
        track_id=getattr(m, "track_id", None),
        batch=(getattr(m, "source", None) or {}).get("measurement_batch", 0),
        calibrated_hashes=calibrated_hashes,
    )


def rank(
    measurements: list[Any],
    *,
    ranking_metric: str,
    ttft_percentile: str,
    benchmark_slug: str = "",
    benchmark_config_hash: str = "",
    accepted_hashes: list[str] | None = None,
    quality_floors: dict[str, float] | None = None,
    reference_measurement_id: int | None = None,
    columns: list[dict] | None = None,
    submitted_by: dict[int, str] | None = None,
    metric_rules: dict | None = None,
    direction: str | None = None,
    unit: str | None = None,
    required_instances: tuple[str, ...] = (),
    reference_config_id: int | None = None,
    include_metrics: bool = False,
    calibrated_hashes: tuple[str, ...] = (),
    origins: dict | None = None,
    measurement_batch: int = 0,
) -> list[dict[str, Any]]:
    """Every measurement as a board row; rankable ones first in rank order,
    the rest newest-first with rank None and the reason."""
    objective = {"target_metric": ranking_metric} if ranking_metric else {}
    if direction:
        objective["direction"] = direction
    columns = list(columns or [])
    for key, rule in (metric_rules or {}).items():
        if rule.get("display") and not any(c["key"] == key for c in columns):
            columns.append({"key": key})
    reference = next((m for m in measurements if m.id == reference_measurement_id), None)
    rows = []
    for original in measurements:
        ranking = ranking_for(
            original,
            ranking_metric=ranking_metric,
            ttft_percentile=ttft_percentile,
            benchmark_slug=benchmark_slug,
            benchmark_config_hash=benchmark_config_hash,
            accepted_hashes=accepted_hashes,
            measurement_batch=measurement_batch,
            quality_floors=quality_floors,
            metric_rules=metric_rules,
            direction=direction,
            unit=unit,
            required_instances=required_instances,
            origins=origins,
        )
        m, verdict, failure = ranking.measurement, ranking.verdict, ranking.failure
        if ranking.stale:
            # Current eligibility cannot turn a successful archived Run into a failed one.
            verdict = {
                **verdict, "status": "incomparable",
                "failures": {"stale_benchmark": ranking.reason, **verdict["failures"]},
            }
        rows.append(
            {
                **({"metrics": dict(verdict["metrics"])} if include_metrics else {}),
                "judgement": {
                    k: verdict[k]
                    for k in (
                        "version",
                        "status",
                        "selected",
                        "missing",
                        "failures",
                        "limits",
                        "checked",
                        "unit",
                        "direction",
                        "rejected",
                    )
                },
                "measurement_id": m.id,
                "submission_id": m.submission_id,
                # The platform's run behind the measurement: what the model
                # catalog export and the agent API know it by.
                "run_id": m.run_id or 0,
                "name": m.name,
                "version": m.version,
                "is_baseline": bool(getattr(m, "is_baseline", False)),
                "engine": m.engine,
                "engine_version": m.engine_version or "",
                "image": m.image or "",
                "precision": m.precision or "",
                "gpu_type": m.gpu_type,
                "gpu_count": m.gpu_count,
                "machine_name": m.machine_name or "",
                "submitted_by": (submitted_by or {}).get(m.submission_id, ""),
                # The whole config, not a summary of it: the top row is the one
                # people copy, and a leader nobody can reproduce teaches nothing.
                # `launch_command` is the exact line that ran.
                "benchmark_slug": m.benchmark_slug or "",
                "benchmark_config_hash": getattr(m, "benchmark_config_hash", "") or "",
                "stale_benchmark": ranking.stale,
                "is_reference": (
                    reference_measurement_id is not None and m.id == reference_measurement_id
                ),
                # Where it came from, and what a reader should know about it.
                "source": dict(getattr(original, "source", None) or {}),
                "config_hash": getattr(original, "config_hash", "") or "",
                # The shared config record of what this row's run ran (app/ledger).
                "config_id": getattr(m, "config_id", None),
                "warnings": warnings_for(
                    original,
                    benchmark_hash=getattr(original, "benchmark_config_hash", "") or "",
                    reference=reference,
                ),
                "engine_args": m.engine_args or {},
                "extra_env": m.extra_env or {},
                "extra_volumes": m.extra_volumes or {},
                "launch_command": m.launch_command or "",
                "value": ranking.value,
                "score": m.score,
                "passed": bool(m.passed),
                "feasible": False
                if failure and failure.details.get("code") == "metric_limit"
                else m.feasible,
                "rank": None,
                "unranked_reason": ranking.reason,
                "scenarios": ranking.scenarios,
                "quality": quality_of(
                    m.metrics or {},
                    m.module_reports or [],
                    columns,
                    None if ranking.stale else quality_floors,
                    None if ranking.stale else metric_rules,
                    verdict["checked"],
                ),
                "measured_at": m.measured_at,
            }
        )
    baseline = next((r for r in rows if r["is_reference"]), None)
    invalid = ""
    if reference_measurement_id:
        if not baseline:
            invalid = "Reference measurement missing"
        elif baseline["unranked_reason"]:
            invalid = baseline["unranked_reason"]
        elif (reference_config_id and baseline["config_id"] != reference_config_id) or baseline[
            "source"
        ].get("config_status") in ("conflict", "unverified"):
            invalid = "Reference configuration could not be verified"
        if invalid:
            baseline = None
    base = measurement_evidence(reference, calibrated_hashes) if baseline else None
    for row, original in zip(rows, measurements, strict=True):
        result = {"gain": None, "ratio": None, "reason": invalid}
        if base:
            if row["unranked_reason"]:
                result["reason"] = row["unranked_reason"]
            else:
                result = compare_measurements(
                    base, measurement_evidence(original, calibrated_hashes),
                    reference=baseline["value"], value=row["value"],
                    direction=direction or "maximize",
                )
        row["comparison"] = {
            "measurement_id": reference_measurement_id,
            "reference": baseline["value"] if baseline else None,
            **result,
        }
    rankable = [r for r in rows if not r["unranked_reason"]]
    rankable.sort(key=lambda r: sort_key(r["value"], objective))
    for position, row in enumerate(rankable, start=1):
        row["rank"] = position
    rest = sorted(
        (r for r in rows if r["unranked_reason"]),
        key=lambda r: r["measurement_id"], reverse=True,
    )
    return rankable + rest
