"""A finished run's vitals: one row of facts the agent (and a person) reads
beside its score, from both sides of the measurement (the benchmark client,
and the engine's own metrics), with flags for the runs whose score is not the
engine's. Ported from TuningAgent's control plane, rules and thresholds
unchanged.

A flag is a fact with its evidence, never a guess: each fires on a direct
count, or on a ratio calibrated against real runs, and when its inputs are
missing the check is listed as not checked, so a missing flag never reads as
a pass. A wrong flag would send the agent after a fault that is not there,
so the rules are deliberately narrow:

- gap: the client saw much longer latencies than the engine did, so time went
  outside the engine (the client, the network, or the engine's HTTP front
  end). Calibrated on 141 timed replays of one workspace: client/engine
  end-to-end p90 stayed in 0.82-1.02 and first-token p90 in 0.89-1.16 on
  every run but two with a gap shown request by request. It fires only when
  both ratios are far out: >= 1.3 and >= 1.5.
- fell_behind: the client could not send on schedule (LLMBench's own check).
- retried: more than 1% of the measured requests were sent more than once.
  Fewer are a count, not a flag: they move the score far less than the
  run-to-run noise.
- errors: requests that failed (a direct count).
- length: with fixed output lengths, responses that did not run to their
  recorded length: the runs did different work.
- disturbed: something else loaded the engine during the run.

Deliberately not flags: a replay running past its schedule (a slow engine
delays each session's next turn), output length without fixed lengths (shown
as a number), and responses that ended at their token cap (a count).

The engine's side (`engine_whole`: per vital, its statistics over the run)
comes from the engines' metrics store; without it the gap check is listed as
not checked.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

CLIENT_KEYS = (
    "ttft_p50_ms", "ttft_p90_ms", "ttft_p99_ms", "tpot_p50_ms", "e2e_p50_ms", "e2e_p90_ms",
    "e2e_mean_ms", "in_flight_mean", "in_flight_max", "avg_completion_tokens",
    "output_tokens_vs_recorded_ratio", "fixed_output_lengths", "output_length_match_rate",
    "requests_with_recorded_length", "finish_reason_length_count", "generation_capped_count",
    "fell_behind", "schedule_lag_p99_s", "error_requests", "measured_requests",
    "successful_requests", "retried_requests", "retry_attempts", "replay_s", "schedule_s",
    "cache_hit_rate",
)

GAP_E2E_RATIO = 1.3
GAP_TTFT_RATIO = 1.5
# Below this many requests on either side, percentiles are too coarse to compare.
GAP_MIN_REQUESTS = 100
LENGTH_MATCH_MIN = 0.99
# Above this share of the measured requests resent, the run is flagged.
RETRIED_MAX_SHARE = 0.01
# The flags that mean the score is not the configuration's: such a run is left
# out of a configuration's clean mean.
FAULT_FLAGS = frozenset({"gap", "fell_behind", "retried", "errors", "length", "disturbed"})
# How close in time a start-config run must be to count as the same window.
WINDOW_MARGIN = timedelta(minutes=30)
# From this many clean runs on both sides, each side's own spread is its
# noise; with fewer the comparison is a screening one.
MIN_RUNS_TO_COMPARE = 3


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return v


def _round(v: float, places: int) -> float:
    # JavaScript's Math.round: halves go up, so the facts read the same.
    f = 10 ** places
    return math.floor(v * f + 0.5) / f


def r1(v: float) -> float:
    return _round(v, 1)


def r2(v: float) -> float:
    return _round(v, 2)


def client_figures(metrics: dict[str, Any]) -> dict[str, float]:
    """The client-side figures of a finished benchmark, from its flattened
    metrics (names like "replay.ttft_p90_ms")."""
    out: dict[str, float] = {}
    for name in CLIENT_KEYS:
        value = _num(metrics.get(name))
        if value is None:
            value = next((v for k, v in metrics.items()
                          if k.endswith(f".{name}") and _num(v) is not None), None)
        if value is not None:
            out[name] = value
    return out


def _fmt(v: float) -> str:
    # The number as JavaScript prints it: no ".0" on a whole number.
    return str(int(v)) if float(v).is_integer() else str(v)


def vitals_row(score: float | None, client: dict[str, float] | None,
               engine_whole: dict[str, Any] | None = None,
               disturbed: bool = False) -> dict[str, Any]:
    """One run's row: its score, the client's and the engine's latencies, the
    load, and the flags, each with its evidence."""
    c = client or {}
    e = engine_whole or {}

    def ms(k: str) -> float | None:
        return _num(c.get(k))

    def sec(vital: str, stat: str) -> float | None:
        return _num((e.get(vital) or {}).get(stat))

    flags: list[dict[str, Any]] = []
    not_checked: list[str] = []

    c_e2e, c_ttft = ms("e2e_p90_ms"), ms("ttft_p90_ms")
    e_e2e, e_ttft = sec("e2e_seconds", "p90"), sec("ttft_seconds", "p90")
    e_count, c_count = sec("e2e_seconds", "count"), ms("measured_requests")
    if c_e2e is None or c_ttft is None:
        not_checked.append("gap: the benchmark reported no end-to-end or first-token p90 "
                           "(only a timed replay does)")
    elif e_e2e is None or e_ttft is None:
        not_checked.append("gap: no engine figures for this run (the engine's metrics were "
                           "not read)")
    elif (e_count or 0) < GAP_MIN_REQUESTS or (
        c_count if c_count is not None else GAP_MIN_REQUESTS
    ) < GAP_MIN_REQUESTS:
        not_checked.append(f"gap: fewer than {GAP_MIN_REQUESTS} requests on one side")
    elif e_e2e > 0 and e_ttft > 0:
        e2e_ratio, ttft_ratio = c_e2e / 1000 / e_e2e, c_ttft / 1000 / e_ttft
        if e2e_ratio >= GAP_E2E_RATIO and ttft_ratio >= GAP_TTFT_RATIO:
            flags.append({
                "flag": "gap",
                "says": (
                    f"the client measured end-to-end p90 {_fmt(r1(c_e2e / 1000))} s and first "
                    f"token p90 {_fmt(r1(c_ttft / 1000))} s; the engine itself {_fmt(r1(e_e2e))} s "
                    f"and {_fmt(r1(e_ttft))} s ({_fmt(r2(e2e_ratio))}x and "
                    f"{_fmt(r2(ttft_ratio))}x). "
                    "Time went outside the engine's own clock (the benchmark client, the "
                    "network, or the engine's HTTP front end), so this score is not the "
                    "configuration's. On normal runs these ratios stay near 1 (end-to-end "
                    "within 1.02, first token within 1.16)."),
                "evidence": {"client_e2e_p90_s": r2(c_e2e / 1000), "engine_e2e_p90_s": r2(e_e2e),
                             "client_ttft_p90_s": r2(c_ttft / 1000),
                             "engine_ttft_p90_s": r2(e_ttft), "e2e_ratio": r2(e2e_ratio),
                             "ttft_ratio": r2(ttft_ratio)},
            })

    fell = ms("fell_behind")
    if fell is None:
        not_checked.append("fell_behind: not reported (only a timed replay keeps a schedule)")
    elif fell > 0:
        lag = ms("schedule_lag_p99_s")
        flags.append({
            "flag": "fell_behind",
            "says": (f"the client could not send on schedule (send lag p99 "
                     f"{_fmt(r2(lag)) if lag is not None else 'NaN'} s): its latencies are not "
                     "a fair reading"),
            "evidence": {"schedule_lag_p99_s": r2(lag) if lag is not None else None},
        })

    retried, measured = ms("retried_requests"), ms("measured_requests")
    if retried is None:
        not_checked.append("retried: not reported by this benchmark service version")
    elif retried > RETRIED_MAX_SHARE * (measured or 0):
        attempts = ms("retry_attempts")
        flags.append({
            "flag": "retried",
            "says": (f"{_fmt(retried)} of {_fmt(measured) if measured is not None else '?'} "
                     f"request(s) were sent more than once "
                     f"({_fmt(attempts) if attempts is not None else '?'} extra sends) after a "
                     "connection error, timeout or broken stream: their latency includes the "
                     "failed attempts, and the engine saw them twice"),
            "evidence": {"retried_requests": retried, "retry_attempts": attempts or 0,
                         "measured_requests": measured or 0},
        })

    errors = ms("error_requests")
    if errors is None:
        not_checked.append("errors: not reported")
    elif errors > 0:
        flags.append({"flag": "errors", "says": f"{_fmt(errors)} request(s) failed",
                      "evidence": {"error_requests": errors}})

    fixed = ms("fixed_output_lengths") == 1
    if fixed:
        rate = ms("output_length_match_rate")
        if rate is None:
            not_checked.append("length: no output-length match rate reported")
        elif rate < LENGTH_MATCH_MIN:
            flags.append({
                "flag": "length",
                "says": (f"output lengths were fixed, but only {_fmt(r1(rate * 100))}% of "
                         "responses ran to their recorded length: this run did different work "
                         "from the others, so its score is not comparable"),
                "evidence": {"output_length_match_rate": r2(rate),
                             "requests_with_recorded_length":
                                 ms("requests_with_recorded_length") or 0},
            })

    if disturbed:
        flags.append({"flag": "disturbed",
                      "says": "something else loaded the engine during this run (it served "
                              "more requests than the benchmark sent): it is no evidence",
                      "evidence": {}})

    def opt(v: float | None, f) -> float | None:
        return None if v is None else f(v)

    at_cap = None
    if not fixed and not (ms("finish_reason_length_count") is None
                          and ms("generation_capped_count") is None):
        at_cap = (ms("finish_reason_length_count") or 0) + (ms("generation_capped_count") or 0)
    replay_s, schedule_s = ms("replay_s"), ms("schedule_s")
    return {
        "score": score,
        "client": {
            "ttft_p50_s": opt(ms("ttft_p50_ms"), lambda v: r2(v / 1000)),
            "ttft_p90_s": opt(c_ttft, lambda v: r2(v / 1000)),
            "ttft_p99_s": opt(ms("ttft_p99_ms"), lambda v: r2(v / 1000)),
            "tpot_p50_ms": opt(ms("tpot_p50_ms"), r2),
            "e2e_p50_s": opt(ms("e2e_p50_ms"), lambda v: r2(v / 1000)),
            "e2e_p90_s": opt(c_e2e, lambda v: r2(v / 1000)),
        },
        "engine": {
            "ttft_p90_s": opt(e_ttft, r2),
            "itl_p50_ms": opt(sec("inter_token_seconds", "p50"), lambda v: r2(v * 1000)),
            "itl_p90_ms": opt(sec("inter_token_seconds", "p90"), lambda v: r2(v * 1000)),
            "e2e_p90_s": opt(e_e2e, r2),
            "queue_p99_s": opt(sec("queue_seconds", "p99"), r2),
            "running_mean": opt(sec("running_requests", "mean"), r2),
            "kv_usage_max": sec("kv_cache_usage", "max"),
        },
        "load": {
            "in_flight_mean": opt(ms("in_flight_mean"), r2),
            "in_flight_max": ms("in_flight_max"),
            "output_tokens_per_request": opt(ms("avg_completion_tokens"),
                                             lambda v: math.floor(v + 0.5)),
            "output_vs_recorded": opt(ms("output_tokens_vs_recorded_ratio"), r2),
            "fixed_output_lengths": ms("fixed_output_lengths"),
            "responses_at_cap": at_cap,
            "cache_hit": opt(ms("cache_hit_rate"), r2),
            "retried_requests": retried,
            "replay_over_schedule_s": None if replay_s is None or schedule_s is None
            else math.floor(replay_s - schedule_s + 0.5),
        },
        "flags": flags,
        "not_checked": not_checked,
    }


def is_clean(row: dict[str, Any]) -> bool:
    return not any(f["flag"] in FAULT_FLAGS for f in row["flags"])


@dataclass
class VitalsRun:
    benchmark: str
    config: str
    started: datetime
    row: dict[str, Any]


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs)


def _sd(xs: list[float]) -> float:
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def config_rollup(runs: list[VitalsRun], config: str, start_config: str | None) -> dict[str, Any]:
    """One configuration's runs: all, the clean ones, and against the start
    configuration's clean runs from the same window of time (30 minutes
    either side of its runs), the change of the clean means with a 95%
    interval. Made from one clean run on each side; with fewer than three on
    a side the noise is the start configuration's over the workspace (it errs
    wide) and the result says "screening"."""
    mine = [r for r in runs if r.config == config and r.row["score"] is not None]
    clean = [r for r in mine if is_clean(r.row)]
    scores = [r.row["score"] for r in clean]
    out: dict[str, Any] = {
        "runs": len(mine),
        "flagged": len(mine) - len(clean),
        "clean_runs": len(clean),
        "clean_mean": math.floor(_mean(scores) + 0.5) if scores else None,
        "clean_cv_pct": r1(_sd(scores) / _mean(scores) * 100) if len(scores) > 1 else None,
    }
    if start_config is None or config == start_config:
        return out
    if not clean:
        out["vs_start_same_window"] = "not compared: 0 clean run(s) of this configuration"
        return out
    lo = min(r.started for r in clean) - WINDOW_MARGIN
    hi = max(r.started for r in clean) + WINDOW_MARGIN
    start_clean = [r for r in runs if r.config == start_config and r.row["score"] is not None
                   and is_clean(r.row)]
    base = [r for r in start_clean if lo <= r.started <= hi]
    if not base:
        out["vs_start_same_window"] = (
            "not compared: 0 clean run(s) of the start configuration in the same window (30 min "
            "either side of this one's runs); measure it beside this one")
        return out
    b = [r.row["score"] for r in base]
    ma, mb = _mean(scores), _mean(b)
    screening = len(scores) < MIN_RUNS_TO_COMPARE or len(b) < MIN_RUNS_TO_COMPARE
    if not screening:
        se = math.sqrt(_sd(scores) ** 2 / len(scores) / ma ** 2 + _sd(b) ** 2 / len(b) / mb ** 2)
    else:
        every = [r.row["score"] for r in start_clean]
        if len(every) < 2:
            out["vs_start_same_window"] = (
                f"not compared: the start configuration has {len(every)} clean run(s) in the "
                "workspace, too few to know the run-to-run noise")
            return out
        se = _sd(every) / _mean(every) * math.sqrt(1 / len(scores) + 1 / len(b))
    if abs(ma / mb - 1) <= 1.96 * se:
        verdict = "within the interval: no difference shown"
    elif ma > mb:
        verdict = "higher than the start configuration beyond the interval"
    else:
        verdict = "lower than the start configuration beyond the interval"
    out["vs_start_same_window"] = {
        "change_pct": r1((ma / mb - 1) * 100),
        "interval_95_pct": r1(1.96 * se * 100),
        "runs": len(scores),
        "start_runs": len(b),
        "screening": screening,
        "says": (f"screening (fewer than {MIN_RUNS_TO_COMPARE} runs on a side; the noise is the "
                 f"start configuration's over the workspace): {verdict}") if screening
        else verdict,
    }
    return out


# -- a workspace's runs ---------------------------------------------------------------


def _benchmark_started(m) -> datetime:
    step = (m.job.steps or {}).get("benchmark") or {}
    at = step.get("started_at")
    if at:
        return datetime.fromisoformat(at)
    return m.result.created_at or m.job.created_at


def run_row(m) -> dict[str, Any]:
    """One measurement's vitals (insights.Measured)."""
    return vitals_row(m.value, client_figures(m.result.metrics or {}), None)


def workspace_vitals(session, ws) -> dict[str, Any]:
    """Every measurement's row, and per configuration the rollup against the
    start configuration in the same window."""
    from app.workspaces import insights

    rows = insights.measurements(session, ws)
    runs = [VitalsRun(str(m.job.id), str(m.job.config_id), _benchmark_started(m), run_row(m))
            for m in rows]
    start = str(ws.search["start"])
    configs = list(dict.fromkeys(r.config for r in runs))
    return {
        "runs": [{"job": r.benchmark, "config": r.config, "started": r.started.isoformat(),
                  **r.row} for r in runs],
        "configs": [{"config": c, "start": c == start, **config_rollup(runs, c, start)}
                    for c in configs],
    }
