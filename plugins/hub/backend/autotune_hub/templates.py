"""Benchmark templates for tracks: LLMBench's own export YAML, verbatim, with
the track's gate filled in.

The file IS the template. Its format is exactly what LLMBench's
`GET /benchmarks/admin/benchmarks/{id}/export` writes and what
`POST /benchmarks/admin/benchmarks/import` reads, so refreshing a template is
exporting a benchmark again and dropping the file into `templates/`, and what
the platform creates can never drift from what LLMBench would have accepted
by hand. Swapping the sweep for another design is adding a YAML file; nothing
here knows what a "sweep" is beyond the three SLO params it fills.

What the fill touches, and nothing else:
  - top level: slug, name, description, status (active — a draft benchmark is
    not listed by the public endpoint the platform reads benchmarks from)
  - every module whose params carry the guidellm-style SLO keys: the gate's
    TTFT ceiling + percentile and the per-request output tok/s floor. The
    deprecated `slo_max_ttft_p99_ms` is cleared because, when set, it
    silently overrides `slo_max_ttft_ms`.
  - the redlines, normalized to exactly the gate: TTFT at the gate's
    percentile, per-request output tok/s, and uptime. Everything else the
    sweep reports is demoted to display.

Why normalize rather than take the redlines the file happens to carry: a
sweep reports TTFT, TPOT and ITL at three percentiles each, and holding an
entry to nine ceilings meant a board where "why did this fail" took reading a
table. The gate is two numbers, so the redlines are those two numbers plus
uptime — a passing entry is one that served the gate, reliably. The demoted
rows are still measured and still shown; they just do not judge.

Only modules that carry the gate params are touched, so a quality suite in the
same benchmark keeps its own redlines (a GPQA floor is not a latency ceiling).
BFCL modules with a per-request output TPS redline take the gate through
their metric configs and retain their accuracy and other workload redlines.

Where templates live: the database (`baseline_track_templates`), edited from
the Hub's Templates tab. Everything here that resolves a name takes the saved
texts as `texts` ({name: yaml}); the caller reads them from the database.

DEPRECATED: the YAML files in `track_templates/`. They are only the seed that
migration hub_005 copied into the table (and test fixtures); nothing reads
them to resolve a template any more, and they will be removed. See the README
in that directory.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

import yaml
from app.plugin_api import (
    Gate,
    get_settings,
)

# DEPRECATED — the seed for the database table, kept for now; see the README
# in this directory. Nothing resolves a template from here.
TEMPLATE_DIR = Path(__file__).resolve().parent / "track_templates"
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

# What the seed marks as the default, and as not offered for a new track (made
# for one-off repairs: re-measuring one scenario to merge into rows taken under
# an older benchmark). After the seed, both are the `is_default` / `listed`
# columns, set from the Templates tab.
SEED_DEFAULT = "sweeps-quality-v1"
SEED_UNLISTED = frozenset({"sweep8k-backfill-v1", "sweep8k-replay-backfill-v1"})

SLO_TTFT_MS = "slo_max_ttft_ms"
SLO_TTFT_PERCENTILE = "slo_ttft_percentile"
SLO_MIN_REQUEST_TPS = "slo_min_request_output_tps"
SLO_TTFT_LEGACY = "slo_max_ttft_p99_ms"
_TTFT_REDLINE = re.compile(r"^ttft_(mean|p50|p90|p99)_ms$")
TTFT_PERCENTILES = ("mean", "p50", "p90", "p99")

# The per-request output rate the gate's floor is enforced against, and the
# reliability floor that is not the gate's business but is everyone's. These
# two plus the gate-percentile TTFT row are the only redlines a sweep module
# keeps; see the module docstring.
MIN_TPS_KEY = "request_output_tps"
UPTIME_KEY = "uptime"
BFCL_MIN_UPTIME = 0.99
BFCL_RANKING_METRIC = "bfcl_v4.total_tpm_card_norm"


class TemplateError(ValueError):
    """The template cannot be used as asked — a fact about the file, never
    about LLMBench."""


class BfclUptimeFloorError(TemplateError):
    """A requested redline would lower gated BFCL uptime below its minimum."""


def check_name(name: str) -> str:
    if not _NAME.match(name or ""):
        raise TemplateError(
            f"bad template name {name!r}: lowercase letters, digits and dashes, "
            "starting with a letter or digit, at most 63 characters"
        )
    return name


def parse_template(text: str, name: str = "") -> dict[str, Any]:
    """A template's YAML text as the document the fill works on. Raises
    TemplateError when it is not shaped like an LLMBench benchmark export."""
    label = f"template {name!r}" if name else "the template"
    try:
        doc = yaml.safe_load(text or "")
    except yaml.YAMLError as exc:
        raise TemplateError(f"{label} is not valid YAML: {exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("modules"), list):
        raise TemplateError(
            f"{label} is not an LLMBench benchmark export (needs a top-level `modules` list)"
        )
    for i, mod in enumerate(doc["modules"]):
        if not isinstance(mod, dict) or not str(mod.get("module_name") or "").strip():
            raise TemplateError(f"{label}: module {i + 1} has no module_name")
        if mod.get("params") is not None and not isinstance(mod["params"], dict):
            raise TemplateError(
                f"{label}: module {i + 1} ({mod['module_name']}) params must be a mapping"
            )
    if not doc["modules"]:
        raise TemplateError(f"{label} has no modules")
    # The files name the traffic replay module `replay`; the LLMBench this
    # deployment talks to may call it something else.
    replay = get_settings().llmbench_replay_module or "replay"
    for mod in doc["modules"]:
        if mod.get("module_name") == "replay":
            mod["module_name"] = replay
    # Hub metadata. Metric names can include derived values outside metric_configs.
    if "ranking_metric" in doc:
        raw = doc["ranking_metric"]
        ranking = raw.strip() if isinstance(raw, str) else ""
        key, _, metric = ranking.partition(".")
        if not metric or len(ranking) > 128 or not re.fullmatch(r"[\w.-]+", metric):
            raise TemplateError(
                f"{label}: ranking_metric must be module.metric (at most 128 characters)"
            )
        if key.split("#")[0] == "replay":
            key = replay + key[len("replay"):]
        if key not in module_keys(doc) or len(key) + 1 + len(metric) > 128:
            raise TemplateError(f"{label}: invalid ranking_metric for module {key!r}")
        doc["ranking_metric"] = f"{key}.{metric}"
    return doc


def load_template(name: str, texts: Mapping[str, str]) -> dict[str, Any]:
    """The template saved under `name`. `texts` = every saved template,
    {name: yaml}, as read from the database."""
    check_name(name)
    if name not in texts:
        raise TemplateError(
            f"no benchmark template {name!r} (have: {', '.join(sorted(texts)) or 'none'})"
        )
    return parse_template(texts[name], name)


# --- the deprecated file seed -------------------------------------------------


def seed_names() -> list[str]:
    return sorted(p.stem for p in TEMPLATE_DIR.glob("*.yaml"))


def seed_templates() -> list[dict[str, Any]]:
    """The rows migration hub_005 seeds the table with, one per shipped file:
    {name, yaml, listed, is_default}. The text is the file's, verbatim."""
    return [
        {
            "name": name,
            "yaml": (TEMPLATE_DIR / f"{name}.yaml").read_text(encoding="utf-8"),
            "listed": name not in SEED_UNLISTED,
            "is_default": name == SEED_DEFAULT,
        }
        for name in seed_names()
    ]


