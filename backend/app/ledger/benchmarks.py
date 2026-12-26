"""Benchmarks in their three forms, and how they map onto one another.

    {"spec": …}                     what to measure, in AutoTune's words
                                    (app/evaluation/benchmark_spec.py)
    {"spec": …, "params": {…}}      the same, with LLMBench parameters set by
                                    "<module key>.<param>" (perf_guidellm_sweep.
                                    max_seconds, opencompass.sample_cap_gpqa…)
    {"llmbench_yaml": "…"}          LLMBench's own export, taken as it is

Every form compiles to the LLMBench export document, and that document is
what is created and locked. Its identity is LLMBench's own config hash
(`benchmark_hash`): two forms of one benchmark are one document, so one hash.
LLMBench computes that hash from what it stored, so it is read from LLMBench,
never recomputed here; `differences` says whether a document is the benchmark
LLMBench holds, field by field, which is what a hash would have said.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

import yaml

from app.evaluation.benchmark_spec import (
    QUALITY_MODULE,
    QUALITY_TASKS,
    SWEEP_MODULE,
    BenchmarkSpec,
    document,
    replay_module,
)
from app.evaluation.llmbench import LLMBenchClient, instance_keys

# What identifies a module in LLMBench's hash, besides its position.
_MODULE_FIELDS = ("module_name", "params", "metric_configs", "weight", "skip_if_prev_failed")


@dataclass
class Compiled:
    doc: dict[str, Any]
    spec: dict[str, Any] | None = None
    params: dict[str, Any] = field(default_factory=dict)
    # Each {"path", "message"}: why the document cannot be created as asked.
    problems: list[dict[str, str]] = field(default_factory=list)


def module_keys(doc: dict[str, Any]) -> list[str]:
    """The key each module's metrics and parameters go by, in order."""
    modules = sorted(doc.get("modules") or [], key=lambda m: m.get("order_index", 0))
    return instance_keys([str(m.get("module_name") or "") for m in modules])


def _params_schema(client: LLMBenchClient | None, module: str) -> set[str] | None:
    if client is None:
        return None
    try:
        schema = client.module_defaults(module).get("params_schema") or {}
    except Exception:
        return None
    properties = schema.get("properties")
    return set(properties) if isinstance(properties, dict) else None


def apply_params(
    doc: dict[str, Any], params: dict[str, Any], client: LLMBenchClient | None = None
) -> list[dict[str, str]]:
    """Set `params` ("<module key>.<param>": value) on `doc`, in place. Each
    key must name a module the document runs and, when LLMBench can be asked,
    a parameter that module takes."""
    problems: list[dict[str, str]] = []
    modules = sorted(doc.get("modules") or [], key=lambda m: m.get("order_index", 0))
    by_key = dict(zip(module_keys(doc), modules, strict=True))
    for key, value in sorted(params.items()):
        module_key, _, name = key.rpartition(".")
        path = f"/params/{key}"
        module = by_key.get(module_key)
        if module is None or not name:
            problems.append({
                "path": path,
                "message": f"no module {module_key!r} in this benchmark; it runs "
                           + ", ".join(by_key),
            })
            continue
        known = _params_schema(client, str(module["module_name"]))
        if known is not None and name not in known:
            problems.append({
                "path": path,
                "message": f"{module['module_name']} takes no parameter {name!r}",
            })
            continue
        module.setdefault("params", {})[name] = value
    return problems


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:8]


