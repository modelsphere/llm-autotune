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

from typing import Any

from app.plugin_api import ConfigRecord, now, record_event
from autotune_hub.public import (
    BaselineTrack,
    classify_track_diff,
    track_reference_summary,
    track_revision_id,
    track_snapshot,
)
from sqlalchemy import select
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
    ref = track_reference_summary(session, track)
    ref_val = ref.get("objective_value") if ref else None
    snap = track_snapshot(track, reference_objective_value=ref_val)
    return snap, track_revision_id(snap), ref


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


def _passes_quality_floors(metrics: dict[str, Any], floors: dict[str, float]) -> bool:
    for key, minimum in (floors or {}).items():
        val = None
        for candidate in (
            key,
            f"opencompass.{key}",
            f"opencompass/accuracy[{key}]",
            f"accuracy[{key}]",
        ):
            if candidate in metrics:
                val = metrics[candidate]
                break
        if not isinstance(val, (int, float)) or isinstance(val, bool):
            continue
        if float(val) < float(minimum):
            return False
    return True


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
                ArenaRun.pinned_revision_id == slot.pinned_revision_id,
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
                ArenaRun.pinned_revision_id == slot.pinned_revision_id,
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
) -> dict[str, Any]:
    """Mandatory dry-run impact preview comparing pinned slot vs live Hub Track."""
    new_snap, new_rev, ref = live_track_snapshot(session, track)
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

    slot.pinned_snapshot = new_snap
    slot.pinned_revision_id = new_rev
    if ref is not None:
        slot.pinned_reference_measurement_id = ref.get("measurement_id")
        if ref.get("objective_value") is not None:
            slot.pinned_reference_value = float(ref["objective_value"])
        if ref.get("config_id") is not None:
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

    if impact == "metadata":
        for r in slot_runs:
            r.pinned_revision_id = new_rev
    elif impact == "rejudge":
        floors = dict(new_snap.get("quality_floors") or {})
        d = scoring.slot_direction(slot)
        fail_pol = scoring.default_scoring(tournament.scoring)["failure_policy"]
        norm_kind = scoring.default_scoring(tournament.scoring)["normalizer"]
        for r in slot_runs:
            r.pinned_revision_id = new_rev
            r.reference_value = slot.pinned_reference_value
            if r.status == ArenaRunStatus.COMPLETED.value:
                still_ok = bool(r.feasible) and _passes_quality_floors(r.metrics or {}, floors)
                r.feasible = still_ok
                r.normalized_score = scoring.normalize_single(
                    r.raw_objective,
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
            r.status = ArenaRunStatus.INVALID.value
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