def seed_template(name: str) -> dict[str, Any]:
    """A shipped file as a template document — for tests and the seed only."""
    check_name(name)
    path = TEMPLATE_DIR / f"{name}.yaml"
    if not path.is_file():
        raise TemplateError(f"no seed template {name!r} (have: {', '.join(seed_names())})")
    return parse_template(path.read_text(encoding="utf-8"), name)


def check_template(doc: dict[str, Any]) -> None:
    """Refuse a template no track could be created from: one in which no module
    takes the gate (`fill` would refuse it at track creation, after the admin
    had saved it in good faith)."""
    takes_gate = any(
        isinstance(m.get("params"), dict) and _takes_gate(m)
        for m in doc.get("modules", [])
    )
    gate = (
        Gate(ttft_ms=1000.0, ttft_percentile="p99", min_request_output_tps=1.0)
        if takes_gate else Gate()
    )
    fill(doc, slug="check", name="check", description="check", gate=gate)


# opencompass caps each benchmark's sample by a short name (0 = the whole set).
_SAMPLE_CAP = {
    "gpqa_diamond": "gpqa", "mmlu_pro": "mmlu", "livecodebench_v6": "lcb",
    "longbench_v2": "longbench", "aime2025": "aime", "hle": "hle", "ifeval": "ifeval",
    "simpleqa": "simpleqa",
}


