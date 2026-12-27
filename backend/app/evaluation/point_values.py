"""Translate verified readings into queryable values. No selection or native scores here."""

from __future__ import annotations

import json
import math
import re
from urllib.parse import quote

from llm_metric_schema import MetricRef, convert

SWEEP = "perf_guidellm_sweep"
BFCL = "bfcl_v4"


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def ref_key(ref: dict | str) -> str:
    if isinstance(ref, str):
        return ref
    item = MetricRef.model_validate(ref)
    key = f"{item.instance}/{item.id}"
    if item.stat:
        key += "@" + item.stat
    if item.dimensions:
        key += (
            "["
            + ",".join(
                f"{k}={quote(json.dumps(v, ensure_ascii=False), safe='')}"
                for k, v in sorted(item.dimensions.items())
            )
            + "]"
        )
    return key


def aliases(module, params, reading):
    """Explicit aliases with the same meaning only. The factor converts from schema units."""
    key = reading["id"]
    family = module.split("#")[0]
    dims, stat = reading.get("dimensions") or {}, reading.get("stat")
    task = dims.get("task")
    bucket = dims.get("input_length_bucket")
    window = dims.get("window")
    if family == BFCL and key == "accuracy":
        yield "accuracy" + (f"_{task}" if task else ""), 1
        yield f"/accuracy[{task or 'overall'}]", 1
    elif key == "opencompass.avg_at_k" and task:
        yield task, 1
        yield f"/accuracy[{task}]", 1
    elif key == "opencompass.pass_at_k" and task:
        yield f"{task}_pass_at_k", 1
    elif key in ("ttft", "bfcl.answer_ttft", "guidellm.itl", "guidellm.tpot", "opencompass.tpot"):
        name = key.split(".")[-1]
        if family == BFCL:
            name = "first_token" if key == "ttft" else "ttft"
        if bucket:
            yield f"ttft_{bucket}_{'avg' if stat == 'mean' else stat}_ms", 1
        else:
            yield f"{name}_{stat}_ms", 1
    elif key == "replay.ttft_sample_count" and bucket:
        yield f"ttft_{bucket}_count", 1
    elif key == "e2e_latency":
        name = (
            "request_e2e" if family == BFCL else "total_time" if stat in ("p50", "p99") else "e2e"
        )
        yield f"{name}_{stat}_ms", 1
    elif key == "request_output_token_rate":
        if family == "replay":
            yield f"output_tps_{stat}", 1
        elif family == BFCL:
            yield "request_output_tps", 1
        elif family == "opencompass":
            yield "output_tps", 1
    elif key == "request_prefill_token_rate" and family == "replay":
        yield f"input_tps_{stat}", 1
    elif key in (
        "input_token_rate",
        "output_token_rate",
        "total_token_rate",
        "equivalent_token_rate",
        "cached_input_token_rate",
        "uncached_input_token_rate",
    ):
        name = key.removesuffix("_token_rate").removesuffix("_input")
        suffix = ""
        if window == "full_run" and params.get("steady_state_only"):
            suffix = "_full_run"
        yield name + "_tpm" + suffix, convert(1, "token/s", "token/min")
        if family in ("perf_guidellm", SWEEP):
            yield name + "_tps_mean", 1
            yield name + "_tps", 1
    elif key == "schedule_lag":
        yield "schedule_lag_p99_s", 0.001
    elif key in ("guidellm.uptime", "bfcl.http_attempt_success_rate", "success_rate"):
        yield "uptime", 1
    elif key == "output_token_rate_per_slot":
        yield "request_output_tps", 1
    elif not dims and not stat:
        yield key.rsplit(".", 1)[-1], 1


