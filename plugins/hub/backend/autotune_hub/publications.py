"""Publish one Track contract and its actual Core target in a single transaction."""
from __future__ import annotations

from typing import Any, NamedTuple

from app.plugin_api import Target, TargetRevision, WorkspaceRefused, bind_track_target, direction
from sqlalchemy import func, insert, inspect, select, update
from sqlalchemy.orm import attributes

from autotune_hub.models import (
    BaselineMeasurement,
    BaselineTrack,
    BaselineTrackStatus,
    TrackAddress,
    TrackPublication,
    TrackRevision,
)
from autotune_hub.revisions import (
    classify_track_diff,
    content,
    track_reference_summary,
    track_revision_id,
    track_snapshot,
)


def find_track(session, slug: str, *, lock=False):
    query = select(BaselineTrack).where(
        BaselineTrack.id == select(TrackAddress.track_id)
        .where(TrackAddress.slug == slug).scalar_subquery()
    )
    if lock:
        query = query.with_for_update(of=BaselineTrack).execution_options(populate_existing=True)
    return session.scalar(query)


def track_binding(session, slug: str) -> dict | None:
    # This hook admits new jobs and workspaces. Existing work reads its frozen revision.
    track = find_track(session, slug, lock=True)
    if track is None:
        return None
    if track.status == BaselineTrackStatus.RETIRED.value:
        raise WorkspaceRefused(
            "This track is retired. Choose an open track.",
            [{"path": "/target", "message": "track retired"}],
            code="state_conflict", status=409,
        )
    pin = track.publication
    if not pin or not pin.target_id:
        raise WorkspaceRefused("track has no published target")
    contract = published_contract(session, track.id, pin.revision_id)
    reference = None
    if contract.get("reference_config_id") and contract.get("reference_measurement_id"):
        reference = {
            "config_id": str(contract["reference_config_id"]),
            "measurement_id": contract["reference_measurement_id"],
        }
    return {
        "reference": reference,
        "track_id": track.id, "revision_id": pin.revision_id, "target_id": pin.target_id,
        "target_revision": pin.target_revision, "placement": {
            "gpu_type": track.gpu_type, "pool_id": track.pool_id,
            "node_ids": list(track.pinned_node_ids or []),
        },
    }


def publication(session, track_id: int, revision_id: str):
    return session.scalar(select(TrackPublication).where(
        TrackPublication.track_id == track_id, TrackPublication.revision_id == revision_id,
    ).order_by(TrackPublication.sequence.desc()).limit(1))


class RevisionLabel(NamedTuple):
    number: int
    measurement_batch: int


def revision_labels(session, track_ids: set[int]) -> dict[int, dict[str, RevisionLabel]]:
    """Get each revision's first publication number and recorded batch in one read."""
    if not track_ids:
        return {}
    p = TrackPublication
    rows = session.execute(
        select(p.track_id, p.revision_id, func.min(p.sequence), p.measurement_batch)
        .where(p.track_id.in_(track_ids))
        .group_by(p.track_id, p.revision_id, p.measurement_batch)
    )
    result: dict[int, dict[str, RevisionLabel]] = {}
    for track_id, revision, sequence, batch in rows:
        result.setdefault(track_id, {})[revision] = RevisionLabel(sequence, batch)
    return result


def revision_numbers(session, track_ids: set[int]) -> dict[int, dict[str, int]]:
    """Label a revision by its first publication within this Track, even after a rollback."""
    return {
        track_id: {rev: label.number for rev, label in labels.items()}
        for track_id, labels in revision_labels(session, track_ids).items()
    }


def published_contract(session, track_id: int, revision_id: str):
    pin = publication(session, track_id, revision_id)
    row = session.get(TrackRevision, revision_id) if pin else None
    if row is None:
        raise ValueError("unknown publication for this Track")
    return row.document


def _revision_track(track_id: int, revision_id: str, snap: dict) -> BaselineTrack:
    return BaselineTrack(
        id=track_id, current_revision_id=revision_id,
        benchmark_slug=snap.get("benchmark_slug") or "",
        benchmark_config_hash=snap["benchmark_config_hash"],
        benchmark_config_hashes=snap.get("accepted_benchmark_hashes", []),
        measurement_batch=snap.get("measurement_batch", 0),
        evaluation_spec=snap["evaluation"],
    )


def reference_evidence(session, track_id: int, revision_id: str, snap: dict):
    """Project the pinned reference for Core, using only this revision's calibration proof."""
    from autotune_hub import board

    mid = snap.get("reference_measurement_id")
    m = session.get(BaselineMeasurement, mid) if mid else None
    if not m or m.track_id != track_id or m.config_id != snap.get("reference_config_id"):
        return None
    track = _revision_track(track_id, revision_id, snap)
    return board.measurement_evidence(m, tuple(board.bfcl_accuracy_calibration_hashes(track)))


def revision_reference(session, track_id: int, revision_id: str) -> dict | None:
    """Recheck immutable evidence against its published rules when switching back."""
    snap = published_contract(session, track_id, revision_id)
    ref = track_reference_summary(session, _revision_track(track_id, revision_id, snap))
    if ref and ref.get("config_id") and ref["config_id"] == snap.get("reference_config_id") and (
        ref["objective_value"] == snap.get("reference_objective_value")
    ):
        return ref
    return None


def contract(session, track: BaselineTrack) -> dict:
    ref = track_reference_summary(session, track)
    snap = track_snapshot(
        track, reference_objective_value=(ref or {}).get("objective_value"),
        reference_config_id=(ref or {}).get("config_id"),
    )
    if ref and track.measurement_only:
        snap["reference_decision"] = {
            k: ref[k] for k in ("selected", "run_id", "result_id", "decision_version")
        }
    return content(snap)


