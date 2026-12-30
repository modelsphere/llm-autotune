"""Arena REST API mounted at `/api/v1/arena/...`."""

from __future__ import annotations

from typing import Any

from app.plugin_api import (
    AgentKindRow,
    ApiError,
    ConfigRecord,
    LlmEndpoint,
    Principal,
    User,
    UserRole,
    Workspace,
    WorkspaceStatus,
    arena_settings,
    contestant_access,
    export_agent,
    get_async_session,
    get_principal,
    now,
    record_event,
    registered_params,
    require_admin_principal,
    stop_workspace,
    workspace_final_measurement,
)
from autotune_hub.public import find_track, handoff_to_track, revision_numbers
from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from autotune_arena import api_helpers as h
from autotune_arena import api_tracks, scoring, sync
from autotune_arena.models import (
    TERMINAL_ARENA_RUN_STATES,
    AgentCheckStatus,
    ArenaAgentCheck,
    ArenaEnrollment,
    ArenaRun,
    ArenaRunStatus,
    ArenaTournament,
    ArenaTrackSlot,
    EnrollmentStatus,
    TournamentStatus,
    TrackSlotStatus,
)

router = APIRouter(prefix="/v1/arena", tags=["Arena"])
router.include_router(api_tracks.router)


def _cancel_attempt(session: Session, run: ArenaRun, actor: str) -> bool:
    if run.workspace_id:
        ws = session.get(Workspace, run.workspace_id, with_for_update=True)
        # Core finishes at the end of a tick. Arena collects that result at the
        # start of the next tick, even if the owner withdraws in between.
        if ws is not None:
            if ws.status in (WorkspaceStatus.STOPPING.value, WorkspaceStatus.STOPPED.value):
                return False
            stop_workspace(session, ws, by=actor, reason="user")
    run.status = ArenaRunStatus.CANCELLED.value
    run.error = ""
    run.finished_at = now()
    return True


def _cancel_pending(session: Session, enrollment_id: int, actor: str) -> None:
    for run in session.scalars(
        select(ArenaRun).where(
            ArenaRun.enrollment_id == enrollment_id,
            ArenaRun.status.in_([ArenaRunStatus.SCHEDULED.value, ArenaRunStatus.RUNNING.value]),
        ).order_by(ArenaRun.id).with_for_update()
    ):
        _cancel_attempt(session, run, actor)


# -- Hosted agent verification ----------------------------------------------------


def _check_phase():
    # A running check owns a Workspace, but may still be waiting for placement.
    return case(
        (ArenaAgentCheck.status != AgentCheckStatus.RUNNING.value, None),
        (Workspace.status == "waiting", "waitingForNode"),
        ((Workspace.status == "running") & Workspace.last_heartbeat.is_(None), "waitingForAgent"),
        (Workspace.status == "stopping", "finishing"),
    )