def reading_values(module, params, readings):
    out, missing = {}, {}
    for r in readings:
        ref = {k: r[k] for k in ("id", "stat", "dimensions") if r.get(k) is not None}
        key = ref_key(dict(instance=module, **ref))
        projections = [(key, 1)]
        for alias, scale in aliases(module, params, r):
            projections.append((module + ("" if alias.startswith("/") else ".") + alias, scale))
        for name, factor in projections:
            if r["value"] is None:
                missing[name] = r.get("reason") or "collection_failed"
            elif name in out and out[name] != r["value"] * factor:
                raise ValueError(f"ambiguous metric alias {name}")
            else:
                out[name] = r["value"] * factor
    return out, missing


def derived(values, module, cards):
    for name in ("total", "input", "output"):
        base = f"{module}.{name}_tpm"
        total = values.get(base)
        if finite(total):
            values.setdefault(f"{module}/{name}_token_rate", total / 60)
            if cards and cards > 0:
                values[base + "_card_norm"] = total * 8 / cards
                values[f"{module}/{name}_tpm_per_gpu"] = total / cards
    if module.split("#")[0] == BFCL:
        for key, v in list(values.items()):
            if key.startswith(module + ".accuracy"):
                task = key.removeprefix(module + ".accuracy").lstrip("_") or "overall"
                values[f"{module}/accuracy[{task}]"] = v
                if task == "overall":
                    values[f"{module}/accuracy"] = v


def points_for(module, report, raw, cards):
    """Each tuple is (identity, concurrency, values, missing reasons, rejection)."""
    params = report.get("params") or {}
    family = module.split("#")[0]
    measured = report.get("measurement")
    if measured is not None:
        diagnostics = report.get("point_diagnostics") or {}
        ext = measured.get("extension") or {}
        for point in measured["points"]:
            pid = point["id"]
            level = point["axes"].get("case_concurrency", point["axes"].get("concurrency"))
            issue = ""
            if point["status"] != "completed":
                issue = point.get("reason") or point["status"]
            elif point["phase"] != "measure" or ext or params.get("search_mode") == "auto":
                if point["phase"] != "confirm" or pid != ext.get("final_confirmation_point_id"):
                    issue = "not the final confirmation"
            diag = diagnostics.get(str(pid)) or {}
            if diag.get("collection_issues"):
                issue = str(diag["collection_issues"])
            values, missing = reading_values(module, params, point["readings"])
            derived(values, module, cards)
            yield pid, level, values, missing, issue
        return

    # Legacy scans may be nested, flattened, or a mix of both.
    levels = {}
    for key, value in raw.items():
        if not key.startswith(module + "."):
            continue
        match = re.fullmatch(r"c(\d+)(?:\.(.+))?", key[len(module) + 1 :])
        if not match:
            continue
        target = levels.setdefault(int(match[1]), {})
        fields = {match[2]: value} if match[2] else value
        if isinstance(fields, dict):
            for field, v in fields.items():
                if field in target and target[field] != v:
                    raise ValueError(f"conflicting point evidence for {key}")
                target[field] = v
    for level, fields in sorted(levels.items()):
        issue = fields.get("error") or ""
        if family == BFCL and fields.get("valid") != 1:
            issue = "invalid BFCL point"
        if family == SWEEP and fields.get("empty_window"):
            issue = "empty measurement window"
        if family == SWEEP and (
            params.get("search_mode") == "auto" or module + ".search_probes" in raw
        ):
            if raw.get(module + ".reported_concurrency") != level or not fields.get("confirmed"):
                issue = "missing confirmation evidence"
        values = {module + "." + k: v for k, v in fields.items()}
        if family == SWEEP:
            for name in ("total", "input", "output"):
                rate = fields.get(name + "_tps_mean")
                if finite(rate):
                    # Native GuideLLM exposes input/output_tps on its representative,
                    # but records only *_tps_mean per level. Resolve the aliases here
                    # so the newly selected point supplies both the objective and gates.
                    if name in ("input", "output"):
                        values.setdefault(f"{module}.{name}_tps", rate)
                    values[f"{module}.{name}_tpm"] = rate * 60
        derived(values, module, cards)
        yield f"c{level}", level, values, {}, issue
