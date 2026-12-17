"""Arena REST API mounted at `/api/v1/arena/...`."""

from __future__ import annotations

import asyncio
from typing import Any

from app.plugin_api import (
    AgentKindRow,
    ApiError,
    ConfigRecord,
    LlmEndpoint,
    Principal,
    UserRole,
    Workspace,
    get_async_session,
    get_principal,
    now,
    record_event,
    require_admin_principal,
    stop_workspace,
    workspace_results,
)
from autotune_hub.public import handoff_to_track
from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from autotune_arena import api_helpers as h
from autotune_arena import api_tracks, controller, scoring, sync
from autotune_arena.models import (
    AgentCheckStatus,
    ArenaAgentCheck,
    ArenaEnrollment,
    ArenaRun,
    ArenaRunStatus,
    ArenaTournament,
    ArenaTrackSlot,
    EnrollmentStatus,
    TournamentStatus,
)

router = APIRouter(prefix="/v1/arena", tags=["Arena"])
router.include_router(api_tracks.router)


def _tournament_or_404(session: Session, slug: str) -> ArenaTournament:
    t = session.scalars(select(ArenaTournament).where(ArenaTournament.slug == slug)).first()
    if t is None:
        raise ApiError(404, "not_found", f"no tournament {slug!r}")
    return t


# -- Agent verification (Option B mock-engine smoke check) & External pull claim -------