def needs_fresh_evidence(previous: dict, proposed: dict) -> bool:
    return classify_track_diff(previous, proposed).fresh_measurement


def prepare_batch(track, previous, *, force=False):
    """Derive one batch number even for multiple edits or an unsealed preview."""
    if force or (
        previous.get("benchmark_config_hash")
        and needs_fresh_evidence(previous, track_snapshot(track))
    ):
        track.measurement_batch = int(previous.get("measurement_batch") or 0) + 1


def stage_revision(session, track, pending):
    """Stage once per logical edit. Draft creation can precede a successful remote seal."""
    old = track.current_revision
    previous = old.document if old else {}
    ready = bool(track.benchmark_slug and track.benchmark_config_hash)
    if old and not ready and track.benchmark_snapshot:
        raise ValueError("cannot attach a benchmark without a hash")
    if track.display_columns is None and "columns" in track.evaluation_spec:
        track.display_columns = track.evaluation_spec["columns"]
    if ready:
        prepare_batch(track, previous)
    snap = contract(session, track)
    key = old.id if old and content(previous) == snap else track_revision_id(snap)
    if key != track.current_revision_id:
        row = pending.get(key) or session.get(TrackRevision, key)
        if row is None:
            row = TrackRevision(id=key, document=snap)
            session.add(row)
            pending[key] = row
        elif content(row.document) != snap:
            raise ValueError("conflicting track revision")
        track.current_revision_id = key
        attributes.set_committed_value(track, "current_revision", row)
        if ready:
            track.publication_no = (track.publication_no or 0) + 1
    track.__dict__.pop("_pending_rules", None)


def persist_publication(connection, track, *, migration=False, core=True):
    """Mapper events have the assigned Track ID and share the writer's connection."""
    addresses = TrackAddress.__table__
    owner = connection.scalar(select(addresses.c.track_id).where(addresses.c.slug == track.slug))
    if owner is None:
        connection.execute(insert(addresses).values(slug=track.slug, track_id=track.id))
    elif owner != track.id:
        raise ValueError("track address is reserved")
    if not track.publication_no:
        return
    if not migration and not inspect(track).attrs.publication_no.history.has_changes():
        if inspect(track).attrs.slug.history.has_changes():
            connection.execute(
                update(Target).where(Target.track_id == track.id).values(track=track.slug)
            )
        return
    actor = (
        "migration" if migration else (track.__dict__.pop("_publisher", "") or "plugin:hub")[:128]
    )
    tid = number = None
    if core:
        adopt_id = None
        if migration:
            # Slug alone cannot prove which execution version was used.
            matches = set()
            for target_id, doc in connection.execute(
                select(Target.id, TargetRevision.document)
                .join(TargetRevision, TargetRevision.target_id == Target.id)
                .where(Target.track == track.slug, Target.track_id.is_(None))
            ):
                if (doc or {}).get("track_revision") == track.current_revision_id:
                    matches.add(target_id)
            if len(matches) == 1:
                adopt_id = matches.pop()
        tid, number = bind_track_target(
            connection,
            track.id,
            track.slug,
            target_document(track),
            actor=actor,
            adopt_id=adopt_id,
        )
    values = dict(
        track_id=track.id, sequence=track.publication_no, revision_id=track.current_revision_id,
        target_id=tid, target_revision=number, actor=actor,
        measurement_batch=track.measurement_batch or 0,
    )
    connection.execute(insert(TrackPublication).values(**values))
    attributes.set_committed_value(track, "publication", TrackPublication(**values))


def revision_redlines(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Mirror the pinned Workspace target, including pre-Revision SLO snapshots."""
    spec = snapshot.get("evaluation") or {}
    if snapshot.get("required_instances") or (spec.get("benchmark") or {}).get("measurement_only"):
        # Managed measurements bind per-instance limits, never a second unscoped gate.
        return []
    return _redlines(spec.get("search_gate", snapshot.get("slo")))


def _redlines(slo: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The track's gate as redlines, by measure name."""
    from autotune_hub.templates import Gate

    gate = Gate.from_dict(slo or {})
    out = []
    if gate.ttft_ms:
        out.append({"metric": f"ttft_ms@{gate.ttft_percentile}", "op": "<=",
                    "value": gate.ttft_ms, "source": "track"})
    if gate.min_request_output_tps:
        out.append({"metric": "request_output_tps", "op": ">=",
                    "value": gate.min_request_output_tps, "source": "track"})
    return out


def target_document(track: BaselineTrack) -> dict:
    metric = track.ranking_metric or ""
    hashes = [h for h in [*(track.benchmark_config_hashes or []),
                          track.benchmark_config_hash] if h]
    return {
        "model": {"hf_id": track.model_name, "served_name": track.served_model_name},
        # Where the weights are on the track's machines: what a job
        # launches from, and what a workspace's target is checked against.
        "model_path": track.model_path or "",
        "checkpoints": [],
        "card_type": track.gpu_type,
        "images": [
            {"tag": str(i.get("image") or ""), "digest": str(i.get("digest") or "")}
            for i in track.images or []
            if isinstance(i, dict)
        ],
        "benchmark": track.benchmark_ref(),
        "track_revision": track.current_revision_id,
        "validation_dataset": None,
        "objective": {
            "metric": metric,
            "direction": (
                track.metric_rules.get(metric, {}).get("direction")
                or direction({"target_metric": metric})
            )
            if metric
            else None,
        },
        "redlines": _redlines(track.slo),
        "metric_rules": track.metric_rules,
        "quality": [
            {"task": task, "floor": floor}
            for task, floor in sorted((track.quality_floors or {}).items())
        ],
        "accepted_benchmark_hashes": list(dict.fromkeys(hashes)),
        **(track.evaluation_target() if track.measurement_only else {}),
    }
