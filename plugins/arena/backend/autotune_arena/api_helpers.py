"""Serialization and validation helpers for the Arena REST API."""

from __future__ import annotations

import math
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
    managed_llm_snapshot,
    metric_choices,
    metric_displays,
    normalize_gpu_type,
    now,
    placement_shape,
    resolve_placement,
)
from autotune_hub.public import BaselineTrack, RevisionLabel, revision_labels
from sqlalchemy import func, select, update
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
    TournamentStatus,
)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
PIN_SYNC_POLICIES = ("auto_rejudge", "manual")


def tournament_or_404(session: Session, slug: str, *, write=False) -> ArenaTournament:
    """Serialize board changes with archive before locking slots, runs or workspaces."""
    stmt = select(ArenaTournament).where(ArenaTournament.slug == slug)
    if write:
        if session.get_bind().dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Take its writer lock before reading
            # status so a concurrent archive cannot race an enrollment.
            session.execute(
                update(ArenaTournament).where(ArenaTournament.slug == slug)
                .values(updated_at=ArenaTournament.updated_at)
                .execution_options(synchronize_session=False)
            )
        # A Hub publish may have committed and released a previous lock in this request.
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    tournament = session.scalar(stmt)
    if tournament is None:
        raise ApiError(404, "not_found", f"no tournament {slug!r}")
    if write and tournament.status == TournamentStatus.ARCHIVED.value:
        raise ApiError(409, "tournament_archived", "An archived tournament is read-only")
    return tournament


def iso(dt) -> str | None:
    return dt.isoformat() if dt is not None else None


