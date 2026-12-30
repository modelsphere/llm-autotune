"""The facts each paragraph of a report reads, as text ready to quote.

The model never does arithmetic and never rounds: every number it may write
is here, already normalized, rounded and formatted the way the report prints
it (`65,000 → 93,700 tok/s (+44.2%)`). The checks then hold the prose to this
set — a number that is not in the facts is a number the model made up.

The comparison document supplies the selected point and measured rates.
Diagnostic levels can explain a missed SLO but never supply a substitute.
"""

from __future__ import annotations

import math
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from app.plugin_api import MACHINE_GPUS, normalized_tps

from autotune_autoreport.bfcl import accuracy_change, accuracy_score, quality_change_available
from autotune_autoreport.bfcl import report_facts as bfcl_facts
from autotune_autoreport.shape import Scenario, Shape

MINUS = "−"
# What the agentic chart draws, in its order: (what the facts call it, metric).
REPLAY_METRICS = (
    ("uncached_input_throughput", "uncached_input_tpm"),
    ("cached_input_throughput", "cached_input_tpm"),
    ("output_throughput", "output_tpm"),
    ("ttft_p50", "ttft_p50_ms"),
    ("ttft_p90", "ttft_p90_ms"),
    ("ttft_p99", "ttft_p99_ms"),
)


# -- formatting -----------------------------------------------------------------


def _num(value: Any) -> float | None:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(v) or math.isinf(v) else v


def _round(value: float, places: int) -> Decimal:
    q = Decimal(1).scaleb(-places) if places > 0 else Decimal(1).scaleb(-places)
    return Decimal(str(value)).quantize(q, rounding=ROUND_HALF_UP)


def _grouped(d: Decimal, places: int) -> str:
    text = f"{abs(d):,.{max(places, 0)}f}"
    return (MINUS if d < 0 else "") + text


