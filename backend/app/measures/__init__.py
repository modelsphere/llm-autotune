"""Measures: the platform's one vocabulary for benchmark results.

    scenarios = measures_of(result.metrics, reports, cards=2)
    value("ttft_ms@p99", scenarios)            # the main scenario's operating point
    value("replay/success_rate", scenarios)
    value("replay.output_tpm_card_norm", metrics=result.metrics)   # a raw key, verbatim

The evaluation layer owns conversion and point selection. This view only exposes
the recorded operating point and explicitly requested diagnostic points.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.evaluation.point_values import cards_from_card_norm, finite, legacy_auto, point_fields
from app.measures.catalog import BY_NAME, MEASURES, Measure, lookup
from app.measures.names import KINDS, family_of, measure_names
from app.measures.refs import MeasureRef, RefError, is_measure_ref, label, parse

__all__ = [
    "BY_NAME",
    "MEASURES",
    "Measure",
    "MeasureRef",
    "RefError",
    "Scenario",
    "is_measure_ref",
    "label",
    "lookup",
    "main_scenario",
    "measures_of",
    "parse",
    "resolve",
    "scenarios_out",
    "value",
]

@dataclass
class Scenario:
    """What one module run measured, as measures."""

    key: str  # the module's instance key in a run's metrics: `replay`, `perf_guidellm_sweep#2`
    module: str  # the module's name without the instance suffix
    family: str
    kind: str  # sweep | single | replay | quality
    # Measures per point: "operating" always (possibly empty), plus "peak" and
    # each "c<N>" for a sweep.
    points: dict[str, dict[str, float]] = field(default_factory=dict)
    # Which level the operating point is (`c16`), for a sweep.
    operating_level: str = ""
    # How the operating point was chosen, in words, for a report or an agent.
    operating_rule: str = ""
    supports: frozenset[str] = frozenset()

    params: dict[str, Any] = field(default_factory=dict)

    @property
    def operating(self) -> dict[str, float]:
        return self.points.get("operating", {})

    @property
    def is_throughput(self) -> bool:
        return self.kind in ("sweep", "single", "replay", "bfcl")


# Keys at the top of a run's metrics that belong to no module.
_SUBMISSION_KEYS = {"score_total"}


def _module_field(key: str) -> tuple[str, str | None]:
    """A legacy instance.field identifies a stored field. An instance/ref identifies
    the same module, but dots in its metric ID or dimensions belong to the ref."""
    head, dot, field = key.partition(".")
    instance, slash, _ = head.partition("/")
    if slash:
        return instance, None
    return (head, field) if dot else ("", None)


def _split(metrics: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Legacy fields by instance in appearance order, including ref-only instances."""
    out: dict[str, dict[str, Any]] = {}
    for key, value in (metrics or {}).items():
        module, field = _module_field(key)
        if not module or key in _SUBMISSION_KEYS:
            continue
        raw = out.setdefault(module, {})
        if field is not None:
            raw[field] = value
    return out


def _scenario(key, fields, report, cards, replay_names, aliases, *, projected=False):
    module = key.split("#")[0]
    family = family_of(module, replay_names, aliases)
    params = dict(report.get("params") or {})
    names = measure_names(family, params, fields)
    view = Scenario(key, module, family, KINDS.get(family, "quality"), params=params,
                    supports=frozenset(names))
    structured = report.get("measurement") is not None
    if not structured and not cards:
        cards = cards_from_card_norm(fields)

    def named(row):
        values = point_fields(row, family, params, cards, structured=structured or projected)
        return {name: values[source] for name, source in names.items()
                if finite(values.get(source))}

    levels = {}
    scalars = {}
    for name, value in fields.items():
        match = re.fullmatch(r"(c[0-9]+)(?:\.(.+))?", name)
        if not match:
            scalars[name] = value
        elif match[2]:
            levels.setdefault(match[1], {})[match[2]] = value
        elif isinstance(value, dict):
            levels.setdefault(match[1], {}).update(value)
    for level, row in levels.items():
        view.points[level] = named({**row, "reported_concurrency": int(level[1:])})
    # :peak is an explicitly requested diagnostic. It never supplies the operating point.
    if view.kind == "sweep":
        candidates = [p for p in view.points.values() if "total_tpm" in p]
        if candidates:
            view.points["peak"] = max(candidates, key=lambda p: p["total_tpm"])
    level = scalars.get("reported_concurrency")
    if finite(level) and view.kind in ("sweep", "bfcl"):
        view.operating_level = f"c{int(level)}"
    if view.kind == "sweep" and levels:
        # Only the recorded level may contribute. An empty decision stays empty.
        row = levels.get(view.operating_level)
        if row is None or (not structured and legacy_auto(params, scalars)
                           and not row.get("confirmed")):
            view.operating_level = ""
            scalars = {}
        else:
            flag = scalars.get("reported_level_meets_slo")
            scalars = {**row, "reported_concurrency": level}
            if flag is not None:
                scalars["meets_slo"] = int(bool(flag))
    view.points["operating"] = named(scalars) if scalars else {}
    view.operating_rule = ("recorded operating point" if view.operating else "no operating point")
    return view