def _kind(params: dict[str, Any]) -> str:
    """What a module is, by the shape of its params (as the board reads it)."""
    if params.get("input_tokens") is not None and params.get("output_tokens") is not None:
        return "sweep"
    if "dataset_profile" in params or "dataset_source" in params:
        return "replay"
    if "selected_benchmarks" in params:
        return "quality"
    return "other"


def _limits(mod: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"metric": str(e.get("key", "")), "min": e.get("min_val"), "max": e.get("max_val")}
        for e in mod.get("metric_configs") or []
        if isinstance(e, dict) and e.get("role") == "redline"
    ]


def _takes_gate(mod: dict[str, Any]) -> bool:
    if mod.get("module_name") == "bfcl_v4":
        return any(limit["metric"] == MIN_TPS_KEY for limit in _limits(mod))
    params = mod.get("params") or {}
    return SLO_TTFT_MS in params or SLO_MIN_REQUEST_TPS in params


# The guidellm sweep knobs the Templates tab shows for every sweep: how long
# each request, level and search may take, how many requests sample a level,
# and what the auto search steers by. None = the template leaves it to
# LLMBench's default.
SWEEP_KNOBS = (
    "request_timeout", "warmup_seconds", "max_seconds", "probe_seconds",
    "max_total_seconds", "requests_per_concurrency", "probe_requests_per_concurrency",
    "bisect_by_total_tps",
)


def summarize(name: str, texts: Mapping[str, str]) -> dict[str, Any]:
    return summarize_doc(name, load_template(name, texts))


def summarize_doc(name: str, doc: dict[str, Any]) -> dict[str, Any]:
    """What a template runs, for the admin form: per module, what kind of test
    it is, what it runs and what an entry must meet to pass. `key` is the
    instance key its metrics are filed under, which is how the form tells the
    module the ranking metric reads from the others."""
    modules = []
    timed_ranking = None
    for key, mod in modules_by_key(doc).items():
        params = mod.get("params") or {}
        kind = "bfcl" if mod.get("module_name") == "bfcl_v4" else _kind(params)
        out: dict[str, Any] = {
            "key": key,
            "module_name": mod.get("module_name", ""),
            "order_index": mod.get("order_index", 0),
            "kind": kind,
            "takes_gate": _takes_gate(mod),
            "limits": _limits(mod),
        }
        if kind == "sweep":
            grid = params.get("search_mode") == "grid"
            out |= {
                "input_tokens": params.get("input_tokens"),
                "output_tokens": params.get("output_tokens"),
                "search_mode": "grid" if grid else "auto",
                "max_concurrency": params.get("search_max_concurrency"),
                "concurrencies": str(params.get("concurrencies") or "") if grid else "",
                "knobs": {k: params.get(k) for k in SWEEP_KNOBS},
            }
        elif kind == "replay":
            if not timed_ranking and params.get("schedule") == "timed" and any(
                metric.get("key") == "equivalent_tpm" for metric in mod.get("metric_configs") or []
            ):
                timed_ranking = f"{key}.equivalent_tpm"
            fixed = params.get("dataset_source") == "fixed" and params.get("dataset_path")
            out |= {
                "dataset": Path(str(params["dataset_path"])).name if fixed
                else str(params.get("dataset_profile") or ""),
                "schedule": params.get("schedule", "closed"),
                "concurrency": None if params.get("schedule") == "timed"
                else params.get("concurrency"),
                "max_samples": params.get("max_samples"),
            }
        elif kind == "bfcl":
            out |= {"task_set": params.get("task_set", ""),
                    "cases_per_category": params.get("cases_per_category"),
                    "concurrency": params.get("concurrency"),
                    "required_metrics": params.get("required_metrics") or []}
        elif kind == "quality":
            out["benchmarks"] = [
                {
                    "name": b,
                    "sample_cap": params.get(f"sample_cap_{_SAMPLE_CAP[b]}")
                    if b in _SAMPLE_CAP else None,
                }
                for b in params.get("selected_benchmarks") or []
            ]
        modules.append(out)
    takes_gate = any(m["takes_gate"] for m in modules)
    ranking = (BFCL_RANKING_METRIC if any(m["kind"] == "bfcl" for m in modules)
               and not any(m["takes_gate"] and m["kind"] != "bfcl" for m in modules)
               else "perf_guidellm_sweep.total_tpm_card_norm")
    return {
        "name": name,
        "title": doc.get("name", name),
        "description": str(doc.get("description") or ""),
        "ranking_metric": doc.get("ranking_metric") or timed_ranking or ranking,
        "takes_gate": takes_gate,
        "modules": modules,
    }


