"""Brief (plan P4, S6): before any cards are held, the agent reads the ready
workspace and writes a plan; the user edits it and confirms.

    POST /brief   (person)  starts it: `drafting`, or `skipped` for a kind
                            without the `brief` capability
    PUT  /brief   (agent)   hands in the plan, the levers it asks for and its
                            search datasets: `waiting_for_user`
    GET  /brief             the plan, levers, search datasets, the setup's
                            checks, and the agent's open blocking questions
    confirm                 refused while a blocking question is open; takes
                            the plan as the user edited it

An ask may block only here (no cards are held yet); during the run it
carries a default.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import WorkspaceMessage, WorkspaceStatus
from app.workspaces.core import WorkspaceRefused, _event, message_out, now, search_datasets

DRAFTING, WAITING, SKIPPED, CONFIRMED = "drafting", "waiting_for_user", "skipped", "confirmed"
# While the agent works on its plan, its pod runs (app/workspaces/hosting.py).
POD_WANTED = (DRAFTING, WAITING)


def in_brief(ws) -> bool:
    return ws.status == WorkspaceStatus.READY.value and (ws.brief or {}).get(
        "status") in POD_WANTED


def start(session: Session, ws, *, actor: str) -> dict[str, Any]:
    if ws.status != WorkspaceStatus.READY.value:
        raise WorkspaceRefused(f"workspace is {ws.status}; Brief starts once it is ready",
                               code="state_conflict", status=409)
    current = (ws.brief or {}).get("status")
    if current in POD_WANTED:
        return ws.brief
    status = DRAFTING if "brief" in (ws.agent.get("capabilities") or []) else SKIPPED
    ws.brief = {"status": status, "plan": "", "levers": dict(ws.search.get("levers") or {}),
                "search_datasets": search_datasets(ws), "started_at": now().isoformat()}
    ws.updated_at = now()
    _event(session, ws, "brief_" + status, actor=actor)
    return ws.brief


def submit(session: Session, ws, body: dict[str, Any], *, actor: str) -> dict[str, Any]:
    if not in_brief(ws):
        raise WorkspaceRefused("the agent hands in a plan during Brief",
                               code="state_conflict", status=409)
    plan = body.get("plan")
    if not isinstance(plan, str) or not plan.strip():
        raise WorkspaceRefused("a plan is markdown text",
                               [{"path": "/plan", "message": "required"}])
    # The search datasets were chosen in Setup; the plan may use fewer of
    # them, not others (sampling its own comes later).
    allowed = search_datasets(ws)
    datasets = [str(d) for d in body.get("search_datasets") or allowed]
    if not datasets or any(d not in allowed for d in datasets):
        raise WorkspaceRefused(
            f"the plan searches on this workspace's datasets: {', '.join(allowed)}",
            [{"path": "/search_datasets", "message": "not a search dataset of this workspace"}],
            code="not_supported")
    levers = body.get("levers") or {}
    if not isinstance(levers, dict):
        raise WorkspaceRefused("levers is an object", [{"path": "/levers", "message": "invalid"}])
    ws.brief = {**ws.brief, "status": WAITING, "plan": plan,
                "levers": {k: (v if isinstance(v, dict) else {"allowed": bool(v)})
                           for k, v in levers.items()},
                "search_datasets": datasets, "submitted_at": now().isoformat()}
    ws.updated_at = now()
    _event(session, ws, "brief_submitted", actor=actor)
    return ws.brief


def open_questions(session: Session, ws) -> list[WorkspaceMessage]:
    return list(session.scalars(select(WorkspaceMessage).where(
        WorkspaceMessage.workspace_id == ws.id, WorkspaceMessage.kind == "ask",
        WorkspaceMessage.status == "open").order_by(WorkspaceMessage.id)))


def blocking_open(session: Session, ws) -> list[WorkspaceMessage]:
    return [m for m in open_questions(session, ws) if (m.annotations or {}).get("blocking")]


def out(session: Session, ws) -> dict[str, Any]:
    from app.workspaces import setup

    brief = dict(ws.brief or {})
    checks = setup.out(session, ws)["checks"] if ws.setup else []
    questions = []
    for m in open_questions(session, ws):
        q = message_out(m)
        q["blocking"] = bool((m.annotations or {}).get("blocking"))
        questions.append(q)
    return {
        "status": brief.get("status") or ("confirmed" if ws.status not in (
            WorkspaceStatus.DRAFT.value, WorkspaceStatus.READY.value) else "not_started"),
        "plan": brief.get("plan") or "",
        "levers": brief.get("levers") or dict((ws.search or {}).get("levers") or {}),
        "search_datasets": brief.get("search_datasets") or ["validation"],
        "questions": questions,
        "checks": checks,
    }


def confirm(session: Session, ws, body: dict[str, Any], *, actor: str) -> None:
    """Before the allocation is asked for: no blocking question open; the
    plan as the user edited it, and the levers it settles, kept."""
    blocking = blocking_open(session, ws)
    if blocking:
        raise WorkspaceRefused(
            "the agent has a question that waits for an answer",
            [{"path": f"/messages/{m.id}", "message": m.text[:200]} for m in blocking],
            code="question_open", status=409)
    plan = body.get("plan")
    if ws.brief:
        ws.brief = {**ws.brief, "status": CONFIRMED,
                    **({"plan": plan} if isinstance(plan, str) else {}),
                    "confirmed_at": now().isoformat(), "confirmed_by": actor}
        levers = ws.brief.get("levers")
        if levers:
            ws.search = {**ws.search, "levers": levers}
        # The search datasets are fixed here, as the plan has them.
        chosen = [d for d in ws.brief.get("search_datasets") or [] if d in search_datasets(ws)]
        if chosen:
            ws.search = {**ws.search, "search_datasets": chosen}
    elif isinstance(plan, str):
        ws.brief = {"status": CONFIRMED, "plan": plan, "confirmed_at": now().isoformat(),
                    "confirmed_by": actor}
