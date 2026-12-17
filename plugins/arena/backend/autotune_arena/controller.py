"""Arena tick controller, Option B smoke-check runner, fresh-track auto-init,
and pull-based external agent claim."""

from __future__ import annotations

import logging
from typing import Any

from app.plugin_api import (
    AgentKindRow,
    ConfigRecord,
    Job,
    JobStatus,
    Machine,
    User,
    Workspace,
    WorkspaceStatus,
    agent_hosting_settings,
    arena_settings,
    confirm_workspace,
    create_target,
    create_workspace,
    issue_workspace_token,
    now,
    record_config,
    record_event,
    target_document_from_input,
    workspace_results,
    workspace_summary,
)
from autotune_hub.public import (
    BaselineSubmission,
    BaselineSubmissionStatus,
    BaselineTrack,
    confirm_track_reference_sync,
    latest_measurement_for_submission,
    track_machines,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from autotune_arena import scoring, sync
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
    TrackSlotStatus,
)

logger = logging.getLogger(__name__)


def _agent_kind_row(session: Session, kind: str, version: str) -> AgentKindRow | None:
    return session.scalars(
        select(AgentKindRow)
        .where(AgentKindRow.kind == kind, AgentKindRow.version == version)
        .order_by(AgentKindRow.id.desc())
        .limit(1)
    ).first()


def _owner_user(session: Session, owner_id: int | None) -> User | None:
    if owner_id is not None:
        u = session.get(User, owner_id)
        if u is not None:
            return u
    return session.scalars(select(User).order_by(User.id).limit(1)).first()


def _resolve_run_grant(
    session: Session,
    tournament: ArenaTournament,
    slot: ArenaTrackSlot,
    track: BaselineTrack,
) -> dict[str, Any]:
    budget = {**(tournament.budget or {}), **(slot.budget_override or {})}
    cards = int(budget.get("max_gpus") or 1)
    hours = float(budget.get("wall_clock_hours") or 1.0)
    if budget.get("gpu_hours") and cards > 0:
        hours = min(hours, float(budget["gpu_hours"]) / float(cards))
    llm: dict[str, Any] = {}
    if budget.get("llm_tokens") is not None:
        llm["tokens"] = int(budget["llm_tokens"])
    if budget.get("llm_cost_usd") is not None:
        llm["cost_usd"] = float(budget["llm_cost_usd"])

    grant: dict[str, Any] = {
        "hours": max(0.05, hours),
        "llm": llm,
        "cards_per_run": cards,
    }
    if budget.get("max_deployments") is not None:
        grant["max_deployments"] = int(budget["max_deployments"])

    # Precedence: slot pool -> slot machines -> tournament pool -> tournament machines -> track
    if slot.machine_pool_id:
        grant["pool"] = slot.machine_pool_id
    elif slot.pinned_machine_names:
        grant["machines"] = list(slot.pinned_machine_names)
    elif tournament.machine_pool_id:
        grant["pool"] = tournament.machine_pool_id
    elif tournament.pinned_machine_names:
        grant["machines"] = list(tournament.pinned_machine_names)
    elif track.machine_pool_id:
        grant["pool"] = track.machine_pool_id
    else:
        cands = track_machines(session, track, include_away=True)
        grant["machines"] = [m.name for m in cands]
    return grant


def _agent_spec_for_run(
    kind_row: AgentKindRow,
    tournament: ArenaTournament,
    enrollment: ArenaEnrollment,
) -> dict[str, Any]:
    budget = dict(tournament.budget or {})
    llm_mode = str(budget.get("llm_mode") or "fixed")
    endpoint_id = (
        enrollment.byo_llm_endpoint_id
        if llm_mode == "byo" and enrollment.byo_llm_endpoint_id is not None
        else budget.get("llm_endpoint_id")
    )
    spec: dict[str, Any] = {
        "kind": kind_row.kind,
        "version": kind_row.version,
        "params": dict(enrollment.params or {}),
        "contract": kind_row.contract,
        "hosting": kind_row.hosting,
        "capabilities": list(kind_row.capabilities or []),
        "image": {"tag": kind_row.image, "digest": ""} if kind_row.image else None,
    }
    if endpoint_id is not None:
        spec["llm"] = {"endpoint": int(endpoint_id), "metered": True}
    elif llm_mode == "fixed":
        spec["llm"] = {"metered": True}
    return spec