def list_templates(
    rows: Iterable[Mapping[str, Any]], *, include_unlisted: bool = False
) -> list[dict[str, Any]]:
    """Summaries of saved templates, by name. `rows` carry name, yaml, listed
    and is_default. A template that no longer parses is left out of the track
    form's list (the Templates tab lists it with `error`) rather than breaking
    the form for every other template."""
    out = []
    for row in sorted(rows, key=lambda r: r["name"]):
        if not row["listed"] and not include_unlisted:
            continue
        flags = {"default": bool(row["is_default"]), "listed": bool(row["listed"])}
        try:
            summary = summarize_doc(row["name"], parse_template(row["yaml"], row["name"]))
            out.append({**summary, **flags, "error": ""})
        except TemplateError as exc:
            if include_unlisted:
                out.append({"name": row["name"], "title": row["name"], "description": "",
                            "modules": [], **flags, "error": str(exc)})
    return out


def _redline(entry: dict[str, Any], *, min_val=None, max_val=None) -> None:
    entry["role"] = "redline"
    entry["min_val"] = min_val
    entry["max_val"] = max_val


def _display(entry: dict[str, Any]) -> None:
    """Still measured, still shown on the board — just no longer a verdict."""
    entry["role"] = "display"
    entry["min_val"] = None
    entry["max_val"] = None


