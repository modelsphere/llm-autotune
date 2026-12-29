"""Arena tick controller, tournament-scoped smoke checks, fresh-track auto-init,
and hosted tournament runs."""

from __future__ import annotations

import logging
from typing import Any

from app.plugin_api import (
    AgentKindRow,
    ApiError,
    Job,
    JobStatus,
    LLMBenchClient,
    User,
    Workspace,
    WorkspaceRefused,
    WorkspaceStatus,
    arena_hosting_ready,
    arena_settings,
    benchmark_reference,
    confirm_workspace,
    create_target,
    create_workspace,
    ensure_benchmark,
    get_settings,
    now,
    recipe_from_fields,
    record_config,
    record_event,
    registered_params,
    settle_managed_usage,
    target_document_from_input,
    workspace_final_measurement,
    workspace_outcome,
    workspace_results,
    workspace_summary,
)
from autotune_hub.public import (
    BaselineSubmission,
    BaselineSubmissionStatus,
    BaselineTrack,
    confirm_track_reference_sync,
    latest_measurement_for_submission,
)
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from autotune_arena import api_helpers as h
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
    return None


def _resolve_run_grant(
    session: Session,
    tournament: ArenaTournament,
    slot: ArenaTrackSlot,
    track: BaselineTrack,
) -> dict[str, Any]:
    budget = h.effective_budget(tournament, slot)
    cards = budget["cards_per_node"]
    hours = budget["wall_clock_hours"]
    if budget.get("gpu_hours") is not None:
        hours = min(hours, budget["gpu_hours"] / (cards * budget["nodes_count"]))
    llm: dict[str, Any] = {}
    if budget.get("llm_tokens") is not None:
        llm["tokens"] = int(budget["llm_tokens"])
    if budget.get("llm_cost_usd") is not None:
        llm["cost_usd"] = float(budget["llm_cost_usd"])

    grant: dict[str, Any] = {
        "hours": hours,
        "nodes_count": budget["nodes_count"],
        "max_gpus": budget["max_gpus"],
        "gang_name": budget["gang_name"],
        "llm": llm,
        "cards_per_node": cards,
    }
    if budget.get("max_deployments") is not None:
        grant["max_deployments"] = int(budget["max_deployments"])

    grant.update(h.run_placement(session, tournament, slot, track))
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
        "params": registered_params(kind_row, enrollment.params or {}),
        "contract": kind_row.contract,
        "hosting": kind_row.hosting,
        "capabilities": list(kind_row.capabilities or []),
        "image": {"tag": kind_row.image, "digest": ""} if kind_row.image else None,
    }
    spec["llm"] = {"metered": True}
    if endpoint_id is not None:
        spec["llm"] = {"endpoint": int(endpoint_id), "metered": True}
    return spec


def launch_arena_workspace(
    session: Session,
    tournament: ArenaTournament,
    slot: ArenaTrackSlot,
    enrollment: ArenaEnrollment,
    run: ArenaRun,
) -> Workspace:
    """Create and confirm an isolated, hands-off Core Workspace for an ArenaRun."""
    track = sync.slot_track(session, slot)
    if track is None:
        raise ValueError(f"track {slot.track_slug!r} not found")
    kind_row = _agent_kind_row(session, enrollment.agent_kind, enrollment.agent_version)
    if kind_row is None:
        raise ValueError(f"agent kind {enrollment.agent_kind}@{enrollment.agent_version} not found")
    h.require_candidate(kind_row)
    if not h.has_passed_smoke_check(session, kind_row.kind, kind_row.version):
        raise ValueError("agent verification required")
    owner = _owner_user(session, enrollment.owner_id)
    if owner is None:
        raise ValueError("no owner user available to own arena workspace")

    start_config_id = slot.pinned_start_config_id
    if not sync.dispatchable(session, slot, track):
        raise ValueError("track needs a pinned reference and target before dispatch")
    if run.pinned_revision_id != slot.pinned_revision_id:
        raise ValueError("scheduled track revision is no longer current")

    run.evidence = {
        "track_id": slot.track_id,
        "target_id": slot.target_id,
        "target_revision": slot.target_revision,
        "start_config_id": start_config_id,
        "reference_value": slot.pinned_reference_value,
        "reference_measurement_id": slot.pinned_reference_measurement_id,
        "track_revision": slot.pinned_revision_id,
    }
    rules = dict(tournament.rules or {})
    grant = _resolve_run_grant(session, tournament, slot, track)
    ws_name = (
        f"arena:{tournament.slug}:{track.slug}:"
        f"{enrollment.agent_kind}@{enrollment.agent_version}"
    )
    ws_body: dict[str, Any] = {
        "name": ws_name,
        "labels": ["arena", f"tournament:{tournament.slug}", f"track:{track.slug}"],
        "target": {"id": slot.target_id, "revision": slot.target_revision},
        "search": {
            "start": {"config": str(start_config_id)},
            "levers": dict(rules.get("allowed_levers") or {}),
            "datasets": "validation",
        },
        "grant": grant,
        "isolated": True,
        "hands_off": True,
        "annotations": {
            "arena_tournament": tournament.slug,
            "arena_run_id": run.id,
            "arena_enrollment_id": enrollment.id,
            "arena_track_slot_id": slot.id,
        },
    }
    agent_spec = _agent_spec_for_run(kind_row, tournament, enrollment)
    ws = create_workspace(
        session, ws_body, owner=owner, actor=f"arena:{tournament.slug}", agent=agent_spec,
        track_revision_id=slot.pinned_revision_id,
    )
    ws.search = {
        **ws.search,
        "start_source": {
            "kind": "arena_slot",
            "slot_id": slot.id,
            "config_id": str(start_config_id),
            "revision": slot.pinned_revision_id,
        },
    }
    confirm_workspace(session, ws, actor=f"arena:{tournament.slug}")
    run.workspace_id = ws.id
    run.status = ArenaRunStatus.RUNNING.value
    run.started_at = now()
    session.flush()
    return ws