def launch_arena_workspace(
    session: Session,
    tournament: ArenaTournament,
    slot: ArenaTrackSlot,
    enrollment: ArenaEnrollment,
    run: ArenaRun,
) -> Workspace:
    """Create and confirm an isolated, hands-off Core Workspace for an ArenaRun."""
    track = session.scalars(
        select(BaselineTrack).where(BaselineTrack.slug == slot.track_slug)
    ).first()
    if track is None:
        raise ValueError(f"track {slot.track_slug!r} not found")
    kind_row = _agent_kind_row(session, enrollment.agent_kind, enrollment.agent_version)
    if kind_row is None:
        raise ValueError(f"agent kind {enrollment.agent_kind}@{enrollment.agent_version} not found")
    owner = _owner_user(session, enrollment.owner_id)
    if owner is None:
        raise ValueError("no owner user available to own arena workspace")

    start_config_id = slot.pinned_start_config_id
    if not start_config_id:
        ref = sync.live_track_snapshot(session, track)[2]
        start_config_id = ref.get("config_id") if ref else None
    if not start_config_id:
        # Fallback to any config recorded for this track's model
        cfg = session.scalars(select(ConfigRecord).order_by(ConfigRecord.id).limit(1)).first()
        if cfg is None:
            raise ValueError(f"no start config available for track {slot.track_slug!r}")
        start_config_id = cfg.id

    rules = dict(tournament.rules or {})
    grant = _resolve_run_grant(session, tournament, slot, track)
    ws_name = (
        f"arena:{tournament.slug}:{slot.track_slug}:"
        f"{enrollment.agent_kind}@{enrollment.agent_version}"
    )
    ws_body: dict[str, Any] = {
        "name": ws_name,
        "labels": ["arena", f"tournament:{tournament.slug}", f"track:{slot.track_slug}"],
        "target": {"track": slot.track_slug},
        "search": {
            "start": {"config": str(start_config_id)},
            "levers": dict(rules.get("allowed_levers") or {}),
            "datasets": "validation",
        },
        "grant": grant,
        "isolated": True,
        "hands_off": bool(rules.get("hands_off", True)),
        "annotations": {
            "arena_tournament": tournament.slug,
            "arena_run_id": run.id,
            "arena_enrollment_id": enrollment.id,
            "arena_track_slot_id": slot.id,
        },
    }
    agent_spec = _agent_spec_for_run(kind_row, tournament, enrollment)
    ws = create_workspace(
        session, ws_body, owner=owner, actor=f"arena:{tournament.slug}", agent=agent_spec
    )
    confirm_workspace(session, ws, actor=f"arena:{tournament.slug}")
    run.workspace_id = ws.id
    run.status = ArenaRunStatus.RUNNING.value
    run.started_at = now()
    session.flush()
    return ws


