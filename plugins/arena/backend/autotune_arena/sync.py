"""Pin & Sync Track evolution and active-only backfill for TuningAgent Arena.

- `additive` (adding a Track slot): schedules backfill runs for ACTIVE enrollments only;
  existing Track results are untouched.
- `metadata`: updates slot pin in place; zero reruns, zero invalidations.
- `rejudge`: re-evaluates existing runs on the slot against updated quality floors &
  reference baseline without GPU reruns.
- Breaking changes archive the current board. Existing workspaces keep their execution pin.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from copy import deepcopy
from functools import cache
from types import SimpleNamespace
from typing import Any

from app.plugin_api import (
    ApiError,
    ConfigRecord,
    MeasurementEvidence,
    compare_measurements,
    evaluate_track,
    now,
    pinning,
    record_event,
)
from autotune_hub.public import (
    BaselineTrack,
    classify_track_diff,
    publication,
    published_contract,
    reference_evidence,
    revision_redlines,
    revision_reference,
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


def slot_track(session: Session, slot: ArenaTrackSlot):
    if slot.track_id:
        return session.get(BaselineTrack, slot.track_id)
    return None


def slot_name(session, slot):
    track = slot_track(session, slot)
    return track.slug if track else slot.track_slug


def dispatchable(session, slot, track):
    """A historical slot can launch only against its own verified publication."""
    snap = slot.pinned_snapshot or {}
    if not track or not slot.target_id or not slot.target_revision or track.id != slot.track_id:
        return False
    slug = snap.get("benchmark_slug")
    digest = snap.get("benchmark_config_hash")
    # A legacy in-place rewrite makes the old definition unavailable.
    if not slug or not digest or (
        slug == track.benchmark_slug and digest != track.benchmark_config_hash
    ):
        return False
    pin = publication(session, slot.track_id, slot.pinned_revision_id)
    if not pin or (pin.target_id, pin.target_revision) != (slot.target_id, slot.target_revision):
        return False
    if published_contract(session, slot.track_id, slot.pinned_revision_id) != snap:
        return False
    ref = revision_reference(session, slot.track_id, slot.pinned_revision_id)
    return bool(
        ref
        and ref["measurement_id"] == slot.pinned_reference_measurement_id
        and ref["objective_value"] == slot.pinned_reference_value
        and ref["objective_value"] > 0
        and slot.pinned_start_config_id
        and session.get(ConfigRecord, slot.pinned_start_config_id)
    )


def pin_target(session: Session, slot: ArenaTrackSlot) -> None:
    pin = publication(session, slot.track_id, slot.pinned_revision_id)
    if not pin or not pin.target_id or not pin.target_revision:
        raise ApiError(409, "missing_target", "No verified Target for this Track revision")
    slot.target_id, slot.target_revision = pin.target_id, pin.target_revision


def _used_images_on_slot(session: Session, slot: ArenaTrackSlot) -> set[str]:
    runs = session.scalars(
        select(ArenaRun).where(
            ArenaRun.track_slot_id == slot.id,
            func.coalesce(
                func.nullif(ArenaRun.scoring_revision_id, ""), ArenaRun.pinned_revision_id
            )
            == slot.pinned_revision_id,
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


def _accepted_hashes(snapshot):
    return {
        h for h in (
            snapshot.get("benchmark_config_hash"),
            *(snapshot.get("accepted_benchmark_hashes") or []),
        ) if h
    }


def _remember_judgement(run):
    run.judgement_history = [*(run.judgement_history or []), {
        "revision_id": run.scoring_revision_id or run.pinned_revision_id,
        "judgement": run.judgement, "reference": run.reference_value,
        "feasible": run.feasible, "objective": run.judged_objective,
        "score": run.normalized_score,
    }]


def slot_comparison(session: Session, slot: ArenaTrackSlot):
    """Load evidence once per revision for a preview, rejudge or initial verdict."""
    snap = slot.pinned_snapshot or {}
    reference = slot.pinned_reference_value
    base = None
    if (
        slot.pinned_reference_measurement_id
        and slot.pinned_reference_measurement_id == snap.get("reference_measurement_id")
        and reference == snap.get("reference_objective_value")
    ):
        base = reference_evidence(session, slot.track_id, slot.pinned_revision_id, snap)

    @cache
    def execution(revision):
        if revision == slot.pinned_revision_id:
            return snap
        try:
            return published_contract(session, slot.track_id, revision)
        except ValueError:
            return None

    def compare(run, value, denominator):
        # A rejudge changes the scoring rules, never the execution conditions.
        source = execution(run.pinned_revision_id)
        if base is None or source is None:
            reason = "Reference evidence missing" if base is None else "Execution revision missing"
            return {"gain": None, "ratio": None, "reason": reason}
        dataset = pinning.dataset_of(run.metrics or {})
        candidate = MeasurementEvidence(
            reports=(run.evidence or {}).get("reports") or [],
            slug=source.get("benchmark_slug") or "",
            config_hash=run.pinned_benchmark_hash or "",
            dataset_build_id=dataset[0] if dataset else "",
            track_id=slot.track_id,
            batch=source.get("measurement_batch", 0),
            calibrated_hashes=base.calibrated_hashes,
        )
        return compare_measurements(
            base, candidate, reference=denominator, value=value,
            direction=scoring.slot_direction(slot),
        )

    return compare


def judge(run: ArenaRun, slot: ArenaTrackSlot, *, compare=None, keep_reference=False) -> bool:
    """Re-select from original measurements, never from the previous judgement."""
    snap = slot.pinned_snapshot or {}
    ev = run.evidence or {}
    key = snap.get("ranking_metric") or ""
    result = evaluate_track(
        run.metrics or {},
        ev.get("reports") or [],
        ev.get("cards"),
        key,
        snap.get("quality_floors") or {},
        (snap.get("evaluation") or {}).get("metrics"),
        direction=snap.get("direction"),
        redlines=revision_redlines(snap),
        unit=(snap.get("objective") or {}).get("unit"),
        required_instances=snap.get("required_instances", ()),
    )
    value = result["value"]
    recorded = getattr(run, "pinned_benchmark_hash", None)
    if (
        (recorded or snap.get("required_instances"))
        and snap.get("benchmark_config_hash")
        and recorded not in _accepted_hashes(snap)
    ):
        result["status"] = "incomparable"
        result["failures"]["benchmark"] = "incompatible measurement conditions"
        value = None
    if value is None and not result["failures"]:
        result["failures"][key] = "ranking metric missing"
        result["missing"].append(key)
    reference = getattr(slot, "pinned_reference_value", None)
    measurement = getattr(slot, "pinned_reference_measurement_id", None)
    # Only first collection in v1 keeps a recorded denominator. A revision
    # rejudge intentionally selects a new one, without rewriting execution evidence.
    if keep_reference and run.reference_value is not None:
        if run.reference_value != reference:
            measurement = None  # The slot's ID cannot justify a different denominator.
        reference = run.reference_value
        if (
            _revision(run) == run.pinned_revision_id
            and ev.get("reference_value") == reference
            and ev.get("reference_measurement_id") is not None
        ):
            measurement = ev["reference_measurement_id"]
    pair = {"gain": None, "ratio": None}
    if not result["failures"] and reference is not None:
        pair = compare(run, value, reference) if compare else {
            **pair, "reason": "Reference evidence missing",
        }
        if pair["reason"]:
            result["status"] = "incomparable"
            result["failures"]["comparison"] = pair["reason"]
            value = None
    if getattr(run, "judgement", None) and run.scoring_revision_id != slot.pinned_revision_id:
        _remember_judgement(run)
    run.scoring_revision_id = slot.pinned_revision_id
    run.judged_objective = value
    run.reference_value = reference
    run.judgement = {
        k: result[k]
        for k in (
            "failures",
            "missing",
            "status",
            "limits",
            "checked",
            "unit",
            "version",
            "rejected",
        )
    }
    run.judgement["points"] = result["selected"]
    run.judgement["reference_measurement_id"] = measurement
    run.judgement["comparison"] = pair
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


def _destination(session, slot, track, revision_id=None):
    if not revision_id or revision_id == track.current_revision_id:
        return live_track_snapshot(session, track)
    try:
        snap = published_contract(session, track.id, revision_id)
        ref = revision_reference(session, track.id, revision_id)
    except ValueError as exc:
        raise ApiError(404, "not_found", "No such publication for this Track") from exc
    if snap.get("benchmark_slug") == track.benchmark_slug and (
        snap.get("benchmark_config_hash") != track.benchmark_config_hash
    ):
        raise ApiError(409, "stale_benchmark", "Previous definition was overwritten")
    return snap, revision_id, ref


def _runs(session, slot):
    return list(session.scalars(
        select(ArenaRun).where(
            ArenaRun.track_slot_id == slot.id,
            ArenaRun.status.not_in([ArenaRunStatus.INVALID.value, ArenaRunStatus.CANCELLED.value]),
        ).order_by(ArenaRun.id)
    ))


def _revision(run):
    return run.scoring_revision_id or run.pinned_revision_id


def _start(slot, revision, ref):
    if revision == slot.pinned_revision_id or not ref:
        return slot.pinned_start_config_id
    previous = next((item for item in reversed(slot.binding_history or [])
                     if item["revision_id"] == revision), None)
    if previous:
        return previous["start_config_id"]
    # Only follow the reference if it was the original starting point.
    old_ref = (slot.pinned_snapshot or {}).get("reference_config_id")
    if slot.pinned_start_config_id and slot.pinned_start_config_id != old_ref:
        return slot.pinned_start_config_id
    return ref.get("config_id")


def _fingerprint(data):
    return hashlib.sha256(json.dumps(
        data, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str,
    ).encode()).hexdigest()


def _rollback_candidates(runs, slot, revision, existing):
    # Compatible edits move a run's scoring revision. Restore only attempts
    # tied to the exact destination, including a failed retry after a success.
    by_enrollment = {}
    for run in runs:
        if (
            run.enrollment_id in existing
            or _revision(run) == slot.pinned_revision_id
            or run.status not in (ArenaRunStatus.COMPLETED.value, ArenaRunStatus.FAILED.value)
        ):
            continue
        if run.pinned_revision_id == revision or any(
            item.get("revision_id") == revision for item in run.judgement_history or []
        ):
            by_enrollment.setdefault(run.enrollment_id, []).append(run)
    return by_enrollment.values()


def preview_sync(session, tournament, slot, track, proposed=None, *, revision_id=None):
    """Plan against the slot's current board and the exact destination of a rollback."""
    if proposed is not None:
        snap = proposed
        new_rev = track_revision_id(proposed)
        ref = None
        if snap.get("reference_objective_value") is not None:
            ref = {"config_id": snap.get("reference_config_id"),
                   "measurement_id": snap.get("reference_measurement_id"),
                   "objective_value": snap["reference_objective_value"]}
    else:
        snap, new_rev, ref = _destination(session, slot, track, revision_id)
    diff = classify_track_diff(slot.pinned_snapshot or {}, snap,
                               used_images=_used_images_on_slot(session, slot))
    all_runs = _runs(session, slot)
    current = [r for r in all_runs if _revision(r) == slot.pinned_revision_id]
    active = list(session.scalars(
        select(ArenaEnrollment.id).where(
            ArenaEnrollment.tournament_id == tournament.id,
            ArenaEnrollment.status == EnrollmentStatus.ACTIVE.value,
        ).order_by(ArenaEnrollment.id)
    ))
    existing = {r.enrollment_id for r in all_runs if _revision(r) == new_rev}
    completed = [r for r in current if r.status == "completed"]
    destination = SimpleNamespace(
        track_id=track.id, pinned_snapshot=snap, pinned_revision_id=new_rev,
        pinned_reference_measurement_id=(ref or {}).get("measurement_id"),
        pinned_reference_value=(ref or {}).get("objective_value"),
    )

    compare = slot_comparison(session, destination)

    def missing_evidence(run):
        probe = SimpleNamespace(
            metrics=run.metrics, evidence=run.evidence, pinned_revision_id=run.pinned_revision_id,
            pinned_benchmark_hash=run.pinned_benchmark_hash,
        )
        judge(probe, destination, compare=compare)
        return bool(probe.judgement["missing"]) or probe.judgement["status"] == "incomparable"

    missing, rejudge, restore = [], [], []
    if diff.impact == "rejudge":
        rejudge = [r.id for r in completed]
        missing = [r.id for r in completed if missing_evidence(r)]
    elif diff.impact == "breaking":
        accepted = _accepted_hashes(snap)
        for attempts in _rollback_candidates(all_runs, slot, new_rev, existing):
            supported = []
            for r in attempts:
                if r.pinned_benchmark_hash not in accepted or (
                    r.status == ArenaRunStatus.COMPLETED.value
                    and (not r.final_job_id or not r.final_result_id or missing_evidence(r))
                ):
                    missing.append(r.id)
                else:
                    supported.append(r)
            # Runs are ordered by id. Never mask an unverifiable last retry
            # with an earlier success from the same enrollment.
            if supported and supported[-1].id == attempts[-1].id:
                restore.extend(supported)
        rejudge = [r.id for r in restore if r.status == ArenaRunStatus.COMPLETED.value]
        existing.update(r.enrollment_id for r in restore)

    scheduled = [r for r in current if r.status == "scheduled" and not r.workspace_id]
    moving = [r for r in scheduled if r.enrollment_id not in existing]
    rerun = []
    if diff.impact == "breaking" and slot.status == "active":
        reassigned = {r.enrollment_id for r in moving}
        rerun = [i for i in active if i not in existing | reassigned]
    public = os.environ.get("AUTOTUNE_ARENA_PUBLIC_URL", "").rstrip("/")
    plan = {
        "url": f"{public}/tournaments/{tournament.slug}"
        if public.startswith(("https://", "http://"))
        else None,
        "track_slug": track.slug,
        "track_id": track.id,
        "tournament": tournament.slug,
        "tournament_status": tournament.status,
        "slot_id": slot.id,
        "slot_status": slot.status,
        "binding_version": slot.binding_version,
        "write_sequence": track.write_sequence,
        "from_revision": slot.pinned_revision_id,
        "to_revision": new_rev,
        "in_sync": slot.pinned_revision_id == new_rev,
        "impact": diff.impact,
        "changed_fields": diff.changed_fields,
        "reasons": diff.reasons,
        "affected_runs": len(current) + len(restore) if diff.impact != "metadata" else 0,
        "restore_ids": [r.id for r in restore],
        "rejudge_ids": rejudge,
        "missing_evidence_ids": missing,
        "retain_ids": [r.id for r in current if r not in scheduled]
        if diff.impact == "breaking"
        else [],
        "reassign_ids": [r.id for r in moving] if slot.pinned_revision_id != new_rev else [],
        "remeasure_config_ids": sorted({r.final_config_id for r in completed if r.final_config_id})
        if diff.impact == "breaking"
        else [],
        "retune_enrollment_ids": rerun,
        "scheduled_reruns": len(rerun),
        "start_config_id": _start(slot, new_rev, ref),
        "reference": ref,
        "reference_required": ref is None,
    }
    plan["preview_id"] = _fingerprint([
        plan, snap, tournament.scoring, tournament.budget, slot.budget_override, active,
        [(r.id, _revision(r), r.status, r.workspace_id, r.final_result_id, r.feasible,
          r.judgement, r.reference_value, r.final_config_id, r.final_job_id,
          r.pinned_revision_id, r.pinned_benchmark_hash) for r in all_runs],
    ])
    return plan


