"""Serialization and validation helpers for the Arena REST API."""

from __future__ import annotations

import re
from typing import Any

from app.plugin_api import (
    AgentKindRow,
    ApiError,
    LlmEndpoint,
    Node,
    PlacementRefused,
    Pool,
    User,
    UserRole,
    agent_hosting_settings,
    arena_settings,
    export_agent,
    now,
    resolve_placement,
)
from autotune_hub.public import BaselineTrack
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from autotune_arena import scoring, sync
from autotune_arena.models import (
    AgentCheckStatus,
    ArenaAgentCheck,
    ArenaEnrollment,
    ArenaRun,
    ArenaTournament,
    ArenaTrackSlot,
    EnrollmentStatus,
)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
PIN_SYNC_POLICIES = ("auto_rejudge", "auto_all", "manual")


def iso(dt) -> str | None:
    return dt.isoformat() if dt is not None else None


def default_budget(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    b = dict(raw or {})
    return {
        "max_gpus": int(b.get("max_gpus") or 1),
        "wall_clock_hours": float(b.get("wall_clock_hours") or 2.0),
        "gpu_hours": float(b["gpu_hours"]) if b.get("gpu_hours") is not None else None,
        "llm_tokens": int(b["llm_tokens"]) if b.get("llm_tokens") is not None else None,
        "llm_cost_usd": float(b["llm_cost_usd"]) if b.get("llm_cost_usd") is not None else None,
        "llm_mode": str(b.get("llm_mode") or "fixed"),
        "llm_endpoint_id": int(b["llm_endpoint_id"]) if b.get("llm_endpoint_id") else None,
        "max_deployments": int(b["max_deployments"]) if b.get("max_deployments") else None,
    }


def default_rules(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    r = dict(raw or {})
    return {
        "allowed_levers": dict(r.get("allowed_levers") or {}),
        "hands_off": True,
        "dataset_mode": str(r.get("dataset_mode") or "validation"),
        "allow_custom_images": bool(r.get("allow_custom_images", False)),
        "hub_handoff": str(r.get("hub_handoff") or "off"),
    }


def default_schedule(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    s = dict(raw or {})
    return {
        "mode": str(s.get("mode") or "immediate"),
        "window_cron": str(s.get("window_cron") or ""),
        "window_duration_hours": (
            float(s["window_duration_hours"])
            if s.get("window_duration_hours") is not None
            else None
        ),
        "window_open": bool(s.get("window_open", True)),
        "wave_open": bool(s.get("wave_open", True)),
        "max_concurrent_runs": int(s.get("max_concurrent_runs") or 4),
        "max_concurrent_per_agent": int(s.get("max_concurrent_per_agent") or 2),
    }


def validate_scoring(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = scoring.default_scoring(raw)
    if not 0 <= cfg["min_track_coverage"] <= 1:
        raise ApiError(422, "invalid", "min_track_coverage must be between zero and one")
    if cfg["normalizer"] not in scoring.NORMALIZERS:
        raise ApiError(
            422,
            "invalid",
            f"normalizer must be one of {', '.join(scoring.NORMALIZERS)}",
            [{"path": "/scoring/normalizer", "message": "unknown"}],
        )
    if cfg["aggregator"] not in scoring.AGGREGATORS:
        raise ApiError(
            422,
            "invalid",
            f"aggregator must be one of {', '.join(scoring.AGGREGATORS)}",
            [{"path": "/scoring/aggregator", "message": "unknown"}],
        )
    if cfg["failure_policy"] not in scoring.FAILURE_POLICIES:
        raise ApiError(
            422,
            "invalid",
            f"failure_policy must be one of {', '.join(scoring.FAILURE_POLICIES)}",
            [{"path": "/scoring/failure_policy", "message": "unknown"}],
        )
    return cfg


def resolve_arena_placement(
    session: Session,
    *,
    pool_ref: Any = None,
    node_refs: list[Any] | None = None,
    parent_pool_id: int | None = None,
    parent_node_ids: list[int] | None = None,
) -> tuple[int | None, list[int]]:
    """Resolve and validate a `{pool, nodes}` pin with hierarchical narrowing."""
    clean_pool = None if pool_ref in (None, "", 0) else pool_ref
    clean_nodes = [r for r in (node_refs or []) if r not in (None, "")]
    if clean_pool is None and not clean_nodes:
        return None, []
    try:
        pool, nodes = resolve_placement(
            session,
            pool_ref=clean_pool,
            node_refs=clean_nodes,
            parent_pool_id=parent_pool_id,
            parent_node_ids=parent_node_ids,
            allow_empty=True,
        )
    except PlacementRefused as exc:
        raise ApiError(exc.status, exc.code, str(exc), exc.problems) from exc
    return (pool.id if pool is not None else None), [n.id for n in nodes]


def _placement_names(
    session: Session, pool_id: int | None, node_ids: list[int] | None
) -> tuple[str, list[str]]:
    pool = session.get(Pool, pool_id) if pool_id else None
    ids = [int(i) for i in (node_ids or [])]
    if not ids:
        return (pool.name if pool is not None else ""), []
    by_id = {n.id: n.name for n in session.scalars(select(Node).where(Node.id.in_(ids))).all()}
    return (pool.name if pool is not None else ""), [by_id[i] for i in ids if i in by_id]


def _endpoint_label(session: Session, endpoint_id: int | None) -> dict[str, Any] | None:
    if not endpoint_id:
        return None
    ep = session.get(LlmEndpoint, endpoint_id)
    if not ep:
        return None
    return {"id": ep.id, "name": ep.name, "model": ep.model}


def tournament_out(
    session: Session,
    t: ArenaTournament,
    *,
    include_slots: bool = False,
) -> dict[str, Any]:
    slots = list(
        session.scalars(
            select(ArenaTrackSlot)
            .where(ArenaTrackSlot.tournament_id == t.id)
            .order_by(ArenaTrackSlot.id)
        ).all()
    )
    enr_count = len(
        session.scalars(
            select(ArenaEnrollment.id).where(ArenaEnrollment.tournament_id == t.id)
        ).all()
    )
    pool_name, pinned_node_names = _placement_names(session, t.pool_id, t.pinned_node_ids)
    out: dict[str, Any] = {
        "id": t.id,
        "slug": t.slug,
        "name": t.name,
        "description": t.description or "",
        "status": t.status,
        "budget": default_budget(t.budget),
        "rules": default_rules(t.rules),
        "schedule": default_schedule(t.schedule),
        "scoring": scoring.default_scoring(t.scoring),
        "pin_sync_policy": "auto_rejudge",
        "pool_id": t.pool_id,
        "pool_name": pool_name,
        "pinned_node_ids": list(t.pinned_node_ids or []),
        "pinned_node_names": pinned_node_names,
        "track_count": len(slots),
        "enrollment_count": enr_count,
        "created_by": t.created_by or "",
        "created_at": iso(t.created_at),
        "updated_at": iso(t.updated_at),
    }
    if include_slots:
        out["tracks"] = [slot_out(session, s) for s in slots]
        default = agent_hosting_settings(session).get("llm_endpoint")
        out["hosting_endpoint"] = _endpoint_label(session, int(default) if default else None)
        out["fixed_endpoint"] = _endpoint_label(session, out["budget"]["llm_endpoint_id"])
    return out


def slot_out(session: Session, s: ArenaTrackSlot) -> dict[str, Any]:
    track = session.scalars(select(BaselineTrack).where(BaselineTrack.slug == s.track_slug)).first()
    live_revision = sync.live_track_snapshot(session, track)[1] if track else None
    pool_name, pinned_node_names = _placement_names(session, s.pool_id, s.pinned_node_ids)
    return {
        "id": s.id,
        "tournament_id": s.tournament_id,
        "track_slug": s.track_slug,
        "track_name": track.name if track else s.track_slug,
        "ranking_metric": (s.pinned_snapshot or {}).get("ranking_metric", ""),
        "metric_categories": (s.pinned_snapshot or {}).get("metric_categories", {}),
        "metric_rules": ((s.pinned_snapshot or {}).get("evaluation") or {}).get("metrics", {}),
        "weight": s.weight,
        "status": s.status,
        "pinned_revision_id": s.pinned_revision_id,
        "live_revision_id": live_revision,
        "target_id": s.target_id,
        "target_revision": s.target_revision,
        "sync_required": not track
        or not s.target_id
        or not track.benchmark_config_hash
        or (
            (s.pinned_snapshot or {}).get("benchmark_config_hash") != track.benchmark_config_hash
            or (s.pinned_snapshot or {}).get("benchmark_slug") != track.benchmark_slug
        ),
        "pinned_reference_value": s.pinned_reference_value,
        "pinned_reference_measurement_id": s.pinned_reference_measurement_id,
        "pinned_start_config_id": s.pinned_start_config_id,
        "budget_override": dict(s.budget_override or {}),
        "pool_id": s.pool_id,
        "pool_name": pool_name,
        "pinned_node_ids": list(s.pinned_node_ids or []),
        "pinned_node_names": pinned_node_names,
        "init_submission_id": s.init_submission_id,
        "init_error": s.init_error or "",
        "added_at": iso(s.added_at),
        "synced_at": iso(s.synced_at),
    }


def enrollment_out(e: ArenaEnrollment) -> dict[str, Any]:
    return {
        "id": e.id,
        "tournament_id": e.tournament_id,
        "agent_kind": e.agent_kind,
        "agent_version": e.agent_version,
        "agent": f"{e.agent_kind}@{e.agent_version}",
        "owner_id": e.owner_id,
        "owner": e.owner or "",
        "params": dict(e.params or {}),
        "byo_llm_endpoint_id": e.byo_llm_endpoint_id,
        "status": e.status,
        "supersedes_id": e.supersedes_id,
        "enrolled_at": iso(e.enrolled_at),
        "updated_at": iso(e.updated_at),
    }


def run_out(r: ArenaRun, *, track_slug: str = "", agent: str = "") -> dict[str, Any]:
    return {
        "id": r.id,
        "tournament_id": r.tournament_id,
        "enrollment_id": r.enrollment_id,
        "track_slot_id": r.track_slot_id,
        "track_slug": track_slug,
        "agent": agent,
        "workspace_id": str(r.workspace_id) if r.workspace_id else None,
        "status": r.status,
        "pinned_revision_id": r.pinned_revision_id,
        "pinned_benchmark_hash": r.pinned_benchmark_hash,
        "trigger_reason": r.trigger_reason,
        "final_job_id": r.final_job_id,
        "final_result_id": r.final_result_id,
        "final_config_id": r.final_config_id,
        "raw_objective": r.raw_objective,
        "judged_objective": r.judged_objective,
        "scoring_revision_id": r.scoring_revision_id or r.pinned_revision_id,
        "judgement": r.judgement,
        "reference_value": r.reference_value,
        "normalized_score": r.normalized_score,
        "feasible": r.feasible,
        "metrics": dict(r.metrics or {}),
        "usage": dict(r.usage or {}),
        "hub_handoff_status": r.hub_handoff_status,
        "hub_entry_id": r.hub_entry_id,
        "invalidated_reason": r.invalidated_reason or "",
        "error": r.error or "",
        "created_at": iso(r.created_at),
        "started_at": iso(r.started_at),
        "finished_at": iso(r.finished_at),
    }


def check_out(c: ArenaAgentCheck) -> dict[str, Any]:
    return {
        "id": c.id,
        "tournament_slug": c.tournament_slug,
        "agent_kind": c.agent_kind,
        "agent_version": c.agent_version,
        "status": c.status,
        "workspace_id": str(c.workspace_id) if c.workspace_id else None,
        "checks": list(c.checks or []),
        "error": c.error or "",
        "triggered_by": c.triggered_by or "",
        "created_at": iso(c.created_at),
        "finished_at": iso(c.finished_at),
    }


def pinned_hosted(agent: AgentKindRow) -> bool:
    containers = (agent.pod or {}).get("containers") or []
    return (
        agent.hosting == "hosted"
        and bool(containers)
        and all(
            re.fullmatch(r"[^@\s]+@sha256:[a-f0-9]{64}", c.get("image", "")) for c in containers
        )
    )


def require_candidate(agent: AgentKindRow) -> None:
    if agent.status != "active" or not pinned_hosted(agent):
        raise ApiError(
            422,
            "invalid_agent",
            "Arena requires an active hosted agent with every image pinned by @sha256 digest",
        )


    try:
        export_agent(agent)
    except ValueError as exc:
        raise ApiError(422, "invalid_agent", "agent has no valid portable manifest") from exc


def check_enrollment_quota(session: Session, tournament_id: int, owner_id: int) -> None:
    session.scalar(select(User.id).where(User.id == owner_id).with_for_update())
    count = session.scalar(
        select(func.count(ArenaEnrollment.id)).where(
            ArenaEnrollment.tournament_id == tournament_id,
            ArenaEnrollment.owner_id == owner_id,
            ArenaEnrollment.status == EnrollmentStatus.ACTIVE.value,
        )
    )
    if count >= arena_settings(session)["max_enrollments_per_user"]:
        raise ApiError(429, "quota_exceeded", "active enrollment quota reached")


def has_passed_smoke_check(session: Session, kind: str, version: str) -> bool:
    return (
        session.scalars(
            select(ArenaAgentCheck.id)
            .where(
                ArenaAgentCheck.agent_kind == kind,
                ArenaAgentCheck.agent_version == version,
                ArenaAgentCheck.status == AgentCheckStatus.PASSED.value,
            )
            .limit(1)
        ).first()
        is not None
    )


def require_owner_or_admin(principal, owner_id: int | None, what: str) -> None:
    if principal.user.role == UserRole.ADMIN.value:
        return
    if owner_id is not None and owner_id == principal.user.id:
        return
    raise ApiError(403, "forbidden", f"only the owner or an admin may modify {what}")


def touch(row) -> None:
    row.updated_at = now()
