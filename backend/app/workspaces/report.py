"""A workspace's report (plan P5): the run as one Markdown page, made from
the ledger alone, so any agent's run reads the same way. The summary links
to it; a report plugin may make a richer one (`Plugin.workspace_report`).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Event, Workspace
from app.objective import sort_key
from app.workspaces import core

# The events a reader of the run wants on its timeline.
_TIMELINE = {f"workspace_{k}" for k in (
    "created", "setup_done", "confirmed", "running", "paused", "resumed", "declared",
    "final_check_started", "final_check_passed", "final_check_failed", "stop_requested",
    "stopped",
)}


def _pct(value: Any) -> str:
    return f"{value * 100:+.1f}%" if isinstance(value, (int, float)) else "–"


def _gain(row: dict) -> str:
    if row.get("gain") is None:
        return "gain unavailable" + (f" ({row['reason']})" if row.get("reason") else "")
    return f"{_pct(row['gain'])} vs. the start"


def _cv(value: Any, runs: int) -> str:
    """A spread needs two runs to mean anything."""
    return _pct(value).lstrip("+") if runs and runs > 1 else "–"


def _runs(n: int) -> str:
    return f"{n} run" if n == 1 else f"{n} runs"


def _final_measured(session: Session, ws: Workspace, check: dict[str, Any],
                    metric: str) -> str:
    """What the final check itself measured, on the final benchmark."""
    from app.db.models import Job

    job = session.get(Job, int(check["job"])) if str(check.get("job") or "").isdigit() else None
    result = core._measured(session, job) if job is not None else None
    value = (
        core._judgement(core.target_document(session, ws), job, result)["value"]
        if result is not None
        else None
    )
    return f" It measured {metric} {_num(value)} on `{job.benchmark_slug}`." \
        if isinstance(value, (int, float)) else ""


def _num(value: Any) -> str:
    if not isinstance(value, (int, float)):
        return "–"
    return f"{value:,.0f}" if abs(value) >= 100 else f"{value:.3g}"


def markdown(session: Session, ws: Workspace) -> str:
    s = core.summary(session, ws)
    doc = core.target_document(session, ws)
    objective = doc.get("objective") or {}
    lines = [f"# {ws.name or f'Workspace {ws.id}'}", ""]
    lines += [
        f"- **Model:** {(doc.get('model') or {}).get('hf_id', '')} on "
        f"{doc.get('card_type', '')}",
        f"- **Objective:** {objective.get('metric')} ({objective.get('direction')}), on "
        f"benchmark `{(doc.get('benchmark') or {}).get('id')}` "
        f"(hash {(doc.get('benchmark') or {}).get('benchmark_hash')})",
        f"- **Status:** {s['status']}" + (f", {s['outcome']}" if s.get("outcome") else ""),
        f"- **Used:** {s['usage']['hours']} h, {s['usage']['card_hours']} card-hours, "
        f"{s['usage']['llm_tokens']:,} LLM tokens",
        f"- **Agent:** {ws.agent.get('kind')} {ws.agent.get('version') or ''}".rstrip(),
    ]
    if core.held_out(ws):
        benchmarks = ws.search.get("benchmarks") or {}
        searched = ", ".join(f"dataset {d} (`{(benchmarks.get(d) or {}).get('id')}`)"
                             for d in core.search_datasets(ws))
        lines.append(f"- **Searched on:** {searched}; the validation dataset "
                     f"{doc.get('validation_dataset')} was held out for the final check")
    lines += [
        "",
        "## Outcome",
        "",
    ]
    start = s["start"] or {}
    rows = [r for r in core.results(session, ws) if r["runs"]]
    main = core.search_datasets(ws)[0]
    if s["final"]:
        f = s["final"]
        check = f.get("final_check") or {}
        on = (" on the held-out validation dataset, measured beside the start; "
              f"{_pct(f.get('search_gain'))} on the search dataset"
              if "search_gain" in f else "")
        lines.append(f"Final result: config {f['config']}, {_gain(f)}{on} "
                     f"({_runs(f['runs'])}, CV {_cv(f.get('cv'), f['runs'])}). "
                     f"Its final check {check.get('status', 'did not run')}."
                     + _final_measured(session, ws, check, objective.get("metric") or ""))
        for p in check.get("problems") or []:
            lines.append(f"- {p.get('message')}")
    elif s["best"]:
        b = s["best"]
        lines.append(f"No final result. The best {'declared' if s['best_declared'] else 'measured'}"
                     f" was config {b['config']}, mean {_num(b.get('mean'))}, "
                     f"{_gain(b)} ({_runs(b['runs'])}).")
    elif not rows:
        lines.append("Nothing was measured.")
    elif any(r["dataset"] == main and r["feasible"] for r in rows):
        lines.append("No final result. The measured configurations used different benchmarks.")
    else:
        lines.append("No final result. No configuration qualified on the main search dataset.")
    if start.get("runs"):
        lines += ["", f"The start, config {start['config']}, measured "
                  f"{_num(start.get('mean'))} over {_runs(start['runs'])} "
                  f"(CV {_cv(start.get('cv'), start['runs'])}).", ""]
    else:
        lines += ["", f"Start config {start.get('config')} has no measurement on {main}.", ""]

    # Keep each comparison group together and put the main start's group first.
    start_hash = next((r["benchmark_hash"] for r in rows if r["id"] == start.get("result")), None)
    rows.sort(key=lambda r: (
        r["dataset"] != main, r["dataset"], r["benchmark_hash"] != start_hash,
        r["benchmark_hash"],
        sort_key((r["objective"] or {}).get("mean") if r["feasible"] else None, objective),
    ))
    lines += [
        "## Configs measured", "",
        "| Config | Runs | Mean | Gain | CV | Feasible | Declared | Dataset | Benchmark hash |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        o = r.get("objective") or {}
        lines.append(f"| {r['config']['id']} | {r['runs']} | {_num(o.get('mean'))} | "
                     f"{_pct(o.get('gain'))} | {_cv(o.get('cv'), r['runs'])} | "
                     f"{'yes' if r['feasible'] else 'no'} | {r['declared'] or ''} | "
                     f"{r['dataset']} | {r['benchmark_hash'] or '–'} |")
    lines += ["", "## Directions", ""]
    for t in s["tried"]:
        n = t["configs"]
        lines.append(f"- {t['direction']}: {n} config{'' if n == 1 else 's'}, best "
                     f"{_pct(t['best_gain'])}")
    if s["untried"]:
        lines.append(f"- Not tried: {', '.join(s['untried'])}")
    plan = (ws.brief or {}).get("plan")
    if plan:
        lines += ["", "## The plan as confirmed", "", plan.strip()]
    events = session.scalars(select(Event).where(Event.workspace_id == ws.id)
                             .order_by(Event.id)).all()
    shown = [e for e in events if e.kind in _TIMELINE]
    if shown:
        lines += ["", "## Timeline", ""]
        for e in shown:
            at = e.ts.strftime("%Y-%m-%d %H:%M UTC") if e.ts else ""
            lines.append(f"- {at} {e.kind.removeprefix('workspace_')} ({e.actor})")
    return "\n".join(lines) + "\n"
