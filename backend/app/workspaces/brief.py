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

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import WorkspaceMessage, WorkspaceStatus
from app.workspaces.core import (
    WorkspaceRefused,
    _event,
    llm_budget_error,
    message_out,
    now,
    search_datasets,
    total_llm_tokens,
)

DRAFTING, WAITING, SKIPPED, CONFIRMED = "drafting", "waiting_for_user", "skipped", "confirmed"
# While the agent works on its plan, its pod runs (app/workspaces/hosting.py).
POD_WANTED = (DRAFTING, WAITING)


def in_brief(ws) -> bool:
    return ws.status == WorkspaceStatus.READY.value and (ws.brief or {}).get(
        "status") in POD_WANTED


# A ready workspace has no allocation deadline. Limit pre-allocation
# inference to one planning window and one default TuningAgent context.
DRAFT_WINDOW = timedelta(minutes=15)
DRAFT_TOKENS = 128_000


def inference(ws) -> dict[str, Any] | None:
    """Shared by the owner's plan view and the proxy. No new token allowance."""
    plan = ws.brief or {}
    agent = ws.agent or {}
    if (ws.status != WorkspaceStatus.READY.value or plan.get("status") != DRAFTING
            or ws.isolated or ws.hands_off or "arena" in (ws.labels or [])
            or ws.stop_requested_at or ws.allocation_id or agent.get("hosting") != "hosted"
            or "brief" not in (agent.get("capabilities") or [])
            or not (agent.get("llm") or {}).get("metered")):
        return None
    used = total_llm_tokens(ws)
    cap = ((ws.grant or {}).get("llm") or {}).get("tokens")
    limit = DRAFT_TOKENS if cap is None else min(DRAFT_TOKENS, int(cap))
    try:
        started = datetime.fromisoformat(plan.get("started_at"))
        expires = started + DRAFT_WINDOW
    except (ValueError, TypeError, OverflowError):
        started = expires = None
    status = "available"
    moment = now()
    if (plan.get("requested_by_id") != ws.owner_id or not started
            or started.tzinfo is None or started > moment):
        status = "unauthorized"
    elif llm_budget_error(ws):
        status = "budget_exhausted"
    elif moment >= expires:
        status = "expired"
    elif used >= limit:
        status = "token_limit"
    return {"status": status, "expires_at": expires.isoformat() if expires else None,
            "tokens_used": used, "token_limit": limit}


def start(session: Session, ws, *, actor: str, requester_id: int) -> dict[str, Any]:
    if ws.status != WorkspaceStatus.READY.value:
        raise WorkspaceRefused(f"workspace is {ws.status}; Brief starts once it is ready",
                               code="state_conflict", status=409)
    if ws.agent.get("hosting") == "hosted" and requester_id != ws.owner_id:
        raise WorkspaceRefused("only the owner can request a hosted plan",
                               code="forbidden", status=403)
    current = (ws.brief or {}).get("status")
    if current in POD_WANTED:
        return ws.brief
    status = DRAFTING if "brief" in (ws.agent.get("capabilities") or []) else SKIPPED
    ws.brief = {"status": status, "requested_by_id": requester_id, "plan": "",
                "levers": dict(ws.search.get("levers") or {}),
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


def _out_of_budget(ws) -> bool:
    metered = (ws.agent.get("llm") or {}).get("metered")
    return bool(in_brief(ws) and metered and llm_budget_error(ws))


def out(session: Session, ws) -> dict[str, Any]:
    from app.workspaces import setup

    brief = dict(ws.brief or {})
    checks = setup.out(session, ws)["checks"] if ws.setup else []
    questions = []
    for m in open_questions(session, ws):
        q = message_out(m)
        q["blocking"] = bool((m.annotations or {}).get("blocking"))
        questions.append(q)
    planning = inference(ws)
    # The last answer may use the remaining budget before the plan is submitted.
    # Review stays available, but the owner cannot request cards with that grant.
    if not planning and _out_of_budget(ws):
        planning = {"status": "budget_exhausted"}
    return {
        **({"inference": planning} if planning else {}),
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
    if _out_of_budget(ws):
        raise WorkspaceRefused("planning exhausted the workspace LLM budget",
                               code="budget_exceeded", status=409)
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
