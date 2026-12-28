"""Compile one track contract. Search inputs belong to the execution, never to a UI default."""

import re
from copy import deepcopy
from itertools import product

from llm_metric_schema import instance_names, registry

from app.evaluation.bfcl_sweep import BFCL_SCAN_METRIC_KEYS
from app.evaluation.point_values import (
    BFCL,
    SWEEP,
    TOKEN_DIRECTIONS,
    aliases,
    finite,
    ref_key,
    replay_totals,
)
from app.evaluation.scenarios import GATE_FLAG
from app.measures import is_measure_ref, problem_with
from app.measures.capabilities import read_catalog


def sweep_limits(params, *, defaults=False, recorded=False):
    if not defaults and not any(k.startswith("slo_") for k in params):
        return {}
    stat = params.get("slo_ttft_percentile", "p99")
    cap = params.get("slo_max_ttft_ms")
    old = params.get("slo_max_ttft_p99_ms")
    # LLMBench saves both fields after filling defaults. For a recorded run,
    # effective_max_ttft_ms() used the old cap at the configured percentile.
    # Keep rejecting conflicting inputs when compiling a new definition.
    if not recorded and old is not None and cap is not None and old != cap:
        raise ValueError("slo_max_ttft_p99_ms conflicts with slo_max_ttft_ms")
    cap = old if old is not None else cap if cap is not None else 120000
    speed = params.get("slo_min_request_output_tps", 10)
    if stat not in ("mean", "p50", "p90", "p99") or not finite(cap) or cap <= 0:
        raise ValueError("invalid slo_ttft_percentile or slo_max_ttft_ms")
    if not finite(speed) or speed < 0:
        raise ValueError("invalid slo_min_request_output_tps")
    return {f"ttft_{stat}_ms": {"max": cap}, "request_output_tps": {"min": speed}}


def compile_measurement(document):
    """Split a filled template once. Native declarations stay in the revision for editing."""
    execution = deepcopy(document)
    execution["measurement_only"] = True
    modules = sorted(execution["modules"], key=lambda m: m.get("order_index") or 0)
    execution["modules"] = modules
    names = instance_names([m["module_name"] for m in modules])
    rules = {}
    for name, mod in zip(names, modules, strict=True):
        params = mod.setdefault("params", {})
        if mod.get("skip_if_prev_failed"):
            raise ValueError(f"{name}.skip_if_prev_failed would change measurement coverage")
        mod.update(weight=0, skip_if_prev_failed=False)
        sweep = {}
        if mod["module_name"] == SWEEP:
            sweep = sweep_limits(params, defaults=True)
            params.pop("slo_max_ttft_p99_ms", None)
            ttft = next(iter(sweep))
            params.update(
                slo_max_ttft_ms=sweep[ttft]["max"],
                slo_ttft_percentile=ttft.split("_")[1],
                slo_min_request_output_tps=sweep["request_output_tps"]["min"],
            )
        for entry in mod.pop("metric_configs", []) or []:
            key = entry["key"]
            if entry.get("role") != "redline":
                continue
            bound = {
                s: entry[s + "_val"] for s in ("min", "max") if entry.get(s + "_val") is not None
            }
            if not bound:
                continue
            if key in sweep and bound != sweep[key]:
                raise ValueError(f"{name}.{key} conflicts with Sweep SLO")
            quality = mod["module_name"] == "opencompass" or (
                mod["module_name"] == "bfcl_v4" and key.startswith("accuracy")
            )
            rules[f"{name}.{key}"] = {**bound, "category": "quality" if quality else "performance"}
        if mod["module_name"] == "bfcl_v4":
            required = list(params.get("required_metrics") or ["accuracy"])
            for key in rules:
                if key.startswith(name + ".") and key not in (name + ".accuracy",):
                    required.append(key[len(name) + 1 :])
            params["required_metrics"] = list(dict.fromkeys(required))
        for key, bound in sweep.items():
            rules[f"{name}.{key}"] = {**bound, "category": "performance"}
    return execution, rules


def metric_choices(raw, document):
    """Machine-readable references and legacy aliases, restricted to actual capabilities."""
    catalog = read_catalog(raw)
    defs = {d.id: d for d in catalog.definitions}
    result = []
    for item, mod in zip(catalog.instances, document["modules"], strict=True):
        if item.module_name != mod["module_name"]:
            raise ValueError("catalog instance mismatch")
        params = mod.get("params") or {}
        refs = []
        for cap in item.capabilities or []:
            for stat, *args in product(cap.statistics or [None], *cap.dimensions.values()):
                dims = dict(zip(cap.dimensions, args, strict=True))
                ref = {"instance": item.instance, "id": cap.id, "dimensions": dims, "stat": stat}
                refs.append(ref)
        totals = [total for total, _, _ in replay_totals(item.instance, params, refs)]
        if totals:
            defs.setdefault("total_token_rate", registry()["total_token_rate"])
            refs.extend(dict(instance=item.instance, stat=None, **total) for total in totals)
        for ref in refs:
            definition = defs[ref["id"]]
            key = ref_key(ref)
            names = {}
            for name, scale in aliases(item.instance, mod.get("params") or {}, ref):
                alias = item.instance + ("" if name.startswith("/") else ".") + name
                names[alias] = scale
                if name.endswith("_tpm") and name[:-4] in TOKEN_DIRECTIONS:
                    names[alias + "_card_norm"] = None
                    names[item.instance + "/" + name + "_per_gpu"] = None
            result.append(
                {
                    "key": key,
                    "ref": ref,
                    "aliases": names,
                    "name": definition.name,
                    "unit": definition.unit,
                    "category": definition.category,
                    "direction": definition.direction,
                    "description": definition.description,
                    "uses": ["constraint"]
                    + ([] if definition.type == "boolean" else ["ranking"]),
                }
            )
    return result