def smoke_placement(session: Session, tournament: ArenaTournament) -> dict[str, Any]:
    """Use only the selected tournament's placement, including any node restrictions."""
    if tournament.pool_id or tournament.pinned_node_ids:
        pool_id, nodes = h.resolve_arena_placement(
            session, pool_ref=tournament.pool_id, node_refs=tournament.pinned_node_ids
        )
        if pool_id:
            return {"pool": pool_id, "nodes": nodes}
        raise ValueError("the tournament resource pool is unavailable")
    # A tournament may delegate placement to each track. Use the first active
    # slot with an eligible pool, never an arbitrary machine on the platform.
    slots = session.scalars(
        select(ArenaTrackSlot)
        .where(
            ArenaTrackSlot.tournament_id == tournament.id,
            ArenaTrackSlot.status == TrackSlotStatus.ACTIVE.value,
        )
        .order_by(ArenaTrackSlot.id)
    )
    for slot in slots:
        track = sync.slot_track(session, slot)
        if not track:
            continue
        try:
            grant = _resolve_run_grant(session, tournament, slot, track)
        except (ApiError, ValueError):
            continue
        return {key: grant[key] for key in ("pool", "nodes", "candidate_pool_ids") if key in grant}
    raise ValueError("bind a tournament pool or add an active track with a resource pool")


_CHECK_BENCHMARK = "autotune-quickstart-v1"


def _smoke_benchmark() -> dict:
    client = LLMBenchClient(max_attempts=1)
    try:
        if get_settings().llmbench_ensure_benchmarks:
            ensure_benchmark(client, _CHECK_BENCHMARK)
        benchmark = client.get_benchmark(_CHECK_BENCHMARK)
    except Exception as exc:
        raise ValueError("could not load the built-in check benchmark from LLMBench") from exc
    if not benchmark or not benchmark.get("is_locked") or not benchmark.get("config_hash"):
        raise ValueError(f"LLMBench needs a locked {_CHECK_BENCHMARK} benchmark")
    return benchmark