def apply_gate(doc: dict[str, Any], gate: Gate) -> list[str]:
    """Write `gate` into every module of `doc` that takes it, IN PLACE, and
    normalize its performance redlines to the gate plus uptime.

    Shared by track creation (a fresh template) and by re-gating a track's
    existing benchmark (its own export), so both produce the same benchmark
    for the same gate — that second caller is why this is not just part of
    `fill`. Returns what was changed; raises when no module takes the gate,
    because a gate that enforces nothing is worse than no gate.
    """
    if gate.ttft_percentile not in TTFT_PERCENTILES:
        raise TemplateError(
            f"gate TTFT percentile must be one of {', '.join(TTFT_PERCENTILES)}"
        )
    applied: list[str] = []
    for mod in doc.get("modules", []):
        params = mod.get("params")
        if not isinstance(params, dict) or not _takes_gate(mod):
            continue
        if gate.ttft_ms <= 0:
            raise TemplateError("a performance gate requires a positive TTFT ceiling")
        label = f"{mod.get('module_name', '?')}[{mod.get('order_index', '?')}]"
        is_bfcl = mod.get("module_name") == "bfcl_v4"
        configs = mod.get("metric_configs") or []
        if is_bfcl:
            keys = {entry.get("key") for entry in configs if isinstance(entry, dict)}
            for key in (f"ttft_{gate.ttft_percentile}_ms", UPTIME_KEY):
                if key not in keys:
                    configs.append({"key": key, "formula": "passthrough"})
        else:
            params[SLO_TTFT_MS] = gate.ttft_ms
            params[SLO_TTFT_PERCENTILE] = gate.ttft_percentile
            params[SLO_MIN_REQUEST_TPS] = gate.min_request_output_tps
            applied.append(f"{label}: gate params")
            if params.get(SLO_TTFT_LEGACY) is not None:
                params[SLO_TTFT_LEGACY] = None
                applied.append(f"{label}: cleared deprecated {SLO_TTFT_LEGACY}")

        demoted: list[str] = []
        for entry in configs:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("key", ""))
            match = _TTFT_REDLINE.match(key)
            if match:
                # Exactly one TTFT percentile judges: the gate's. The others
                # are demoted even when the file made them redlines, so moving
                # the gate's percentile moves the ceiling rather than adding one.
                if match.group(1) == gate.ttft_percentile:
                    _redline(entry, max_val=gate.ttft_ms)
                    applied.append(f"{label}: redline {key} <= {gate.ttft_ms:g}")
                elif entry.get("role") == "redline":
                    _display(entry)
                    demoted.append(key)
            elif key == MIN_TPS_KEY:
                _redline(entry, min_val=gate.min_request_output_tps)
                applied.append(
                    f"{label}: redline {key} >= {gate.min_request_output_tps:g}"
                )
            elif key == UPTIME_KEY:
                if is_bfcl:
                    floor = max(float(entry.get("min_val") or 0), BFCL_MIN_UPTIME)
                    _redline(entry, min_val=floor)
                    applied.append(f"{label}: redline {key} >= {floor:g}")
            elif not is_bfcl and entry.get("role") == "redline":
                _display(entry)
                demoted.append(key)
        if demoted:
            applied.append(f"{label}: demoted to display — {', '.join(demoted)}")
    if not applied:
        bfcl = any(m.get("module_name") == "bfcl_v4" for m in doc.get("modules", []))
        if bfcl and not gate.ttft_ms and not gate.min_request_output_tps:
            return []  # BFCL judges accuracy/telemetry through its own redlines.
        raise TemplateError(
            "no module in the template takes the SLO gate "
            f"({SLO_TTFT_MS}/{SLO_MIN_REQUEST_TPS} or a BFCL {MIN_TPS_KEY} redline)"
        )
    return applied


def module_keys(doc: dict[str, Any]) -> list[str]:
    """The instance key of every module in `doc`, in benchmark order — the
    prefix its metrics are filed under (`perf_guidellm_sweep`, `opencompass`,
    `opencompass#2`). Same rule as the harvest side (`instance_keys`), so a
    floor named `<key>.<metric>` lands on the module that reported it."""
    from app.plugin_api import instance_keys

    modules = sorted(
        doc.get("modules", []),
        key=lambda m: (m.get("order_index") if m.get("order_index") is not None else 0),
    )
    return instance_keys(str(m.get("module_name") or "module") for m in modules)