def _launch_smoke_check_workspace(session: Session, check: ArenaAgentCheck) -> Workspace:
    """Option B smoke check: 0-GPU isolated Workspace on the mock-engine CPU machine."""
    cfg = arena_settings(session)
    machine_name = str(cfg.get("smoke_check_machine") or "").strip()
    if not machine_name:
        m = session.scalars(select(Machine).where(Machine.gpu_count == 0).limit(1)).first()
        if m is None:
            raise ValueError(
                "no smoke_check_machine configured in Settings -> Arena "
                "(and no 0-GPU mock machine registered)"
            )
        machine_name = m.name
    bench_slug = str(cfg.get("smoke_check_benchmark_slug") or "autotune-quickstart-v1")
    timeout_min = int(cfg.get("smoke_check_timeout_minutes") or 10)
    kind_row = _agent_kind_row(session, check.agent_kind, check.agent_version)
    if kind_row is None:
        raise ValueError(f"agent {check.agent_kind}@{check.agent_version} not registered")
    owner = _owner_user(session, kind_row.owner_id)
    if owner is None:
        raise ValueError("no user to own smoke-check workspace")

    # Ensure a minimal mock start config exists
    start_cfg = session.scalars(select(ConfigRecord).order_by(ConfigRecord.id).limit(1)).first()
    if start_cfg is None:
        from app.plugin_api import parse_recipe

        parsed = parse_recipe("sglang serve --model mock-model --tp 1")
        start_cfg = record_config(
            session, parsed.recipe, model="mock/quickstart", origin_kind="arena_smoke_check"
        )

    doc = target_document_from_input(
        {
            "model": {"hf_id": "mock/quickstart", "served_name": "mock-model"},
            "card_type": "CPU",
            "benchmark": bench_slug,
            "objective": "throughput",
        },
        benchmark_hash="mock-smoke",
    )
    target = create_target(session, doc, actor="plugin:arena")
    agent_spec = {
        "kind": kind_row.kind,
        "version": kind_row.version,
        "params": {},
        "contract": kind_row.contract,
        "hosting": kind_row.hosting,
        "capabilities": list(kind_row.capabilities or []),
        "image": {"tag": kind_row.image, "digest": ""} if kind_row.image else None,
    }
    ws = create_workspace(
        session,
        {
            "name": f"arena-smoke:{check.agent_kind}@{check.agent_version}",
            "labels": ["arena", "smoke_check"],
            "target": {"id": str(target.id)},
            "search": {"start": {"config": str(start_cfg.id)}},
            "grant": {
                "cards": [{"machine": machine_name, "count": 0}],
                "hours": max(0.05, timeout_min / 60.0),
            },
            "isolated": True,
            "hands_off": True,
            "annotations": {"arena_agent_check_id": check.id},
        },
        owner=owner,
        actor="plugin:arena",
        agent=agent_spec,
    )
    confirm_workspace(session, ws, actor="plugin:arena")
    check.workspace_id = ws.id
    check.status = AgentCheckStatus.RUNNING.value
    session.flush()
    return ws


def _evaluate_smoke_check(session: Session, check: ArenaAgentCheck, ws: Workspace) -> None:
    jobs = list(session.scalars(select(Job).where(Job.workspace_id == ws.id)).all())
    done_jobs = [j for j in jobs if j.status == JobStatus.DONE.value]
    res = workspace_results(session, ws)
    final_ok = any(
        r.get("declared") == "final" and (r.get("final_check") or {}).get("status") == "passed"
        for r in res
    )
    steps = [
        {
            "name": "heartbeat",
            "ok": ws.last_heartbeat is not None,
            "detail": (
                f"last heartbeat {ws.last_heartbeat.isoformat()}"
                if ws.last_heartbeat
                else "agent never sent a heartbeat"
            ),
        },
        {
            "name": "job_executed",
            "ok": len(done_jobs) >= 1,
            "detail": f"{len(done_jobs)} completed job(s) out of {len(jobs)}",
        },
        {
            "name": "final_declared",
            "ok": final_ok,
            "detail": "final result declared and passed final check"
            if final_ok
            else "no final result passed final check",
        },
        {
            "name": "clean_stop",
            "ok": ws.outcome in ("completed", "stopped", "deadline", "budget"),
            "detail": f"workspace outcome={ws.outcome or ws.status}",
        },
    ]
    check.checks = steps
    passed = all(s["ok"] for s in steps)
    check.status = AgentCheckStatus.PASSED.value if passed else AgentCheckStatus.FAILED.value
    if not passed:
        failed_names = [s["name"] for s in steps if not s["ok"]]
        check.error = f"failed smoke checks: {', '.join(failed_names)}"
    check.finished_at = now()
    record_event(
        session,
        f"arena_agent_check_{check.status}",
        plugin="arena",
        payload={"check_id": check.id, "agent": f"{check.agent_kind}@{check.agent_version}"},
    )


