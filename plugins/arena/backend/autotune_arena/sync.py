"""Pin & Sync Track evolution and active-only backfill for TuningAgent Arena.

- `additive` (adding a Track slot): schedules backfill runs for ACTIVE enrollments only;
  existing Track results are untouched.
- `metadata`: updates slot pin in place; zero reruns, zero invalidations.
- `rejudge`: re-evaluates existing runs on the slot against updated quality floors &
  reference baseline without GPU reruns.
- `breaking`: marks affected runs `invalid` and schedules reruns for ACTIVE enrollments only
  (archived / superseded / withdrawn enrollments are never re-run).
"""

from __future__ import annotations

import math
from copy import deepcopy
from typing import Any

from app.plugin_api import (
    ApiError,
    ConfigRecord,
    Workspace,
    evaluate_track,
    now,
    record_event,
    stop_workspace,
    target_of_track,
)
from autotune_hub.public import (
    BaselineTrack,
    classify_track_diff,
    track_reference_summary,
    track_revision_id,
)
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from autotune_arena import scoring
from autotune_arena.models import (
    ArenaEnrollment,
    ArenaRun,
    ArenaRunStatus,
    ArenaTournament,
    ArenaTrackSlot,
    EnrollmentStatus,
    TrackSlotStatus,
)


def live_track_snapshot(
    session: Session, track: BaselineTrack
) -> tuple[dict[str, Any], str, dict[str, Any] | None]:
    session.flush()
    snap = deepcopy(track.current_revision.document)
    ref = track_reference_summary(session, track)
    ref_val = snap.get("reference_objective_value")
    accepted = {track.benchmark_config_hash, *(track.benchmark_config_hashes or [])}
    if ref and (
        not ref.get("config_id")
        or ref["config_id"] != snap.get("reference_config_id")
        or ref["objective_value"] != ref_val
        or not track.benchmark_config_hash
        or not ref.get("benchmark_config_hash")
        or ref["benchmark_config_hash"] not in accepted
        or ref_val is None
        or not math.isfinite(ref_val)
        or ref_val <= 0
    ):
        ref = None
    return snap, track.current_revision_id, ref


def pin_target(session: Session, slot: ArenaTrackSlot) -> None:
    target = target_of_track(session, slot.track_slug, actor="plugin:arena")
    slot.target_id = target.id
    slot.target_revision = target.latest_revision


def _used_images_on_slot(session: Session, slot: ArenaTrackSlot) -> set[str]:
    runs = session.scalars(
        select(ArenaRun).where(
            ArenaRun.track_slot_id == slot.id,
            ArenaRun.status.in_([ArenaRunStatus.COMPLETED.value, ArenaRunStatus.RUNNING.value]),
            ArenaRun.final_config_id.is_not(None),
        )
    ).all()
    cids = {r.final_config_id for r in runs if r.final_config_id is not None}
    if not cids:
        return set()
    return {
        c.image
        for c in session.scalars(select(ConfigRecord).where(ConfigRecord.id.in_(cids))).all()
        if c.image
    }


def judge(run: ArenaRun, slot: ArenaTrackSlot) -> bool:
    """Re-select from original measurements, never from the previous judgement."""
    snap = slot.pinned_snapshot or {}
    ev = run.evidence or {}
    key = snap.get("ranking_metric") or ""
    result = evaluate_track(
        run.metrics or {}, ev.get("reports") or [], ev.get("cards"), key,
        snap.get("quality_floors") or {}, (snap.get("evaluation") or {}).get("metrics"),
    )
    value = result["value"]
    if value is None and (not key or key.split(".")[0].split("#")[0] != "bfcl_v4"):
        # The old ledger sometimes stored the primary measurement separately.
        # A change of primary metric is breaking, so this is the same unit.
        value = run.raw_objective
    if value is None:
        result["failures"][key] = "ranking metric missing"
        result["missing"].append(key)
    run.scoring_revision_id = slot.pinned_revision_id
    run.judged_objective = value
    run.judgement = {k: result[k] for k in ("failures", "missing")}
    run.judgement["selected"] = {
        k: v for k, v in result["metrics"].items() if k.endswith(".reported_concurrency")
    }
    return not result["failures"]