def compile_benchmark(
    body: dict[str, Any], client: LLMBenchClient | None = None, *, workspace_measurement=False,
) -> Compiled:
    """The LLMBench document for a benchmark in any of its forms."""
    if "llmbench_yaml" in body:
        try:
            doc = yaml.safe_load(str(body["llmbench_yaml"]))
        except yaml.YAMLError as exc:
            return Compiled({}, problems=[{"path": "/llmbench_yaml", "message": str(exc)}])
        if not isinstance(doc, dict) or not isinstance(doc.get("modules"), list) or not doc.get(
            "slug"
        ):
            return Compiled({}, problems=[{
                "path": "/llmbench_yaml",
                "message": "an LLMBench export has a slug and a list of modules",
            }])
        if type(doc.get("measurement_only", False)) is not bool:
            return Compiled({}, problems=[{
                "path": "/measurement_only", "message": "expected a boolean",
            }])
        if doc.get("measurement_only") and any(
            not isinstance(m, dict) or not m.get("module_name") or "params_json" in m
            or "metric_configs_json" in m for m in doc["modules"]
        ):
            return Compiled({}, problems=[{
                "path": "/modules", "message": "expected LLMBench YAML module fields",
            }])
        return Compiled(doc, spec=to_spec(doc, client))
    if "spec" not in body:
        return Compiled({}, problems=[{
            "path": "", "message": "give spec (optionally with params) or llmbench_yaml",
        }])
    spec = BenchmarkSpec.model_validate(body["spec"])
    doc = document(spec, client, native_metrics=not workspace_measurement)
    params = dict(body.get("params") or {})
    problems = apply_params(doc, params, client) if params else []
    if params:
        # Another document, so another benchmark: the spec's slug, marked.
        doc["slug"] = f"{spec.slug}-p{_digest(params)}"
    if workspace_measurement:
        from app.evaluation.track_rules import compile_measurement

        # Setup owns the objective, redlines and quality checks. Keep old native
        # slugs intact, including in deployments with a pre-existing spec.
        doc, _ = compile_measurement(doc)
        doc["slug"] += "-measure"
        return Compiled(doc, params=params, problems=problems)
    return Compiled(doc, spec=spec.model_dump(mode="json"), params=params, problems=problems)