def sig3(value: float) -> str:
    """Three significant figures, grouped: 65012 → 65,000; 812.34 → 812."""
    if value == 0:
        return "0"
    exp = math.floor(math.log10(abs(value)))
    places = 2 - exp
    d = Decimal(str(value)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    return _grouped(d, places)


def tput(value: Any) -> str | None:
    v = _num(value)
    return None if v is None else f"{sig3(v)} tok/s"


def speed(value: Any) -> str | None:
    v = _num(value)
    return None if v is None else f"{_grouped(_round(v, 1), 1)} tok/s"


def latency(value: Any, ms: bool = False) -> str | None:
    """Whole ms below 10 s, seconds with one decimal above; `ms` keeps ms
    (a value read against a limit is written in the limit's unit)."""
    v = _num(value)
    if v is None:
        return None
    if ms or abs(v) < 10_000:
        return f"{_grouped(_round(v, 0), 0)} ms"
    return f"{_grouped(_round(v / 1000, 1), 1)} s"


def pct(value: Any) -> str | None:
    v = _num(value)
    if v is None:
        return None
    d = _round(v, 1)
    sign = "+" if d > 0 else (MINUS if d < 0 else "±")
    return f"{sign}{abs(d)}%"


def percent_score(value: Any) -> str | None:
    v = _num(value)
    return None if v is None else f"{_round(v * 100, 2)}%"


def paren(text: str, lang: str) -> str:
    """` (x)` in English, `（x）` in Chinese."""
    return f"（{text}）" if lang == "zh" else f" ({text})"


def _change(before: str | None, after: str | None, pct_text: str | None,
            lang: str = "en") -> str | None:
    """`A → B (+x%)` (Chinese: `A → B（+x%）`), with the unit once, at the end of B."""
    if before is None or after is None:
        return None
    unit_b, unit_a = before.rsplit(" ", 1), after.rsplit(" ", 1)
    if len(unit_b) == 2 and len(unit_a) == 2 and unit_b[1] == unit_a[1]:
        text = f"{unit_b[0]} → {after}"
    else:
        text = f"{before} → {after}"
    return text + paren(pct_text, lang) if pct_text else text


change = _change


def pct_of(before: Any, after: Any) -> float | None:
    b, a = _num(before), _num(after)
    if b is None or a is None or b == 0:
        return None
    return (a - b) / abs(b) * 100


def tokens_label(n: Any) -> str:
    v = _num(n)
    if v is None:
        return "?"
    if v >= 1000:
        short = v / 1000
        return f"{short:.0f}k" if short == int(short) else f"{short:.1f}k"
    return f"{v:.0f}"


# -- reading the comparison -------------------------------------------------------


def runs_of(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [doc["baseline"], *doc.get("attempts", [])]


def config_names(doc: dict[str, Any], words: dict[str, str], labels: list[str]) -> dict[int, str]:
    """run id → what the report calls the config: the labels the person gave,
    else the glossary's (Baseline, Optimized, Optimized 1…)."""
    attempts = doc.get("attempts", [])
    out = {doc["baseline"]["run_id"]: labels[0] if labels else words["baseline"]}
    for i, a in enumerate(attempts):
        if labels and len(labels) > i + 1:
            out[a["run_id"]] = labels[i + 1]
        elif len(attempts) > 1:
            out[a["run_id"]] = words["optimized_n"].format(n=a["position"])
        else:
            out[a["run_id"]] = words["optimized"]
    return out


def _scenario(run: dict[str, Any], key: str) -> dict[str, Any]:
    for s in run["results"].get("scenarios", []):
        if s["key"] == key:
            return s
    return {}


def _deltas(attempt: dict[str, Any], key: str) -> dict[str, Any]:
    for s in (attempt.get("deltas") or {}).get("scenarios", []):
        if s["key"] == key:
            return s
    return {}


def _cards(run: dict[str, Any]) -> int:
    return max(1, int(run["launch"].get("cards") or 1))


def slo_of(doc: dict[str, Any]) -> dict[str, Any]:
    return (doc.get("benchmark") or {}).get("platform", {}).get("slo") or {}


def _miss(metrics: dict[str, Any], slo: dict[str, Any]) -> tuple[bool, list[dict[str, str]]]:
    """Did a level meet the SLO, and if not, which limit it missed, as text."""
    p = slo.get("ttft_percentile") or "p50"
    ttft = _num(metrics.get(f"ttft_{p}_ms"))
    otps = _num(metrics.get("request_output_tps"))
    missed = []
    limit_ttft, limit_otps = _num(slo.get("ttft_ms")), _num(slo.get("min_request_output_tps"))
    if limit_ttft and (ttft is None or ttft > limit_ttft):
        in_ms = limit_ttft < 10_000
        missed.append({"metric": f"TTFT {p}", "value": latency(ttft, ms=in_ms) or "—",
                       "limit": f"≤ {latency(limit_ttft)}"})
    if limit_otps and (otps is None or otps < limit_otps):
        missed.append({"metric": "OTPS / request", "value": speed(otps) or "—",
                       "limit": f"≥ {speed(limit_otps)}"})
    flag = metrics.get("meets_slo")
    met = bool(flag) if isinstance(flag, bool | int | float) else not missed
    return met, missed if not met else []


# -- the facts, slot by slot ---------------------------------------------------------


def _setting_changes(doc: dict[str, Any], attempt: dict[str, Any]) -> list[str]:
    """What an attempt changes, spelled as the serving command spells it."""
    diff = attempt.get("diff_vs_baseline") or {}
    bflags = doc["baseline"]["launch"].get("rendered", {}).get("engine_flags") or {}
    aflags = attempt["launch"].get("rendered", {}).get("engine_flags") or {}
    out: list[str] = []
    args = diff.get("engine_args") or {}

    def flag(k: str, flags: dict[str, str], value: Any) -> str:
        f = flags.get(k) or k
        return f if value in (True, None, "", "true", "True") else f"{f} {value}"

    for k, v in (args.get("added") or {}).items():
        out.append(f"added {flag(k, aflags, v)}")
    for k, v in (args.get("removed") or {}).items():
        out.append(f"removed {flag(k, bflags, v)}")
    for k, v in (args.get("changed") or {}).items():
        out.append(f"{bflags.get(k) or aflags.get(k) or k} {v.get('from')} → {v.get('to')}")
    env = diff.get("extra_env") or {}
    for k, v in (env.get("added") or {}).items():
        out.append(f"added environment {k}={v}")
    for k in env.get("removed") or {}:
        out.append(f"removed environment {k}")
    for k, v in (env.get("changed") or {}).items():
        out.append(f"environment {k}={v.get('from')} → {v.get('to')}")
    for field in ("engine", "image"):
        if diff.get(field):
            out.append(f"{field} {diff[field].get('from')} → {diff[field].get('to')}")
    return out


def _cards_change(doc: dict[str, Any], attempt: dict[str, Any]) -> str | None:
    b, a = _cards(doc["baseline"]), _cards(attempt)
    return f"{b} → {a} GPUs per instance" if a != b else None


def build(doc: dict[str, Any], shape: Shape, names: dict[int, str],
          words: dict[str, str], lang: str, bfcl_labels: dict[str, str]) -> dict[str, Any]:
    """Every slot's facts: {slot id: {...}}, plus `common` for all of them,
    formatted for `lang` (the brackets around a change differ)."""

    def change(before: str | None, after: str | None, pct_text: str | None) -> str | None:
        return _change(before, after, pct_text, lang)

    diagnostic = bool(shape.of("bfcl")) and not doc.get("comparable", True)
    slo = slo_of(doc)
    p = slo.get("ttft_percentile") or "p50"
    base = doc["baseline"]
    attempts = doc.get("attempts", [])
    group = doc.get("group") or {}
    env = base.get("environment") or {}
    model = group.get("model_name") or base["launch"]["config"].get("served_model_name") or ""
    card = (group.get("gpu_type") or env.get("card_type") or env.get("gpu_name")
            or (env.get("machine") or {}).get("gpu_type") or "")

    def name(run: dict[str, Any]) -> str:
        return names[run["run_id"]]

    scenario_rows = []
    benchmark_modules = {m["key"]: m for m in doc.get("benchmark", {}).get("modules", [])}
    for s in shape.scenarios:
        row: dict[str, Any] = {"key": s.key, "kind": s.kind}
        if s.input_tokens or s.output_tokens:
            row["shape"] = (
                f"{tokens_label(s.input_tokens)} in / {tokens_label(s.output_tokens)} out")
        if s.concurrency is not None:
            row["concurrency"] = s.concurrency
        if s.schedule:
            row["schedule"] = s.schedule
            if s.window:
                row["window"] = s.window
        if s.kind == "bfcl":
            params = benchmark_modules.get(s.key, {}).get("params") or {}
            if task_set := params.get("task_set"):
                row["task_set"] = task_set
        scenario_rows.append(row)

    common: dict[str, Any] = {
        "model": model,
        "card": card,
        **({"precision": group["precision"]} if group.get("precision") else {}),
        "configs": [name(r) for r in runs_of(doc)],
        "normalized_to": (f"{MACHINE_GPUS} GPUs" if any(
            s.kind != "bfcl" and s.schedule != "timed" for s in shape.scenarios)
                          else None),
        "slo": {
            "ttft": f"TTFT {p} ≤ {latency(slo.get('ttft_ms'))}" if slo.get("ttft_ms") else None,
            "per_request_speed": f"≥ {speed(slo.get('min_request_output_tps'))}"
            if slo.get("min_request_output_tps") else None,
        },
        "scenarios": scenario_rows,
        "comparable": bool(doc.get("comparable", True)),
    }

    slots: dict[str, dict[str, Any]] = {}

    # Per scenario, per config: what that scenario's section reads.
    def sweep_facts(s: Scenario) -> dict[str, Any]:
        rows = []
        for r in runs_of(doc):
            sc = _scenario(r, s.key)
            best = sc.get("best_level") or {}
            levels = sorted(sc.get("levels") or [], key=lambda lv: lv.get("concurrency") or 0)
            if (sc.get("summary") or {}).get("search_mode") == "auto":
                levels = []
            stop = None
            for lv in levels:
                met, missed = _miss(lv.get("metrics") or {}, slo)
                if not met:
                    stop = {"first_missed_concurrency": lv.get("concurrency"), "missed": missed}
                    break
            row: dict[str, Any] = {"config": name(r)}
            if r["results"].get("status") != "measured":
                row["status"] = "did not finish"
            elif not best:
                row["best_concurrency_within_slo"] = None
                summary = sc.get("summary") or {}
                reason = summary.get("selection_status")
                if reason == "insufficient_evidence":
                    row["note"] = ("no usable final confirmation" if
                                   summary.get("search_mode") == "auto" else
                                   "insufficient measurement evidence")
                elif reason in ("failed", "cancelled"):
                    row["note"] = "measurement " + reason
                elif summary.get("meets_gate") is False:
                    row["note"] = "the selected level missed the SLO"
                else:
                    row["note"] = "no eligible operating point"
            else:
                row["best_concurrency_within_slo"] = best.get("concurrency")
                row["normalized_throughput"] = tput(best.get("total_tps_per_machine"))
                row["normalized_output_throughput"] = tput(best.get("output_tps_per_machine"))
                row[f"ttft_{p}"] = latency(best.get("ttft_ms"))
                row["per_request_speed"] = speed(best.get("request_output_tps"))
            if stop:
                row["slo_stops_search"] = stop
            elif levels and best:
                row["slo_stops_search"] = {
                    "note": "every measured concurrency met the SLO",
                    "highest_measured_concurrency": levels[-1].get("concurrency"),
                }
            if r is not base and best:
                d = _deltas(r, s.key).get("best_level") or {}
                bb = _scenario(base, s.key).get("best_level") or {}
                row["changes_vs_baseline"] = {
                    "normalized_throughput": change(
                        tput(bb.get("total_tps_per_machine")),
                        tput(best.get("total_tps_per_machine")),
                        pct((d.get("total_tps_per_machine") or {}).get("pct"))),
                    f"ttft_{p}": change(
                        latency(bb.get("ttft_ms")), latency(best.get("ttft_ms")),
                        pct((d.get("ttft_ms") or {}).get("pct"))),
                    "per_request_speed": change(
                        speed(bb.get("request_output_tps")), speed(best.get("request_output_tps")),
                        pct((d.get("request_output_tps") or {}).get("pct"))),
                }
            rows.append(row)
        return {"scenario": s.key, "configs": rows}

    def point_facts(s: Scenario) -> dict[str, Any]:
        rows = []
        values: dict[int, dict[str, Any]] = {}
        for r in runs_of(doc):
            sc = _scenario(r, s.key)
            m = sc.get("metrics") or {}
            summary = sc.get("summary") or {}
            row: dict[str, Any] = {"config": name(r)}
            if r["results"].get("status") != "measured":
                row["status"] = "did not finish"
                rows.append(row)
                continue
            if (summary.get("selected_point_id") is None
                    or summary.get("concurrency") != s.concurrency):
                row["status"] = "fixed concurrency unavailable"
                rows.append(row)
                continue
            met, missed = _miss(m, slo)
            if summary.get("meets_gate") is not None:
                met = summary["meets_gate"]
            v = {
                "tput": normalized_tps(m, "total_tpm", _cards(r)),
                "out": normalized_tps(m, "output_tpm", _cards(r)),
                "ttft": _num(m.get(f"ttft_{p}_ms")),
                "otps": _num(m.get("request_output_tps")),
            }
            values[r["run_id"]] = v
            row.update({
                "concurrency": s.concurrency,
                "normalized_throughput": tput(v["tput"]),
                "normalized_output_throughput": tput(v["out"]),
                f"ttft_{p}": latency(v["ttft"]),
                "per_request_speed": speed(v["otps"]),
                "meets_slo": met,
            })
            if missed and not met:
                row["missed"] = missed
            rows.append(row)
        bv = values.get(base["run_id"])
        for r, row in zip(runs_of(doc), rows, strict=True):
            av = values.get(r["run_id"])
            if r is base or not bv or not av:
                continue
            row["changes_vs_baseline"] = {
                "normalized_throughput": change(tput(bv["tput"]), tput(av["tput"]),
                                                pct(pct_of(bv["tput"], av["tput"]))),
                f"ttft_{p}": change(latency(bv["ttft"]), latency(av["ttft"]),
                                    pct(pct_of(bv["ttft"], av["ttft"]))),
                "per_request_speed": change(speed(bv["otps"]), speed(av["otps"]),
                                            pct(pct_of(bv["otps"], av["otps"]))),
            }
        return {"scenario": s.key, "concurrency": s.concurrency, "configs": rows}

    def replay_facts(s: Scenario) -> dict[str, Any]:
        rows = []
        for r in runs_of(doc):
            sc = _scenario(r, s.key)
            m = sc.get("metrics") or {}
            row: dict[str, Any] = {"config": name(r)}
            if r["results"].get("status") != "measured" or not m:
                row["status"] = "did not finish"
                rows.append(row)
                continue
            if s.schedule == "timed":
                summary = sc.get("summary") or {}
                row.update({key: summary.get(key, m.get(key)) for key in (
                    "equivalent_tpm", "schedule_lag_p99_s", "fell_behind",
                )})
                if row["fell_behind"] is None:
                    row["status"] = "unknown lag"
                else:
                    row["fell_behind"] = bool(row["fell_behind"])
                    if row["fell_behind"]:
                        row["status"] = "behind schedule"
                rows.append(row)
                continue
            row.update({
                label: tput(normalized_tps(m, key, _cards(r))) if key.endswith("_tpm")
                else latency(m.get(key))
                for label, key in REPLAY_METRICS
            })
            if r is not base:
                d = _deltas(r, s.key).get("metrics") or {}
                row["changes_vs_baseline_pct"] = {
                    label: pct((d.get(key) or {}).get("pct"))
                    for label, key in REPLAY_METRICS
                }
            rows.append(row)
        if s.schedule == "timed":
            return {"scenario": s.key, "schedule": "timed", "configs": rows}
        return {"scenario": s.key, "schedule": "closed", "window": s.window,
                "concurrency": s.concurrency, "configs": rows}

    per_scenario: dict[str, dict[str, Any]] = {}
    for s in shape.scenarios:
        f = (bfcl_facts(doc, s.key, names, lang, bfcl_labels) if s.kind == "bfcl" else
             {"sweep": sweep_facts, "point": point_facts, "replay": replay_facts}[s.kind](s))
        for run, row in zip(attempts, f["configs"][1:], strict=True):
            headline = (run.get("deltas") or {}).get("headline") or {}
            if diagnostic or (headline.get("ranking_value") or {}).get("pct") is None:
                row.pop("changes_vs_baseline", None)
                row.pop("changes_vs_baseline_pct", None)
        per_scenario[s.key] = f
        slots[f"{s.kind}:{s.key}"] = f

    if shape.of("sweep"):
        slots["capacity"] = {
            "scenarios": [
                {"scenario": s.key, "configs": [
                    {k: v for k, v in row.items()
                     if k in ("config", "status", "note", "best_concurrency_within_slo",
                              "normalized_throughput")}
                    | ({"change": row["changes_vs_baseline"]["normalized_throughput"]}
                       if "changes_vs_baseline" in row else {})
                    for row in per_scenario[s.key]["configs"]
                ]}
                for s in shape.of("sweep")
            ]
        }

    # Quality: both scores, the change in points and in percent.
    if shape.quality and not diagnostic:
        score = accuracy_score if shape.bfcl_only else percent_score
        rows = []
        for key in shape.quality:
            b = _num((base["results"].get("headline") or {}).get("quality", {}).get(key))
            module, _, metric = key.rpartition(".")
            scores = [{"config": name(base), "role": "baseline", "score": score(b)}]
            for a in attempts:
                if a["results"].get("status") != "measured":
                    continue
                v = _num((a["results"].get("headline") or {}).get("quality", {}).get(key))
                entry = {"config": name(a), "role": "attempt", "score": score(v)}
                scores.append(entry)
                if not quality_change_available(a, key):
                    continue
                if shape.bfcl_only:
                    points, relative = accuracy_change(b, v, words["points"])
                    if points is not None:
                        entry["change"] = points + (
                            paren(relative, lang) if relative is not None else ""
                        )
                elif b is not None and v is not None:
                    pts = _round((v - b) * 100, 2)
                    sign = "+" if pts > 0 else (MINUS if pts < 0 else "±")
                    d = (a.get("deltas") or {}).get("quality", {}).get(key) or {}
                    entry["change"] = (
                        f"{sign}{abs(pts)} {words['points']}"
                        + paren(pct(d.get("pct")) or "", lang)
                    )
            rows.append({"score": metric, "module": module, "configs": scores})
        slots["quality"] = {"scores": rows}

    # The conclusion: the headline of every scenario, and what did not finish.
    headline = []
    for s in shape.scenarios:
        f = per_scenario[s.key]
        for row in f["configs"]:
            if s.kind == "bfcl":
                headline.append({
                    "scenario": s.key, "kind": s.kind,
                    **{k: v for k, v in row.items() if k not in ("levels", "verdicts")},
                })
            elif diagnostic:
                headline.append({"scenario": s.key, "kind": s.kind, **row})
            elif "changes_vs_baseline" in row:
                headline.append({
                    "scenario": s.key, "kind": s.kind, "config": row["config"],
                    "normalized_throughput": row["changes_vs_baseline"]["normalized_throughput"],
                    **({"concurrency": f.get("concurrency")} if s.kind != "sweep" else {}),
                    **({"meets_slo": row.get("meets_slo")} if s.kind == "point" else {}),
                })
            elif s.schedule == "timed":
                headline.append({"scenario": s.key, "schedule": "timed", **row})
            elif s.kind == "replay" and "changes_vs_baseline_pct" in row:
                headline.append({
                    "scenario": s.key, "kind": s.kind, "config": row["config"],
                    "output_throughput_change": row["changes_vs_baseline_pct"]["output_throughput"],
                    "concurrency": f.get("concurrency"),
                })
    slots["conclusion"] = {
        "headline": headline,
        "quality": slots.get("quality", {}).get("scores", []),
        "did_not_finish": [name(a) for a in attempts if a["results"].get("status") != "measured"],
        "not_comparable_reasons": [
            bfcl_labels["protocol_fingerprint_differs"] if r.get("field") == "protocol_hash"
            else r.get("detail") or r.get("code") for r in doc.get("reasons", [])
        ],
    }

    slots["variables"] = {
        "attempts": [
            {
                "config": name(a),
                "changes": _setting_changes(doc, a),
                "gpus": _cards_change(doc, a),
            }
            for a in attempts
        ]
    }

    for a in attempts:
        if a["results"].get("status") != "measured":
            failure = a["results"].get("failure") or {}
            slots[f"failed:{a['position']}"] = {
                "config": name(a),
                "changes": _setting_changes(doc, a),
                "failure": (failure.get("error") or failure.get("failure_class") or "")
                .split("\n")[0][:300],
            }

    return {"common": common, "slots": slots}
