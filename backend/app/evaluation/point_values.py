"""Translate verified readings into queryable values. No selection or native scores here."""

from __future__ import annotations

import json
import math
import re
from urllib.parse import quote

from llm_metric_schema import MetricRef, convert

SWEEP = "perf_guidellm_sweep"
BFCL = "bfcl_v4"
MACHINE_GPUS = 8
TOKEN_DIRECTIONS = ("total", "input", "output", "cached_input", "uncached_input")
LEGACY_OPENCOMPASS_TASKS = ("gpqa",)
OPENCOMPASS_TASKS = (
    "aime2025",
    "gpqa_diamond",
    "ifeval",
    "mmlu_pro",
    "hle",
    "livecodebench_v6",
    "simpleqa",
    "longbench_v2",
)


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
        name = "request_e2e" if family == BFCL else "total_time"
        if family == "replay" and params.get("schedule") == "timed" and stat in ("mean", "p90"):
            name = "e2e"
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
        name = key.removesuffix("_token_rate")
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


def replay_totals(module, params, refs):
    """Only same-window Closed readings contribute. Used for choices and actual values."""
    if module.split("#")[0] != "replay" or params.get("schedule") == "timed":
        return
    windows = {}
    for ref in refs:
        dims = ref.get("dimensions") or {}
        if ref.get("stat") or set(dims) != {"window"}:
            continue
        window = dims["window"]
        if window in ("full_run", "steady_state"):
            windows.setdefault(window, {})[ref["id"]] = ref
    for window, by_id in windows.items():
        if (
            "total_token_rate" in by_id
            or not {"input_token_rate", "output_token_rate"} <= by_id.keys()
        ):
            continue
        yield (
            {"id": "total_token_rate", "dimensions": {"window": window}},
            by_id["input_token_rate"],
            by_id["output_token_rate"],
        )


def _total(left, right):
    if finite(left) and finite(right) and finite(left + right):
        return left + right
    return None


def reading_values(module, params, readings):
    extra = []
    for ref, left, right in replay_totals(module, params, readings):
        extra.append(
            {
                **ref,
                "value": _total(left["value"], right["value"]),
                "reason": left.get("reason") or right.get("reason"),
            }
        )
    out, missing = {}, {}
    for r in (*readings, *extra):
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


def normalized_tpm(tpm, cards):
    """Rate at the historic eight-card baseline, given total deployment cards."""
    if finite(tpm) and finite(cards) and cards > 0:
        return tpm * MACHINE_GPUS / cards
    return None


def _legacy_guide_input(total, output):
    # Some GuideLLM input rates measure overlapping request prefill windows.
    # Only total and output share a known wall-clock denominator.
    if finite(total) and finite(output) and 0 <= output <= total:
        return total - output
    return None


def guide_card_input(metrics, prefix=""):
    """Older records can have only eight-card rates, without deployment TPS."""
    return _legacy_guide_input(
        metrics.get(prefix + "total_tpm_card_norm"),
        metrics.get(prefix + "output_tpm_card_norm"),
    )


def legacy_guide_summary(metrics, module, report):
    # Canonical refs can survive even when the structured report is absent.
    return (
        module.split("#")[0] in (SWEEP, "perf_guidellm")
        and report.get("measurement") is None
        and not any(key.startswith(module + "/") for key in metrics)
    )


def project_guide_card_input(fields, prefix=""):
    key = prefix + "input_tpm_card_norm"
    value = guide_card_input(fields, prefix)
    if value is None:
        fields.pop(key, None)
    else:
        fields[key] = value


def normalized_tps(fields, key, cards):
    """Read a deployment TPM as tokens/s on the reference machine."""
    norm = fields.get(key + "_card_norm")
    if not finite(norm):
        norm = normalized_tpm(fields.get(key), cards)
    return norm / 60 if finite(norm) else None


def cards_from_card_norm(fields):
    """Recover historical card counts only from deployment-level rate pairs."""
    for key, name, scale in (("output_tpm", "output", 1), ("input_tpm", "input", 1),
                             ("total_tps_mean", "total", 60)):
        norm = fields.get(name + "_tpm_card_norm")
        value = fields.get(key)
        if finite(value) and value > 0 and finite(norm) and norm > 0:
            cards = value * scale * MACHINE_GPUS / norm
            if math.isclose(cards, round(cards), abs_tol=0.05) and round(cards) > 0:
                return round(cards)
    return None


_GUIDE_RATIOS = (("request_rate", "requests_completed", "duration_seconds"),)
_RATIOS = {
    SWEEP: _GUIDE_RATIOS,
    "perf_guidellm": _GUIDE_RATIOS,
    "agentic": (("error_rate", "errored_queries", "total_queries"),),
    "replay": (
        ("request_rate", "successful_requests", "wall_time_s"),
        ("truncated_rate", "finish_reason_length_count", "successful_requests"),
        ("not_started_rate", "not_started_requests", "total_requests"),
    ),
}


