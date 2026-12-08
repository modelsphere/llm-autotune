"""Which two entries of a track a report and a catalog entry compare.

One rule, read by the track page (the catalog export it opens), the agent
API's track document and whatever writes the report, so the report a catalog
export looks for is the one that was written:

- the baseline is the entry an admin confirmed, else the newest entry marked
  as the baseline, else the newest whose name starts with "baseline" (or
  基线), preferring one measured under the track's current benchmark;
- the optimized entry is the board's best-ranked entry that is not the
  baseline. When nothing besides the baseline ranks, it is the best-scoring
  passed entry measured under the current benchmark, and the reason says it
  did not rank.

Works on the rows `board.rank` returns.
"""

from __future__ import annotations

import re
from typing import Any

_BASELINE_NAME = re.compile(r"^\s*(baseline\b|基线)", re.IGNORECASE)
_LOWER_IS_BETTER = ("ttft", "tpot", "itl", "e2e", "latency")


def named_baseline(name: str) -> bool:
    return bool(_BASELINE_NAME.match(name or ""))


def _newest(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return max(rows, key=lambda r: r["measurement_id"])


def pair_of(rows: list[dict[str, Any]], ranking_metric: str = "") -> dict[str, Any]:
    """`{baseline_run_id, optimized_run_id, baseline_why, optimized_why}`;
    a run id is None when the track has no such entry, and its why says so."""
    out: dict[str, Any] = {
        "baseline_run_id": None, "optimized_run_id": None,
        "baseline_why": "", "optimized_why": "",
    }
    measured = [r for r in rows if r.get("run_id")]
    base = next((r for r in measured if r.get("is_reference")), None)
    if base is not None:
        out["baseline_why"] = "the track's confirmed baseline"
    else:
        marked = [r for r in measured if r.get("is_baseline")]
        named = marked or [r for r in measured if named_baseline(r.get("name", ""))]
        current = [r for r in named if not r.get("stale_benchmark")]
        if current or named:
            base = _newest(current or named)
            how = "marked" if marked else "named"
            out["baseline_why"] = f"the newest entry {how} as the baseline" + (
                "" if current else " (measured under an earlier benchmark)"
            )
        else:
            out["baseline_why"] = (
                "no confirmed baseline, and no entry whose name starts with \"baseline\""
            )
    if base is not None:
        out["baseline_run_id"] = base["run_id"]

    others = [
        r for r in measured
        if r["run_id"] != out["baseline_run_id"] and not r.get("is_baseline")
        and not named_baseline(r.get("name", ""))
    ]
    ranked = sorted((r for r in others if r.get("rank")), key=lambda r: r["rank"])
    if ranked:
        best = ranked[0]
        out["optimized_why"] = f"the board's best entry besides the baseline (#{best['rank']})"
    else:
        lower = any(ranking_metric.split(".")[-1].startswith(p) for p in _LOWER_IS_BETTER)
        scored = [
            r for r in others
            if r.get("passed") and not r.get("stale_benchmark") and r.get("value") is not None
        ]
        if not scored:
            out["optimized_why"] = "no measured entry besides the baseline passed"
            return out
        best = sorted(scored, key=lambda r: r["value"], reverse=not lower)[0]
        out["optimized_why"] = (
            "the best-scoring passed entry; none besides the baseline ranks"
            + (f" ({best['unranked_reason']})" if best.get("unranked_reason") else "")
        )
    out["optimized_run_id"] = best["run_id"]
    return out