@router.post(
    "/agents/{kind}/{version}/check",
    status_code=202,
    summary="Trigger an Option B 0-GPU contract smoke check against mock-engine",
)
async def trigger_agent_check(
    kind: str,
    version: str,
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
        chk = ArenaAgentCheck(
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
            payload={"check_id": chk.id, "agent": f"{kind}@{version}"},
        )
        return chk.id

    chk_id = await db.run_sync(_create)
    await db.commit()
    return await db.run_sync(lambda s: h.check_out(s.get(ArenaAgentCheck, chk_id)))


@router.get("/agents/{kind}/{version}/checks", summary="List contract smoke-check history")
async def list_agent_checks(
    kind: str,
    version: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        rows = list(
            session.scalars(
                select(ArenaAgentCheck)
                .where(
                    ArenaAgentCheck.agent_kind == kind,
                    ArenaAgentCheck.agent_version == version,
                )
                .order_by(ArenaAgentCheck.id.desc())
            ).all()
        )
        return {
            "agent": f"{kind}@{version}",
            "verified": any(r.status == AgentCheckStatus.PASSED.value for r in rows),
            "items": [h.check_out(r) for r in rows],
        }

    return await db.run_sync(_list)


@router.post(
    "/agents/{kind}/claim",
    summary="External runner pull-claim: claims a scheduled Arena run or smoke check",
)
async def claim_external_work(
    kind: str,
    body: dict[str, Any] = Body(default={}),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    if principal.is_agent:
        raise ApiError(403, "forbidden", "claim requires a user API key, not a workspace token")
    version = str(body.get("version") or "").strip() or None
    wait_seconds = max(0, min(30, int(body.get("wait_seconds") or 0)))
    is_admin = principal.user.role == UserRole.ADMIN.value

    def _try(session: Session) -> dict[str, Any] | None:
        return controller.claim_next_work(
            session,
            agent_kind=kind,
            agent_version=version,
            caller_user_id=principal.user.id,
            is_admin=is_admin,
        )

    claimed = await db.run_sync(_try)
    waited = 0
    while claimed is None and waited < wait_seconds:
        await asyncio.sleep(1)
        waited += 1
        db.expire_all()
        claimed = await db.run_sync(_try)
    if claimed is None:
        return {"claimed": False, "work": None}
    await db.commit()
    return {"claimed": True, "work": claimed}


# -- Tournaments CRUD & Lifecycle ------------------------------------------------------


@router.get("/tournaments", summary="List Arena Tournaments")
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
    pin_policy = str(body.get("pin_sync_policy") or "auto_rejudge")
    if pin_policy not in h.PIN_SYNC_POLICIES:
        raise ApiError(
            422, "invalid", f"pin_sync_policy must be one of {', '.join(h.PIN_SYNC_POLICIES)}"
        )
    sc_cfg = h.validate_scoring(body.get("scoring"))
    budget = h.default_budget(body.get("budget"))
    rules = h.default_rules(body.get("rules"))
    schedule = h.default_schedule(body.get("schedule"))

    def _create(session: Session) -> int:
        if session.scalars(select(ArenaTournament).where(ArenaTournament.slug == slug)).first():
            raise ApiError(409, "conflict", f"tournament slug {slug!r} already exists")
        if (
            budget.get("llm_endpoint_id")
            and session.get(LlmEndpoint, budget["llm_endpoint_id"]) is None
        ):
            raise ApiError(422, "invalid", f"no LLM endpoint {budget['llm_endpoint_id']}")
        pool_id = h.resolve_pool_ref(
            session, body.get("machine_pool_id") or body.get("machine_pool")
        )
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
            machine_pool_id=pool_id,
            pinned_machine_names=[str(m) for m in (body.get("pinned_machine_names") or [])],
            created_by=principal.actor,
            created_at=now(),
        )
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
async def get_tournament(
    slug: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    return await db.run_sync(
        lambda s: h.tournament_out(s, _tournament_or_404(s, slug), include_slots=True)
    )


@router.patch("/tournaments/{slug}", summary="Update Tournament config, budget, schedule or pool")
async def update_tournament(
    slug: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _update(session: Session) -> int:
        t = _tournament_or_404(session, slug)
        if "name" in body and body["name"]:
            t.name = str(body["name"]).strip()[:128]
        if "description" in body and body["description"] is not None:
            t.description = str(body["description"])
        if isinstance(body.get("budget"), dict):
            t.budget = h.default_budget({**(t.budget or {}), **body["budget"]})
        if isinstance(body.get("rules"), dict):
            t.rules = h.default_rules({**(t.rules or {}), **body["rules"]})
        if isinstance(body.get("schedule"), dict):
            t.schedule = h.default_schedule({**(t.schedule or {}), **body["schedule"]})
        if isinstance(body.get("scoring"), dict):
            t.scoring = h.validate_scoring({**(t.scoring or {}), **body["scoring"]})
        if "pin_sync_policy" in body and body["pin_sync_policy"] is not None:
            pol = str(body["pin_sync_policy"])
            if pol not in h.PIN_SYNC_POLICIES:
                raise ApiError(422, "invalid", "unknown pin_sync_policy")
            t.pin_sync_policy = pol
        if "machine_pool_id" in body or "machine_pool" in body:
            raw = (
                body.get("machine_pool_id")
                if "machine_pool_id" in body
                else body.get("machine_pool")
            )
            t.machine_pool_id = h.resolve_pool_ref(session, raw)
        if "pinned_machine_names" in body and body["pinned_machine_names"] is not None:
            t.pinned_machine_names = [str(m) for m in body["pinned_machine_names"]]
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
        t = _tournament_or_404(session, slug)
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
async def list_enrollments(
    slug: str,
    status: str | None = None,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        t = _tournament_or_404(session, slug)
        q = (
            select(ArenaEnrollment)
            .where(ArenaEnrollment.tournament_id == t.id)
            .order_by(ArenaEnrollment.id)
        )
        if status:
            q = q.where(ArenaEnrollment.status == status)
        return {"items": [h.enrollment_out(e) for e in session.scalars(q).all()]}

    return await db.run_sync(_list)


@router.post(
    "/tournaments/{slug}/enrollments", status_code=201, summary="Enroll an AgentKind@version"
)
async def enroll_agent(
    slug: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    if principal.is_agent:
        raise ApiError(403, "forbidden", "workspace tokens cannot enroll agents")
    kind = str(body.get("agent_kind") or body.get("kind") or "").strip()
    version = str(body.get("agent_version") or body.get("version") or "").strip()
    if not kind or not version:
        raise ApiError(422, "invalid", "agent_kind and agent_version are required")

    def _enroll(session: Session) -> tuple[int, int]:
        t = _tournament_or_404(session, slug)
        if t.status not in (TournamentStatus.OPEN.value, TournamentStatus.DRAFT.value):
            raise ApiError(409, "state_conflict", f"tournament is {t.status}; cannot enroll")
        ag = session.scalars(
            select(AgentKindRow).where(AgentKindRow.kind == kind, AgentKindRow.version == version)
        ).first()
        if ag is None:
            raise ApiError(404, "not_found", f"agent kind {kind}@{version} is not registered")
        if (ag.status or "active") != "active":
            raise ApiError(409, "state_conflict", f"agent {kind}@{version} is {ag.status}")
        h.require_owner_or_admin(principal, ag.owner_id, f"agent {kind}@{version}")

        skip_check = bool(body.get("skip_smoke_check")) and (
            principal.user.role == UserRole.ADMIN.value
        )
        if not skip_check and not h.has_passed_smoke_check(session, kind, version):
            raise ApiError(
                409,
                "verification_required",
                f"agent {kind}@{version} has not passed its contract smoke check yet "
                f"(POST /api/v1/arena/agents/{kind}/{version}/check)",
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
        if body.get("supersede_previous", True):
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
            if prev is not None:
                prev.status = EnrollmentStatus.SUPERSEDED.value
                h.touch(prev)
                supersedes_id = prev.id

        byo_ep = body.get("byo_llm_endpoint_id")
        if byo_ep is not None and session.get(LlmEndpoint, int(byo_ep)) is None:
            raise ApiError(422, "invalid", f"no LLM endpoint {byo_ep}")

        enr = ArenaEnrollment(
            tournament_id=t.id,
            agent_kind=kind,
            agent_version=version,
            owner_id=ag.owner_id or principal.user.id,
            owner=ag.owner or principal.user.username,
            params=dict(body.get("params") or {}),
            byo_llm_endpoint_id=int(byo_ep) if byo_ep is not None else None,
            status=EnrollmentStatus.ACTIVE.value,
            supersedes_id=supersedes_id,
            enrolled_at=now(),
        )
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
async def act_enrollment(
    slug: str,
    enrollment_id: int,
    action: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    if action not in ("withdraw", "archive", "backfill"):
        raise ApiError(404, "not_found", f"unknown enrollment action {action!r}")

    def _do(session: Session) -> dict[str, Any]:
        t = _tournament_or_404(session, slug)
        enr = session.get(ArenaEnrollment, enrollment_id)
        if enr is None or enr.tournament_id != t.id:
            raise ApiError(404, "not_found", f"no enrollment {enrollment_id} in {slug}")
        h.require_owner_or_admin(principal, enr.owner_id, f"enrollment {enrollment_id}")
        if action == "withdraw":
            enr.status = EnrollmentStatus.WITHDRAWN.value
            h.touch(enr)
            for run in session.scalars(
                select(ArenaRun).where(
                    ArenaRun.enrollment_id == enr.id,
                    ArenaRun.status.in_(
                        [ArenaRunStatus.SCHEDULED.value, ArenaRunStatus.RUNNING.value]
                    ),
                )
            ).all():
                if run.workspace_id:
                    ws = session.get(Workspace, run.workspace_id)
                    if ws is not None:
                        stop_workspace(session, ws, by=principal.actor, reason="user")
                run.status = ArenaRunStatus.CANCELLED.value
                run.finished_at = now()
            return h.enrollment_out(enr)
        if action == "archive":
            enr.status = EnrollmentStatus.ARCHIVED.value
            h.touch(enr)
            return h.enrollment_out(enr)
        created = sync.schedule_backfill_for_enrollment(
            session, t, enr, trigger_reason="manual_backfill"
        )
        return {**h.enrollment_out(enr), "scheduled_runs": len(created)}

    out = await db.run_sync(_do)
    await db.commit()
    return out


# -- Runs & Hub Handoff ----------------------------------------------------------------


@router.get("/tournaments/{slug}/runs", summary="List Arena runs in a Tournament")
async def list_runs(
    slug: str,
    track: str | None = None,
    status: str | None = None,
    enrollment_id: int | None = None,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        t = _tournament_or_404(session, slug)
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
            slot_ids = [sid for sid, s in slots.items() if s.track_slug == track]
            q = q.where(ArenaRun.track_slot_id.in_(slot_ids or [-1]))
        items = []
        for r in session.scalars(q).all():
            s = slots.get(r.track_slot_id)
            e = enrs.get(r.enrollment_id)
            items.append(
                h.run_out(
                    r,
                    track_slug=s.track_slug if s else "",
                    agent=f"{e.agent_kind}@{e.agent_version}" if e else "",
                )
            )
        return {"items": items}

    return await db.run_sync(_list)


@router.get("/tournaments/{slug}/runs/{run_id}", summary="Inspect one Arena run")
async def get_run(
    slug: str,
    run_id: int,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _get(session: Session) -> dict[str, Any]:
        t = _tournament_or_404(session, slug)
        r = session.get(ArenaRun, run_id)
        if r is None or r.tournament_id != t.id:
            raise ApiError(404, "not_found", f"no run {run_id} in {slug}")
        s = session.get(ArenaTrackSlot, r.track_slot_id)
        e = session.get(ArenaEnrollment, r.enrollment_id)
        return h.run_out(
            r,
            track_slug=s.track_slug if s else "",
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
        t = _tournament_or_404(session, slug)
        r = session.get(ArenaRun, run_id)
        if r is None or r.tournament_id != t.id:
            raise ApiError(404, "not_found", f"no run {run_id} in {slug}")
        e = session.get(ArenaEnrollment, r.enrollment_id)
        h.require_owner_or_admin(principal, e.owner_id if e else None, f"run {run_id}")
        if r.workspace_id:
            ws = session.get(Workspace, r.workspace_id)
            if ws is not None:
                stop_workspace(session, ws, by=principal.actor, reason="user")
        r.status = ArenaRunStatus.CANCELLED.value
        r.finished_at = now()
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
        t = _tournament_or_404(session, slug)
        old = session.get(ArenaRun, run_id)
        if old is None or old.tournament_id != t.id:
            raise ApiError(404, "not_found", f"no run {run_id} in {slug}")
        slot = session.get(ArenaTrackSlot, old.track_slot_id)
        assert slot is not None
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
        return h.run_out(new_run, track_slug=slot.track_slug)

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
        t = _tournament_or_404(session, slug)
        r = session.get(ArenaRun, run_id)
        if r is None or r.tournament_id != t.id:
            raise ApiError(404, "not_found", f"no run {run_id} in {slug}")
        if r.status != ArenaRunStatus.COMPLETED.value or not r.feasible or not r.final_config_id:
            raise ApiError(409, "state_conflict", "only feasible completed runs can be handed off")
        slot = session.get(ArenaTrackSlot, r.track_slot_id)
        enr = session.get(ArenaEnrollment, r.enrollment_id)
        cfg = session.get(ConfigRecord, r.final_config_id)
        if not slot or not cfg:
            raise ApiError(404, "not_found", "track slot or config missing")
        ws = session.get(Workspace, r.workspace_id) if r.workspace_id else None
        final_res_id = None
        if ws is not None:
            for item in workspace_results(session, ws):
                if item.get("declared") == "final":
                    final_res_id = item["id"]
                    break
        evidence = (
            {"workspace": {"id": str(ws.id), "result": str(final_res_id)}}
            if ws is not None and final_res_id
            else {}
        )
        label = (
            f"arena:{t.slug}:{enr.agent_kind}@{enr.agent_version}" if enr else f"arena-run-{r.id}"
        )
        return slot.track_slug, cfg.id, evidence, label

    track_slug, cfg_id, evidence, label = await db.run_sync(_prep)
    cfg = await db.get(ConfigRecord, cfg_id)
    assert cfg is not None
    try:
        outcome = await handoff_to_track(
            db,
            principal,
            cfg,
            evidence,
            {"slug": track_slug, "name": label[:128], "note": f"Arena handoff from {slug}"},
        )
    except ValueError as exc:
        raise ApiError(422, "handoff_failed", str(exc)) from exc

    run_row = await db.get(ArenaRun, run_id)
    assert run_row is not None
    run_row.hub_handoff_status = "submitted"
    run_row.hub_entry_id = (
        int(outcome["entry"]) if str(outcome.get("entry") or "").isdigit() else None
    )
    await db.commit()
    return {"run_id": run_id, "hub_handoff_status": "submitted", "outcome": outcome}


# -- Leaderboard, Matrix & Convergence -------------------------------------------------


@router.get("/tournaments/{slug}/leaderboard", summary="Ranked Tournament leaderboard")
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
    if override:
        h.validate_scoring(override)

    def _rank(session: Session) -> dict[str, Any]:
        t = _tournament_or_404(session, slug)
        slots = list(
            session.scalars(
                select(ArenaTrackSlot).where(ArenaTrackSlot.tournament_id == t.id)
            ).all()
        )
        enrs = list(
            session.scalars(
                select(ArenaEnrollment).where(ArenaEnrollment.tournament_id == t.id)
            ).all()
        )
        runs = list(session.scalars(select(ArenaRun).where(ArenaRun.tournament_id == t.id)).all())
        return scoring.rank_tournament(
            t,
            slots,
            enrs,
            runs,
            include_provisional=include_provisional,
            include_archived=include_archived,
            scoring_override=override or None,
        )

    return await db.run_sync(_rank)


@router.get("/tournaments/{slug}/matrix", summary="Agents x Tracks performance matrix")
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
async def get_convergence(
    slug: str,
    track: str | None = None,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _series(session: Session) -> dict[str, Any]:
        t = _tournament_or_404(session, slug)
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
        q = (
            select(ArenaRun)
            .where(
                ArenaRun.tournament_id == t.id,
                ArenaRun.status == ArenaRunStatus.COMPLETED.value,
            )
            .order_by(ArenaRun.finished_at, ArenaRun.id)
        )
        if track:
            sids = [sid for sid, s in slots.items() if s.track_slug == track]
            q = q.where(ArenaRun.track_slot_id.in_(sids or [-1]))
        series: dict[str, list[dict[str, Any]]] = {}
        for r in session.scalars(q).all():
            e = enrs.get(r.enrollment_id)
            s = slots.get(r.track_slot_id)
            if not e or not s:
                continue
            key = f"{e.agent_kind}@{e.agent_version}"
            u = dict(r.usage or {})
            series.setdefault(key, []).append(
                {
                    "run_id": r.id,
                    "track_slug": s.track_slug,
                    "at": h.iso(r.finished_at),
                    "normalized_score": r.normalized_score,
                    "gpu_hours": float(u.get("gpu_hours") or 0.0),
                    "llm_cost_usd": float(u.get("llm_cost_usd") or 0.0),
                }
            )
        return {"tournament": t.slug, "series": series}

    return await db.run_sync(_series)