def _reconcile_checks(session: Session) -> None:
    cfg = arena_settings(session)
    max_conc = int(cfg.get("smoke_check_max_concurrent") or 2)
    running = list(
        session.scalars(
            select(ArenaAgentCheck).where(ArenaAgentCheck.status == AgentCheckStatus.RUNNING.value)
        ).all()
    )
    for chk in running:
        ws = session.get(Workspace, chk.workspace_id) if chk.workspace_id else None
        if ws is None:
            chk.status = AgentCheckStatus.FAILED.value
            chk.error = "smoke-check workspace vanished"
            chk.finished_at = now()
        elif ws.status == WorkspaceStatus.STOPPED.value:
            _evaluate_smoke_check(session, chk, ws)

    active_count = len(
        session.scalars(
            select(ArenaAgentCheck.id).where(
                ArenaAgentCheck.status == AgentCheckStatus.RUNNING.value
            )
        ).all()
    )
    for chk in session.scalars(
        select(ArenaAgentCheck)
        .where(ArenaAgentCheck.status == AgentCheckStatus.QUEUED.value)
        .order_by(ArenaAgentCheck.id)
    ).all():
        if active_count >= max_conc:
            break
        kind_row = _agent_kind_row(session, chk.agent_kind, chk.agent_version)
        if kind_row is None:
            chk.status = AgentCheckStatus.FAILED.value
            chk.error = "agent kind not registered"
            chk.finished_at = now()
            continue
        if kind_row.hosting != "hosted":
            continue  # external agents pull via /agents/{kind}/claim
        try:
            _launch_smoke_check_workspace(session, chk)
            active_count += 1
        except Exception as exc:  # noqa: BLE001
            chk.status = AgentCheckStatus.FAILED.value
            chk.error = str(exc)[:500]
            chk.finished_at = now()


def _reconcile_initializing_slots(session: Session) -> None:
    """Watch fresh Tracks measuring their initial reference baseline."""
    slots = list(
        session.scalars(
            select(ArenaTrackSlot).where(
                ArenaTrackSlot.status == TrackSlotStatus.INITIALIZING.value
            )
        ).all()
    )
    for slot in slots:
        track = session.scalars(
            select(BaselineTrack).where(BaselineTrack.slug == slot.track_slug)
        ).first()
        if track is None:
            slot.init_error = f"track {slot.track_slug!r} vanished"
            continue
        # If reference was confirmed out-of-band (e.g., via Hub UI), activate immediately!
        snap, rev, ref = sync.live_track_snapshot(session, track)
        if ref is not None:
            _activate_slot(session, slot, snap, rev, ref)
            continue
        if not slot.init_submission_id:
            continue
        sub = session.get(BaselineSubmission, slot.init_submission_id)
        if sub is None:
            continue
        if sub.status == BaselineSubmissionStatus.MEASURED.value:
            m = latest_measurement_for_submission(session, sub.id)
            if m is not None:
                confirm_track_reference_sync(
                    session,
                    track,
                    m,
                    margin_points=float(slot.init_margin_points or 2.0),
                )
                snap, rev, ref = sync.live_track_snapshot(session, track)
                _activate_slot(session, slot, snap, rev, ref)
        elif sub.status in (
            BaselineSubmissionStatus.FAILED.value,
            BaselineSubmissionStatus.ABORTED.value,
        ):
            slot.init_error = f"baseline init entry #{sub.id} {sub.status}: {sub.error or ''}"[:500]