def measures_of(
    metrics: dict[str, Any] | None,
    reports: list[dict[str, Any]] | None = None,
    cards: float | None = None,
    replay_names: tuple[str, ...] | None = None,
    aliases: dict[str, str] | None = None,
) -> list[Scenario]:
    """Every module of a run as a Scenario.

    `metrics` is the flat dict a run's Result stores. `reports` (optional) are
    the module reports, for each module's params — a replay's concurrency, a
    sweep's configured token lengths. `cards` is what the config occupied;
    without it per-GPU measures are recovered from LLMBench's card-normalized
    pairs, or left out.
    """
    reports_by_key: dict[str, dict[str, Any]] = {}
    for report in reports or []:
        if isinstance(report, dict):
            key = str(report.get("module") or report.get("module_name") or "")
            reports_by_key[key] = report
    if replay_names is None or aliases is None:
        from app.core.config import get_settings

        settings = get_settings()
        if replay_names is None:
            configured = settings.llmbench_replay_module
            replay_names = (configured,) if configured else ()
        if aliases is None:
            aliases = dict(settings.llmbench_module_families or {})
    # Readers of stored metric maps may not have a module report. Canonical refs
    # still identify the projections whose missing readings must stay missing.
    projected = {k.partition("/")[0] for k in metrics or {} if "/" in k}
    return [
        _scenario(key, raw, reports_by_key.get(key, {}), cards, replay_names, aliases,
                  projected=key in projected)
        for key, raw in _split(metrics or {}).items()
    ]


def main_scenario(scenarios: list[Scenario], wanted: str | None = None) -> Scenario | None:
    """The scenario a reference without one means: the named one, else the
    first throughput scenario in benchmark order, else the first of any kind."""
    if wanted:
        return next((s for s in scenarios if s.key == wanted), None)
    return next((s for s in scenarios if s.is_throughput), scenarios[0] if scenarios else None)


def resolve(ref: MeasureRef, scenarios: list[Scenario]) -> float | None:
    scenario = main_scenario(scenarios, ref.scenario)
    if scenario is None:
        return None
    point = scenario.points.get(ref.point or "operating") or {}
    return point.get(ref.key)


def value(
    name: str,
    scenarios: list[Scenario] | None = None,
    *,
    metrics: dict[str, Any] | None = None,
) -> Any:
    """What `name` reads to in a run: a measure reference through the
    scenarios, a raw LLMBench key verbatim from the stored metrics."""
    if is_measure_ref(name):
        if scenarios is None:
            scenarios = measures_of(metrics or {})
        return resolve(parse(name), scenarios)
    return (metrics or {}).get(name)


