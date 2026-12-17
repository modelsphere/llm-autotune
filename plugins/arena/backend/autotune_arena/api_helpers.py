"""Serialization and validation helpers for the Arena REST API."""

from __future__ import annotations

import re
from typing import Any

from app.plugin_api import ApiError, UserRole, now, resolve_machine_pool
from autotune_hub.public import BaselineTrack
from sqlalchemy import select
from sqlalchemy.orm import Session

from autotune_arena import scoring
from autotune_arena.models import (
    AgentCheckStatus,
    ArenaAgentCheck,
    ArenaEnrollment,
    ArenaRun,
    ArenaTournament,
    ArenaTrackSlot,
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
        "hands_off": bool(r.get("hands_off", True)),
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


def resolve_pool_ref(session: Session, raw_pool: Any) -> int | None:
    if raw_pool in (None, "", 0):
        return None
    pool = resolve_machine_pool(session, raw_pool)
    if pool is None:
        raise ApiError(
            404,
            "not_found",
            f"no machine pool {raw_pool!r}",
            [{"path": "/machine_pool", "message": "unknown"}],
        )
    return pool.id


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
        "pin_sync_policy": t.pin_sync_policy,
        "machine_pool_id": t.machine_pool_id,
        "pinned_machine_names": list(t.pinned_machine_names or []),
        "track_count": len(slots),
        "enrollment_count": enr_count,
        "created_by": t.created_by or "",
        "created_at": iso(t.created_at),
        "updated_at": iso(t.updated_at),
    }
    if include_slots:
        out["tracks"] = [slot_out(session, s) for s in slots]
    return out


def slot_out(session: Session, s: ArenaTrackSlot) -> dict[str, Any]:
    track = session.scalars(select(BaselineTrack).where(BaselineTrack.slug == s.track_slug)).first()
    return {
        "id": s.id,
        "tournament_id": s.tournament_id,
        "track_slug": s.track_slug,
        "track_name": track.name if track else s.track_slug,
        "weight": s.weight,
        "status": s.status,
        "pinned_revision_id": s.pinned_revision_id,
        "pinned_reference_value": s.pinned_reference_value,
        "pinned_reference_measurement_id": s.pinned_reference_measurement_id,
        "pinned_start_config_id": s.pinned_start_config_id,
        "budget_override": dict(s.budget_override or {}),
        "machine_pool_id": s.machine_pool_id,
        "pinned_machine_names": list(s.pinned_machine_names or []),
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
        "final_config_id": r.final_config_id,
        "raw_objective": r.raw_objective,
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