def unknown_target_metrics(catalog, modules, doc):
    """Check manual rules only when every instance declares its capabilities."""
    instances = catalog["instances"]
    if any(i["capabilities"] is None for i in instances):
        return []
    params = {m["id"]: m.get("params_json") or {} for m in modules}
    benchmark = {"modules": [
        {"module_name": i["module_name"], "params": params[i["benchmark_module_id"]]}
        for i in instances
    ]}
    names = set()
    for choice in metric_choices(catalog, benchmark):
        names.add(choice["key"])
        names.update(choice["aliases"])
        # derived() also exposes a selected window's deployment rates without dimensions.
        ref = choice["ref"]
        if ref["id"].removesuffix("_token_rate") in TOKEN_DIRECTIONS:
            names.add(f"{ref['instance']}/{ref['id']}")

    # Reader also resolves legacy measure references, bare quality tasks and
    # the per-level fields generated during point selection.
    families = {i["instance"]: i["module_name"] for i in instances}

    def supported(key):
        if not isinstance(key, str) or key in names:
            return True
        if "." not in key and "/" not in key and (
            f"opencompass/accuracy[{key}]" in names
            or f"{key}.accuracy" in names
            or key.startswith("accuracy[") and f"opencompass/{key}" in names
        ):
            return True
        if is_measure_ref(key):
            return problem_with(key, list(families.values())) is None
        module, _, name = key.partition(".")
        family = families.get(module)
        if family and name == "reported_concurrency":
            return True
        if family == BFCL and name in BFCL_SCAN_METRIC_KEYS:
            return True
        if family == SWEEP and name == GATE_FLAG:
            return True
        level = re.fullmatch(r"c\d+\.(.+)", name)
        if not level or family not in (BFCL, SWEEP):
            return False
        field = level[1]
        return (
            field == "valid"
            or family == SWEEP and field == "meets_slo"
            or f"{module}.{field}" in names
        )

    metrics = [("/objective/metric", doc["objective"]["metric"])]
    metrics.extend((f"/redlines/{i}/metric", r["metric"])
                   for i, r in enumerate(doc.get("redlines") or []))
    if not doc.get("final_benchmark"):
        metrics.extend((f"/quality/{i}/task", q["task"])
                       for i, q in enumerate(doc.get("quality") or []))
    return [(path, key) for path, key in metrics if not supported(key)]


def metric_displays(choices, keys):
    """Describe the selected spellings in their own units without changing stored rules."""
    wanted, result, ambiguous = set(keys), {}, set()
    for choice in choices:
        for key, factor in {**choice["aliases"], choice["key"]: 1}.items():
            if key not in wanted:
                continue
            unit = choice["unit"]
            if factor is None and key.endswith("_tpm_card_norm"):
                unit = "TPM@8"
            elif factor is None and key.endswith("_tpm_per_gpu"):
                unit = "token/min/GPU"
            elif factor == 60 and unit == "token/s":
                unit = "token/min"
            elif factor == 0.001 and unit == "ms":
                unit = "s"
            elif factor != 1:
                continue
            descriptor = {"ref": choice["ref"], "name": choice["name"], "unit": unit}
            if key in result and descriptor != result[key]:
                ambiguous.add(key)
            result[key] = descriptor
    return {k: v for k, v in result.items() if k not in ambiguous}


def compile_limits(floors, rules, redlines=()):
    limits = {}

    def add(key, side, value, strict=False):
        if value is None:
            return
        if not finite(value):
            raise ValueError(f"{key}.{side} must be finite")
        bound = limits.setdefault(key, {})
        previous = bound.get(side)
        if previous is None or (value > previous if side == "min" else value < previous):
            bound[side] = value
            bound[side + "_strict"] = strict
        elif value == previous and strict:
            bound[side + "_strict"] = True
        lo, hi = bound.get("min"), bound.get("max")
        if (
            lo is not None
            and hi is not None
            and (lo > hi or (lo == hi and (bound["min_strict"] or bound["max_strict"])))
        ):
            raise ValueError(f"{key}: conflicting boundaries")

    for key, r in (rules or {}).items():
        for side in ("min", "max"):
            add(key, side, r.get(side))
    for key, floor in floors.items():
        add(key, "min", floor)
    for line in redlines:
        op = line["op"]
        if op not in ("<", "<=", ">", ">="):
            raise ValueError(f"unsupported operator {op}")
        add(
            ref_key(line["metric"]),
            "min" if op.startswith(">") else "max",
            line["value"],
            len(op) == 1,
        )
    return limits