def _launch_smoke_check_workspace(session: Session, check: ArenaAgentCheck) -> Workspace:
    """Exercise the full agent contract without loading weights or allocating GPUs."""
    tournament = session.scalar(
        select(ArenaTournament).where(ArenaTournament.slug == check.tournament_slug)
    )
    if tournament is None or tournament.status not in (
        TournamentStatus.OPEN.value, TournamentStatus.DRAFT.value
    ):
        raise ValueError("select an open tournament and run the check again")
    placement = smoke_placement(session, tournament)
    cfg = arena_settings(session)
    timeout_min = int(cfg.get("smoke_check_timeout_minutes") or 10)
    kind_row = _agent_kind_row(session, check.agent_kind, check.agent_version)
    if kind_row is None:
        raise ValueError(f"agent {check.agent_kind}@{check.agent_version} not registered")
    owner = _owner_user(session, kind_row.owner_id)
    if owner is None:
        raise ValueError("no user to own smoke-check workspace")

    h.require_candidate(kind_row)
    # The smoke workspace must not inherit a real model, files or engine image.
    recipe = recipe_from_fields(
        engine="sglang",
        image=cfg["smoke_check_image"],
        served_model_name="mock-model",
        engine_args={"tp": 1},
    )
    start_cfg = record_config(
        session, recipe, model="mock/quickstart", origin_kind="arena_smoke_check"
    )

    benchmark = _smoke_benchmark()
    doc = target_document_from_input(
        {
            "model": {"hf_id": "mock/quickstart", "served_name": "mock-model"},
            "card_type": "CPU",
            "benchmark": _CHECK_BENCHMARK,
            "objective": "perf_guidellm_sweep.output_tps",
        },
        benchmark_hash=benchmark["config_hash"],
    )
    doc["benchmark"] = benchmark_reference({**benchmark, "slug": _CHECK_BENCHMARK})
    target = create_target(session, doc, actor="plugin:arena")
    agent_spec = {
        "kind": kind_row.kind,
        "version": kind_row.version,
        "params": registered_params(kind_row, {}),
        "llm": {"metered": True},
        "contract": kind_row.contract,
        "hosting": kind_row.hosting,
        "capabilities": list(kind_row.capabilities or []),
        "image": {"tag": kind_row.image, "digest": ""} if kind_row.image else None,
    }
    budget = tournament.budget or {}
    if budget.get("llm_mode", "fixed") == "fixed" and budget.get("llm_endpoint_id"):
        agent_spec["llm"]["endpoint"] = budget["llm_endpoint_id"]
    ws = create_workspace(
        session,
        {
            "name": f"arena-smoke:{check.agent_kind}@{check.agent_version}",
            "labels": ["arena", "smoke_check"],
            "target": {"id": str(target.id)},
            "search": {"start": {"config": str(start_cfg.id)}},
            "grant": {
                **placement,
                "llm": {"tokens": 50000},
                "cards_per_node": 0,
                "hours": max(0.05, timeout_min / 60.0),
            },
            "isolated": True,
            "hands_off": True,
            "annotations": {
                "arena_agent_check_id": check.id, "arena_tournament": tournament.slug,
            },
        },
        owner=owner,
        actor="plugin:arena",
        agent=agent_spec,
    )
    confirm_workspace(session, ws, actor="plugin:arena", cpu_only=True)
    check.workspace_id = ws.id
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
            "ok": workspace_outcome(ws) in ("completed", "stopped", "deadline", "budget"),
            "detail": f"workspace outcome={workspace_outcome(ws) or ws.status}",
        },
    ]
    passed = all(s["ok"] for s in steps)
    status = AgentCheckStatus.PASSED if passed else AgentCheckStatus.FAILED
    if not h.transition_check(session, check, status):
        return  # cancellation won while the worker was collecting evidence
    check.checks = steps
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
            if not h.transition_check(session, chk, AgentCheckStatus.FAILED):
                continue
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
        if not arena_hosting_ready(session):
            if not chk.error and h.transition_check(session, chk, AgentCheckStatus.QUEUED):
                chk.error = "waiting for isolated Arena hosting"
            break
        # Claim before creating any Workspace. A competing cancellation or
        # second worker must not leave an orphan running, even on SQLite.
        if not h.transition_check(session, chk, AgentCheckStatus.RUNNING):
            continue
        chk.error = ""
        kind_row = _agent_kind_row(session, chk.agent_kind, chk.agent_version)
        if kind_row is None:
            chk.status = AgentCheckStatus.FAILED.value
            chk.error = "agent kind not registered"
            chk.finished_at = now()
            continue
        try:
            with session.begin_nested():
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
            select(ArenaTrackSlot).join(ArenaTournament).where(
                ArenaTrackSlot.status == TrackSlotStatus.INITIALIZING.value,
                ArenaTournament.status != TournamentStatus.ARCHIVED.value,
            ).with_for_update(of=ArenaTournament, skip_locked=True)
        ).all()
    )
    for slot in slots:
        track = sync.slot_track(session, slot)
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
                try:
                    confirm_track_reference_sync(
                        session, track, m, margin_points=float(slot.init_margin_points or 2.0)
                    )
                except ValueError as exc:
                    slot.init_error = str(exc)
                    continue
                snap, rev, ref = sync.live_track_snapshot(session, track)
                if ref is not None:
                    _activate_slot(session, slot, snap, rev, ref)
                else:
                    slot.init_error = "confirm a reference matching the current benchmark"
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
    sync.pin_target(session, slot)
    if ref is not None:
        slot.pinned_reference_measurement_id = ref.get("measurement_id")
        if ref.get("objective_value") is not None:
            slot.pinned_reference_value = float(ref["objective_value"])
        if not slot.pinned_start_config_id and ref.get("config_id") is not None:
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


