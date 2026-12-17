"""Track evaluation snapshots, deterministic diff classification, and unified
machine pool resolution for Hub Tracks & Arena Tournaments."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from app.plugin_api import (
    Machine,
    direction,
    resolve_pool_candidates,
)
from sqlalchemy.orm import Session

from autotune_hub.models import BaselineMeasurement, BaselineTrack


@dataclass(frozen=True)
class TrackDiff:
    """Deterministic change impact when a Hub Track evolves relative to a pinned snapshot.

    - `metadata`: zero run invalidation (name, notes, machine pool, adding allowed images).
    - `rejudge`: existing measurements remain valid and can be re-evaluated without GPU reruns
      (e.g. quality floor / redline adjustments where old benchmark hash stays in accepted lineage,
      or reference baseline updates).
    - `breaking`: benchmark workload, SLO gate, ranking metric, model/card/precision, or a used
      image changed incompatibly — existing Arena runs on this Track must be invalidated & rerun.
    """

    impact: str  # "metadata" | "rejudge" | "breaking"
    changed_fields: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)


def _image_tags(images: list[Any] | None) -> list[str]:
    out = []
    for item in images or []:
        if isinstance(item, dict) and item.get("image"):
            out.append(str(item["image"]).strip())
        elif isinstance(item, str) and item.strip():
            out.append(item.strip())
    return sorted(dict.fromkeys(out))


def track_machines(
    session: Session, track: BaselineTrack, *, include_away: bool = False
) -> list[Machine]:
    """Candidate machines for a Track: `machine_pool_id` -> `pinned_machine_ids`
    -> `[pinned_machine_id]` -> all matching `gpu_type` machines."""
    pool_id = track.machine_pool_id
    machine_ids: list[int] | None = None
    if pool_id is None:
        raw_ids = [int(i) for i in (track.pinned_machine_ids or []) if str(i).isdigit()]
        if raw_ids:
            machine_ids = raw_ids
        elif track.pinned_machine_id:
            machine_ids = [int(track.pinned_machine_id)]
    return resolve_pool_candidates(
        session,
        pool_id=pool_id,
        machine_ids=machine_ids,
        gpu_type=track.gpu_type or "",
        include_away=include_away,
    )


def track_reference_summary(session: Session, track: BaselineTrack) -> dict[str, Any] | None:
    """Summary of the Track's confirmed reference baseline, or None if unconfirmed."""
    ref = dict(track.reference or {})
    mid = ref.get("measurement_id")
    if not mid:
        return None
    m = session.get(BaselineMeasurement, int(mid))
    metric = track.ranking_metric or ""
    obj_val: float | None = None
    config_id: int | None = None
    bench_hash = ""
    if m is not None:
        obj_val = m.objective_value
        if obj_val is None and metric:
            raw_v = (m.metrics or {}).get(metric)
            if isinstance(raw_v, (int, float)) and not isinstance(raw_v, bool):
                obj_val = float(raw_v)
        config_id = m.config_id
        bench_hash = m.benchmark_config_hash or ""
    return {
        "measurement_id": int(mid),
        "submission_id": int(ref["submission_id"]) if ref.get("submission_id") else None,
        "config_id": config_id,
        "objective_value": obj_val,
        "metric": metric,
        "direction": direction({"target_metric": metric}) if metric else "maximize",
        "benchmark_config_hash": bench_hash,
        "quality_floors": dict(track.quality_floors or {}),
        "confirmed_at": ref.get("confirmed_at"),
    }


def track_snapshot(
    track: BaselineTrack, *, reference_objective_value: float | None = None
) -> dict[str, Any]:
    """Canonical evaluation contract snapshot of a Hub Track."""
    hashes = [
        h
        for h in [*(track.benchmark_config_hashes or []), track.benchmark_config_hash or ""]
        if h
    ]
    ref = dict(track.reference or {})
    return {
        "slug": track.slug,
        "model_name": track.model_name or "",
        "served_model_name": track.served_model_name or "",
        "precision": track.precision or "",
        "gpu_type": track.gpu_type or "",
        "benchmark_slug": track.benchmark_slug or "",
        "benchmark_config_hash": track.benchmark_config_hash or "",
        "accepted_benchmark_hashes": sorted(dict.fromkeys(hashes)),
        "ranking_metric": track.ranking_metric or "",
        "slo": dict(track.slo or {}),
        "quality_floors": {
            str(k): float(v) for k, v in sorted((track.quality_floors or {}).items())
        },
        "images": _image_tags(track.images),
        "allow_custom_image": bool(track.allow_custom_image),
        "reference_measurement_id": ref.get("measurement_id"),
        "reference_objective_value": reference_objective_value,
    }