def schedule_backfill_for_slot(
    session: Session,
    tournament: ArenaTournament,
    slot: ArenaTrackSlot,
    *,
    trigger_reason: str = "track_added",
) -> list[ArenaRun]:
    """Create `scheduled` runs for ACTIVE enrollments missing a valid run on `slot`."""
    if slot.status != TrackSlotStatus.ACTIVE.value:
        return []
    enrollments = list(
        session.scalars(
            select(ArenaEnrollment)
            .where(
                ArenaEnrollment.tournament_id == tournament.id,
                ArenaEnrollment.status == EnrollmentStatus.ACTIVE.value,
            )
            .order_by(ArenaEnrollment.id)
        ).all()
    )
    created: list[ArenaRun] = []
    bench_hash = str((slot.pinned_snapshot or {}).get("benchmark_config_hash") or "")
    for enr in enrollments:
        existing = session.scalars(
            select(ArenaRun).where(
                ArenaRun.tournament_id == tournament.id,
                ArenaRun.enrollment_id == enr.id,
                ArenaRun.track_slot_id == slot.id,
                func.coalesce(
                    func.nullif(ArenaRun.scoring_revision_id, ""), ArenaRun.pinned_revision_id
                ) == slot.pinned_revision_id,
                ArenaRun.status.not_in(
                    [
                        ArenaRunStatus.INVALID.value,
                        ArenaRunStatus.CANCELLED.value,
                    ]
                ),
            )
        ).first()
        if existing is not None:
            continue
        run = ArenaRun(
            tournament_id=tournament.id,
            enrollment_id=enr.id,
            track_slot_id=slot.id,
            status=ArenaRunStatus.SCHEDULED.value,
            pinned_revision_id=slot.pinned_revision_id,
            scoring_revision_id=slot.pinned_revision_id,
            pinned_benchmark_hash=bench_hash,
            reference_value=slot.pinned_reference_value,
            trigger_reason=trigger_reason,
            created_at=now(),
        )
        session.add(run)
        created.append(run)
    session.flush()
    return created


def schedule_backfill_for_enrollment(
    session: Session,
    tournament: ArenaTournament,
    enrollment: ArenaEnrollment,
    *,
    trigger_reason: str = "enroll",
) -> list[ArenaRun]:
    """Create `scheduled` runs for every ACTIVE track slot missing a valid run for `enrollment`."""
    if enrollment.status != EnrollmentStatus.ACTIVE.value:
        return []
    slots = list(
        session.scalars(
            select(ArenaTrackSlot)
            .where(
                ArenaTrackSlot.tournament_id == tournament.id,
                ArenaTrackSlot.status == TrackSlotStatus.ACTIVE.value,
            )
            .order_by(ArenaTrackSlot.id)
        ).all()
    )
    created: list[ArenaRun] = []
    for slot in slots:
        existing = session.scalars(
            select(ArenaRun).where(
                ArenaRun.tournament_id == tournament.id,
                ArenaRun.enrollment_id == enrollment.id,
                ArenaRun.track_slot_id == slot.id,
                func.coalesce(
                    func.nullif(ArenaRun.scoring_revision_id, ""), ArenaRun.pinned_revision_id
                ) == slot.pinned_revision_id,
                ArenaRun.status.not_in(
                    [
                        ArenaRunStatus.INVALID.value,
                        ArenaRunStatus.CANCELLED.value,
                    ]
                ),
            )
        ).first()
        if existing is not None:
            continue
        bench_hash = str((slot.pinned_snapshot or {}).get("benchmark_config_hash") or "")
        run = ArenaRun(
            tournament_id=tournament.id,
            enrollment_id=enrollment.id,
            track_slot_id=slot.id,
            status=ArenaRunStatus.SCHEDULED.value,
            pinned_revision_id=slot.pinned_revision_id,
            scoring_revision_id=slot.pinned_revision_id,
            pinned_benchmark_hash=bench_hash,
            reference_value=slot.pinned_reference_value,
            trigger_reason=trigger_reason,
            created_at=now(),
        )
        session.add(run)
        created.append(run)
    session.flush()
    return created