def _activate_slot(
    session: Session,
    slot: ArenaTrackSlot,
    snap: dict[str, Any],
    rev: str,
    ref: dict[str, Any] | None,
) -> None:
    slot.pinned_snapshot = snap
    slot.pinned_revision_id = rev
    if ref is not None:
        slot.pinned_reference_measurement_id = ref.get("measurement_id")
        if ref.get("objective_value") is not None:
            slot.pinned_reference_value = float(ref["objective_value"])
        if ref.get("config_id") is not None:
            slot.pinned_start_config_id = int(ref["config_id"])
    slot.status = TrackSlotStatus.ACTIVE.value
    slot.init_error = ""
    slot.synced_at = now()
    tournament = session.get(ArenaTournament, slot.tournament_id)
    if tournament is not None:
        sync.schedule_backfill_for_slot(session, tournament, slot, trigger_reason="track_added")
        record_event(
            session,
            "arena_track_slot_activated",
            plugin="arena",
            payload={"tournament": tournament.slug, "track": slot.track_slug, "revision": rev},
        )


def _schedule_allows_launch(tournament: ArenaTournament) -> bool:
    if tournament.status != TournamentStatus.OPEN.value:
        return False
    sched = dict(tournament.schedule or {})
    mode = str(sched.get("mode") or "immediate")
    if mode == "window":
        if sched.get("window_open") is False:
            return False
    if mode == "wave":
        if sched.get("wave_open") is False:
            return False
    return True


def _concurrency_ok(
    session: Session, tournament: ArenaTournament, enrollment: ArenaEnrollment
) -> bool:
    sched = dict(tournament.schedule or {})
    defaults = arena_settings(session)
    max_total = int(
        sched.get("max_concurrent_runs") or defaults.get("default_max_concurrent_runs") or 4
    )
    max_per = int(
        sched.get("max_concurrent_per_agent")
        or defaults.get("default_max_concurrent_per_agent")
        or 2
    )
    running_in_t = list(
        session.scalars(
            select(ArenaRun).where(
                ArenaRun.tournament_id == tournament.id,
                ArenaRun.status == ArenaRunStatus.RUNNING.value,
            )
        ).all()
    )
    if len(running_in_t) >= max_total:
        return False
    running_for_enr = sum(1 for r in running_in_t if r.enrollment_id == enrollment.id)
    return running_for_enr < max_per


def _harvest_finished_run(
    session: Session,
    tournament: ArenaTournament,
    slot: ArenaTrackSlot,
    run: ArenaRun,
    ws: Workspace,
) -> None:
    summ = workspace_summary(session, ws)
    usage = dict(summ.get("usage") or {})
    run.usage = {
        "wall_clock_hours": float(usage.get("hours") or 0.0),
        "gpu_hours": float(usage.get("gpu_hours") or ws.gpu_hours or 0.0),
        "llm_input_tokens": int(usage.get("llm_input_tokens") or ws.llm_input_tokens or 0),
        "llm_cached_input_tokens": int(
            usage.get("llm_cached_input_tokens") or ws.llm_cached_input_tokens or 0
        ),
        "llm_output_tokens": int(usage.get("llm_output_tokens") or ws.llm_output_tokens or 0),
        "llm_cost_usd": float(usage.get("llm_cost_usd") or ws.llm_cost_usd or 0.0),
        "measured_configs": int(summ.get("measured_configs") or 0),
    }

    final = summ.get("final")
    all_res = workspace_results(session, ws)
    final_row = next((r for r in all_res if r.get("declared") == "final"), None)

    if final and final_row and (final.get("final_check") or {}).get("status") == "passed":
        raw_val = final.get("mean")
        if raw_val is None:
            raw_val = (final_row.get("objective") or {}).get("mean")
        run.final_config_id = (
            int(final["config"]) if str(final.get("config") or "").isdigit() else None
        )
        run.raw_objective = float(raw_val) if raw_val is not None else None
        run.feasible = True
        run.metrics = {
            k: v.get("mean")
            for k, v in (final_row.get("metrics") or {}).items()
            if isinstance(v, dict) and v.get("mean") is not None
        }
        run.reference_value = (
            run.reference_value if run.reference_value is not None else slot.pinned_reference_value
        )
        sc = scoring.default_scoring(tournament.scoring)
        run.normalized_score = scoring.normalize_single(
            run.raw_objective,
            run.reference_value,
            direction=scoring.slot_direction(slot),
            feasible=True,
            normalizer=sc["normalizer"],
            failure_policy=sc["failure_policy"],
        )
        run.status = ArenaRunStatus.COMPLETED.value
        handoff_mode = str((tournament.rules or {}).get("hub_handoff") or "off")
        if handoff_mode == "approve":
            run.hub_handoff_status = "pending_approval"
        elif handoff_mode == "auto":
            run.hub_handoff_status = "pending_approval"  # auto-submitted via API/helper
        else:
            run.hub_handoff_status = "skipped"
    else:
        run.feasible = False
        sc = scoring.default_scoring(tournament.scoring)
        run.normalized_score = scoring.normalize_single(
            None,
            run.reference_value or slot.pinned_reference_value,
            direction=scoring.slot_direction(slot),
            feasible=False,
            normalizer=sc["normalizer"],
            failure_policy=sc["failure_policy"],
        )
        run.status = ArenaRunStatus.FAILED.value
        run.error = (
            f"workspace ended without a passing final check (outcome={ws.outcome or ws.status})"
        )
        run.hub_handoff_status = "skipped"

    run.finished_at = now()
    record_event(
        session,
        f"arena_run_{run.status}",
        plugin="arena",
        payload={
            "tournament": tournament.slug,
            "run_id": run.id,
            "workspace_id": ws.id,
            "normalized_score": run.normalized_score,
            "feasible": run.feasible,
        },
    )