def modules_by_key(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Every module of `doc`, addressed by the instance key its metrics are
    filed under — the one way a caller names a module from outside."""
    modules = sorted(
        doc.get("modules", []),
        key=lambda m: (m.get("order_index") if m.get("order_index") is not None else 0),
    )
    return dict(zip(module_keys(doc), modules, strict=True))


def grid_report_levels(doc: dict[str, Any]) -> dict[str, str]:
    """Expose only the recorded GuideLLM grid setting, never infer a mode from points."""
    if not doc.get("measurement_only"):
        return {}
    levels = {}
    for key, module in modules_by_key(doc).items():
        params = module.get("params") or {}
        if (module.get("module_name") != "perf_guidellm_sweep"
                or params.get("search_mode") != "grid"):
            continue
        if "report_level" not in params:
            levels[key] = "default"
        elif params["report_level"] in ("slo_best", "peak", "fixed"):
            levels[key] = params["report_level"]
    return levels


def _module_for(doc: dict[str, Any], full_key: str) -> tuple[dict[str, Any], str]:
    """The module and metric/param `<module key>.<name>` addresses. Raises
    when the benchmark has no such module, because a rule that binds nothing
    is a lie on the rules card."""
    module_key, _, name = str(full_key).rpartition(".")
    mod = modules_by_key(doc).get(module_key)
    if mod is None or not name:
        raise TemplateError(
            f"no module {module_key!r} in the benchmark to hold {full_key!r}"
        )
    return mod, name


# The params the gate owns. They are written by `apply_gate` from the track's
# recorded SLO, so setting one here would leave the track advertising a gate
# its benchmark no longer runs.
GATE_PARAMS = frozenset({SLO_TTFT_MS, SLO_TTFT_PERCENTILE, SLO_MIN_REQUEST_TPS,
                         SLO_TTFT_LEGACY})


def is_gate_metric(key: str) -> bool:
    """TTFT and per-request tok/s are owned by the track's Gate."""
    return bool(_TTFT_REDLINE.match(key)) or key == MIN_TPS_KEY


# What an exported benchmark holds that the params editor does NOT own, and
# the control that does. An edit landing on one of these is REFUSED by name
# rather than dropped: `apply_params` could not carry it, and an editor that
# quietly ignored it would go on showing a value LLMBench does not run.
_NOT_PARAMS_TOP = {
    "slug": "the benchmark's identity",
    "name": "the benchmark's identity",
    "description": "the benchmark's identity",
    "status": "the benchmark's lifecycle",
    "version": "the benchmark's lifecycle",
}
_NOT_PARAMS_MODULE = {
    "module_name": "which module runs",
    "weight": "scoring",
    "order_index": "the order modules run in",
    "skip_if_prev_failed": "the order modules run in",
    "metric_configs": "redlines and scoring — a quality floor moves under Redlines, "
                      "the gate under Gate",
}

_MISSING = object()


def params_diff(base: dict[str, Any], edited: dict[str, Any]) -> dict[str, Any]:
    """What an admin changed between two exported benchmarks, as the
    `{"<module key>.<param>": value}` that `apply_params` takes.

    The diff is against the document the editor LOADED, never against each
    track it will be applied to. That is the whole reason a change can go to
    several tracks at once: what generalizes is the CHANGE, not the document.
    Every track's benchmark carries its own identity, its own gate written
    from its own SLO, and its own quality floors — deepseek on an H100 holds a
    confirmed `gpqa_diamond >= 0.8` where its B300 twin holds the template's
    0.6 — so writing one track's document onto the others would stamp one
    track's rules over three others' by accident.

    Raises TemplateError, naming the control that owns it, for any edit that
    is not a module param: a redline, a weight, the slug. Also for adding or
    removing a module or a param, neither of which the write path can do.
    """
    for key, owner in _NOT_PARAMS_TOP.items():
        if base.get(key) != edited.get(key):
            raise TemplateError(
                f"{key!r} is {owner}, not something this editor changes — "
                f"put it back to {base.get(key)!r}"
            )

    base_mods, edited_mods = modules_by_key(base), modules_by_key(edited)
    if set(base_mods) != set(edited_mods):
        raise TemplateError(
            "this editor cannot add or remove modules — it moves the params of "
            f"the ones already there ({', '.join(sorted(base_mods))})"
        )

    diff: dict[str, Any] = {}
    for key in module_keys(base):  # benchmark order, so the diff reads in order
        before, after = base_mods[key], edited_mods[key]
        for field, owner in _NOT_PARAMS_MODULE.items():
            if before.get(field) != after.get(field):
                raise TemplateError(f"{key}: {field!r} is {owner}")

        before_params = before.get("params") or {}
        after_params = after.get("params") or {}
        removed = sorted(set(before_params) - set(after_params))
        if removed:
            raise TemplateError(
                f"{key}: a param cannot be removed, only given a value — put "
                f"{', '.join(repr(r) for r in removed)} back"
            )
        for name, value in after_params.items():
            if before_params.get(name, _MISSING) == value:
                continue
            if name in GATE_PARAMS:
                raise TemplateError(
                    f"{key}: {name!r} is the track's gate — change it under Gate, "
                    "where the track's own record of it moves too"
                )
            diff[f"{key}.{name}"] = value
    return diff


def apply_params(doc: dict[str, Any], params: dict[str, Any]) -> list[str]:
    """Write module params into `doc`, IN PLACE: `params` maps
    `<module key>.<param>` to its new value.

    Unlike a floor, this changes what the benchmark MEASURES — a longer
    sample per concurrency level, a warmup discarded from the front. Whether
    rows taken under the old params still compare is a judgement about the
    change, not a fact this file can decide, so it belongs to the caller.

    A param the module does not carry today is written all the same: that is
    how a knob LLMBench has only just grown reaches a benchmark exported
    before it existed. Which is why the caller checks the name against the
    module's live schema first — LLMBench's params model ignores what it does
    not know, so a typo would be dropped in silence rather than refused.

    Returns what was changed; refuses the gate's own params, which have their
    own endpoint and are mirrored on the track.
    """
    applied: list[str] = []
    for full_key, value in params.items():
        mod, name = _module_for(doc, full_key)
        if name in GATE_PARAMS:
            raise TemplateError(
                f"{name!r} belongs to the track's gate; change it through the gate, "
                "not as a loose param"
            )
        module_params = mod.get("params")
        if not isinstance(module_params, dict):
            module_params = {}
            mod["params"] = module_params
        module_key = full_key[: -(len(name) + 1)]
        before = module_params.get(name, "<unset>")
        module_params[name] = value
        applied.append(
            f"{module_key}: {name} = {value!r}"
            + ("" if before == value else f" (was {before!r})")
        )
    return applied


def apply_floors(doc: dict[str, Any], floors: dict[str, float]) -> list[str]:
    """Write minimum redlines into `doc`, IN PLACE: `floors` maps
    `<module key>.<metric>` to the least value that passes. The metric becomes
    a redline with that floor whatever role it had (a display-only score is
    promoted; an existing floor is moved). Nothing else about the module is
    touched — not its params, not its other redlines — which is the point:
    this is how a track tightens a rule without changing what it measures.

    Returns what was changed; raises when a floor names a module or metric the
    benchmark does not have, because a floor that binds nothing is a lie on
    the rules card — and when it names one of the gate's own redlines, which
    have their own endpoint and their own consequences.
    """
    applied: list[str] = []
    for full_key, floor in floors.items():
        mod, metric = _module_for(doc, full_key)
        if is_gate_metric(metric):
            raise TemplateError(
                f"{metric!r} is the gate's own redline — change it through the "
                "gate, which also moves the SLO the track advertises and un-ranks "
                "the rows measured under the old one"
            )
        if (metric == UPTIME_KEY and mod.get("module_name") == "bfcl_v4"
                and _takes_gate(mod) and floor < BFCL_MIN_UPTIME):
            raise BfclUptimeFloorError(f"gated BFCL uptime must be at least {BFCL_MIN_UPTIME}")
        module_key = full_key[: -(len(metric) + 1)]
        entry = next(
            (e for e in mod.get("metric_configs") or []
             if isinstance(e, dict) and str(e.get("key", "")) == metric),
            None,
        )
        if entry is None:
            raise TemplateError(
                f"module {module_key!r} does not report {metric!r}; cannot floor it"
            )
        _redline(entry, min_val=float(floor))
        applied.append(f"{module_key}: redline {metric} >= {float(floor):g}")
    return applied


def fill(
    template: dict[str, Any], *, slug: str, name: str, description: str, gate: Gate
) -> tuple[dict[str, Any], list[str]]:
    """The template with this track's identity and gate written in. Returns
    the document and the list of what was changed, so the track can record
    exactly which knobs the platform set. Refuses a template no module of
    which takes the gate — the gate would then be decoration."""
    doc = deepcopy(template)
    doc.pop("ranking_metric", None)  # Hub chooses the board metric, LLMBench runs the tests.
    doc["slug"] = slug
    doc["name"] = name
    doc["description"] = description
    doc["status"] = "active"
    return doc, apply_gate(doc, gate)


def to_yaml(doc: dict[str, Any]) -> str:
    """Serialized the way LLMBench's own exporter does (key order kept,
    unicode intact), so an import round-trips byte-for-byte modulo the fill."""
    return yaml.safe_dump(doc, default_flow_style=False, allow_unicode=True, sort_keys=False)


# --- what a params change does to a board ------------------------------------
#
# Marking a params change "comparable" is the admin's word that old rows and
# new rows measure the same thing; nothing checks it. These lists say, per
# param, what is known about that claim, so the editor can put it in front of
# the admin before they make it. Unknown params are treated as changing the
# measurement: the cautious reading.

# Params a module does not read in the mode it is in (or at all any more).
_INERT_IN_AUTO = frozenset({"concurrencies", "report_level", "fixed_level"})
_INERT = frozenset({"dataset_path"})
# Time limits and budgets: raising one only matters to a level or request that
# hit the old limit; lowering one can cut measurements short.
_CAPS = frozenset({
    "request_timeout", "max_seconds", "probe_seconds", "max_total_seconds",
    "level_drain_max_seconds", "max_run_seconds", "timeout",
})


def classify_param(doc: dict[str, Any], full_key: str) -> dict[str, str]:
    """{key, kind, why} for one `<module key>.<param>` change on `doc`:
    kind is `inert` (the module does not read it here), `cap` (a time limit:
    comparable only if no old row hit the old limit) or `measures` (changes
    what is measured — old and new rows are not comparable)."""
    module_key, _, name = full_key.rpartition(".")
    mod = modules_by_key(doc).get(module_key) or {}
    params = mod.get("params") or {}
    auto = params.get("search_mode") == "auto"
    if name in _INERT or (auto and name in _INERT_IN_AUTO):
        return {"key": full_key, "kind": "inert",
                "why": "not read by this module in its current mode"}
    if name in _CAPS:
        return {"key": full_key, "kind": "cap",
                "why": "a time limit: comparable only if no old row ran into the old limit"}
    return {"key": full_key, "kind": "measures",
            "why": "changes what is measured: old rows and new rows are not comparable"}


def classify_params(doc: dict[str, Any], params: Mapping[str, Any]) -> list[dict[str, str]]:
    return [classify_param(doc, k) for k in params]


def template_sync(
    current: dict[str, Any], template: dict[str, Any], gate: Gate
) -> tuple[dict[str, Any], list[str]]:
    """The module-param changes that bring a track's live benchmark
    (`current`, its export) to what `template` would create for this track's
    gate: `({"<module key>.<param>": value}, notes)`.

    Only params move. Raises TemplateError when the two differ in structure —
    other modules, or other metrics/redlines on a module — because only a
    replaced benchmark can carry that, and a sync that quietly took the params
    and left the rest would leave a track that matches neither. Quality floor
    values, weights and params the template does not set are the track's own
    and are left alone (listed in the notes)."""
    filled, _ = fill(template, slug="sync", name="sync", description="sync", gate=gate)
    cur, tpl = modules_by_key(current), modules_by_key(filled)
    if set(cur) != set(tpl):
        raise TemplateError(
            "the template runs other modules than this track's benchmark "
            f"(track: {', '.join(cur) or 'none'}; template: {', '.join(tpl) or 'none'}) — "
            "only replacing the benchmark can carry that"
        )
    params: dict[str, Any] = {}
    notes: list[str] = []
    for key in module_keys(current):
        a, b = cur[key], tpl[key]
        if a.get("module_name") != b.get("module_name"):
            raise TemplateError(f"{key}: the template runs {b.get('module_name')!r} here")
        a_metrics = {str(m.get("key")): m for m in a.get("metric_configs") or []
                     if isinstance(m, dict)}
        b_metrics = {str(m.get("key")): m for m in b.get("metric_configs") or []
                     if isinstance(m, dict)}
        if set(a_metrics) != set(b_metrics):
            raise TemplateError(
                f"{key}: the template reports or scores other metrics than this "
                "benchmark — only replacing the benchmark can carry that"
            )
        for k, m in a_metrics.items():
            t = b_metrics[k]
            if (m.get("role"), m.get("min_val"), m.get("max_val")) != (
                    t.get("role"), t.get("min_val"), t.get("max_val")):
                notes.append(f"{key}.{k}: redline differs from the template — kept "
                             "(the track's own; move it under Redlines)")
        if a.get("weight") != b.get("weight"):
            notes.append(f"{key}: weight differs from the template — kept")
        a_params, b_params = a.get("params") or {}, b.get("params") or {}
        for name, value in b_params.items():
            if name in GATE_PARAMS:
                continue
            if a_params.get(name, _MISSING) != value:
                params[f"{key}.{name}"] = value
        for name in sorted(set(a_params) - set(b_params) - GATE_PARAMS):
            notes.append(f"{key}.{name}: not in the template — kept as {a_params[name]!r}")
    return params, notes