class Reader:
    """One run's numbers by name: a measure reference through its scenarios,
    a raw LLMBench key verbatim. Has the `.get` of the metrics dict it
    replaces, so everything that judges a run (objective, redlines, gate)
    reads both kinds of name without knowing there are two.
    """

    def __init__(
        self,
        metrics: dict[str, Any] | None,
        reports: list[dict[str, Any]] | None = None,
        cards: float | None = None,
        benchmark_config_hash: str = "",
    ):
        self.metrics = metrics or {}
        self.benchmark_config_hash = benchmark_config_hash
        self._reports = reports
        self._cards = cards
        self._scenarios: list[Scenario] | None = None

    @property
    def scenarios(self) -> list[Scenario]:
        if self._scenarios is None:
            self._scenarios = measures_of(self.metrics, self._reports, self._cards)
        return self._scenarios

    def scenario_for(self, name: str) -> Scenario | None:
        """The module instance supplying a raw key or measure reference."""
        module, field = _module_field(name)
        if module and (field is not None or name in self.metrics):
            return main_scenario(self.scenarios, module)
        if is_measure_ref(name):
            try:
                return main_scenario(self.scenarios, parse(name).scenario)
            except RefError:
                return None
        return None

    def get(self, name: str, default: Any = None) -> Any:
        if name in self.metrics:
            return self.metrics[name]
        # Old stored rules may still reference the pre-directional cache names.
        if name and (cache := re.fullmatch(
            r"(replay(?:#\d+)?\.(?:un)?cached)(_tpm(?:_full_run|_card_norm)?)", name
        )):
            return self.metrics.get(cache[1] + "_input" + cache[2], default)
        if name and is_measure_ref(name):
            try:
                found = resolve(parse(name), self.scenarios)
            except RefError:
                return default
            return default if found is None else found
        return self.metrics.get(name, default)

    def __contains__(self, name: str) -> bool:
        return self.get(name) is not None


def reader_for(
    metrics: dict[str, Any] | None,
    raw: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
    campaign: Any = None,
) -> Reader:
    """A Reader for a stored result: module params from the raw submission,
    cards from the config it measured (tp × dp × pp).

    With the campaign, the cards are those one launch of the config claims:
    a recipe campaign's config holds only what differs from its recipe, so
    the config alone has no tp and reads as one card (an 8-card launch then
    reported 8× its per-GPU rate), and production's config is empty."""
    reports = None
    if raw:
        from app.evaluation.llmbench import module_reports

        try:
            reports = module_reports(raw)
        except Exception:
            reports = None
    cards = None
    if campaign is not None and getattr(campaign, "recipe", None):
        from app.control.recipe.campaign import config_cards

        try:
            cards = config_cards(campaign, config) or None
        except Exception:
            cards = None
    elif config:
        from app.control.search.validation import cards_used

        try:
            cards = cards_used(config) or None
        except Exception:
            cards = None
    return Reader(metrics, reports, cards, (raw or {}).get("benchmark_config_hash") or "")


def scenarios_out(scenarios: list[Scenario]) -> list[dict[str, Any]]:
    """Scenarios as the APIs send them (policy benchmarks, report results):
    the operating point, the other points, what each module can report."""
    return [
        {
            "scenario": sc.key,
            "module": sc.module,
            "kind": sc.kind,
            "operating_level": sc.operating_level or None,
            "operating_rule": sc.operating_rule,
            "operating": dict(sc.operating),
            "points": {k: dict(v) for k, v in sc.points.items() if k != "operating"},
            "supports": sorted(sc.supports),
        }
        for sc in scenarios
    ]


def problem_with(
    name: str,
    modules: list[str],
    replay_names: tuple[str, ...] | None = None,
    aliases: dict[str, str] | None = None,
) -> str | None:
    """Why a benchmark running `modules` (in order) can never report `name`,
    or None when it can. A raw key is the caller's business."""
    from app.evaluation.llmbench import instance_keys

    if not is_measure_ref(name):
        return None
    try:
        ref = parse(name)
    except RefError as exc:
        return str(exc)
    if replay_names is None or aliases is None:
        from app.core.config import get_settings

        settings = get_settings()
        replay_names = (settings.llmbench_replay_module,) if replay_names is None else replay_names
        aliases = dict(settings.llmbench_module_families or {}) if aliases is None else aliases
    scenarios = [
        _scenario(key, {}, {}, None, replay_names, aliases) for key in instance_keys(modules)
    ]
    scenario = main_scenario(scenarios, ref.scenario)
    if scenario is None:
        return (
            f"no module {ref.scenario} in this benchmark"
            if ref.scenario
            else "this benchmark runs no modules"
        )
    if ref.point and scenario.kind != "sweep":
        return f"{scenario.key} is not a sweep, so it has no point {ref.point}"
    if ref.key not in scenario.supports:
        return f"{scenario.key} never reports {ref.key}"
    return None
