"""Baseline against attempts: the arithmetic a report is made of.

The agent never computes a percentage or decides whether two runs may be
compared. Both happen here, once, from the parts. Attempt order is the
ablation order the caller chose: every attempt is diffed against the baseline
and against the attempt before it, so both a "baseline vs optimized" table
and a "one knob at a time" narrative read straight off the document.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pydantic import ValidationError

from app import metrics_catalog, plugins
from app.agent.loader import RunBundle
from app.agent.parts import (
    benchmark_part,
    environment_part,
    frozen_reports,
    launch_part,
    ranking_objective_of,
    results_part,
    results_status,
    run_label,
)
from app.evaluation.bfcl_comparison import bfcl_status
from app.evaluation.measurement_comparison import (
    MeasurementEvidence,
    compare_measurements,
    frozen_dataset,
    protocol_differences,
)
from app.evaluation.scenarios import is_bfcl
from app.evaluation.track_metrics import comparison, objective_unit
from app.objective import direction, target_metric
from app.schemas.agent import (
    BestOut,
    CatalogEntry,
    ComparisonAttempt,
    ComparisonDocument,
    ComparisonRun,
    ConfigDiff,
    Delta,
    Deltas,
    NotComparableReason,
    RankingComparison,
    ResultsPart,
    ScenarioDeltas,
    Series,
    SeriesLine,
    VerdictChange,
)

# Per-concurrency metrics charted by default. Overridable per request; only
# the ones that actually appear in the levels are emitted.
DEFAULT_SERIES_METRICS = (
    "output_tps_mean",  # what the guidellm sweep calls it per level
    "output_tps",  # what a plain module calls it
    "request_output_tps",
    "total_tps_mean",
    "ttft_p50_ms",
    "ttft_p99_ms",
    "tpot_p50_ms",
    "tpot_p99_ms",
    "itl_p50_ms",
    "itl_p99_ms",
)

_LOWER_HINTS = (
    "_ms", "latency", "ttft", "tpot", "itl", "fail", "error", "http_status_4", "http_status_5",
    "unfinished", "wall_time", "elapsed",
)
# Moved, but not better or worse: how much was sent, how many landed in a
# bucket, which dataset it was. A replay reports dozens of these.
_NEUTRAL_HINTS = (
    "concurrency", "http_status_200", "measured_requests", "duration", "search_",
    "_count", "_requests", "_tokens", "dataset_",
)


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def direction_of(metric: str) -> str:
    """Which way is better for a metric, from the catalog when it knows the
    key, from the name otherwise. Unknown names default to higher."""
    bare = metric.rsplit(".", 1)[-1]
    for spec in metrics_catalog.METRICS:
        if spec["key"].rsplit(".", 1)[-1] == bare:
            return spec["better"]
    if any(h in bare for h in _LOWER_HINTS):
        return "lower"
    return "higher"


def catalog_entry(metric: str) -> CatalogEntry:
    bare = metric.rsplit(".", 1)[-1]
    spec = next((m for m in metrics_catalog.METRICS if m["key"].rsplit(".", 1)[-1] == bare), None)
    if spec is not None:
        return CatalogEntry(
            key=bare, label=spec["label"], unit=spec.get("unit", ""),
            better=spec["better"], help=spec.get("help", ""),
        )
    unit = "ms" if bare.endswith("_ms") else ("tok/s" if "tps" in bare else "")
    label = bare.replace("_ms", "").replace("_", " ")
    return CatalogEntry(key=bare, label=label, unit=unit, better=direction_of(bare))


def delta(baseline: Any, attempt: Any, metric: str, *, better: str | None = None) -> Delta | None:
    b, a = _num(baseline), _num(attempt)
    if b is None and a is None:
        return None
    better = better or direction_of(metric)
    pct = None
    improved = None
    if b is not None and a is not None:
        # pct is raw movement for existing charts. Ranking gain accounts for direction.
        change = comparison(a, b)["gain"]
        if change is not None:
            pct = round(change * 100.0, 2) + 0.0
        if a != b and not any(h in metric for h in _NEUTRAL_HINTS):
            improved = (a > b) if better == "higher" else (a < b)
    return Delta(baseline=b, attempt=a, pct=pct, better=better, improved=improved)


def _dict_deltas(base: dict[str, Any], att: dict[str, Any]) -> dict[str, Delta]:
    out: dict[str, Delta] = {}
    for key in sorted(set(base) | set(att)):
        d = delta(base.get(key), att.get(key), key)
        if d is not None:
            out[key] = d
    return out


def deltas_between(base: ResultsPart, att: ResultsPart, *, objective: dict | None = None) -> Deltas:
    headline_fields = {"ranking_metric", "ranking_value", "quality", "meets_gate"}
    headline = _dict_deltas(
        base.headline.model_dump(exclude=headline_fields),
        att.headline.model_dump(exclude=headline_fields),
    )
    if base.headline.ranking_metric == att.headline.ranking_metric:
        minimize = direction({**(objective or {}), "target_metric": base.headline.ranking_metric})
        ranking = delta(
            base.headline.ranking_value, att.headline.ranking_value, "ranking_value",
            better="lower" if minimize == "minimize" else "higher",
        )
        if ranking is not None:
            headline["ranking_value"] = ranking
    scenarios: list[ScenarioDeltas] = []
    att_scenarios = {s.key: s for s in att.scenarios}
    for bs in base.scenarios:
        a_s = att_scenarios.get(bs.key)
        if a_s is None:
            continue
        levels = []
        a_levels = {lv.concurrency: lv.metrics for lv in a_s.levels}
        for lv in bs.levels:
            if lv.concurrency in a_levels:
                levels.append({
                    "concurrency": lv.concurrency,
                    "metrics": _dict_deltas(lv.metrics, a_levels[lv.concurrency]),
                })
        scenarios.append(
            ScenarioDeltas(
                key=bs.key,
                label=bs.label,
                summary=_dict_deltas(bs.summary, a_s.summary),
                best_level=_dict_deltas(bs.best_level, a_s.best_level),
                levels=levels,
                # A replay has no levels; what it measured beyond the summary
                # (score, cached vs uncached TPM, TTFT by input length) is
                # its module-level metrics, so those get deltas too.
                metrics=(
                    _dict_deltas(bs.metrics, a_s.metrics) if bs.kind in ("replay", "bfcl") else {}
                ),
            )
        )
    return Deltas(
        headline=headline,
        scenarios=scenarios,
        quality=_dict_deltas(base.headline.quality, att.headline.quality),
    )


# -- config diff -----------------------------------------------------------------


def _same(a: Any, b: Any) -> bool:
    """Equal as a launch setting: `2` and `"2"`, `0.9` and `"0.90"`, `True`
    and `"true"` are the same flag value, whichever way the form stored it."""
    if a == b:
        return True
    if isinstance(a, dict | list) or isinstance(b, dict | list):
        return False
    sa, sb = str(a).strip().lower(), str(b).strip().lower()
    if sa == sb:
        return True
    try:
        return float(sa) == float(sb)
    except ValueError:
        return False


def _dict_diff(base: dict[str, Any], att: dict[str, Any]) -> dict[str, Any]:
    added = {k: att[k] for k in att if k not in base}
    removed = {k: base[k] for k in base if k not in att}
    changed = {k: {"from": base[k], "to": att[k]}
               for k in base if k in att and not _same(base[k], att[k])}
    return {"added": added, "removed": removed, "changed": changed}


def config_diff(base: ComparisonRun, att: ComparisonRun) -> ConfigDiff:
    b, a = base.launch.config, att.launch.config

    def scalar(name: str) -> dict[str, Any] | None:
        bv, av = getattr(b, name), getattr(a, name)
        return {"from": bv, "to": av} if bv != av else None

    args = _dict_diff(b.engine_args, a.engine_args)
    env = _dict_diff(b.extra_env, a.extra_env)
    cards = None
    if base.launch.cards != att.launch.cards:
        cards = {"from": base.launch.cards, "to": att.launch.cards}
    diff = ConfigDiff(
        engine=scalar("engine"),
        image=scalar("image"),
        model_path=scalar("model_path"),
        engine_args=args,
        extra_env=env,
        cards=cards,
    )
    diff.changed = any([
        diff.engine, diff.image, diff.model_path, cards,
        args["added"], args["removed"], args["changed"],
        env["added"], env["removed"], env["changed"],
    ])
    return diff


def verdict_changes(base: ResultsPart, att: ResultsPart) -> list[VerdictChange]:
    # Keyed by role too: the same metric can be both an LLMBench redline and a
    # platform quality floor, with different limits and different verdicts.
    b = {(v.module, v.metric, v.role): v.ok for v in base.verdicts}
    a = {(v.module, v.metric, v.role): v.ok for v in att.verdicts}
    return [
        VerdictChange(
            module=m, metric=k, role=role, baseline_ok=b.get((m, k, role)),
            attempt_ok=a.get((m, k, role)),
        )
        for (m, k, role) in sorted(set(b) | set(a))
        if b.get((m, k, role)) != a.get((m, k, role))
    ]


# -- comparability -------------------------------------------------------------


def _evidence(bundle: RunBundle) -> MeasurementEvidence:
    overlay = bundle.overlay
    track = overlay.origin.get("track_evaluation", {}) if overlay else {}
    bench = benchmark_part(bundle).llmbench
    calibrated = overlay.benchmark.get("compatible_bfcl_config_hashes") if overlay else ()
    job = bundle.run.job if bundle.job_launch is not None else None
    pin = (job.benchmark_pin or {}) if job else {}
    raw = (bundle.result.raw or {}) if bundle.result else {}
    metrics = (bundle.result.metrics or {}) if bundle.result else {}
    _, sha = frozen_dataset(raw, metrics, pin)
    objective = ranking_objective_of(bundle)
    metric = target_metric(objective) if objective else ""
    return MeasurementEvidence(
        reports=frozen_reports(bundle),
        slug=bench.slug,
        config_hash=bench.config_hash_frozen or (
            bundle.result.benchmark_hash or "" if bundle.result and job else ""
        ),
        dataset_build_id=bench.dataset_build_id,
        dataset_sha256=sha,
        dataset_label=(job.dataset or "") if job else "",
        metric=metric,
        direction=direction(objective) if objective else "",
        unit=objective_unit(metric, objective.get("unit")) or "",
        track_id=track.get("track_id") if not track.get("stale_benchmark") else None,
        batch=track.get("measurement_batch", 0),
        calibrated_hashes=tuple(calibrated or ()),
        measured=results_status(bundle) == "measured",
    )


def comparability(baseline: RunBundle, attempts: list[RunBundle]) -> list[NotComparableReason]:
    reasons: list[NotComparableReason] = []
    for bundle in (baseline, *attempts):
        origin = bundle.overlay.origin if bundle.overlay else {}
        if (origin.get("track_evaluation") or {}).get("stale_benchmark"):
            bfcl = any(is_bfcl(r) for r in frozen_reports(bundle))
            reasons.append(NotComparableReason(
                code="bfcl_stale_benchmark" if bfcl else "stale_benchmark", run_id=bundle.run.id,
                detail="A configuration was measured under an earlier benchmark version",
            ))
        if (bundle.job_launch is not None and bundle.overlay is None
                and bundle.run.job.workspace_id is not None and not ranking_objective_of(bundle)):
            reasons.append(NotComparableReason(
                code="ranking_objective_unknown", run_id=bundle.run.id, field="ranking_objective",
            ))
    base = _evidence(baseline)
    base_status = results_status(baseline)
    if base_status not in ("measured", "failed"):
        reasons.append(NotComparableReason(
            code="run_not_finished", run_id=baseline.run.id, detail=f"baseline is {base_status}",
        ))
    for att in attempts:
        rid = att.run.id
        b_group = baseline.overlay.group if baseline.overlay is not None else None
        a_group = att.overlay.group if att.overlay is not None else None
        if b_group is not None and a_group is not None:
            # A group supplies model and placement identity. The measurement
            # protocol must still match.
            if (b_group.kind, b_group.slug) != (a_group.kind, a_group.slug):
                reasons.append(NotComparableReason(
                    code="group_differs", run_id=rid, field=b_group.kind,
                    baseline=b_group.slug, attempt=a_group.slug,
                ))
        else:
            b_cfg, a_cfg = launch_part(baseline).config, launch_part(att).config
            if any(
                bundle.job_launch is not None and not bundle.job_launch.served_model_name
                for bundle in (baseline, att)
            ):
                reasons.append(NotComparableReason(
                    code="model_unknown", run_id=rid, field="served_model_name",
                ))
            elif b_cfg.served_model_name != a_cfg.served_model_name:
                reasons.append(NotComparableReason(
                    code="model_differs", run_id=rid, field="served_model_name",
                    baseline=b_cfg.served_model_name, attempt=a_cfg.served_model_name,
                ))
            if b_cfg.gpu_type and a_cfg.gpu_type and b_cfg.gpu_type != a_cfg.gpu_type:
                reasons.append(NotComparableReason(
                    code="gpu_type_differs", run_id=rid, field="gpu_type",
                    baseline=b_cfg.gpu_type, attempt=a_cfg.gpu_type,
                ))
        evidence = _evidence(att)
        status = results_status(att)
        reasons.extend(NotComparableReason(run_id=rid, **item)
                       for item in protocol_differences(base, evidence))
        if status not in ("measured", "failed"):
            reasons.append(NotComparableReason(
                code="run_not_finished", run_id=rid, detail=f"attempt is {status}",
            ))
    return reasons


# -- best + series -----------------------------------------------------------------


def _bfcl_passed(results: ResultsPart) -> bool:
    """Native Campaigns can mark partial or cancelled BFCL scans as passed."""
    modules = {m.key: m for m in results.modules}
    for scenario in results.scenarios:
        if scenario.kind != "bfcl":
            continue
        module = modules.get(scenario.key)
        summary = scenario.summary
        scan = bool(scenario.levels or summary.get("concurrency_grid")
                    or summary.get("sweep_points_planned") is not None)
        # Confirmed floors follow native thresholds and replace them by metric.
        verdicts = {
            v.metric: v.ok for v in results.verdicts
            if v.module == scenario.key and v.role in {"redline", "quality_floor"}
        }
        if bfcl_status(
            measured=results.status == "measured",
            passed=(module.passed and not module.error) if module else results.passed,
            scan=scan,
            cancelled=summary.get("sweep_canceled") in (1, "1", "true", True),
            selected=scenario.best_level.get("case_concurrency") is not None,
            verdicts=verdicts,
        ) != "passed":
            return False
    return True


def _qualified(run: ComparisonRun, *, require_feasible: bool) -> bool:
    if run.results.status != "measured":
        return False
    origin = run.launch.origin.extensions if getattr(run, "launch", None) else {}
    track = origin.get("track_evaluation") or {}
    ranking = origin.get("bfcl_report_ranking") or {}
    if track.get("stale_benchmark") or ranking.get("stale_benchmark"):
        return False
    eligible = track.get("eligible", ranking.get("eligible"))
    if eligible is not None:
        return eligible is True
    if not run.results.passed or run.results.feasible is False:
        return False
    if require_feasible and run.results.feasible is not True:
        return False
    return _bfcl_passed(run.results)


def best_of(
    baseline: ComparisonRun, attempts: list[ComparisonAttempt], *, objective: dict,
    require_qualified: bool = False,
) -> BestOut:
    runs = [r for r in (baseline, *attempts) if _qualified(r, require_feasible=require_qualified)]
    ranking_metric = baseline.results.headline.ranking_metric or next(
        (a.results.headline.ranking_metric for a in attempts if a.results.headline.ranking_metric),
        "",
    )
    minimize = direction({**objective, "target_metric": ranking_metric}) == "minimize"
    ranked = []
    for run in runs:
        origin = run.launch.origin.extensions if getattr(run, "launch", None) else {}
        ranking = origin.get("bfcl_report_ranking") or {}
        value = ranking.get("value", run.results.headline.ranking_value)
        if value is None:
            continue
        order = ranking.get("order", value if minimize else -value)
        ranked.append((order, run, ranking.get("metric", ranking_metric), value))
    overall = None
    if ranked:
        _, winner, metric, value = min(ranked, key=lambda item: item[0])
        overall = {
            "run_id": winner.run_id, "label": winner.label,
            "by": metric, "value": value, "passed_only": True,
        }
    per_scenario = []
    keys: list[str] = []
    for r in runs:
        for s in r.results.scenarios:
            if s.key not in keys:
                keys.append(s.key)
    for key in keys:
        pool_s = []
        for r in runs:
            s = next((x for x in r.results.scenarios if x.key == key), None)
            if s is None:
                continue
            v = _num(s.summary.get("output_tpm_card_norm")) or _num(s.summary.get("tpm_card_norm"))
            if v is not None:
                pool_s.append((r, v, bool(s.summary.get("passed"))))
        passed_s = [p for p in pool_s if p[2]] or pool_s
        if passed_s:
            pick = max(passed_s, key=lambda p: p[1])
            per_scenario.append({
                "key": key, "run_id": pick[0].run_id, "label": pick[0].label,
                "by": "output_tpm_card_norm", "value": pick[1],
            })
    return BestOut(overall=overall, per_scenario=per_scenario)


def series_of(
    baseline: ComparisonRun, attempts: list[ComparisonAttempt], metrics: tuple[str, ...]
) -> list[Series]:
    runs: list[ComparisonRun] = [baseline, *attempts]
    out: list[Series] = []
    seen: list[tuple[str, str]] = []
    for r in runs:
        for s in r.results.scenarios:
            for metric in metrics:
                if (s.key, metric) in seen:
                    continue
                lines: list[SeriesLine] = []
                for rr in runs:
                    sc = next((x for x in rr.results.scenarios if x.key == s.key), None)
                    if sc is None:
                        continue
                    points = [
                        [float(lv.concurrency), _num(lv.metrics.get(metric))]
                        for lv in sc.levels
                        if _num(lv.metrics.get(metric)) is not None
                    ]
                    if points:
                        lines.append(SeriesLine(run_id=rr.run_id, label=rr.label, points=points))
                if lines:
                    entry = catalog_entry(metric)
                    out.append(Series(
                        scenario=s.key, scenario_label=s.label, metric=metric,
                        unit=entry.unit, better=entry.better, lines=lines,
                    ))
                seen.append((s.key, metric))
    return out


def catalog_for(doc_runs: list[ComparisonRun], series: list[Series]) -> dict[str, CatalogEntry]:
    names: set[str] = set()
    for r in doc_runs:
        h = r.results.headline
        if h.ranking_metric:
            names.add(h.ranking_metric.rsplit(".", 1)[-1])
        skip = ("ranking_metric", "ranking_value", "quality", "meets_gate")
        names.update(k for k in h.model_dump() if k not in skip)
        for s in r.results.scenarios:
            names.update(s.summary)
            for lv in s.levels:
                names.update(lv.metrics)
    names.update(s.metric for s in series)
    return {n: catalog_entry(n) for n in sorted(names) if n}


# -- the document -------------------------------------------------------------------


def comparison_run(b: RunBundle) -> ComparisonRun:
    return ComparisonRun(
        run_id=b.run.id,
        label=run_label(b),
        launch=launch_part(b),
        environment=environment_part(b),
        results=results_part(b),
    )


def _diagnostic(deltas: Deltas, *, comparable: bool) -> None:
    """Keep both readings for diagnosis without publishing a gain."""
    if not comparable:
        deltas.headline.pop("ranking_value", None)
        if deltas.comparison:
            deltas.comparison.gain = deltas.comparison.ratio = None
            deltas.comparison.reason = deltas.comparison.reason or "Measurements not comparable"
    groups = [deltas.headline, deltas.quality]
    for scenario in deltas.scenarios:
        groups.extend((scenario.summary, scenario.metrics, scenario.best_level))
        groups.extend(level["metrics"] for level in scenario.levels)
    for group in groups:
        for change in group.values():
            # Levels are untyped dictionaries after an extension hook round trip.
            if isinstance(change, dict):
                change.update(pct=None, improved=None)
            else:
                change.pct = change.improved = None


def build_comparison(
    baseline: RunBundle,
    attempts: list[RunBundle],
    *,
    reasons: list[NotComparableReason],
    series_metrics: tuple[str, ...] = DEFAULT_SERIES_METRICS,
) -> ComparisonDocument:
    base = comparison_run(baseline)
    base_objective = ranking_objective_of(baseline)
    rows: list[ComparisonAttempt] = []
    previous: ComparisonRun = base
    previous_bundle = baseline
    previous_objective = base_objective
    base_evidence = previous_evidence = _evidence(baseline)
    require_feasible = any(b.workspace_decision for b in (baseline, *attempts))
    base_ok = previous_ok = _qualified(base, require_feasible=require_feasible)
    for position, bundle in enumerate(attempts, start=1):
        run = comparison_run(bundle)
        objective = ranking_objective_of(bundle)
        against_base = deltas_between(base.results, run.results, objective=base_objective)
        against_previous = deltas_between(
            previous.results, run.results, objective=previous_objective,
        )
        qualified = _qualified(run, require_feasible=require_feasible)
        current = _evidence(bundle)
        for prior, prior_run, prior_ok, changes in (
            (base_evidence, base, base_ok, against_base),
            (previous_evidence, previous, previous_ok, against_previous),
        ):
            better = prior.direction or direction(base_objective)
            result = compare_measurements(
                prior, current, direction=better,
                reference=prior_run.results.headline.ranking_value if prior_ok else None,
                value=run.results.headline.ranking_value if qualified else None,
            )
            changes.comparison = RankingComparison(
                direction=better, unit=prior.unit or None, **result,
            )
            if reasons:
                # The whole document is diagnostic, but a conflict in another
                # attempt must not be attributed to this pair.
                pair = (reasons if prior_run is base else comparability(previous_bundle, [bundle]))
                issue = next((r for r in pair if r.run_id in (prior_run.run_id, run.run_id)), None)
                if issue:
                    changes.comparison.reason = issue.detail or issue.code
                elif not changes.comparison.reason:
                    changes.comparison.reason = "Another pair in this comparison is incompatible"
            if reasons or result["gain"] is None:
                _diagnostic(changes, comparable=not reasons)
        previous_evidence = current
        previous_ok = qualified
        rows.append(
            ComparisonAttempt(
                **run.model_dump(),
                position=position,
                diff_vs_baseline=config_diff(base, run),
                diff_vs_previous=config_diff(previous, run),
                deltas=against_base,
                deltas_vs_previous=against_previous,
                verdict_changes=verdict_changes(base.results, run.results),
            )
        )
        previous = run
        previous_bundle = bundle
        previous_objective = objective
    series = series_of(base, rows, series_metrics)
    ids = ",".join(str(a.run_id) for a in rows)
    best = BestOut() if reasons else best_of(
        base, rows, objective=base_objective, require_qualified=require_feasible,
    )
    return ComparisonDocument(
        comparable=not reasons,
        reasons=reasons,
        group=baseline.overlay.group if baseline.overlay is not None else None,
        benchmark=benchmark_part(baseline),
        baseline=base,
        attempts=rows,
        best=best,
        series=series,
        catalog=catalog_for([base, *rows], series),
        links={
            "self": f"/api/agent/v1/comparison?baseline={base.run_id}&attempts={ids}",
            "markdown": (
                f"/api/agent/v1/comparison?baseline={base.run_id}&attempts={ids}&format=markdown"
            ),
            "baseline": f"/api/agent/v1/runs/{base.run_id}",
            **{f"attempt_{a.position}": f"/api/agent/v1/runs/{a.run_id}" for a in rows},
        },
    )


def finalized_comparison(
    baseline: RunBundle,
    attempts: list[RunBundle],
    *,
    series_metrics: tuple[str, ...] = DEFAULT_SERIES_METRICS,
) -> ComparisonDocument:
    """The comparison used by API clients, saved reports, and catalog exports."""
    doc = build_comparison(
        baseline, attempts, reasons=comparability(baseline, attempts),
        series_metrics=series_metrics,
    )
    hooks = [plugin.finalize_comparison for plugin in plugins.enabled()
             if plugin.finalize_comparison is not None]
    bfcl = any(
        s.kind == "bfcl" for r in (doc.baseline, *doc.attempts) for s in r.results.scenarios
    )
    if bfcl or hooks:
        benchmarks = {baseline.run.id: doc.benchmark.model_dump(mode="json")}
        benchmarks.update({
            bundle.run.id: benchmark_part(bundle).model_dump(mode="json") for bundle in attempts
        })
        if bfcl:
            # Preserve the historical snapshot format, including the protocol
            # of each attempt, whether or not the report writer is installed.
            doc.extensions["autoreport"] = {
                "bfcl_benchmarks": {str(rid): bench for rid, bench in benchmarks.items()},
            }
    if hooks:
        payload = doc.model_dump(mode="json")
        for hook in hooks:
            hook(payload, benchmarks)
        doc = ComparisonDocument.model_validate(payload)
        if not doc.comparable:
            doc.best = BestOut()
            for attempt in doc.attempts:
                _diagnostic(attempt.deltas, comparable=False)
                _diagnostic(attempt.deltas_vs_previous, comparable=False)
    return doc


def _canonical(value: Any) -> Any:
    """What a value reads back as from Postgres JSONB, which has no negative
    zero: hashing this keeps a saved report's frozen copy matching the
    comparison it was saved from."""
    if isinstance(value, float):
        return value + 0.0
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_canonical(v) for v in value]
    return value


def _strip_volatile_benchmark(bench: Any) -> None:
    """Drop live/admin/display fields from a benchmark part before hashing."""
    if not isinstance(bench, dict):
        return
    llmbench = bench.get("llmbench")
    if isinstance(llmbench, dict):
        for key in ("url", "submission_url", "config_hash_recorded", "drifted", "benchmark_id"):
            llmbench.pop(key, None)
    for mod in bench.get("modules") or ():
        if isinstance(mod, dict):
            mod.pop("label", None)
    platform = bench.get("platform")
    if isinstance(platform, dict):
        platform.pop("gate_text", None)
        platform.pop("max_run_minutes", None)
        ext = platform.get("extensions")
        if isinstance(ext, dict):
            for key in ("board_columns", "reference", "template"):
                ext.pop(key, None)


def _strip_volatile_fields(snapshot: dict[str, Any]) -> None:
    """Strip live DB, deployment URL, and code-formatted display fields from
    the canonical comparison snapshot so capacity probes, track/machine admin
    edits, URL changes, and display copy tweaks do not invalidate reports whose
    underlying configs, frozen environment, benchmark rules, and measurements
    are unchanged."""
    group = snapshot.get("group")
    if isinstance(group, dict):
        group.pop("name", None)
        group.pop("page_path", None)

    _strip_volatile_benchmark(snapshot.get("benchmark"))
    extensions = snapshot.get("extensions")
    if isinstance(extensions, dict):
        autoreport = extensions.get("autoreport")
        if isinstance(autoreport, dict):
            bfcl_benches = autoreport.get("bfcl_benchmarks")
            if isinstance(bfcl_benches, dict):
                for bench in bfcl_benches.values():
                    _strip_volatile_benchmark(bench)

    best = snapshot.get("best")
    if isinstance(best, dict):
        overall = best.get("overall")
        if isinstance(overall, dict):
            overall.pop("label", None)
        for row in best.get("per_scenario") or ():
            if isinstance(row, dict):
                row.pop("label", None)

    for series in snapshot.get("series") or ():
        if not isinstance(series, dict):
            continue
        series.pop("scenario_label", None)
        for line in series.get("lines") or ():
            if isinstance(line, dict):
                line.pop("label", None)

    for run in [snapshot.get("baseline"), *(snapshot.get("attempts") or ())]:
        if not isinstance(run, dict):
            continue
        run.pop("label", None)
        env = run.get("environment")
        if isinstance(env, dict):
            # Live Machine row (name, gpu_type, gpu_count, driver) drifts on
            # capacity probes, renames, and fleet cleanup. Keep launch.cards,
            # assigned gpu_indices, and the frozen env_snapshot hashed.
            env.pop("machine", None)
        launch = run.get("launch")
        if isinstance(launch, dict):
            rendered = launch.get("rendered")
            if isinstance(rendered, dict):
                for key in ("engine_command", "serve_command", "engine_flags"):
                    rendered.pop(key, None)
            origin = launch.get("origin")
            if isinstance(origin, dict):
                origin.pop("campaign_name", None)
                orig_ext = origin.get("extensions")
                if isinstance(orig_ext, dict):
                    for key in ("submission_name", "notes", "submitted_by", "page_path"):
                        orig_ext.pop(key, None)
                    evidence = orig_ext.get("track_evaluation")
                    if isinstance(evidence, dict):
                        # Derived inputs for eligibility. Revisions, selected points,
                        # stale status, results and the winner remain hashed.
                        for key in ("measurement_batch", "current_batch", "eligible",
                                    "reason", "direction", "unit"):
                            evidence.pop(key, None)
                    bfcl_rank = orig_ext.get("bfcl_report_ranking")
                    if isinstance(bfcl_rank, dict):
                        bfcl_rank.pop("columns", None)
        results = run.get("results")
        if isinstance(results, dict):
            results.pop("links", None)
            for sc in results.get("scenarios") or ():
                if isinstance(sc, dict):
                    sc.pop("label", None)
        for delta_key in ("deltas", "deltas_vs_previous"):
            deltas = run.get(delta_key)
            if isinstance(deltas, dict):
                for sc in deltas.get("scenarios") or ():
                    if isinstance(sc, dict):
                        sc.pop("label", None)


def comparison_digest(doc: ComparisonDocument) -> str:
    snapshot = _canonical(
        doc.model_dump(mode="json", exclude={"snapshot_digest", "rendered", "links", "catalog"})
    )
    _strip_volatile_fields(snapshot)
    payload = json.dumps(snapshot, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def matches_snapshot(frozen: dict, digest: str | None) -> bool:
    """Recompute after JSONB storage. Do not trust a copied snapshot_digest."""
    if not digest:
        return False
    try:
        doc = ComparisonDocument.model_validate(frozen)
    except ValidationError:
        return False
    for run in [doc.baseline, *doc.attempts]:
        evidence = run.launch.origin.extensions.get("track_evaluation")
        if isinstance(evidence, dict) and evidence.get("stale_benchmark"):
            # Even a fresh diagnostic report over retired measurements is historical.
            return False
    return comparison_digest(doc) == digest