def _reconcile_pins(session: Session) -> set[int]:
    """Only compatible changes may advance an active slot automatically."""
    blocked = set()
    rows = session.execute(
        select(ArenaTrackSlot, ArenaTournament, BaselineTrack)
        .join(ArenaTournament, ArenaTournament.id == ArenaTrackSlot.tournament_id)
        .outerjoin(BaselineTrack, BaselineTrack.id == ArenaTrackSlot.track_id)
        .where(
            ArenaTrackSlot.status == TrackSlotStatus.ACTIVE.value,
            ArenaTournament.status == TournamentStatus.OPEN.value,
        )
    ).all()
    for slot, tournament, track in rows:
        if not track:
            blocked.add(slot.id)
            continue
        try:
            with session.begin_nested():
                _, revision, ref = sync.live_track_snapshot(session, track)
                if ref and (not slot.target_id or revision != slot.pinned_revision_id):
                    # Recheck under the same tournament lock as archival. Ordinary
                    # read-only checks on unchanged pins do not need to take it.
                    locked = session.scalar(select(ArenaTournament.id).where(
                        ArenaTournament.id == tournament.id,
                        ArenaTournament.status == TournamentStatus.OPEN.value,
                    ).with_for_update(skip_locked=True))
                    if locked is None:
                        blocked.add(slot.id)
                        continue
                if revision == slot.pinned_revision_id:
                    if not slot.target_id and ref:
                        sync.pin_target(session, slot)  # upgrade a matching legacy slot
                elif ref and tournament.pin_sync_policy != "manual":
                    impact = sync.preview_sync(session, tournament, slot, track)["impact"]
                    if impact != "breaking":
                        sync.apply_sync(session, tournament, slot, track)
        except Exception:
            logger.exception("failed to synchronize track slot %s", slot.id)
            blocked.add(slot.id)
            continue
        if not sync.dispatchable(session, slot, track):
            blocked.add(slot.id)
    return blocked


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
    if running_for_enr >= max_per:
        return False
    running_for_user = session.scalar(
        select(func.count(ArenaRun.id))
        .join(ArenaEnrollment, ArenaEnrollment.id == ArenaRun.enrollment_id)
        # Older versions could archive with a running row. Once its workspace
        # has stopped, the frozen record must not consume a live user slot.
        .join(Workspace, Workspace.id == ArenaRun.workspace_id)
        .where(
            Workspace.status != WorkspaceStatus.STOPPED.value,
            ArenaRun.status == ArenaRunStatus.RUNNING.value,
            ArenaEnrollment.owner_id == enrollment.owner_id,
        )
    )
    return running_for_user < defaults["max_concurrent_per_user"]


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
        "llm_cost_usd": usage.get("llm_cost_usd", float(ws.llm_cost_usd or 0.0)),
        "measured_configs": int(summ.get("measured_configs") or 0),
    }

    evidence = workspace_final_measurement(session, ws)
    if (
        evidence
        and run.pinned_benchmark_hash
        and (evidence["benchmark_hash"] != run.pinned_benchmark_hash)
    ):
        run.status = ArenaRunStatus.INVALID.value
        run.invalidated_reason = "final benchmark does not match the scheduled revision"
        run.error = run.invalidated_reason
        run.finished_at = now()
        record_event(session, "arena_run_invalid", plugin="arena", payload={"run_id": run.id})
        return
    if evidence:
        run.final_config_id = evidence["config_id"]
        run.raw_objective = evidence["value"]
        run.metrics = evidence["metrics"]
        run.final_job_id = evidence["job_id"]
        run.final_result_id = evidence["result_id"]
        run.evidence = {
            **(run.evidence or {}), "reports": evidence.get("reports", []),
            "cards": evidence.get("cards"),
        }
        run.feasible = sync.judge(run, slot)
        run.reference_value = (
            run.reference_value if run.reference_value is not None else slot.pinned_reference_value
        )
        sc = scoring.default_scoring(tournament.scoring)
        run.normalized_score = scoring.normalize_single(
            run.judged_objective,
            run.reference_value,
            direction=scoring.slot_direction(slot),
            feasible=run.feasible,
            normalizer=sc["normalizer"],
            failure_policy=sc["failure_policy"],
        )
        run.status = ArenaRunStatus.COMPLETED.value
        handoff_mode = str((tournament.rules or {}).get("hub_handoff") or "off")
        if not run.feasible:
            run.hub_handoff_status = "skipped"
        elif handoff_mode in ("approve", "auto"):
            run.hub_handoff_status = "pending_approval"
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
            "workspace ended without a passing final check "
            f"(outcome={workspace_outcome(ws) or ws.status})"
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
    blocked = _reconcile_pins(session)
    # A concurrent withdrawal or archive owns the tournament first. Skip it
    # until the next tick, without blocking unrelated tournaments.
    def attempts(status):
        stmt = select(ArenaRun).join(ArenaTournament).where(
            ArenaRun.status == status,
            ArenaTournament.status != TournamentStatus.ARCHIVED.value,
        )
        if status == ArenaRunStatus.RUNNING.value:
            # Leave ongoing work unlocked for withdrawal until it needs harvesting.
            stmt = stmt.outerjoin(Workspace, Workspace.id == ArenaRun.workspace_id).where(
                or_(Workspace.id.is_(None), Workspace.status == WorkspaceStatus.STOPPED.value)
            )
        return session.scalars(
            stmt.order_by(ArenaRun.id).with_for_update(of=ArenaTournament, skip_locked=True)
        ).all()

    # 1. Harvest finished running workspaces
    for run in attempts(ArenaRunStatus.RUNNING.value):
        ws = session.get(Workspace, run.workspace_id) if run.workspace_id else None
        if ws is None:
            run.status = ArenaRunStatus.FAILED.value
            run.error = "linked workspace not found"
            run.finished_at = now()
            continue
        if ws.status == WorkspaceStatus.STOPPED.value:
            # The GPU allocation is already released. Wait only for the last
            # inference bill, at most until the managed proxy lease expires.
            if not settle_managed_usage(session, ws):
                continue
            tournament = session.get(ArenaTournament, run.tournament_id)
            slot = session.get(ArenaTrackSlot, run.track_slot_id)
            if tournament and slot:
                context = sync.scoring_slot(slot, run)
                if context is None:
                    run.status = ArenaRunStatus.INVALID.value
                    run.invalidated_reason = "no verified historical Track binding"
                    run.finished_at = now()
                    continue
                _harvest_finished_run(session, tournament, context, run, ws)
                if context is not slot:
                    run.hub_handoff_status = "skipped"

    # An unconfigured host must not reserve accelerators for an absent agent.
    hosting_ready = arena_hosting_ready(session)
    # 2. Launch scheduled HOSTED runs respecting schedule & concurrency caps
    for run in attempts(ArenaRunStatus.SCHEDULED.value):
        tournament = session.get(ArenaTournament, run.tournament_id)
        slot = session.get(ArenaTrackSlot, run.track_slot_id)
        enrollment = session.get(ArenaEnrollment, run.enrollment_id)
        if not tournament or not slot or not enrollment:
            continue
        if slot.status != TrackSlotStatus.ACTIVE.value or (
            enrollment.status != EnrollmentStatus.ACTIVE.value
        ):
            continue
        if slot.id in blocked:
            run.error = "Track benchmark unavailable at the pinned revision. Sync required."
            continue
        if not _schedule_allows_launch(tournament):
            run.error = (
                f"Tournament is {tournament.status}"
                if tournament.status != TournamentStatus.OPEN.value
                else "Waiting for an administrator to open the launch gate"
            )
            continue
        if not hosting_ready:
            run.error = "Waiting for isolated Arena hosting"
            continue
        kind_row = _agent_kind_row(session, enrollment.agent_kind, enrollment.agent_version)
        if kind_row is None or not h.pinned_hosted(kind_row):
            run.status = ArenaRunStatus.INVALID.value
            run.invalidated_reason = "requires a digest-pinned hosted agent"
            run.finished_at = now()
            continue
        if not _concurrency_ok(session, tournament, enrollment):
            run.error = "Waiting for a free concurrency slot"
            continue
        run.error = ""
        try:
            with session.begin_nested():
                launch_arena_workspace(session, tournament, slot, enrollment, run)
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, WorkspaceRefused) and exc.code == "llm_unavailable":
                # A changed site endpoint must not count as an agent failure.
                run.error = f"Waiting for LLM configuration: {exc}"
                continue
            run.status = ArenaRunStatus.FAILED.value
            run.error = f"failed to launch workspace: {exc}"[:500]
            run.finished_at = now()


def advance_arena(supervisor, session: Session) -> None:
    """Worker tick step: reconcile smoke checks, fresh track inits, hosted launches & harvests."""
    _reconcile_checks(session)
    _reconcile_initializing_slots(session)
    _reconcile_runs(session)