def _reconcile_runs(session: Session) -> None:
    # 1. Harvest finished running workspaces
    for run in session.scalars(
        select(ArenaRun)
        .where(ArenaRun.status == ArenaRunStatus.RUNNING.value)
        .order_by(ArenaRun.id)
    ).all():
        ws = session.get(Workspace, run.workspace_id) if run.workspace_id else None
        if ws is None:
            run.status = ArenaRunStatus.FAILED.value
            run.error = "linked workspace not found"
            run.finished_at = now()
            continue
        if ws.status == WorkspaceStatus.STOPPED.value:
            tournament = session.get(ArenaTournament, run.tournament_id)
            slot = session.get(ArenaTrackSlot, run.track_slot_id)
            if tournament and slot:
                _harvest_finished_run(session, tournament, slot, run, ws)

    # 2. Launch scheduled HOSTED runs respecting schedule & concurrency caps
    for run in session.scalars(
        select(ArenaRun)
        .where(ArenaRun.status == ArenaRunStatus.SCHEDULED.value)
        .order_by(ArenaRun.id)
    ).all():
        tournament = session.get(ArenaTournament, run.tournament_id)
        slot = session.get(ArenaTrackSlot, run.track_slot_id)
        enrollment = session.get(ArenaEnrollment, run.enrollment_id)
        if not tournament or not slot or not enrollment:
            continue
        if slot.status != TrackSlotStatus.ACTIVE.value or (
            enrollment.status != EnrollmentStatus.ACTIVE.value
        ):
            continue
        if not _schedule_allows_launch(tournament):
            continue
        kind_row = _agent_kind_row(session, enrollment.agent_kind, enrollment.agent_version)
        if kind_row is None or kind_row.hosting != "hosted":
            continue  # external runners claim via POST /agents/{kind}/claim
        if not _concurrency_ok(session, tournament, enrollment):
            continue
        try:
            launch_arena_workspace(session, tournament, slot, enrollment, run)
        except Exception as exc:  # noqa: BLE001
            run.status = ArenaRunStatus.FAILED.value
            run.error = f"failed to launch workspace: {exc}"[:500]
            run.finished_at = now()