def point_fields(fields, family, params, cards, *, structured):
    """One projection for both the judgement and the named view of stored points.

    Raw pre-manifest data can supply old spellings. Once measured, an absent
    structured reading stays absent, even when a native summary could fill it.
    """
    out = dict(fields)
    if not structured:
        if family == "replay" and params.get("schedule") != "timed":
            for suffix in ("", "_full_run"):
                for name in ("cached", "uncached"):
                    old = name + "_tpm" + suffix
                    if old in out:
                        out.setdefault(name + "_input_tpm" + suffix, out.pop(old))
                total = _total(out.get("input_tpm" + suffix), out.get("output_tpm" + suffix))
                if total is not None:
                    out["total_tpm" + suffix] = total
        elif family in ("perf_guidellm", SWEEP):
            for name in ("input", "output", "total"):
                tps = name + "_tps"
                rate = out.get(tps + "_mean", out.get(tps))
                if finite(rate):
                    out[tps] = rate
                    out[name + "_tpm"] = rate * 60
            project_guide_card_input(out)
            output = out.get("output_tpm")
            sustained = _legacy_guide_input(out.get("total_tpm"), output)
            if sustained is not None:
                out["input_tpm"] = sustained
            level = out.get("reported_concurrency", params.get("concurrency"))
            if finite(level) and level > 0 and finite(output):
                out.setdefault("request_output_tps", output / 60 / level)
        elif family == "opencompass" and finite(out.get("service_tps")):
            out["output_tpm"] = out["service_tps"] * 60
    if family == "opencompass":
        tasks = params.get("selected_benchmarks") or params.get("datasets") or ()
        for task in (*OPENCOMPASS_TASKS, *LEGACY_OPENCOMPASS_TASKS, *tasks):
            n = out.get(task)
            if finite(n) and 0 <= n <= 100:
                out[f"accuracy[{task}]"] = n / 100 if n > 1 else n
    if family in (SWEEP, "perf_guidellm", "replay") and params.get("schedule") != "timed":
        if not structured and "concurrency" in params:
            out.setdefault("reported_concurrency", params["concurrency"])
    if family in (SWEEP, "perf_guidellm"):
        for direction, name in (("input", "prompt"), ("output", "completion")):
            if finite(params.get(direction + "_tokens")):
                out[name + "_tokens_mean"] = params[direction + "_tokens"]
        uptime = out.get("uptime")
        count = out.get("measured_requests", out.get("request_count"))
        if finite(uptime):
            out["error_rate"] = 1 - uptime
            if finite(count):
                out["requests_total"] = count
                out["requests_completed"] = round(count * uptime)
                out["requests_failed"] = count - out["requests_completed"]
    if not structured and family == "tool_call_success" and "tool_call_success_rate" in out:
        out.setdefault("valid_response_rate", out["tool_call_success_rate"])
    if not structured and family == "replay":
        if "output_tps_avg" in out:
            out.setdefault("output_tps_mean", out["output_tps_avg"])
        runaway = [out.get(k) for k in ("generation_capped_count", "repetitive_token_count")]
        if any(finite(x) for x in runaway):
            out["requests_runaway"] = sum(x for x in runaway if finite(x))
        if finite(out.get("score")) and finite(cards) and cards > 0:
            out["score_per_gpu"] = out["score"] / cards
    for name, numerator, denominator in _RATIOS.get(family, ()):
        n, d = out.get(numerator), out.get(denominator)
        if finite(n) and finite(d) and d > 0:
            out[name] = n / d
    if finite(cards) and cards > 0:
        for name in TOKEN_DIRECTIONS:
            key = name + "_tpm"
            value = out.get(key)
            if finite(value):
                out[key + "_per_gpu"] = value / cards
                out[key + "_card_norm"] = normalized_tpm(value, cards)
    return out


def derived(values, module, cards, params=None, *, structured=False):
    prefix = module + "."
    structured = structured or any(k.startswith(module + "/") for k in values)
    fields = {
        k[len(prefix) :]: v
        for k, v in values.items()
        if k.startswith(prefix) and "." not in k[len(prefix) :]
    }
    projected = point_fields(
        fields, module.split("#")[0], params or {}, cards, structured=structured
    )
    for old in fields.keys() - projected.keys():
        del values[prefix + old]
    for key, value in projected.items():
        if key.endswith("_tpm_per_gpu") or key.startswith("accuracy["):
            values[module + "/" + key] = value
        else:
            values[prefix + key] = value
    for name in TOKEN_DIRECTIONS:
        total = projected.get(name + "_tpm")
        if finite(total):
            values.setdefault(f"{module}/{name}_token_rate", total / 60)
    if module.split("#")[0] == BFCL:
        for key, v in list(values.items()):
            if key.startswith(module + ".accuracy"):
                task = key.removeprefix(module + ".accuracy").lstrip("_") or "overall"
                values[f"{module}/accuracy[{task}]"] = v
                if task == "overall":
                    values[f"{module}/accuracy"] = v


def legacy_auto(params, fields, prefix=""):
    return params.get("search_mode") == "auto" or prefix + "search_probes" in fields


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
            derived(values, module, cards, params, structured=True)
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
        if family == SWEEP and legacy_auto(params, raw, module + "."):
            if raw.get(module + ".reported_concurrency") != level or not fields.get("confirmed"):
                issue = "missing confirmation evidence"
        values = {module + "." + k: v for k, v in fields.items()}
        values[module + ".reported_concurrency"] = level
        derived(values, module, cards, params)
        yield f"c{level}", level, values, {}, issue