def preview_sync(
    session: Session,
    tournament: ArenaTournament,
    slot: ArenaTrackSlot,
    track: BaselineTrack,
    proposed: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare the pinned contract to the live Hub Track or a proposed change."""
    new_snap, new_rev, ref = live_track_snapshot(session, track)
    if proposed is not None:
        new_snap, new_rev = proposed, track_revision_id(proposed)
    old_snap = dict(slot.pinned_snapshot or {})
    used_imgs = _used_images_on_slot(session, slot)
    diff = classify_track_diff(old_snap, new_snap, used_images=used_imgs)

    slot_runs = list(
        session.scalars(
            select(ArenaRun).where(
                ArenaRun.track_slot_id == slot.id,
                ArenaRun.status.not_in(
                    [
                        ArenaRunStatus.INVALID.value,
                        ArenaRunStatus.CANCELLED.value,
                    ]
                ),
            )
        ).all()
    )
    active_enr_count = len(
        session.scalars(
            select(ArenaEnrollment.id).where(
                ArenaEnrollment.tournament_id == tournament.id,
                ArenaEnrollment.status == EnrollmentStatus.ACTIVE.value,
            )
        ).all()
    )

    affected = len(slot_runs) if diff.impact in ("rejudge", "breaking") else 0
    reruns = active_enr_count if diff.impact == "breaking" else 0
    return {
        "track_slug": slot.track_slug,
        "from_revision": slot.pinned_revision_id,
        "to_revision": new_rev,
        "in_sync": slot.pinned_revision_id == new_rev,
        "impact": diff.impact,
        "changed_fields": diff.changed_fields,
        "reasons": diff.reasons,
        "affected_runs": affected,
        "scheduled_reruns": reruns,
        "reference": ref,
        "reference_required": ref is None,
    }


def apply_sync(
    session: Session,
    tournament: ArenaTournament,
    slot: ArenaTrackSlot,
    track: BaselineTrack,
    *,
    actor: str = "system",
) -> dict[str, Any]:
    """Sync a Tournament Track slot to the live Hub Track according to impact class."""
    preview = preview_sync(session, tournament, slot, track)
    new_snap, new_rev, ref = live_track_snapshot(session, track)
    impact = preview["impact"]
    if ref is None:
        raise ApiError(409, "reference_required", "confirm a compatible Hub reference before sync")

    if preview["in_sync"]:
        return {**preview, "applied": False, "rejudged_runs": 0, "invalidated_runs": 0}
    pin_target(session, slot)
    slot.pinned_snapshot = new_snap
    slot.pinned_revision_id = new_rev
    if ref is not None:
        slot.pinned_reference_measurement_id = ref.get("measurement_id")
        if ref.get("objective_value") is not None:
            slot.pinned_reference_value = float(ref["objective_value"])
        if impact == "breaking" and ref.get("config_id") is not None:
            slot.pinned_start_config_id = int(ref["config_id"])
    slot.synced_at = now()

    slot_runs = list(
        session.scalars(
            select(ArenaRun).where(
                ArenaRun.track_slot_id == slot.id,
                ArenaRun.status.not_in(
                    [
                        ArenaRunStatus.INVALID.value,
                        ArenaRunStatus.CANCELLED.value,
                    ]
                ),
            )
        ).all()
    )

    rejudged = 0
    invalidated = 0
    reruns_created = 0

    if impact != "breaking":
        for r in slot_runs:
            if r.status == ArenaRunStatus.SCHEDULED.value:
                r.pinned_revision_id = new_rev
                r.pinned_benchmark_hash = str(new_snap.get("benchmark_config_hash") or "")
            r.scoring_revision_id = new_rev
            r.reference_value = slot.pinned_reference_value
    if impact == "rejudge":
        d = scoring.slot_direction(slot)
        fail_pol = scoring.default_scoring(tournament.scoring)["failure_policy"]
        norm_kind = scoring.default_scoring(tournament.scoring)["normalizer"]
        for r in slot_runs:
            if r.status == ArenaRunStatus.COMPLETED.value:
                still_ok = judge(r, slot)
                if not still_ok and r.hub_handoff_status == "pending_approval":
                    r.hub_handoff_status = "skipped"
                elif (
                    still_ok
                    and not r.feasible
                    and (tournament.rules or {}).get("hub_handoff") in ("auto", "approve")
                    and not r.hub_entry_id
                ):
                    r.hub_handoff_status = "pending_approval"
                r.feasible = still_ok
                r.normalized_score = scoring.normalize_single(
                    r.judged_objective,
                    r.reference_value,
                    direction=d,
                    feasible=still_ok,
                    normalizer=norm_kind,
                    failure_policy=fail_pol,
                )
                rejudged += 1
    elif impact == "breaking":
        reason = "; ".join(preview["reasons"]) or "breaking track change"
        for r in slot_runs:
            if r.status == ArenaRunStatus.RUNNING.value and r.workspace_id:
                ws = session.get(Workspace, r.workspace_id)
                if ws is not None and ws.status not in ("stopped", "stopping"):
                    stop_workspace(session, ws, by=actor, reason="user")
            r.status = ArenaRunStatus.INVALID.value
            r.finished_at = r.finished_at or now()
            r.invalidated_reason = reason[:500]
            invalidated += 1
        created = schedule_backfill_for_slot(session, tournament, slot, trigger_reason="track_sync")
        reruns_created = len(created)

    record_event(
        session,
        "arena_track_synced",
        plugin="arena",
        actor=actor,
        payload={
            "tournament": tournament.slug,
            "track": slot.track_slug,
            "impact": impact,
            "to_revision": new_rev,
            "rejudged": rejudged,
            "invalidated": invalidated,
            "reruns_created": reruns_created,
        },
    )
    session.flush()
    return {
        **preview,
        "applied": True,
        "rejudged_runs": rejudged,
        "invalidated_runs": invalidated,
        "scheduled_reruns": reruns_created,
    }