def claim_next_work(
    session: Session,
    *,
    agent_kind: str,
    agent_version: str | None,
    caller_user_id: int,
    is_admin: bool = False,
) -> dict[str, Any] | None:
    """Pull-based claim for external agent runners: claims either a queued smoke check
    or the oldest eligible scheduled ArenaRun, creating & confirming the Workspace ONLY
    when the runner is actively claiming (so zero GPUs are held while offline)."""
    ah = agent_hosting_settings(session)
    api_url = str(ah.get("api_url") or "/api/v1").rstrip("/")

    # 1. Check queued smoke checks first
    chk_q = (
        select(ArenaAgentCheck)
        .where(
            ArenaAgentCheck.agent_kind == agent_kind,
            ArenaAgentCheck.status == AgentCheckStatus.QUEUED.value,
        )
        .order_by(ArenaAgentCheck.id)
    )
    if agent_version:
        chk_q = chk_q.where(ArenaAgentCheck.agent_version == agent_version)
    for chk in session.scalars(chk_q).all():
        kind_row = _agent_kind_row(session, chk.agent_kind, chk.agent_version)
        if kind_row is None or kind_row.hosting != "external":
            continue
        if not is_admin and kind_row.owner_id is not None and kind_row.owner_id != caller_user_id:
            continue
        ws = _launch_smoke_check_workspace(session, chk)
        token = issue_workspace_token(session, ws)
        return {
            "kind": "smoke_check",
            "check_id": chk.id,
            "agent_kind": chk.agent_kind,
            "agent_version": chk.agent_version,
            "workspace_id": str(ws.id),
            "workspace_token": token,
            "api_url": api_url,
            "llm_proxy_url": f"{api_url}/llm-proxy",
        }

    # 2. Claim oldest eligible scheduled ArenaRun
    enr_q = select(ArenaEnrollment).where(
        ArenaEnrollment.agent_kind == agent_kind,
        ArenaEnrollment.status == EnrollmentStatus.ACTIVE.value,
    )
    if agent_version:
        enr_q = enr_q.where(ArenaEnrollment.agent_version == agent_version)
    enrollments = list(session.scalars(enr_q.order_by(ArenaEnrollment.id)).all())
    enr_ids = []
    for enr in enrollments:
        kind_row = _agent_kind_row(session, enr.agent_kind, enr.agent_version)
        if kind_row is None or kind_row.hosting != "external":
            continue
        if not is_admin and enr.owner_id is not None and enr.owner_id != caller_user_id:
            continue
        enr_ids.append(enr.id)
    if not enr_ids:
        return None

    for run in session.scalars(
        select(ArenaRun)
        .where(
            ArenaRun.enrollment_id.in_(enr_ids),
            ArenaRun.status == ArenaRunStatus.SCHEDULED.value,
        )
        .order_by(ArenaRun.id)
    ).all():
        tournament = session.get(ArenaTournament, run.tournament_id)
        slot = session.get(ArenaTrackSlot, run.track_slot_id)
        enrollment = session.get(ArenaEnrollment, run.enrollment_id)
        if not tournament or not slot or not enrollment:
            continue
        if slot.status != TrackSlotStatus.ACTIVE.value or not _schedule_allows_launch(tournament):
            continue
        if not _concurrency_ok(session, tournament, enrollment):
            continue
        ws = launch_arena_workspace(session, tournament, slot, enrollment, run)
        token = issue_workspace_token(session, ws)
        return {
            "kind": "arena_run",
            "run_id": run.id,
            "tournament": tournament.slug,
            "track_slug": slot.track_slug,
            "agent_kind": enrollment.agent_kind,
            "agent_version": enrollment.agent_version,
            "workspace_id": str(ws.id),
            "workspace_token": token,
            "api_url": api_url,
            "llm_proxy_url": f"{api_url}/llm-proxy",
        }
    return None


def advance_arena(supervisor, session: Session) -> None:
    """Worker tick step: reconcile smoke checks, fresh track inits, hosted launches & harvests."""
    _reconcile_checks(session)
    _reconcile_initializing_slots(session)
    _reconcile_runs(session)