def track_revision_id(snapshot_or_track: dict[str, Any] | BaselineTrack) -> str:
    """Deterministic 16-char hash of a Track's evaluation contract snapshot."""
    snap = (
        track_snapshot(snapshot_or_track)
        if isinstance(snapshot_or_track, BaselineTrack)
        else dict(snapshot_or_track)
    )
    canonical = json.dumps(snap, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()[:16]


def classify_track_diff(
    old_snapshot: dict[str, Any],
    new_snapshot: dict[str, Any],
    *,
    used_images: list[str] | tuple[str, ...] | set[str] = (),
) -> TrackDiff:
    """Deterministically classify the change between two Track snapshots."""
    breaking: list[str] = []
    rejudge: list[str] = []
    changed: list[str] = []

    def _note(field_name: str, severity: str, reason: str) -> None:
        if field_name not in changed:
            changed.append(field_name)
        if severity == "breaking":
            breaking.append(reason)
        elif severity == "rejudge":
            rejudge.append(reason)

    # 1. Immutable hardware / model / metric identity
    for key, label in (
        ("model_name", "model"),
        ("precision", "precision"),
        ("gpu_type", "card type"),
        ("ranking_metric", "ranking metric"),
        ("benchmark_slug", "benchmark slug"),
    ):
        if old_snapshot.get(key) != new_snapshot.get(key):
            _note(
                key,
                "breaking",
                f"{label} changed ({old_snapshot.get(key)!r} -> {new_snapshot.get(key)!r})",
            )

    # 2. SLO gate
    if (old_snapshot.get("slo") or {}) != (new_snapshot.get("slo") or {}):
        _note("slo", "breaking", "SLO gate thresholds changed")

    # 3. Benchmark config hash vs accepted lineage
    old_hash = str(old_snapshot.get("benchmark_config_hash") or "")
    new_hash = str(new_snapshot.get("benchmark_config_hash") or "")
    new_accepted = set(new_snapshot.get("accepted_benchmark_hashes") or [])
    if new_hash:
        new_accepted.add(new_hash)
    if old_hash and new_hash and old_hash != new_hash:
        if old_hash in new_accepted:
            _note(
                "benchmark_config_hash",
                "rejudge",
                f"benchmark hash updated compatibly ({old_hash} stays in accepted lineage)",
            )
        else:
            _note(
                "benchmark_config_hash",
                "breaking",
                f"benchmark hash changed incompatibly ({old_hash} -> {new_hash})",
            )

    # 4. Quality floors & confirmed reference
    if (old_snapshot.get("quality_floors") or {}) != (new_snapshot.get("quality_floors") or {}):
        _note("quality_floors", "rejudge", "quality floors changed; existing runs can be re-judged")
    if old_snapshot.get("reference_measurement_id") != new_snapshot.get(
        "reference_measurement_id"
    ) or old_snapshot.get("reference_objective_value") != new_snapshot.get(
        "reference_objective_value"
    ):
        _note(
            "reference",
            "rejudge",
            "confirmed reference baseline changed; scores can be re-normalized",
        )

    # 5. Images & custom image policy
    old_imgs = set(old_snapshot.get("images") or [])
    new_imgs = set(new_snapshot.get("images") or [])
    removed_imgs = old_imgs - new_imgs
    added_imgs = new_imgs - old_imgs
    if removed_imgs:
        used_removed = sorted(removed_imgs & set(used_images))
        if used_removed:
            _note(
                "images",
                "breaking",
                f"removed image(s) used by existing runs: {', '.join(used_removed)}",
            )
        else:
            changed.append("images")
    elif added_imgs:
        changed.append("images")

    if bool(old_snapshot.get("allow_custom_image")) != bool(
        new_snapshot.get("allow_custom_image")
    ):
        if old_snapshot.get("allow_custom_image") and not new_snapshot.get("allow_custom_image"):
            _note("allow_custom_image", "rejudge", "custom images were restricted")
        else:
            changed.append("allow_custom_image")

    if old_snapshot.get("served_model_name") != new_snapshot.get("served_model_name"):
        changed.append("served_model_name")

    if breaking:
        return TrackDiff(impact="breaking", changed_fields=changed, reasons=breaking + rejudge)
    if rejudge:
        return TrackDiff(impact="rejudge", changed_fields=changed, reasons=rejudge)
    return TrackDiff(
        impact="metadata",
        changed_fields=changed,
        reasons=(
            ["metadata or additive image update only"] if changed else ["no evaluation changes"]
        ),
    )