def track_impact(session, track_id, candidate):
    rows = session.execute(
        select(ArenaTrackSlot, ArenaTournament)
        .join(ArenaTournament, ArenaTournament.id == ArenaTrackSlot.tournament_id)
        .where(ArenaTrackSlot.track_id == track_id).order_by(ArenaTrackSlot.id)
    )
    track = session.get(BaselineTrack, track_id)
    return [preview_sync(session, t, slot, track, proposed=candidate) for slot, t in rows]


def _saved_binding(slot):
    return {"revision_id": slot.pinned_revision_id, "snapshot": slot.pinned_snapshot,
            "reference_value": slot.pinned_reference_value,
            "reference_measurement_id": slot.pinned_reference_measurement_id,
            "start_config_id": slot.pinned_start_config_id,
            "target_id": slot.target_id, "target_revision": slot.target_revision,
            "archived_at": now().isoformat()}


def scoring_slot(slot, run):
    """A late result retains the archived evaluation context after a breaking switch."""
    revision = _revision(run)
    if revision == slot.pinned_revision_id:
        return slot
    for b in reversed(slot.binding_history or []):
        if b["revision_id"] == revision:
            return SimpleNamespace(track_id=slot.track_id, pinned_snapshot=b["snapshot"],
                                   pinned_revision_id=revision,
                                   pinned_reference_value=b["reference_value"],
                                   pinned_reference_measurement_id=b["reference_measurement_id"])
    return None


