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
    launch_part,
    ranking_objective_of,
    results_part,
    run_label,
)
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
    ResultsPart,
    ScenarioDeltas,
    Series,
    SeriesLine,
    VerdictChange,
)

# Module params that define what a scenario measured. Two runs whose scenario
# modules differ in any of these measured different things.
SCENARIO_PARAMS = (
    "input_tokens",
    "output_tokens",
    "concurrencies",
    "requests_per_concurrency",
    "slo_max_ttft_ms",
    "slo_ttft_percentile",
    "slo_min_request_output_tps",
    "dataset_path",
    # a traffic replay: what it replays, how much of it, how hard
    "dataset_source",
    "dataset_profile",
    "max_samples",
    "concurrency", "concurrency_grid", "max_total_seconds",
    "max_generation_tokens",
    "task_set", "cases_per_category", "request_timeout_seconds", "request_retries",
    "max_seconds", "probe_endpoint", "required_metrics", "min_ttft_coverage",
    "min_usage_coverage", "min_cache_usage_coverage",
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
        if b != 0:
            # + 0.0 turns a rounded -0.0 into 0.0: Postgres JSONB has no
            # negative zero, so a saved report would read back as 0.0.
            pct = round((a - b) / abs(b) * 100.0, 2) + 0.0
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


# A replay's frozen `dataset_path` is the per-submission pin LLMBench copied
# the build to (`pins/s1286-r2701__<build>__<ts>.jsonl.gz`): two runs of the
# same build never share it. What they replayed is compared by build id
# (`dataset_differs`) instead.
_REPLAY_UNCOMPARED = frozenset({"dataset_path"})
_BFCL_PROTOCOL_DEFAULTS = {"case_selection": "head", "allow_request_failures": False}
_BFCL_PROTOCOL_FIELDS = (
    *_BFCL_PROTOCOL_DEFAULTS, "bfcl_revision", "protocol_hash",
    "max_total_seconds", "max_generation_tokens",
)


def _scenario_params(bundle_benchmark) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for m in bundle_benchmark.modules:
        if not m.is_scenario:
            continue
        skip = _REPLAY_UNCOMPARED if m.module_name.startswith("replay") else frozenset()
        out[m.key] = {
            p: m.params.get(p) for p in SCENARIO_PARAMS if p in m.params and p not in skip
        }
        if m.module_name.split("#")[0] == "bfcl_v4":
            out[m.key].update({
                field: m.params.get(field, _BFCL_PROTOCOL_DEFAULTS.get(field))
                for field in _BFCL_PROTOCOL_FIELDS
            })
    return out


def _bfcl_accuracy_calibration_matches(
    baseline: RunBundle, attempt: RunBundle, base_hash: str, att_hash: str,
) -> bool:
    b_overlay, a_overlay = baseline.overlay, attempt.overlay
    if b_overlay is None or a_overlay is None or b_overlay.group is None or a_overlay.group is None:
        return False
    if (b_overlay.group.kind, b_overlay.group.slug) != (a_overlay.group.kind, a_overlay.group.slug):
        return False
    hashes = {base_hash, att_hash}
    return all(
        hashes.issubset(overlay.benchmark.get("compatible_bfcl_config_hashes") or [])
        for overlay in (b_overlay, a_overlay)
    )


def comparability(baseline: RunBundle, attempts: list[RunBundle]) -> list[NotComparableReason]:
    reasons: list[NotComparableReason] = []
    unknown = set()
    for bundle in (baseline, *attempts):
        if (bundle.job_launch is not None and bundle.overlay is None
                and bundle.run.job.workspace_id is not None and not ranking_objective_of(bundle)):
            unknown.add(bundle.run.id)
            reasons.append(NotComparableReason(
                code="ranking_objective_unknown", run_id=bundle.run.id, field="ranking_objective",
            ))
    base_bench = benchmark_part(baseline)
    base_params = _scenario_params(base_bench)
    base_objective = ranking_objective_of(baseline)
    base_ranking = (target_metric(base_objective), direction(base_objective))
    base_status = results_part(baseline).status
    if base_status not in ("measured", "failed"):
        reasons.append(NotComparableReason(
            code="run_not_finished", run_id=baseline.run.id, detail=f"baseline is {base_status}",
        ))
    for att in attempts:
        rid = att.run.id
        b_group = baseline.overlay.group if baseline.overlay is not None else None
        a_group = att.overlay.group if att.overlay is not None else None
        if b_group is not None and a_group is not None:
            # Runs a plugin keeps in groups compare by the group's rules: two
            # runs of one group are comparable whatever else differs.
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
        att_bench = benchmark_part(att)
        if base_bench.llmbench.slug != att_bench.llmbench.slug:
            reasons.append(NotComparableReason(
                code="benchmark_differs", run_id=rid, field="benchmark_slug",
                baseline=base_bench.llmbench.slug, attempt=att_bench.llmbench.slug,
            ))
        elif any(
            b.job_launch is not None and b.run.job.workspace_id is not None
            for b in (baseline, att)
        ) or any(m.module_name.split("#")[0] == "bfcl_v4" for m in base_bench.modules):
            base_hash = base_bench.llmbench.config_hash_frozen
            att_hash = att_bench.llmbench.config_hash_frozen
            if (base_hash and att_hash and base_hash != att_hash
                    and not _bfcl_accuracy_calibration_matches(baseline, att, base_hash, att_hash)):
                reasons.append(NotComparableReason(
                    code="benchmark_differs", run_id=rid, field="config_hash_frozen",
                    baseline=base_hash, attempt=att_hash,
                ))
        b_ds, a_ds = base_bench.llmbench.dataset_build_id, att_bench.llmbench.dataset_build_id
        if b_ds and a_ds and b_ds != a_ds:
            reasons.append(NotComparableReason(
                code="dataset_differs", run_id=rid, field="dataset_build_id",
                baseline=b_ds, attempt=a_ds,
            ))
        att_params = _scenario_params(att_bench)
        bfcl_only = all(
            m.module_name.split("#")[0] == "bfcl_v4"
            for bench in (base_bench, att_bench) for m in bench.modules if m.is_scenario
        )
        if (bfcl_only and base_params and att_params) or (
            baseline.job_launch is not None or att.job_launch is not None
        ):
            att_objective = ranking_objective_of(att)
            att_ranking = (target_metric(att_objective), direction(att_objective))
            if base_ranking != att_ranking and not unknown.intersection((rid, baseline.run.id)):
                reasons.append(NotComparableReason(
                    code="ranking_objective_differs", run_id=rid, field="ranking_objective",
                    baseline={"target_metric": base_ranking[0], "direction": base_ranking[1]},
                    attempt={"target_metric": att_ranking[0], "direction": att_ranking[1]},
                ))
        # Only modules both runs actually ran can disagree; a failed attempt
        # that never reached the benchmark has no frozen params to compare.
        for key in sorted(set(base_params) & set(att_params)):
            base_grid = base_params[key].get("concurrency_grid")
            att_grid = att_params[key].get("concurrency_grid")
            is_bfcl = key.split("#")[0] == "bfcl_v4"
            if is_bfcl and bool(base_grid) != bool(att_grid):
                reasons.append(NotComparableReason(
                    code="module_params_differ", run_id=rid, module=key, field="concurrency_grid",
                    baseline=base_grid, attempt=att_grid,
                ))
            for field in sorted(base_params[key].keys() | att_params[key].keys()):
                if bfcl_only and field in ("concurrency", "concurrency_grid"):
                    continue
                bv, av = base_params[key].get(field), att_params[key].get(field)
                known = (is_bfcl and field in _BFCL_PROTOCOL_FIELDS) or (
                    bv is not None and av is not None
                )
                # JSON stores the same numeric threshold as e.g. 0 or 0.0.
                if type(bv) in (int, float) and type(av) in (int, float) and bv == av:
                    continue
                if known and str(bv) != str(av):
                    reasons.append(NotComparableReason(
                        code="module_params_differ", run_id=rid, module=key, field=field,
                        baseline=bv, attempt=av,
                    ))
        status = results_part(att).status
        if status not in ("measured", "failed"):
            reasons.append(NotComparableReason(
                code="run_not_finished", run_id=rid, detail=f"attempt is {status}",
            ))
    return reasons


# -- best + series -----------------------------------------------------------------


def best_of(
    baseline: ComparisonRun, attempts: list[ComparisonAttempt], *, objective: dict,
    require_qualified: bool = False,
) -> BestOut:
    runs: list[ComparisonRun] = [baseline, *attempts]
    if require_qualified:
        runs = [r for r in runs if r.results.passed and r.results.feasible]
    ranking_metric = baseline.results.headline.ranking_metric or next(
        (a.results.headline.ranking_metric for a in attempts if a.results.headline.ranking_metric),
        "",
    )
    minimize = direction({**objective, "target_metric": ranking_metric}) == "minimize"
    # Passed configs first: a faster service that failed a redline is not a win.
    candidates = [
        (r, r.results.headline.ranking_value) for r in runs
        if r.results.status == "measured" and r.results.headline.ranking_value is not None
    ]
    passed = [(r, v) for r, v in candidates if r.results.passed and r.results.feasible is not False]
    has_bfcl = any(s.kind == "bfcl" for r in runs for s in r.results.scenarios)
    pool = passed if has_bfcl else passed or candidates
    overall = None
    if pool:
        pick = (min if minimize else max)(pool, key=lambda rv: rv[1])
        overall = {
            "run_id": pick[0].run_id, "label": pick[0].label,
            "by": ranking_metric, "value": pick[1], "passed_only": bool(passed),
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
    previous_objective = base_objective
    for position, bundle in enumerate(attempts, start=1):
        run = comparison_run(bundle)
        objective = ranking_objective_of(bundle)
        against_base = deltas_between(base.results, run.results, objective=base_objective)
        against_previous = deltas_between(
            previous.results, run.results, objective=previous_objective,
        )
        # Forced comparisons are diagnostics. Opposite objectives cannot
        # support a claim of improvement, even for identically named metrics.
        for prior, changes in (
            (base_objective, against_base), (previous_objective, against_previous),
        ):
            if direction(prior) != direction(objective):
                changes.headline.pop("ranking_value", None)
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
        previous_objective = objective
    series = series_of(base, rows, series_metrics)
    ids = ",".join(str(a.run_id) for a in rows)
    best = best_of(
        base, rows, objective=base_objective,
        require_qualified=any(b.workspace_decision for b in (baseline, *attempts)),
    )
    if any(
        reason.code in {"ranking_objective_unknown", "ranking_objective_differs", "model_unknown"}
        or (reason.field == "concurrency_grid" and bool(reason.baseline) != bool(reason.attempt))
        for reason in reasons
    ):
        best.overall = None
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
    if hooks:
        benchmarks = {baseline.run.id: doc.benchmark.model_dump(mode="json")}
        benchmarks.update({
            bundle.run.id: benchmark_part(bundle).model_dump(mode="json") for bundle in attempts
        })
        payload = doc.model_dump(mode="json")
        for hook in hooks:
            hook(payload, benchmarks)
        doc = ComparisonDocument.model_validate(payload)
    if not doc.comparable:
        doc.best = BestOut()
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