def _modules(doc: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for m in sorted(doc.get("modules") or [], key=lambda m: m.get("order_index", 0)):
        out.append({
            "module_name": m.get("module_name"),
            "params": m.get("params", m.get("params_json")) or {},
            # LLMBench's read merges its module's display rows in (shown, not
            # stored, not hashed): only the rules that score and judge count.
            "metric_configs": [c for c in (m.get("metric_configs", m.get("metric_configs_json"))
                                           or []) if not (isinstance(c, dict)
                                                          and c.get("role") == "display")],
            "weight": float(m.get("weight") or 0),
            "skip_if_prev_failed": bool(m.get("skip_if_prev_failed", False)),
        })
    return out


def differences(doc: dict[str, Any], held: dict[str, Any]) -> list[str]:
    """Where `doc` is not the benchmark LLMBench holds (`held`, as LLMBench
    returns it): every field its config hash covers. Empty = the same
    benchmark, so the same hash."""
    out: list[str] = []
    if doc.get("measurement_only", False) is not held.get("measurement_only", False):
        out.append("measurement_only differs")
    for name in ("slug", "version"):
        if str(doc.get(name, "1" if name == "version" else "")) != str(held.get(name) or ""):
            out.append(f"{name}: {doc.get(name)!r} here, {held.get(name)!r} on LLMBench")
    mine, theirs = _modules(doc), _modules(held)
    if len(mine) != len(theirs):
        return [*out, f"{len(mine)} module(s) here, {len(theirs)} on LLMBench"]
    for index, (a, b) in enumerate(zip(mine, theirs, strict=True)):
        for name in _MODULE_FIELDS:
            if a[name] != b[name]:
                out.append(f"module {index} ({a['module_name']}) {name} differs")
    return out


# -- back to a spec -------------------------------------------------------------------


def _workload(module: dict[str, Any], client: LLMBenchClient | None) -> dict[str, Any] | None:
    name, p = module.get("module_name"), dict(module.get("params") or {})
    if name == SWEEP_MODULE:
        w: dict[str, Any] = {
            "kind": "sweep", "mode": p.get("search_mode", "grid"),
            "input_tokens": p.get("input_tokens"), "output_tokens": p.get("output_tokens"),
            "requests_per_concurrency": p.get("requests_per_concurrency"),
            "max_seconds_per_level": p.get("max_seconds"),
        }
        if w["mode"] == "auto":
            w.update(max_concurrency=p.get("search_max_concurrency"),
                     probe_requests_per_concurrency=p.get("probe_requests_per_concurrency"),
                     probe_seconds=p.get("probe_seconds"),
                     granularity=p.get("search_granularity"),
                     max_total_seconds=p.get("max_total_seconds"))
        else:
            w["concurrencies"] = [int(c) for c in str(p.get("concurrencies") or "").split(",") if c]
            w["report_level"] = p.get("report_level", "slo_best")
            if p.get("fixed_level"):
                w["fixed_level"] = p["fixed_level"]
        if "slo_max_ttft_ms" in p:
            w["slo"] = {"ttft_ms": p.get("slo_max_ttft_ms"),
                        "ttft_percentile": p.get("slo_ttft_percentile"),
                        "min_request_output_tps": p.get("slo_min_request_output_tps")}
        return {k: v for k, v in w.items() if v is not None}
    if name == replay_module():
        w = {"kind": "replay", "schedule": p.get("schedule", "closed"),
             "fixed_output_lengths": bool(p.get("fixed_output_lengths", False))}
        if w["schedule"] == "timed":
            w.update(warmup_s=p.get("warmup_s"), max_lag_s=p.get("max_lag_s"))
        else:
            w.update(concurrency=p.get("concurrency"), requests=p.get("max_samples"),
                     steady_state_only=bool(p.get("steady_state_only", False)))
        if p.get("dataset_source") == "auto":
            w["dataset_profile"] = p.get("dataset_profile", "")
        elif p.get("dataset_source") == "fixed":
            name_of = _frozen_name(str(p.get("dataset_path") or ""), client)
            if name_of is None:
                return None
            w["dataset_frozen"] = name_of
        return {k: v for k, v in w.items() if v is not None}
    return None


def _frozen_name(path: str, client: LLMBenchClient | None) -> str | None:
    if client is None or not path:
        return None
    from app.datasets.profiles import DatasetProfileClient

    try:
        for dataset in DatasetProfileClient(client).frozen():
            if dataset.get("path") == path and dataset.get("name"):
                return str(dataset["name"])
    except Exception:
        return None
    return None


def _quality(module: dict[str, Any]) -> dict[str, Any] | None:
    p = dict(module.get("params") or {})
    tasks = list(p.get("selected_benchmarks") or [])
    if not tasks or any(t not in QUALITY_TASKS for t in tasks):
        return None
    caps = {p.get(f"sample_cap_{QUALITY_TASKS[t]}") for t in tasks}
    if len(caps) != 1:
        return None
    return {"tasks": tasks, "questions": caps.pop(), "max_tokens": p.get("max_tokens"),
            "workers": p.get("max_workers"), "max_seconds": p.get("max_seconds")}


def to_spec(doc: dict[str, Any], client: LLMBenchClient | None = None) -> dict[str, Any] | None:
    """The spec `doc` is, or None when no spec compiles to exactly it (other
    modules, other metric configs, parameters a spec does not set)."""
    if doc.get("measurement_only"):
        return None  # Native specs cannot reproduce this execution mode.
    modules = sorted(copy.deepcopy(doc.get("modules") or []),
                     key=lambda m: m.get("order_index", 0))
    workloads: list[dict[str, Any]] = []
    quality: dict[str, Any] | None = None
    for module in modules:
        if module.get("module_name") == QUALITY_MODULE:
            if quality is not None:
                return None
            quality = _quality(module)
            if quality is None:
                return None
            continue
        if quality is not None:
            return None  # a workload after the quality suite is not a spec's order
        workload = _workload(module, client)
        if workload is None:
            return None
        workloads.append(workload)
    if not workloads:
        return None
    raw: dict[str, Any] = {**workloads[0], "more": workloads[1:]}
    if quality is not None:
        raw["quality"] = quality
    try:
        spec = BenchmarkSpec.model_validate(raw)
    except Exception:
        return None
    if [m for m in differences({**document(spec, client), "slug": doc.get("slug"),
                                "version": doc.get("version", "1")}, doc)]:
        return None
    return spec.model_dump(mode="json")