@router.get("/agents/checks", summary="Latest check and prior acceptance by hosted agent version")
@contestant_access
async def agent_check_statuses(
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    # Keep history and diagnostics behind the version-specific owner check.
    check = ArenaAgentCheck
    latest = (
        select(
            func.max(check.id).label("latest"),
            func.max(case((check.status == "passed", check.id), else_=0)).label("passed"),
        )
        .join(
            AgentKindRow,
            (AgentKindRow.kind == check.agent_kind) & (AgentKindRow.version == check.agent_version),
        )
        .where(AgentKindRow.hosting == "hosted")
        .group_by(check.agent_kind, check.agent_version)
    )
    if principal.user.role != UserRole.ADMIN.value:
        latest = latest.where(AgentKindRow.owner_id == principal.user.id)
    grouped = latest.subquery()
    rows = await db.execute(
        select(check.agent_kind, check.agent_version, check.status, grouped.c.passed,
               _check_phase())
        .join(grouped, grouped.c.latest == check.id)
        .outerjoin(Workspace, Workspace.id == check.workspace_id)
    )
    return {
        "items": {
            f"{kind}@{version}": {"status": status, "verified": bool(passed),
                                  **({"phase": phase} if phase else {})}
            for kind, version, status, passed, phase in rows
        }
    }


@router.post(
    "/agents/{kind}/{version}/check",
    status_code=202,
    summary="Run a CPU-only agent check on a tournament’s resources",
)
@contestant_access
async def trigger_agent_check(
    kind: str,
    version: str,
    tournament: str | None = Query(default=None, max_length=63),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    if principal.is_agent:
        raise ApiError(403, "forbidden", "workspace tokens cannot trigger smoke checks")

    def _create(session: Session) -> int:
        row = session.scalars(
            select(AgentKindRow).where(AgentKindRow.kind == kind, AgentKindRow.version == version)
        ).first()
        if row is None:
            raise ApiError(404, "not_found", f"no agent kind {kind}@{version}")
        h.require_owner_or_admin(principal, row.owner_id, f"agent {kind}@{version}")
        h.require_candidate(row)
        try:
            registered_params(row, {})
        except ValueError as exc:
            raise ApiError(422, "invalid", "smoke checks require valid parameter defaults") from exc
        owner_id = row.owner_id or principal.user.id
        session.scalar(select(User.id).where(User.id == owner_id).with_for_update())
        pending = session.scalar(
            select(ArenaAgentCheck.id)
            .join(
                AgentKindRow,
                (AgentKindRow.kind == ArenaAgentCheck.agent_kind)
                & (AgentKindRow.version == ArenaAgentCheck.agent_version),
            )
            .where(
                AgentKindRow.owner_id == owner_id,
                ArenaAgentCheck.status.in_(["queued", "running"]),
            )
        )
        if pending is not None:
            raise ApiError(429, "quota_exceeded", "another check is queued or running")
        if not tournament:
            raise ApiError(422, "invalid", "select a tournament for this check")
        target = h.tournament_or_404(session, tournament)
        if target.status != TournamentStatus.OPEN.value and not (
            principal.user.role == UserRole.ADMIN.value
            and target.status == TournamentStatus.DRAFT.value
        ):
            raise ApiError(409, "state_conflict", "the tournament is not accepting checks")
        try:
            from autotune_arena.controller import smoke_placement

            smoke_placement(session, target)
        except ValueError as exc:
            raise ApiError(422, "invalid", str(exc)) from exc
        chk = ArenaAgentCheck(
            tournament_slug=target.slug,
            agent_kind=kind,
            agent_version=version,
            status=AgentCheckStatus.QUEUED.value,
            triggered_by=principal.actor,
            created_at=now(),
        )
        session.add(chk)
        session.flush()
        record_event(
            session,
            "arena_agent_check_queued",
            plugin="arena",
            actor=principal.actor,
            payload={"check_id": chk.id, "agent": f"{kind}@{version}", "tournament": target.slug},
        )
        return chk.id

    chk_id = await db.run_sync(_create)
    await db.commit()
    return await db.run_sync(lambda s: h.check_out(s.get(ArenaAgentCheck, chk_id)))


@router.post(
    "/agents/{kind}/{version}/checks/{check_id}/cancel",
    summary="Cancel a queued or running CPU check for this agent version",
)
@contestant_access
async def cancel_agent_check(
    kind: str,
    version: str,
    check_id: int,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    if principal.is_agent:
        raise ApiError(403, "forbidden", "workspace tokens cannot cancel smoke checks")

    def _cancel(session: Session):
        agent = session.scalar(
            select(AgentKindRow).where(AgentKindRow.kind == kind, AgentKindRow.version == version)
        )
        if not agent:
            raise ApiError(404, "not_found", "unknown agent")
        h.require_owner_or_admin(principal, agent.owner_id, f"agent {kind}@{version}")
        check = session.get(ArenaAgentCheck, check_id)
        if not check or (check.agent_kind, check.agent_version) != (kind, version):
            raise ApiError(404, "not_found", "unknown check for this agent version")
        if check.status not in (AgentCheckStatus.QUEUED.value, AgentCheckStatus.RUNNING.value):
            raise ApiError(409, "state_conflict", "only pending checks can be cancelled")
        if (check.status == AgentCheckStatus.RUNNING.value) != (check.workspace_id is not None):
            raise ApiError(409, "state_conflict", "inconsistent check workspace")
        # The worker may already hold the Workspace while finishing its tick.
        # Take locks in the same order, then claim this exact check and binding.
        ws = None
        if check.workspace_id is not None:
            ws = session.get(Workspace, check.workspace_id, with_for_update=True)
            if (
                not ws or ws.owner_id != agent.owner_id or not ws.isolated or not ws.hands_off
                or (ws.agent or {}).get("hosting") != "hosted"
                or (ws.agent or {}).get("kind") != kind
                or (ws.agent or {}).get("version") != version
                or (ws.annotations or {}).get("arena_agent_check_id") != check.id
                or "arena_run_id" in (ws.annotations or {})
                or (ws.grant or {}).get("cards_per_node") != 0
                or session.scalar(select(ArenaRun.id).where(ArenaRun.workspace_id == ws.id))
            ):
                raise ApiError(409, "state_conflict", "cannot verify the CPU check workspace")
        if not h.transition_check(session, check, AgentCheckStatus.CANCELLED):
            raise ApiError(409, "state_conflict", "check changed, refresh before cancelling")
        if ws is not None:
            stop_workspace(session, ws, by=principal.actor, reason="user")
        check.error = ""
        check.finished_at = now()
        record_event(
            session, "arena_agent_check_cancelled", plugin="arena", actor=principal.actor,
            payload={"check_id": check.id, "agent": f"{kind}@{version}",
                     "workspace_id": check.workspace_id, "tournament": check.tournament_slug},
        )
        return h.check_out(check)

    result = await db.run_sync(_cancel)
    await db.commit()
    return result


@router.get("/agents/{kind}/{version}/checks", summary="List contract smoke-check history")
@contestant_access
async def list_agent_checks(
    kind: str,
    version: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        agent = session.scalar(
            select(AgentKindRow).where(AgentKindRow.kind == kind, AgentKindRow.version == version)
        )
        if not agent:
            raise ApiError(404, "not_found", "unknown agent")
        h.require_owner_or_admin(principal, agent.owner_id, f"agent {kind}@{version}")
        rows = list(
            session.execute(
                select(ArenaAgentCheck, _check_phase())
                .outerjoin(Workspace, Workspace.id == ArenaAgentCheck.workspace_id)
                .where(
                    ArenaAgentCheck.agent_kind == kind,
                    ArenaAgentCheck.agent_version == version,
                )
                .order_by(ArenaAgentCheck.id.desc())
            ).all()
        )
        return {
            "agent": f"{kind}@{version}",
            "verified": any(r.status == AgentCheckStatus.PASSED.value for r, _ in rows),
            "items": [{**h.check_out(r), **({"phase": phase} if phase else {})}
                      for r, phase in rows],
        }

    return await db.run_sync(_list)


# -- Tournaments CRUD & Lifecycle ------------------------------------------------------


@router.get("/tournaments", summary="List Arena Tournaments")
@contestant_access
async def list_tournaments(
    status: str | None = None,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        q = select(ArenaTournament).order_by(ArenaTournament.id.desc())
        if status:
            q = q.where(ArenaTournament.status == status)
        rows = list(session.scalars(q).all())
        return {"items": [h.tournament_out(session, t) for t in rows]}

    return await db.run_sync(_list)


@router.post("/tournaments", status_code=201, summary="Create an Arena Tournament")
async def create_tournament(
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    slug = str(body.get("slug") or "").strip()
    name = str(body.get("name") or "").strip()
    if not slug or not h.SLUG_RE.match(slug):
        raise ApiError(
            422,
            "invalid",
            "slug must be lowercase alphanumeric/hyphens (2-63 chars)",
            [{"path": "/slug", "message": "invalid"}],
        )
    if not name:
        raise ApiError(
            422, "invalid", "name is required", [{"path": "/name", "message": "required"}]
        )
    h.validate_settings(body)
    pin_policy = body.get("pin_sync_policy", "auto_rejudge")
    sc_cfg = h.validate_scoring(body.get("scoring"))
    budget = h.default_budget(body.get("budget"))
    rules = h.default_rules(body.get("rules"))

    def _create(session: Session) -> int:
        if session.scalars(select(ArenaTournament).where(ArenaTournament.slug == slug)).first():
            raise ApiError(409, "conflict", f"tournament slug {slug!r} already exists")
        if (
            budget.get("llm_endpoint_id")
            and session.get(LlmEndpoint, budget["llm_endpoint_id"]) is None
        ):
            raise ApiError(422, "invalid", f"no LLM endpoint {budget['llm_endpoint_id']}")
        pool_id, pinned_node_ids = h.resolve_arena_placement(
            session,
            pool_ref=body.get("pool_id") if body.get("pool_id") is not None else body.get("pool"),
            node_refs=body.get("pinned_node_ids") or body.get("nodes"),
        )
        defaults = arena_settings(session)
        schedule = h.default_schedule({
            "max_concurrent_runs": defaults["default_max_concurrent_runs"],
            "max_concurrent_per_agent": defaults["default_max_concurrent_per_agent"],
            **(body.get("schedule") or {}),
        })
        t = ArenaTournament(
            slug=slug,
            name=name[:128],
            description=str(body.get("description") or ""),
            status=TournamentStatus.DRAFT.value,
            budget=budget,
            rules=rules,
            schedule=schedule,
            scoring=sc_cfg,
            pin_sync_policy=pin_policy,
            pool_id=pool_id,
            pinned_node_ids=pinned_node_ids,
            created_by=principal.actor,
            created_at=now(),
        )
        h.validate_llm_budget(session, t)
        session.add(t)
        session.flush()
        record_event(
            session,
            "arena_tournament_created",
            plugin="arena",
            actor=principal.actor,
            payload={"tournament": t.slug},
        )
        return t.id

    tid = await db.run_sync(_create)
    await db.commit()
    return await db.run_sync(
        lambda s: h.tournament_out(s, s.get(ArenaTournament, tid), include_slots=True)
    )


@router.get("/tournaments/{slug}", summary="Get Tournament details and pinned Track slots")
@contestant_access
async def get_tournament(
    slug: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    return await db.run_sync(
        lambda s: h.tournament_out(s, h.tournament_or_404(s, slug), include_slots=True)
    )


@router.patch("/tournaments/{slug}", summary="Update Tournament config, budget, schedule or pool")
async def update_tournament(
    slug: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _update(session: Session) -> int:
        t = h.tournament_or_404(session, slug, write=True)
        h.validate_settings(body, t)
        if "name" in body and body["name"]:
            t.name = str(body["name"]).strip()[:128]
        if "description" in body and body["description"] is not None:
            t.description = str(body["description"])
        if isinstance(body.get("budget"), dict):
            base = dict(t.budget or {})
            if "max_gpus" in body["budget"] and "cards_per_node" not in body["budget"]:
                base.pop("cards_per_node", None)
            budget = h.default_budget({**base, **body["budget"]})
            endpoint = budget["llm_endpoint_id"]
            if endpoint and not session.get(LlmEndpoint, endpoint):
                raise ApiError(422, "invalid", f"no LLM endpoint {endpoint}")
            t.budget = budget
            if any(budget[key] != base.get(key) for key in (
                "llm_cost_usd", "llm_mode", "llm_endpoint_id"
            )):
                h.validate_llm_budget(session, t)
        if isinstance(body.get("rules"), dict):
            t.rules = h.default_rules({**(t.rules or {}), **body["rules"]})
        if isinstance(body.get("schedule"), dict):
            t.schedule = h.default_schedule({**(t.schedule or {}), **body["schedule"]})
        if "scoring" in body and body.get("scoring_preview_id"):
            _publish_scoring(session, t, body["scoring"], body["scoring_preview_id"], principal)
        elif "scoring" in body:
            if t.scoring_version == 1:
                raise ApiError(
                    409, "preview_required", "Review the ranking change before upgrading"
                )
            if not isinstance(body["scoring"], dict):
                raise ApiError(422, "invalid", "scoring must be an object")
            cfg = h.validate_scoring({**(t.scoring or {}), **body["scoring"]})
            if cfg != t.scoring and session.scalar(
                select(ArenaRun.id).where(ArenaRun.tournament_id == t.id).limit(1)
            ):
                raise ApiError(409, "preview_required", "Review the ranking change before applying")
            t.scoring = cfg
        if "pin_sync_policy" in body:
            t.pin_sync_policy = body["pin_sync_policy"]
        if any(k in body for k in ("pool_id", "pool", "pinned_node_ids", "nodes")):
            pool_ref = (
                body.get("pool_id")
                if "pool_id" in body
                else body.get("pool")
                if "pool" in body
                else t.pool_id
            )
            node_refs = (
                body.get("pinned_node_ids")
                if "pinned_node_ids" in body
                else body.get("nodes")
                if "nodes" in body
                else t.pinned_node_ids
            )
            t.pool_id, t.pinned_node_ids = h.resolve_arena_placement(
                session, pool_ref=pool_ref, node_refs=node_refs
            )
            # A new parent restriction must also contain every existing explicit slot pin.
            for slot in session.scalars(
                select(ArenaTrackSlot).where(ArenaTrackSlot.tournament_id == t.id)
            ):
                h.resolve_arena_placement(
                    session,
                    pool_ref=slot.pool_id,
                    node_refs=slot.pinned_node_ids,
                    parent_pool_id=t.pool_id,
                    parent_node_ids=t.pinned_node_ids,
                )
        if any(k in body for k in ("budget", "pool", "pool_id", "nodes", "pinned_node_ids")):

            for slot in session.scalars(select(ArenaTrackSlot).where(
                ArenaTrackSlot.tournament_id == t.id, ArenaTrackSlot.status != "removed"
            )):
                track = sync.slot_track(session, slot)
                if track is not None:
                    h.run_placement(session, t, slot, track, require_pool=False)
        h.touch(t)
        return t.id

    tid = await db.run_sync(_update)
    await db.commit()
    return await db.run_sync(
        lambda s: h.tournament_out(s, s.get(ArenaTournament, tid), include_slots=True)
    )


async def _transition_tournament(
    slug: str, target_status: str, db: AsyncSession, principal: Principal
) -> dict[str, Any]:
    def _do(session: Session) -> int:
        t = h.tournament_or_404(session, slug, write=True)
        if target_status == TournamentStatus.ARCHIVED.value:
            initializing = session.scalars(select(ArenaTrackSlot).where(
                ArenaTrackSlot.tournament_id == t.id,
                ArenaTrackSlot.status == TrackSlotStatus.INITIALIZING.value,
            ).order_by(ArenaTrackSlot.id).with_for_update()).all()
            unfinished = session.scalars(select(ArenaRun).where(
                ArenaRun.tournament_id == t.id,
                ArenaRun.status.not_in(TERMINAL_ARENA_RUN_STATES),
            ).order_by(ArenaRun.id).with_for_update()).all()
            if any(r.status != ArenaRunStatus.SCHEDULED.value or r.workspace_id
                   for r in unfinished):
                raise ApiError(409, "archive_pending",
                               "Wait for results or cancel active runs before archiving.")
            # An unfinished Hub reference belongs to the shared Track.
            # Retire the local binding only. Hub may still finish independently.
            for slot in initializing:
                slot.status = TrackSlotStatus.RETIRED.value
            for run in unfinished:
                _cancel_attempt(session, run, principal.actor)
        t.status = target_status
        h.touch(t)
        record_event(
            session,
            f"arena_tournament_{target_status}",
            plugin="arena",
            actor=principal.actor,
            payload={"tournament": t.slug},
        )
        return t.id

    tid = await db.run_sync(_do)
    await db.commit()
    return await db.run_sync(
        lambda s: h.tournament_out(s, s.get(ArenaTournament, tid), include_slots=True)
    )


@router.post("/tournaments/{slug}/open", summary="Open Tournament for enrollments & runs")
async def open_tournament(
    slug: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    return await _transition_tournament(slug, TournamentStatus.OPEN.value, db, principal)


@router.post("/tournaments/{slug}/pause", summary="Pause Tournament scheduling")
async def pause_tournament(
    slug: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    return await _transition_tournament(slug, TournamentStatus.PAUSED.value, db, principal)


@router.post("/tournaments/{slug}/close", summary="Close Tournament to new enrollments")
async def close_tournament(
    slug: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    return await _transition_tournament(slug, TournamentStatus.CLOSED.value, db, principal)


@router.post("/tournaments/{slug}/archive", summary="Archive Tournament")
async def archive_tournament(
    slug: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    return await _transition_tournament(slug, TournamentStatus.ARCHIVED.value, db, principal)


# -- Enrollments -----------------------------------------------------------------------


@router.get("/tournaments/{slug}/enrollments", summary="List enrolled agents in a Tournament")
@contestant_access
async def list_enrollments(
    slug: str,
    status: str | None = None,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        t = h.tournament_or_404(session, slug)
        q = (
            select(ArenaEnrollment)
            .where(ArenaEnrollment.tournament_id == t.id)
            .order_by(ArenaEnrollment.id)
        )
        if status:
            q = q.where(ArenaEnrollment.status == status)
        items = []
        for e in session.scalars(q):
            item = h.enrollment_out(e)
            if e.owner_id != principal.user.id and principal.user.role != UserRole.ADMIN.value:
                item.update(params={}, byo_llm_endpoint_id=None)
            items.append(item)
        return {"items": items}

    return await db.run_sync(_list)


@router.get("/tournaments/{slug}/enrollments/{enrollment_id}/export")
@contestant_access
async def export_enrollment(slug: str, enrollment_id: int,
                            db: AsyncSession = Depends(get_async_session),
                            principal: Principal = Depends(get_principal)):
    def _export(session: Session):
        t = h.tournament_or_404(session, slug)
        e = session.get(ArenaEnrollment, enrollment_id)
        if e is None or e.tournament_id != t.id:
            raise ApiError(404, "not_found", "no such enrollment")
        h.require_owner_or_admin(principal, e.owner_id, "enrollment")
        agent = session.scalar(select(AgentKindRow).filter_by(
            kind=e.agent_kind, version=e.agent_version))
        if agent is None:
            raise ApiError(404, "not_found", "agent version missing")
        try:
            return export_agent(agent, e.params or {})
        except ValueError as exc:
            raise ApiError(422, "invalid_agent", str(exc)) from exc

    return await db.run_sync(_export)


@router.post(
    "/tournaments/{slug}/enrollments", status_code=201, summary="Enroll an AgentKind@version"
)
@contestant_access
async def enroll_agent(
    slug: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    """Keep other versions active unless supersede_previous is explicitly true.

    For replacement, send the latest active entry's id as supersedes_id to
    guard against changes. A stale target returns 409 without changing any entry.
    """
    if principal.is_agent:
        raise ApiError(403, "forbidden", "workspace tokens cannot enroll agents")
    kind = str(body.get("agent_kind") or body.get("kind") or "").strip()
    version = str(body.get("agent_version") or body.get("version") or "").strip()
    if not kind or not version:
        raise ApiError(422, "invalid", "agent_kind and agent_version are required")

    def _enroll(session: Session) -> tuple[int, int]:
        t = h.tournament_or_404(session, slug, write=True)
        if t.status != TournamentStatus.OPEN.value:
            raise ApiError(409, "state_conflict", f"cannot enroll while tournament is {t.status}")
        ag = session.scalars(
            select(AgentKindRow).where(AgentKindRow.kind == kind, AgentKindRow.version == version)
        ).first()
        if ag is None:
            raise ApiError(404, "not_found", f"agent kind {kind}@{version} is not registered")
        if (ag.status or "active") != "active":
            raise ApiError(409, "state_conflict", f"agent {kind}@{version} is {ag.status}")
        h.require_owner_or_admin(principal, ag.owner_id, f"agent {kind}@{version}")

        h.require_candidate(ag)
        try:
            params = registered_params(ag, body.get("params", {}))
        except ValueError as exc:
            raise ApiError(422, "invalid", str(exc)) from exc
        session.scalar(
            select(User.id).where(User.id == (ag.owner_id or principal.user.id)).with_for_update()
        )
        if not h.has_passed_smoke_check(session, kind, version):
            raise ApiError(
                409,
                "verification_required",
                f"agent {kind}@{version} has not passed its contract smoke check yet "
                f"(POST /api/v1/arena/agents/{kind}/{version}/check?tournament={slug})",
            )

        dup = session.scalars(
            select(ArenaEnrollment).where(
                ArenaEnrollment.tournament_id == t.id,
                ArenaEnrollment.agent_kind == kind,
                ArenaEnrollment.agent_version == version,
            )
        ).first()
        if dup is not None:
            raise ApiError(409, "conflict", f"{kind}@{version} is already enrolled in {slug}")

        supersedes_id = None
        replace = body.get("supersede_previous", False)
        if type(replace) is not bool:
            raise ApiError(422, "invalid", "supersede_previous must be a boolean")
        expected_id = body.get("supersedes_id")
        if expected_id is not None:
            if not replace:
                raise ApiError(422, "invalid", "supersedes_id requires supersede_previous=true")
            if type(expected_id) is not int or expected_id < 1:
                raise ApiError(422, "invalid", "supersedes_id must be a positive integer")
        if replace:
            prev = session.scalars(
                select(ArenaEnrollment)
                .where(
                    ArenaEnrollment.tournament_id == t.id,
                    ArenaEnrollment.agent_kind == kind,
                    ArenaEnrollment.status == EnrollmentStatus.ACTIVE.value,
                )
                .order_by(ArenaEnrollment.id.desc())
                .limit(1)
            ).first()
            if "supersedes_id" in body and expected_id != (prev.id if prev else None):
                raise ApiError(409, "state_conflict", "the previous version has changed")
            if prev is not None:
                h.require_owner_or_admin(principal, prev.owner_id, "previous enrollment")
                _cancel_pending(session, prev.id, principal.actor)
                prev.status = EnrollmentStatus.SUPERSEDED.value
                h.touch(prev)
                supersedes_id = prev.id

        h.check_enrollment_quota(session, t.id, ag.owner_id or principal.user.id)
        byo_ep = body.get("byo_llm_endpoint_id")
        if byo_ep is not None and principal.user.role != UserRole.ADMIN.value:
            raise ApiError(403, "forbidden", "only administrators can bind a platform endpoint")
        if byo_ep is not None:
            if (t.budget or {}).get("llm_mode") != "byo":
                raise ApiError(422, "invalid", "the tournament has a fixed LLM endpoint")
            if type(byo_ep) is not int or byo_ep < 1 or session.get(LlmEndpoint, byo_ep) is None:
                raise ApiError(422, "invalid", "choose a valid LLM endpoint")

        enr = ArenaEnrollment(
            tournament_id=t.id,
            agent_kind=kind,
            agent_version=version,
            owner_id=ag.owner_id or principal.user.id,
            owner=ag.owner or principal.user.username,
            params=params,
            byo_llm_endpoint_id=byo_ep,
            status=EnrollmentStatus.ACTIVE.value,
            supersedes_id=supersedes_id,
            enrolled_at=now(),
        )
        h.validate_llm_budget(session, t, enrollment=enr)
        session.add(enr)
        session.flush()
        created_runs = sync.schedule_backfill_for_enrollment(
            session, t, enr, trigger_reason="enroll"
        )
        record_event(
            session,
            "arena_agent_enrolled",
            plugin="arena",
            actor=principal.actor,
            payload={"tournament": t.slug, "agent": f"{kind}@{version}", "runs": len(created_runs)},
        )
        return enr.id, len(created_runs)

    enr_id, scheduled_count = await db.run_sync(_enroll)
    await db.commit()
    out = await db.run_sync(lambda s: h.enrollment_out(s.get(ArenaEnrollment, enr_id)))
    return {**out, "scheduled_runs": scheduled_count}


@router.post("/tournaments/{slug}/enrollments/{enrollment_id}/{action}")
@contestant_access
async def act_enrollment(
    slug: str,
    enrollment_id: int,
    action: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    if action not in ("withdraw", "reinstate", "archive", "backfill"):
        raise ApiError(404, "not_found", f"unknown enrollment action {action!r}")

    def _do(session: Session) -> dict[str, Any]:
        t = h.tournament_or_404(session, slug, write=True)
        enr = session.get(ArenaEnrollment, enrollment_id)
        if enr is None or enr.tournament_id != t.id:
            raise ApiError(404, "not_found", f"no enrollment {enrollment_id} in {slug}")
        h.require_owner_or_admin(principal, enr.owner_id, f"enrollment {enrollment_id}")
        if action == "withdraw":
            if enr.status != EnrollmentStatus.ACTIVE.value:
                raise ApiError(409, "state_conflict", "only active enrollments can withdraw")
            enr.status = EnrollmentStatus.WITHDRAWN.value
            h.touch(enr)
            _cancel_pending(session, enr.id, principal.actor)
            return h.enrollment_out(enr)
        if action in ("reinstate", "backfill") and t.status in (
            TournamentStatus.CLOSED.value, TournamentStatus.ARCHIVED.value,
        ):
            raise ApiError(409, "state_conflict", f"cannot {action} in a {t.status} tournament")
        if action == "reinstate":
            if enr.status != EnrollmentStatus.WITHDRAWN.value:
                raise ApiError(
                    409, "state_conflict", "only withdrawn enrollments can be reinstated"
                )
            candidate = session.scalar(
                select(AgentKindRow).where(
                    AgentKindRow.kind == enr.agent_kind, AgentKindRow.version == enr.agent_version
                )
            )
            if not candidate or not h.has_passed_smoke_check(
                session, enr.agent_kind, enr.agent_version
            ):
                raise ApiError(409, "verification_required", "a verified agent is required")
            h.require_candidate(candidate)
            h.check_enrollment_quota(session, t.id, enr.owner_id or principal.user.id)
            h.validate_llm_budget(session, t, enrollment=enr)
            enr.status = EnrollmentStatus.ACTIVE.value
            h.touch(enr)
            created = sync.schedule_backfill_for_enrollment(
                session, t, enr, trigger_reason="reinstated"
            )
            record_event(
                session,
                "arena_enrollment_reinstated",
                plugin="arena",
                payload={"tournament": t.slug, "enrollment_id": enr.id},
            )
            return {**h.enrollment_out(enr), "scheduled_runs": len(created)}
        if action == "archive":
            _cancel_pending(session, enr.id, principal.actor)
            enr.status = EnrollmentStatus.ARCHIVED.value
            h.touch(enr)
            return h.enrollment_out(enr)
        if enr.status != EnrollmentStatus.ACTIVE.value:
            raise ApiError(409, "state_conflict", "only active enrollments can backfill")
        created = sync.schedule_backfill_for_enrollment(
            session, t, enr, trigger_reason="manual_backfill"
        )
        return {**h.enrollment_out(enr), "scheduled_runs": len(created)}

    out = await db.run_sync(_do)
    await db.commit()
    return out


# -- Runs & Hub Handoff ----------------------------------------------------------------


def _matching_slots(session: Session, slots: dict[int, ArenaTrackSlot], slug: str) -> list[int]:
    # A slot keeps the slug at adoption. Only Hub knows every intermediate address.
    track = find_track(session, slug)
    if track is not None:
        return [sid for sid, slot in slots.items() if slot.track_id == track.id]
    return [
        sid for sid, slot in slots.items() if slot.track_id is None and slot.track_slug == slug
    ]


@router.get("/tournaments/{slug}/runs", summary="List Arena runs in a Tournament")
@contestant_access
async def list_runs(
    slug: str,
    track: str | None = None,
    status: str | None = None,
    enrollment_id: int | None = None,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        t = h.tournament_or_404(session, slug)
        slots = {
            s.id: s
            for s in session.scalars(
                select(ArenaTrackSlot).where(ArenaTrackSlot.tournament_id == t.id)
            ).all()
        }
        enrs = {
            e.id: e
            for e in session.scalars(
                select(ArenaEnrollment).where(ArenaEnrollment.tournament_id == t.id)
            ).all()
        }
        q = select(ArenaRun).where(ArenaRun.tournament_id == t.id).order_by(ArenaRun.id.desc())
        if status:
            q = q.where(ArenaRun.status == status)
        if enrollment_id:
            q = q.where(ArenaRun.enrollment_id == enrollment_id)
        if track:
            q = q.where(ArenaRun.track_slot_id.in_(_matching_slots(session, slots, track)))
        items = []
        for r in session.scalars(q).all():
            s = slots.get(r.track_slot_id)
            e = enrs.get(r.enrollment_id)
            items.append(
                h.run_out(
                    r,
                    track_slug=sync.slot_name(session, s) if s else "",
                    agent=f"{e.agent_kind}@{e.agent_version}" if e else "",
                )
            )
        return {"items": items}

    return await db.run_sync(_list)


@router.get("/tournaments/{slug}/runs/{run_id}", summary="Inspect one Arena run")
@contestant_access
async def get_run(
    slug: str,
    run_id: int,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _get(session: Session) -> dict[str, Any]:
        t = h.tournament_or_404(session, slug)
        r = session.get(ArenaRun, run_id)
        if r is None or r.tournament_id != t.id:
            raise ApiError(404, "not_found", f"no run {run_id} in {slug}")
        s = session.get(ArenaTrackSlot, r.track_slot_id)
        e = session.get(ArenaEnrollment, r.enrollment_id)
        return h.run_out(
            r,
            track_slug=sync.slot_name(session, s) if s else "",
            agent=f"{e.agent_kind}@{e.agent_version}" if e else "",
        )

    return await db.run_sync(_get)


@router.post(
    "/tournaments/{slug}/runs/{run_id}/cancel", summary="Cancel a scheduled or running run"
)
async def cancel_run(
    slug: str,
    run_id: int,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    def _cancel(session: Session) -> dict[str, Any]:
        t = h.tournament_or_404(session, slug, write=True)
        r = session.get(ArenaRun, run_id, with_for_update=True)
        if r is None or r.tournament_id != t.id:
            raise ApiError(404, "not_found", f"no run {run_id} in {slug}")
        e = session.get(ArenaEnrollment, r.enrollment_id)
        h.require_owner_or_admin(principal, e.owner_id if e else None, f"run {run_id}")
        if r.status not in (ArenaRunStatus.SCHEDULED.value, ArenaRunStatus.RUNNING.value):
            raise ApiError(409, "state_conflict", "a finished attempt cannot be cancelled")
        if not _cancel_attempt(session, r, principal.actor):
            raise ApiError(409, "run_finishing", "The workspace is finishing. Refresh the board.")
        return h.run_out(r)

    out = await db.run_sync(_cancel)
    await db.commit()
    return out


@router.post(
    "/tournaments/{slug}/runs/{run_id}/retry", status_code=201, summary="Schedule a retry run"
)
async def retry_run(
    slug: str,
    run_id: int,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _retry(session: Session) -> dict[str, Any]:
        t = h.tournament_or_404(session, slug, write=True)
        old = session.get(ArenaRun, run_id)
        if old is None or old.tournament_id != t.id:
            raise ApiError(404, "not_found", f"no run {run_id} in {slug}")
        slot = session.scalar(
            select(ArenaTrackSlot).where(ArenaTrackSlot.id == old.track_slot_id).with_for_update()
        )
        enrollment = session.get(ArenaEnrollment, old.enrollment_id)
        if (
            not slot
            or not enrollment
            or slot.status != TrackSlotStatus.ACTIVE.value
            or enrollment.status != EnrollmentStatus.ACTIVE.value
            or t.status in (TournamentStatus.CLOSED.value, TournamentStatus.ARCHIVED.value)
        ):
            raise ApiError(409, "state_conflict", "retry requires an active entry and track")
        if not scoring.matches_revision(old, slot, legacy=t.scoring_version == 1):
            raise ApiError(409, "state_conflict", "cannot retry an archived attempt")
        pending = session.scalars(
            select(ArenaRun).where(
                ArenaRun.track_slot_id == slot.id,
                ArenaRun.enrollment_id == old.enrollment_id,
                ArenaRun.status.in_([ArenaRunStatus.SCHEDULED.value, ArenaRunStatus.RUNNING.value]),
            )
        )
        if any(scoring.matches_revision(r, slot, legacy=t.scoring_version == 1) for r in pending):
            raise ApiError(409, "state_conflict", "an attempt is already pending")
        new_run = ArenaRun(
            tournament_id=t.id,
            enrollment_id=old.enrollment_id,
            track_slot_id=old.track_slot_id,
            status=ArenaRunStatus.SCHEDULED.value,
            pinned_revision_id=slot.pinned_revision_id,
            pinned_benchmark_hash=str(
                (slot.pinned_snapshot or {}).get("benchmark_config_hash") or ""
            ),
            reference_value=slot.pinned_reference_value,
            trigger_reason="manual_rerun",
            created_at=now(),
        )
        session.add(new_run)
        session.flush()
        return h.run_out(new_run, track_slug=sync.slot_name(session, slot))

    out = await db.run_sync(_retry)
    await db.commit()
    return out


@router.post(
    "/tournaments/{slug}/runs/{run_id}/approve-handoff",
    summary="Submit a completed Arena run's final config to its Baseline Hub Track",
)
async def approve_hub_handoff(
    slug: str,
    run_id: int,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _prep(session: Session):
        t = h.tournament_or_404(session, slug, write=True)
        r = session.get(ArenaRun, run_id)
        if not r or r.tournament_id != t.id:
            raise ApiError(404, "not_found", f"no run {run_id} in {slug}")
        # Serialize with a revision switch in the same slot -> run order as sync.
        slot = session.get(ArenaTrackSlot, r.track_slot_id, with_for_update=True)
        session.refresh(r, with_for_update=True)
        if (
            r.status != ArenaRunStatus.COMPLETED.value
            or not r.feasible
            or not r.final_config_id
            or not r.final_result_id
            or not r.final_job_id
            or r.hub_handoff_status != "pending_approval"
        ):
            raise ApiError(409, "state_conflict", "only feasible completed runs can be handed off")
        enr = session.get(ArenaEnrollment, r.enrollment_id)
        cfg = session.get(ConfigRecord, r.final_config_id)
        if not slot or not cfg:
            raise ApiError(404, "not_found", "track slot or config missing")
        if t.scoring_version != 1 and scoring.reference_conflict(r, slot):
            raise ApiError(409, "state_conflict", "the scoring reference differs from this slot")
        ws = session.get(Workspace, r.workspace_id) if r.workspace_id else None
        measured = workspace_final_measurement(session, ws) if ws is not None else None
        if (
            not measured or ws.track_revision_id != r.pinned_revision_id
            or measured["job_id"] != r.final_job_id
            or measured["result_id"] != r.final_result_id
            or measured["config_id"] != r.final_config_id
        ):
            raise ApiError(409, "state_conflict", "the original final measurement is unavailable")
        # A metric-only failure requalified by a later revision has no declared final.
        evidence = {
            "workspace": {"id": str(ws.id), "result": str(measured["workspace_result_id"])},
            "arena": {
                "run_id": r.id, "scoring_revision": r.scoring_revision_id or r.pinned_revision_id,
                "final_job_id": r.final_job_id, "final_result_id": r.final_result_id,
            },
        }
        label = (
            f"arena:{t.slug}:{enr.agent_kind}@{enr.agent_version}" if enr else f"arena-run-{r.id}"
        )
        track = sync.slot_track(session, slot)
        if not track or (r.scoring_revision_id or r.pinned_revision_id) != slot.pinned_revision_id:
            raise ApiError(409, "state_conflict", "Cannot hand off an archived result")
        # SQLite ignores FOR UPDATE. Claim the pending receipt atomically before
        # calling Hub. Both writes roll back together if submission fails.
        claim = session.execute(
            update(ArenaRun).where(
                ArenaRun.id == run_id, ArenaRun.hub_handoff_status == "pending_approval",
                ArenaRun.hub_entry_id.is_(None),
            ).values(hub_handoff_status="submitted")
        )
        if claim.rowcount != 1:
            raise ApiError(409, "state_conflict", "this run was already handed off")
        return track.slug, track.id, cfg.id, evidence, label

    track_slug, track_id, cfg_id, evidence, label = await db.run_sync(_prep)
    cfg = await db.get(ConfigRecord, cfg_id)
    assert cfg is not None
    try:
        outcome = await handoff_to_track(
            db,
            principal,
            cfg,
            evidence,
            {"slug": track_slug, "track_id": track_id, "name": label[:128],
             "note": f"Arena handoff from {slug}"},
        )
    except ValueError as exc:
        raise ApiError(422, "handoff_failed", str(exc)) from exc

    run_row = await db.get(ArenaRun, run_id)
    assert run_row is not None
    run_row.hub_entry_id = (
        int(outcome["entry"]) if str(outcome.get("entry") or "").isdigit() else None
    )
    await db.commit()
    return {"run_id": run_id, "hub_handoff_status": "submitted", "outcome": outcome}


# -- Leaderboard, Matrix & Convergence -------------------------------------------------


def _verified_enrollments(session, t):
    # Legacy external/unverified entries stay inspectable in run history only.
    verified = (
        select(ArenaAgentCheck.id)
        .where(
            ArenaAgentCheck.agent_kind == ArenaEnrollment.agent_kind,
            ArenaAgentCheck.agent_version == ArenaEnrollment.agent_version,
            ArenaAgentCheck.status == AgentCheckStatus.PASSED.value,
        )
        .exists()
    )
    entrants = session.execute(
        select(ArenaEnrollment, AgentKindRow)
        .join(
            AgentKindRow,
            (AgentKindRow.kind == ArenaEnrollment.agent_kind)
            & (AgentKindRow.version == ArenaEnrollment.agent_version),
        )
        .where(ArenaEnrollment.tournament_id == t.id, verified)
    )
    return [e for e, ag in entrants if h.pinned_hosted(ag)]


def _standings(session, t, *, include_provisional=True, include_archived=False, override=None):
    slots = list(
        session.scalars(
            select(ArenaTrackSlot).where(ArenaTrackSlot.tournament_id == t.id)
        ).all()
    )
    enrs = _verified_enrollments(session, t)
    runs = list(session.scalars(select(ArenaRun).where(ArenaRun.tournament_id == t.id)).all())
    runs = [
        r
        for r in runs
        if r.status != ArenaRunStatus.COMPLETED.value or (r.final_result_id and r.final_job_id)
    ]
    for slot in slots:
        slot.canonical_slug = sync.slot_name(session, slot)
    return scoring.rank_tournament(
        t, slots, enrs, runs, include_provisional=include_provisional,
        include_archived=include_archived, scoring_override=override,
    )


def _scoring_diff(session, t, requested):
    previous = _standings(session, t)
    if requested is None:
        proposed = scoring.upgrade_options(t.scoring)
    else:
        proposed = scoring.validate_scoring(requested)
    current = _standings(session, t, override=proposed)
    history = {row["enrollment_id"]: row for row in previous["rows"]}
    changes = []
    for row in current["rows"]:
        old = history.get(row["enrollment_id"], {})
        if any(row[k] != old.get(k) for k in ("score", "rank")):
            changes.append({
                "agent": row["agent"], "enrollment_id": row["enrollment_id"],
                "before_rank": old.get("rank"), "rank": row["rank"],
                "before_score": old.get("score"), "score": row["score"],
            })
    reasons = scoring.upgrade_reasons(previous["scoring"], proposed)
    return {
        "preview_id": sync._fingerprint([t.id, t.scoring_version, len(t.scoring_history or []),
                                         previous, current]),
        "before": previous, "after": current, "changes": changes, "reasons": reasons,
    }


@router.get("/tournaments/{slug}/scoring/history")
async def scoring_history(slug: str, db: AsyncSession = Depends(get_async_session),
                          _: Principal = Depends(require_admin_principal)):
    return await db.run_sync(lambda s: {"items": h.tournament_or_404(s, slug).scoring_history})


@router.post("/tournaments/{slug}/scoring/preview")
async def preview_scoring(slug: str, body: dict[str, Any] = Body(...),
                          db: AsyncSession = Depends(get_async_session),
                          _: Principal = Depends(require_admin_principal)):
    return await db.run_sync(
        lambda s: _scoring_diff(s, h.tournament_or_404(s, slug), body.get("scoring"))
    )


def _publish_scoring(session, t, requested, preview_id, principal):
    plan = _scoring_diff(session, t, requested)
    if preview_id != plan["preview_id"]:
        raise ApiError(409, "preview_stale", "Standings or scoring changed. Preview again.")
    t.scoring_history = [*(t.scoring_history or []), {
        "actor": principal.actor, "at": now().isoformat(), "standings": plan["before"],
        "preview_id": plan["preview_id"], "changes": plan["changes"], "reasons": plan["reasons"],
    }]
    t.scoring = plan["after"]["scoring"]
    t.scoring_version = 2
    record_event(session, "arena_scoring_published", plugin="arena", actor=principal.actor,
                 payload={"tournament": t.slug, "preview_id": plan["preview_id"]})
    return plan


@router.post("/tournaments/{slug}/scoring/apply")
async def apply_scoring(slug: str, body: dict[str, Any] = Body(...),
                        db: AsyncSession = Depends(get_async_session),
                        principal: Principal = Depends(require_admin_principal)):
    def publish(session):
        t = h.tournament_or_404(session, slug, write=True)
        return _publish_scoring(session, t, body.get("scoring"), body.get("preview_id"), principal)
    data = await db.run_sync(publish)
    await db.commit()
    return data


@router.get("/tournaments/{slug}/leaderboard", summary="Ranked Tournament leaderboard")
@contestant_access
async def get_leaderboard(
    slug: str,
    include_provisional: bool = Query(True),
    include_archived: bool = Query(False),
    normalizer: str | None = Query(None),
    aggregator: str | None = Query(None),
    failure_policy: str | None = Query(None),
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    override: dict[str, Any] = {}
    if normalizer:
        override["normalizer"] = normalizer
    if aggregator:
        override["aggregator"] = aggregator
    if failure_policy:
        override["failure_policy"] = failure_policy
    def _rank(session):
        t = h.tournament_or_404(session, slug)
        # A leaderboard query supplies a partial view over the tournament rules.
        # Publication previews, in contrast, pass complete validated proposals.
        proposal = None
        if override:
            base = (
                scoring.upgrade_options(t.scoring)
                if t.scoring_version == 1
                else scoring.validate_scoring(t.scoring)
            )
            proposal = {**base, **override}
        board = _standings(
            session, t, include_provisional=include_provisional,
            include_archived=include_archived, override=proposal,
        )
        # Attach presentation metadata to the response only, never to a scoring snapshot.
        tracks = board["active_tracks"]
        numbers = revision_numbers(session, {tr["track_id"] for tr in tracks if tr["track_id"]})
        for tr in tracks:
            versions = numbers.get(tr["track_id"], {})
            visible = {tr["pinned_revision_id"]}
            for row in board["rows"]:
                cell = row["tracks"][tr["slug"]]
                visible.update((cell.get("pinned_revision_id"), cell.get("scoring_revision_id")))
                visible.update(
                    item.get("revision_id") for item in cell.get("judgement_history", [])
                )
            tr["revision_numbers"] = {
                rev: versions[rev] for rev in visible if rev and rev in versions
            }
        return board

    return await db.run_sync(_rank)


@router.get("/tournaments/{slug}/matrix", summary="Agents x Tracks performance matrix")
@contestant_access
async def get_matrix(
    slug: str,
    include_archived: bool = Query(False),
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    board = await get_leaderboard(
        slug,
        include_provisional=True,
        include_archived=include_archived,
        normalizer=None,
        aggregator=None,
        failure_policy=None,
        db=db,
        _=_,
    )
    return {
        "tournament": board["tournament"],
        "tracks": board["active_tracks"],
        "rows": [
            {
                "rank": r["rank"],
                "agent": r["agent"],
                "owner": r["owner"],
                "score": r["score"],
                "provisional": r["provisional"],
                "cells": r["tracks"],
            }
            for r in board["rows"]
        ],
    }


@router.get("/tournaments/{slug}/convergence", summary="Best-so-far progression across runs")
@contestant_access
async def get_convergence(
    slug: str,
    track: str | None = None,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _series(session: Session) -> dict[str, Any]:
        t = h.tournament_or_404(session, slug)
        slots = {
            s.id: s
            for s in session.scalars(
                select(ArenaTrackSlot).where(ArenaTrackSlot.tournament_id == t.id)
            ).all()
        }
        enrs = {
            e.id: e
            for e in _verified_enrollments(session, t)
            if e.status in (EnrollmentStatus.ACTIVE.value, EnrollmentStatus.WITHDRAWN.value)
        }
        q = (
            select(ArenaRun)
            .where(
                ArenaRun.tournament_id == t.id,
                ArenaRun.status == ArenaRunStatus.COMPLETED.value,
            )
            .order_by(ArenaRun.finished_at, ArenaRun.id)
        )
        if track:
            q = q.where(ArenaRun.track_slot_id.in_(_matching_slots(session, slots, track)))
        series: dict[str, list[dict[str, Any]]] = {}
        for r in session.scalars(q).all():
            e = enrs.get(r.enrollment_id)
            s = slots.get(r.track_slot_id)
            if (
                not e or not s or s.status != TrackSlotStatus.ACTIVE.value
                or not r.final_job_id or not r.final_result_id
                or not scoring.matches_revision(r, s, legacy=t.scoring_version == 1)
                or (t.scoring_version != 1 and scoring.reference_conflict(r, s))
            ):
                continue
            key = f"{e.agent_kind}@{e.agent_version}"
            u = dict(r.usage or {})
            series.setdefault(key, []).append(
                {
                    "run_id": r.id,
                    "track_slug": sync.slot_name(session, s),
                    "at": h.iso(r.finished_at),
                    "normalized_score": r.normalized_score,
                    "gpu_hours": float(u.get("gpu_hours") or 0.0),
                    "llm_cost_usd": scoring.reported_usd(u, legacy=t.scoring_version == 1),
                }
            )
        return {"tournament": t.slug, "series": series}

    return await db.run_sync(_series)