def _rejudge(run, slot, tournament, compare):
    passed = judge(run, slot, compare=compare)
    if not passed and run.hub_handoff_status == "pending_approval":
        run.hub_handoff_status = "skipped"
    elif (passed and not run.feasible and not run.hub_entry_id
          and (tournament.rules or {}).get("hub_handoff") in ("auto", "approve")):
        run.hub_handoff_status = "pending_approval"
    run.feasible = passed
    sc = scoring.default_scoring(tournament.scoring)
    run.normalized_score = scoring.normalize_single(
        run.judged_objective, run.reference_value, direction=scoring.slot_direction(slot),
        feasible=passed, normalizer=sc["normalizer"], failure_policy=sc["failure_policy"],
    )


def apply_sync(session, tournament, slot, track, *, actor="system", revision_id=None,
               preview_id=None):
    preview = preview_sync(session, tournament, slot, track, revision_id=revision_id)
    if preview_id is not None and preview_id != preview["preview_id"]:
        raise ApiError(
            409, "preview_stale", "The binding or affected results changed. Preview again."
        )
    new_snap, new_rev, ref = _destination(session, slot, track, revision_id)
    if not ref or not preview["start_config_id"]:
        raise ApiError(409, "reference_required", "confirm a compatible Hub reference before sync")
    if preview["in_sync"]:
        return {**preview, "applied": False, "rejudged_runs": 0, "invalidated_runs": 0}
    restore = set(preview["restore_ids"])
    runs = [
        r for r in _runs(session, slot)
        if _revision(r) == slot.pinned_revision_id or r.id in restore
    ]
    slot.binding_history = [*(slot.binding_history or []), _saved_binding(slot)]
    slot.track_id = track.id
    slot.pinned_snapshot = new_snap
    slot.pinned_revision_id = new_rev
    slot.pinned_reference_measurement_id = ref["measurement_id"]
    slot.pinned_reference_value = float(ref["objective_value"])
    slot.pinned_start_config_id = preview["start_config_id"]
    slot.synced_at = now()
    pin_target(session, slot)
    rejudged = 0
    compare = slot_comparison(session, slot)
    for r in runs:
        if r.status == "scheduled" and not r.workspace_id:
            if r.id not in preview["reassign_ids"]:
                r.status = "cancelled"
                r.finished_at = now()
                continue
            r.pinned_revision_id = new_rev
            r.pinned_benchmark_hash = str(new_snap.get("benchmark_config_hash") or "")
        elif preview["impact"] == "breaking" and r.id not in restore:
            continue
        if r.id in preview["rejudge_ids"]:
            _rejudge(r, slot, tournament, compare)
            rejudged += 1
        else:
            if r.status in (ArenaRunStatus.FAILED.value, ArenaRunStatus.COMPLETED.value):
                _remember_judgement(r)
            r.scoring_revision_id = new_rev
            r.reference_value = slot.pinned_reference_value
    session.flush()
    created = []
    if preview["impact"] == "breaking":
        created = schedule_backfill_for_slot(session, tournament, slot, trigger_reason="track_sync")
    if [r.enrollment_id for r in created] != preview["retune_enrollment_ids"]:
        raise ApiError(409, "preview_stale", "Enrollment changed during sync. Preview again.")
    record_event(
        session, "arena_track_synced", plugin="arena", actor=actor,
        payload={"tournament": tournament.slug, "track": track.slug, "track_id": track.id,
                 "impact": preview["impact"], "from_revision": preview["from_revision"],
                 "to_revision": new_rev, "rejudged": rejudged, "reruns_created": len(created),
                 "preview_id": preview["preview_id"]},
    )
    return {**preview, "applied": True, "rejudged_runs": rejudged, "invalidated_runs": 0,
            "scheduled_reruns": len(created)}