def default_budget(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    if raw is not None and not isinstance(raw, dict):
        raise ApiError(422, "invalid", "budget must be an object")
    b = {"max_gpus": 1, "wall_clock_hours": 2.0, **(raw or {})}
    for key in ("wall_clock_hours", "gpu_hours", "llm_cost_usd", "llm_tokens", "max_deployments",
                "llm_endpoint_id", "max_gpus"):
        value = b.get(key)
        if value is None and key not in ("max_gpus", "wall_clock_hours"):
            continue
        kind = (int, float) if key in ("wall_clock_hours", "gpu_hours", "llm_cost_usd") else int
        if (
            not isinstance(value, kind)
            or isinstance(value, bool)
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ApiError(422, "invalid", f"{key} must be positive",
                           [{"path": f"/budget/{key}", "message": "invalid"}])
    try:
        shape = placement_shape(b)
    except PlacementRefused as exc:
        raise ApiError(exc.status, exc.code, str(exc),
                       [{**p, "path": "/budget" + p["path"]} for p in exc.problems]) from exc
    hours = b["wall_clock_hours"]
    if b.get("gpu_hours") is not None:
        hours = min(hours, b["gpu_hours"] / shape.total_cards)
    if hours * 60 < 1:
        raise ApiError(422, "invalid", "budget must cover at least one minute for all GPUs")
    return {
        "max_gpus": shape.max_gpus,
        "nodes_count": shape.nodes_count,
        "cards_per_node": shape.cards_per_node,
        "gang_name": shape.gang_name,
        "wall_clock_hours": b["wall_clock_hours"],
        "gpu_hours": b.get("gpu_hours"),
        "llm_tokens": b.get("llm_tokens"),
        "llm_cost_usd": b.get("llm_cost_usd"),
        "llm_mode": str(b.get("llm_mode") or "fixed"),
        "llm_endpoint_id": b.get("llm_endpoint_id"),
        "max_deployments": b.get("max_deployments"),
    }


def validate_llm_budget(
    session: Session, tournament: ArenaTournament, *,
    enrollment: ArenaEnrollment | None = None, slot: ArenaTrackSlot | None = None,
) -> None:
    """Check each applicable endpoint when adding a USD limit or binding an entry."""
    budget = tournament.budget or {}
    if budget.get("llm_cost_usd") is None:
        if tournament.id is None:
            return
        overrides = [slot.budget_override] if slot else session.scalars(
            select(ArenaTrackSlot.budget_override).where(
                ArenaTrackSlot.tournament_id == tournament.id, ArenaTrackSlot.status != "removed"
            )
        )
        if not any((o or {}).get("llm_cost_usd") is not None for o in overrides):
            return

    endpoint = budget.get("llm_endpoint_id")
    if budget.get("llm_mode") == "byo":
        # The organizer can select a different endpoint for every entry.
        # A draft with no entries has no binding to validate yet.
        bindings = [enrollment.byo_llm_endpoint_id] if enrollment else session.scalars(
            select(ArenaEnrollment.byo_llm_endpoint_id).where(
                ArenaEnrollment.tournament_id == tournament.id, ArenaEnrollment.status == "active"
            )
        )
        endpoints = {bound or endpoint for bound in bindings}
    else:
        endpoints = {endpoint}
    for chosen in endpoints:
        if managed_llm_snapshot(session, chosen)["rates_usd"] is None:
            path = "/budget_override" if slot else "/budget"
            raise ApiError(
                422, "invalid",
                "A USD limit requires USD input and output prices. Choose a priced endpoint "
                "or clear the USD limit and use a token limit.",
                [{"path": f"{path}/llm_cost_usd", "message": "USD rates required"}],
            )


def effective_budget(tournament: ArenaTournament, slot: ArenaTrackSlot) -> dict[str, Any]:
    base = default_budget(tournament.budget)
    override = slot.budget_override or {}
    if not isinstance(override, dict):
        raise ApiError(422, "invalid", "budget_override must be an object")
    if "max_gpus" in override and "cards_per_node" not in override:
        # Old slots used a single total for both shape and limit.
        base.pop("cards_per_node")
    budget = default_budget({**base, **override})
    for key in ("max_gpus", "gpu_hours", "wall_clock_hours", "llm_cost_usd", "llm_tokens",
                "max_deployments"):
        limit = base[key]
        if limit is not None and (budget[key] is None or budget[key] > limit):
            raise ApiError(422, "invalid", f"slot exceeds tournament {key}",
                           [{"path": f"/budget_override/{key}", "message": "over budget"}])
    return budget


def run_placement(session: Session, tournament: ArenaTournament, slot: ArenaTrackSlot,
                  track: BaselineTrack, *, require_pool: bool = True) -> dict[str, Any]:
    """Intersect Track and Tournament constraints, then narrow to the slot's pin."""
    expected = (slot.pinned_snapshot or {}).get("gpu_type") or track.gpu_type
    pool_id = None
    allowed = []
    for owner in (track, tournament, slot):
        if not owner.pool_id and not owner.pinned_node_ids:
            continue
        pool, nodes = resolve_arena_placement(
            session, pool_ref=owner.pool_id, node_refs=owner.pinned_node_ids,
            parent_pool_id=pool_id, parent_node_ids=allowed,
        )
        pool_id, allowed = pool, nodes
    budget = effective_budget(tournament, slot)
    if pool_id is not None:
        pool = session.get(Pool, pool_id)
        if expected and normalize_gpu_type(pool.gpu_type) != normalize_gpu_type(expected):
            raise ApiError(422, "invalid", "pool incompatible with the pinned card type")
        if allowed and len(allowed) < budget["nodes_count"]:
            raise ApiError(422, "invalid", "insufficient candidate nodes for this slot")
        return {"pool": pool_id, "nodes": allowed}
    if budget["gang_name"]:
        raise ApiError(422, "invalid", "a named gang needs an explicit pool")
    ids = list(session.scalars(select(Pool.id).where(Pool.gpu_type == expected).order_by(Pool.id)))
    if not ids and require_pool:
        raise ApiError(422, "invalid", "no compatible pool for the pinned card type")
    return {"candidate_pool_ids": ids}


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


def _invalid(path: str, message: str) -> None:
    raise ApiError(422, "invalid", f"{path} {message}", [{"path": path, "message": message}])


def _check_keys(path: str, values: Any, supported: set[str]) -> None:
    if not isinstance(values, dict):
        _invalid(path, "must be an object")
    for key in values.keys() - supported:
        _invalid(f"{path}/{key}", "is not supported")


def slot_budget_override(raw: Any) -> dict[str, Any]:
    # The controller resolves endpoints per enrollment, never per slot.
    _check_keys("/budget_override", raw, set(default_budget()) - {"llm_mode", "llm_endpoint_id"})
    return raw


def validate_settings(body: dict[str, Any], previous: ArenaTournament | None = None) -> None:
    """Validate explicit writes only. Stored legacy settings remain readable and editable."""
    budget = body.get("budget", {})
    rules = body.get("rules", {})
    schedule = body.get("schedule", {})
    _check_keys("/budget", budget, set(default_budget()))
    _check_keys("/rules", rules, set(default_rules()))
    _check_keys("/schedule", schedule, set(default_schedule()))

    if "allowed_levers" in rules and not isinstance(rules["allowed_levers"], dict):
        _invalid("/rules/allowed_levers", "must be an object")
    for key in ("max_concurrent_runs", "max_concurrent_per_agent"):
        if key in schedule and (type(schedule[key]) is not int or schedule[key] < 1):
            _invalid(f"/schedule/{key}", "must be a positive integer")
    for key in ("window_open", "wave_open"):
        if key in schedule and type(schedule[key]) is not bool:
            _invalid(f"/schedule/{key}", "must be a boolean")
    for section, key, choices in (
        ("budget", "llm_mode", ("fixed", "byo")),
        ("rules", "dataset_mode", ("validation",)),
        ("rules", "hands_off", (True,)),
        ("rules", "allow_custom_images", (False,)),
        ("rules", "hub_handoff", ("off", "approve")),
        ("schedule", "mode", ("immediate", "window", "wave")),
        ("schedule", "window_cron", ("",)),
        ("schedule", "window_duration_hours", (None,)),
    ):
        if key not in body.get(section, {}):
            continue
        value = body[section][key]
        old = getattr(previous, section, None) or {}
        if key in old and type(value) is type(old[key]) and value == old[key]:
            continue
        if not any(type(value) is type(option) and value == option for option in choices):
            _invalid(f"/{section}/{key}", f"must be one of {choices}")
    policy = body.get("pin_sync_policy", "auto_rejudge")
    if policy not in PIN_SYNC_POLICIES and not (previous and previous.pin_sync_policy == policy):
        _invalid("/pin_sync_policy", f"must be one of {PIN_SYNC_POLICIES}")


validate_scoring = scoring.validate_scoring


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
        "scoring": scoring.default_scoring(t.scoring, legacy=t.scoring_version == 1),
        "scoring_version": t.scoring_version,
        "proposed_scoring": scoring.upgrade_options(t.scoring) if t.scoring_version == 1 else None,
        "pin_sync_policy": t.pin_sync_policy,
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
        labels = revision_labels(session, {s.track_id for s in slots if s.track_id})
        out["tracks"] = [slot_out(session, s, labels.get(s.track_id, {})) for s in slots]
        default = agent_hosting_settings(session).get("llm_endpoint")
        out["hosting_endpoint"] = _endpoint_label(session, int(default) if default else None)
        out["fixed_endpoint"] = _endpoint_label(session, out["budget"]["llm_endpoint_id"])
    return out


def _pinned_metric_displays(snapshot):
    """A tournament may still use an older catalog, even after a Hub rebind."""
    spec = snapshot.get("evaluation") or {}
    raw = (spec.get("metric_catalog") or {}).get("metric_catalog")
    document = spec.get("benchmark") or {}
    if not raw or not document.get("modules"):
        return {}
    keys = [snapshot.get("ranking_metric"), *(spec.get("metrics") or {})]
    try:
        return metric_displays(metric_choices(raw, document), keys)
    except ValueError:
        # Keep raw identifiers visible for unsupported historical catalogs.
        return {}


def slot_out(
    session: Session, s: ArenaTrackSlot, labels: dict[str, RevisionLabel] | None = None,
) -> dict[str, Any]:
    track = sync.slot_track(session, s)
    live_revision = sync.live_track_snapshot(session, track)[1] if track else None
    pool_name, pinned_node_names = _placement_names(session, s.pool_id, s.pinned_node_ids)
    if labels is None:
        labels = revision_labels(session, {s.track_id}).get(s.track_id, {}) if s.track_id else {}
    # The canonical snapshot omits zero. Only a matching publication can fill the gap.
    batch = (s.pinned_snapshot or {}).get("measurement_batch")
    if batch is None and s.pinned_revision_id in labels:
        batch = labels[s.pinned_revision_id].measurement_batch
    revisions = {s.pinned_revision_id, live_revision}
    revisions.update(item.get("revision_id") for item in s.binding_history or [])
    return {
        "id": s.id,
        "tournament_id": s.tournament_id,
        "track_id": s.track_id,
        "track_slug": track.slug if track else s.track_slug,
        "binding_version": s.binding_version,
        "binding_history": [{k: v for k,v in b.items() if k != "snapshot"}
                            for b in s.binding_history or []],
        "track_name": track.name if track else s.track_slug,
        "ranking_metric": (s.pinned_snapshot or {}).get("ranking_metric", ""),
        "objective": (s.pinned_snapshot or {}).get("objective"),
        "metric_displays": _pinned_metric_displays(s.pinned_snapshot or {}),
        "metric_categories": (s.pinned_snapshot or {}).get("metric_categories", {}),
        "metric_rules": ((s.pinned_snapshot or {}).get("evaluation") or {}).get("metrics", {}),
        "weight": s.weight,
        "status": s.status,
        "pinned_revision_id": s.pinned_revision_id,
        "live_revision_id": live_revision,
        "revision_numbers": {rev: labels[rev].number for rev in revisions if rev and rev in labels},
        "measurement_batch": batch,
        "live_write_sequence": track.write_sequence if track else None,
        "live_slo": track.slo if track else None,
        "target_id": s.target_id,
        "target_revision": s.target_revision,
        "sync_required": not sync.dispatchable(session, s, track),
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
        "judgement_history": list(r.judgement_history or []),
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


def transition_check(session: Session, check: ArenaAgentCheck, status: AgentCheckStatus) -> bool:
    """Only the transaction that still owns this attempt may launch, stop or finish it."""
    if check.status not in (AgentCheckStatus.QUEUED.value, AgentCheckStatus.RUNNING.value):
        return False
    changed = session.execute(
        update(ArenaAgentCheck).where(
            ArenaAgentCheck.id == check.id,
            ArenaAgentCheck.status == check.status,
            ArenaAgentCheck.workspace_id == check.workspace_id,
        ).values(status=status.value).execution_options(synchronize_session=False)
    )
    session.refresh(check)
    return changed.rowcount == 1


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
