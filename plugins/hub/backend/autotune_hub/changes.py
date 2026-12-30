"""One non-writing change planner for Hub, Arena and the compatibility routes."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime

import anyio
from app.plugin_api import compile_limits, compile_measurement, record_event, track_impacts
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import attributes
from sqlalchemy.orm.exc import StaleDataError

from autotune_hub import baselines, board
from autotune_hub.api import tracks as api
from autotune_hub.benchmark_binding import BindingError, UnavailableMetric, prepare_gate
from autotune_hub.models import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineTrack,
    BaselineTrackStatus,
)
from autotune_hub.publications import contract, find_track, prepare_batch
from autotune_hub.revisions import classify_track_diff, content, track_revision_id
from autotune_hub.schemas import (
    BaselineTrackUpdate,
    TrackBenchmarkSet,
    TrackGateSet,
    TrackParamsSet,
    TrackRedlinesSet,
)
from autotune_hub.templates import (
    Gate,
    TemplateError,
    apply_floors,
    apply_params,
    is_gate_metric,
)


class TrackChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_sequence: int | None = None
    update: BaselineTrackUpdate | None = None
    redlines: TrackRedlinesSet | None = None
    gate: TrackGateSet | None = None
    params: TrackParamsSet | None = None
    benchmark: TrackBenchmarkSet | None = None


@dataclass
class ChangePlan:
    original: BaselineTrack
    candidate: BaselineTrack
    change: TrackChange
    preview: dict
    remote: tuple | None


def _candidate(track):
    detached = BaselineTrack(**{
        key: deepcopy(getattr(track, key)) for key in BaselineTrack.__table__.columns.keys()
    })
    attributes.set_committed_value(detached, "current_revision", track.current_revision)
    return detached


def _quality(track, floors, actor):
    if any(k not in baselines.quality_keys(track) or not 0 <= v <= 1 for k, v in floors.items()):
        raise HTTPException(422, "Only declared ratio quality floors can be rejudged")
    try:
        rules, updated, retained = baselines.quality_update(track, floors)
        compile_limits(updated, rules)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    track.metric_rules = rules
    track.quality_sources = {
        **retained, **{
            key: {"kind": "manual", "actor": actor, "rule_revision": track.current_revision_id,
                  "floor": value, "previous": track.quality_floors.get(key)}
            for key, value in floors.items()
        }
    }
    track.quality_floors = updated


def _preview_template(snapshot):
    binder = api.BenchmarkBinder()
    doc, rules, notes = api._render_template(binder, snapshot)
    receipt = {}
    if doc.get("measurement_only"):
        receipt = binder.preview_measurement(
            doc, {"objective": snapshot["ranking_metric"], "rules": rules},
        )
    return (doc, rules, notes), receipt


async def _benchmark(session, track, body):
    snapshot = await api._benchmark_request(session, track, body)
    if body.mode == "bind":
        # Re-read the remote identity on both preview and apply. Binding a
        # third-party definition must never seal or import it.
        outcome = await anyio.to_thread.run_sync(api._bind, snapshot)
        if not outcome["ok"]:
            raise HTTPException(502, outcome["error"])
        retired = track.status == BaselineTrackStatus.RETIRED.value
        api._apply_binding(track, outcome)
        if retired:
            track.status = BaselineTrackStatus.RETIRED.value
        return None

    try:
        prepared, receipt = await anyio.to_thread.run_sync(_preview_template, snapshot)
    except BindingError as exc:
        raise HTTPException(502, str(exc)) from exc
    doc, rules, _ = prepared
    api._reset_binding(track)
    track.benchmark_id = None
    track.benchmark_slug = doc["slug"]
    track.benchmark_config_hash = ""
    track.benchmark_digest = ""
    track.benchmark_snapshot = doc
    track.metric_rules = rules
    track.metric_catalog = receipt
    # The provisional document is detached. Only a verified receipt from
    # create() may be copied to a published Track.
    snapshot.update(prepared=prepared, preview_digest=receipt.get("preview_digest"))
    return api._bind, snapshot, False


def _remote(track, change, actor):
    """Compile the detached rules; no LLMBench objects are created here."""
    doc = track.benchmark_snapshot
    managed = track.measurement_only
    if change.redlines:
        floors = change.redlines.floors
        if not floors:
            raise HTTPException(422, "give at least one floor")
        if managed:
            _quality(track, floors, actor)
        else:
            api._require_rewritable(track)
            if any(is_gate_metric(k.rpartition(".")[2]) for k in floors):
                raise HTTPException(422, "move the gate's own redline with the gate")
            if doc:
                apply_floors(doc, floors)
            track.quality_floors = {
                key: float(floors.get(key, v)) for key, v in track.quality_floors.items()
            }
            track.benchmark_snapshot = doc
            return api._set_floors, {**api._replacement(track), "floors": floors}, True
    if not change.gate and not change.params:
        return None
    api._require_rewritable(track)
    args = api._replacement(track)
    if change.gate:
        wanted = change.gate.gate.model_dump()
        gate = Gate.from_dict(wanted)
        comparable = gate.to_dict() == api.gate_of(track).to_dict()
        track.slo = wanted
        if doc:
            prepare_gate(doc, gate, track.metric_rules)
        args.update(slo=wanted, rules=track.metric_rules if managed else {})
        send = api._regate
    else:
        params = change.params.params
        comparable = change.params.comparable
        if not params:
            raise HTTPException(422, "give at least one param")
        if managed and comparable:
            raise HTTPException(422, "Managed benchmark parameter changes require remeasurement")
        if doc:
            apply_params(doc, params)
        args.update(params=params)
        send = api._set_params
    if managed:
        doc, generated = compile_measurement(doc)
        api._merge_generated_rules(track, generated)
    track.benchmark_snapshot = doc
    return send, args, comparable


def _digest(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False,
                      default=str).encode()
    return hashlib.sha256(data).hexdigest()


def _impact(session, original, candidate, change, remote, actor, *, lock):
    previous = original.current_revision.document
    prepare_batch(candidate, previous)
    if remote and not remote[2]:
        candidate.measurement_batch = original.measurement_batch + 1
        candidate.benchmark_config_hashes = []
    fresh = candidate.measurement_batch != original.measurement_batch
    if fresh:
        candidate.reference = {}
    snap = contract(session, candidate)
    diff = classify_track_diff(previous, snap)
    changed = content(previous) != snap
    measurements = select(BaselineMeasurement).where(
        BaselineMeasurement.track_id == original.id
    ).order_by(BaselineMeasurement.id)
    if lock:
        measurements = measurements.with_for_update()
    rows = list(session.scalars(measurements))
    pending = list(session.execute(
        select(BaselineSubmission.id, BaselineSubmission.status).where(
            BaselineSubmission.track_id == original.id,
            BaselineSubmission.status.in_(["queued", "running"]),
        ).order_by(BaselineSubmission.id)
    ))
    affected = [
        m for m in rows
        if not board.stale_benchmark(
            m, original.benchmark_config_hash, original.benchmark_config_hashes,
            original.measurement_batch,
        ) and not board.benchmark_slug_differs(
            m, original.benchmark_slug, original.benchmark_origins,
        )
    ]
    rejudge = []
    missing = []
    if changed and not fresh and diff.impact != "metadata":
        for item in board.rank(affected, **api._rank_rules(candidate)):
            rejudge.append(item["measurement_id"])
            if (item.get("judgement") or {}).get("missing"):
                missing.append(item["measurement_id"])
    tournaments = track_impacts(session, original.id, snap)
    if remote or change.redlines or not any(
        (change.gate, change.params, change.update, change.benchmark)
    ):
        # The actual revision also includes a new seal or the confirmation time.
        for impact in tournaments:
            impact["to_revision"] = None
    plan = {
        "track_id": original.id,
        "slug": original.slug,
        "new_slug": candidate.slug,
        "write_sequence": original.write_sequence,
        "from_revision": original.current_revision_id,
        "to_revision": None
        if remote or change.redlines
        else (track_revision_id(snap) if changed else original.current_revision_id),
        "impact": diff.impact,
        "reasons": diff.reasons,
        "changed_fields": diff.changed_fields,
        "new_benchmark": bool(remote),
        "fresh_measurement": fresh,
        "measurement_batch": candidate.measurement_batch,
        "reference_required": snap.get("reference_objective_value") is None,
        "reference_config_id": snap.get("reference_config_id"),
        "reference_measurement_id": snap.get("reference_measurement_id"),
        "rejudge_ids": rejudge,
        "missing_evidence_ids": missing,
        "remeasure_ids": [m.id for m in affected] if fresh else [],
        "remeasure_config_ids": sorted({m.config_id for m in affected if m.config_id})
        if fresh
        else [],
        "in_flight": [dict(id=i, status=status) for i, status in pending],
        "tournaments": tournaments,
    }
    if change.benchmark:
        plan["benchmark"] = {
            "mode": change.benchmark.mode,
            "from_slug": original.benchmark_slug,
            "to_slug": candidate.benchmark_slug,
            "template": candidate.template,
            "ranking_metric": candidate.ranking_metric,
        }
    collection = candidate.metric_catalog if change.benchmark else None
    if remote and "contract" in remote[1]:
        collection = remote[1]["contract"]["preview_digest"]
    plan["preview_id"] = _digest([
        actor, plan, change.model_dump(exclude={
            "params": {"confirm"}, "gate": {"confirm"}, "benchmark": {"confirm"},
        }), snap,
        collection,
        (candidate.benchmark_managed, candidate.benchmark_locked) if change.benchmark else None,
        [(m.id, m.config_id, m.benchmark_config_hash, m.objective_value, m.source) for m in rows],
    ])
    return plan, len(rows)


async def _prepare(session, slug, principal, raw, *, lock=False, legacy=False):
    try:
        change = TrackChange.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_context=False)) from exc
    edits = (change.gate, change.params, change.redlines, change.update)
    if change.benchmark and any(edits):
        raise HTTPException(422, "Preview a benchmark replacement separately from other edits")
    if not change.benchmark and not any(edits):
        raise HTTPException(422, "Expected a Track edit")
    original = await session.run_sync(lambda db: find_track(db, slug, lock=lock))
    if not original:
        raise HTTPException(404, f"no track {slug!r}")
    if change.expected_sequence is not None and change.expected_sequence != original.write_sequence:
        raise HTTPException(409, "Track changed while editing. Reload the original form.")
    track = _candidate(original)
    if change.update:
        await api._update_fields(session, track, change.update)
    writes = sum(
        map(bool, (change.gate, change.params, change.redlines and not track.measurement_only))
    )
    if writes > 1 or (writes and change.update and change.update.contest_benchmark_id is not None):
        raise HTTPException(422, "Only one benchmark replacement is allowed in a publication")
    try:
        remote = (
            await _benchmark(session, track, change.benchmark) if change.benchmark
            else _remote(track, change, principal.actor)
        )
        if track.measurement_only:
            api._validate_objective(track)
            if remote and not change.benchmark:
                # Parameter changes can remove a task on just one repeated instance.
                # Check the effective inputs before import, including confirmed floors.
                required = {
                    "objective": track.ranking_metric,
                    "rules": compile_limits(track.quality_floors, track.metric_rules),
                }
                receipt = await anyio.to_thread.run_sync(
                    api.BenchmarkBinder().preview_measurement, track.benchmark_snapshot, required
                )
                remote[1]["contract"] = {**required, "preview_digest": receipt["preview_digest"]}
        preview, measured = await session.run_sync(
            _impact, original, track, change, remote, principal.actor, lock=lock
        )
    except UnavailableMetric as exc:
        raise HTTPException(
            422, f"{exc}. Keep the required readings or replace the benchmark with new rules."
        ) from exc
    except BindingError as exc:
        raise HTTPException(502, str(exc)) from exc
    except (TemplateError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    requires_confirmation = (
        preview["fresh_measurement"]
        and (track.benchmark_slug != original.benchmark_slug or original.measurement_only)
        if change.benchmark else remote and not remote[2]
    )
    if (
        legacy
        and requires_confirmation
        and measured
        and not (change.benchmark or change.gate or change.params).confirm
    ):
        raise HTTPException(
            409, f"{measured} measured rows would stop ranking. Repeat with confirm=true."
        )
    return ChangePlan(original, track, change, preview, remote)


async def plan_change(session, slug, principal, change):
    return (await _prepare(session, slug, principal, change)).preview


async def apply_change(session, slug, principal, change, *, preview_id=None, legacy=False):
    """The caller commits. A failed seal or a stale preview never changes the local pointer."""
    plan = await _prepare(session, slug, principal, change, lock=True, legacy=legacy)
    if not legacy and plan.preview["preview_id"] != preview_id:
        raise HTTPException(409, "Track, evidence or tournament bindings changed. Preview again.")
    track, candidate = plan.original, plan.candidate
    outcome = {}
    if plan.remote:
        send, args, compatible = plan.remote
        outcome = await anyio.to_thread.run_sync(send, args)
        if not outcome["ok"]:
            raise HTTPException(outcome.get("status_code", 502), outcome["error"])
        if plan.change.benchmark:
            api._apply_binding(candidate, outcome)
            if track.status == BaselineTrackStatus.RETIRED.value:
                candidate.status = track.status
        else:
            api._record_replacement(candidate, outcome)
            if compatible:
                api._keep_hash_in_lineage(candidate, outcome["config_hash"])
            else:
                candidate.benchmark_config_hash = outcome["config_hash"]
        if candidate.measurement_only or (track.measurement_only and not plan.change.benchmark):
            if not candidate.measurement_only or not candidate.benchmark_digest:
                raise HTTPException(409, "Missing sealed measurement definition")
            api._validate_objective(candidate)
    update = plan.change.update
    if plan.change.benchmark:
        await api._sync_contest(session, candidate)
    if update and update.contest_benchmark_id is not None:
        await api._sync_contest(session, candidate, unbinding=not candidate.contest_benchmark_id)
    if plan.change.redlines and candidate.measurement_only:
        sources = candidate.quality_sources
        for key in plan.change.redlines.floors:
            sources[key]["at"] = datetime.now(UTC).isoformat()
        candidate.quality_sources = sources
    for key in BaselineTrack.__table__.columns.keys():
        if getattr(track, key) != getattr(candidate, key):
            setattr(track, key, getattr(candidate, key))
    if track.evaluation_spec != candidate.evaluation_spec:
        track.evaluation_spec = candidate.evaluation_spec
    track._publisher = principal.actor
    try:
        await session.flush()
    except (StaleDataError, IntegrityError) as exc:
        raise HTTPException(409, "Concurrent Track publication. Preview again.") from exc
    await session.refresh(track)
    event = next((name for key, name in [
        ("benchmark", "benchmark_changed"),
        ("gate", "gate_changed"), ("params", "params_changed"), ("redlines", "redlines_changed"),
    ] if getattr(plan.change, key)), "updated")
    record_event(
        session, f"baseline_track_{event}", plugin="hub", actor=principal.actor,
        payload={"track": track.id, "from": plan.preview["from_revision"],
                 "to": track.current_revision_id, "publication": track.publication_no,
                 "preview_id": plan.preview["preview_id"], "applied": outcome.get("notes", []),
                 "config_hash": track.benchmark_config_hash,
                 "fields": plan.preview["changed_fields"]},
    )
    stats = await api._stats(session, [track])
    return {
        **plan.preview,
        "to_revision": track.current_revision_id,
        "tournaments": [
            {**item, "to_revision": track.current_revision_id}
            for item in plan.preview["tournaments"]
        ],
        "applied_notes": outcome.get("notes", []),
        "track": await api._track_out(session, track, stats.get(track.id)),
    }



async def reference_impact(session, track, principal, body, ref, changes, sources):
    # Exclude publication time from the preview fingerprint, retaining the source and point.
    candidate = _candidate(track)
    ref = {k: value for k, value in ref.items() if k != "confirmed_at"}
    sources = {key: {k: v for k,v in source.items() if k != "at"}
               for key,source in sources.items()}
    baselines.apply(candidate, ref, changes, sources)
    plan, _ = await session.run_sync(
        _impact, track, candidate, TrackChange(), None, principal.actor, lock=not body.dry_run
    )
    plan["to_revision"] = None
    if not body.dry_run and body.preview_id and plan["preview_id"] != body.preview_id:
        raise HTTPException(409, "Reference, rules or affected entries changed. Preview again.")
    return plan
