"""Track evaluation snapshots, deterministic diff classification, and unified
machine pool resolution for Hub Tracks & Arena Tournaments."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from app.plugin_api import (
    Node,
    direction,
    evaluate_track,
    resolve_placement_nodes,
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


def track_nodes(
    session: Session, track: BaselineTrack, *, include_away: bool = False
) -> list[Node]:
    """Candidate nodes for a Track: `{pool_id, pinned_node_ids}` -> matching `gpu_type` nodes."""
    node_ids = [int(i) for i in (track.pinned_node_ids or []) if str(i).isdigit()]
    return resolve_placement_nodes(
        session,
        pool_id=track.pool_id,
        node_ids=node_ids or None,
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
        result = evaluate_track(
            m.metrics or {}, m.module_reports or [], (m.gpu_count or 0) * (m.machine_count or 1),
            metric, track.quality_floors or {}, track.metric_rules,
        )
        if result["failures"]:
            return None
        if result["value"] is not None and (
            metric != m.target_metric or obj_val is None
            or metric.split(".")[0].split("#")[0] == "bfcl_v4"
        ):
            obj_val = result["value"]
        elif result["value"] is None and metric and metric != m.target_metric:
            return None
    return {
        "measurement_id": int(mid),
        "submission_id": int(ref["submission_id"]) if ref.get("submission_id") else None,
        "config_id": config_id,
        "objective_value": obj_val,
        "metric": metric,
        "direction": track.metric_rules.get(metric, {}).get("direction")
                     or (direction({"target_metric": metric}) if metric else "maximize"),
        "benchmark_config_hash": bench_hash,
        "quality_floors": dict(track.quality_floors or {}),
        "confirmed_at": ref.get("confirmed_at"),
    }


def track_snapshot(
    track: BaselineTrack, *, reference_objective_value: float | None = None,
    reference_config_id: int | None = None,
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
        "evaluation": track.evaluation_spec,
        "metric_categories": track.metric_categories,
        "model_path": track.model_path or "",
        "engine_images": list(track.images or []),
        "benchmark_id": track.benchmark_id,
        "direction": track.metric_rules.get(track.ranking_metric, {}).get("direction")
                     or direction({"target_metric": track.ranking_metric}),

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
        "reference_config_id": reference_config_id,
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


def _workload_changed(old: dict, new: dict) -> bool:
    from autotune_hub.templates import classify_param, modules_by_key

    previous, current = modules_by_key(old), modules_by_key(new)
    if list(previous) != list(current):
        return True
    for key, module in previous.items():
        a, b = module.get("params") or {}, current[key].get("params") or {}
        for name in a.keys() | b.keys():
            if a.get(name) == b.get(name):
                continue
            if name == "dataset_path" and a.get("dataset_source") == "fixed":
                return True
            if classify_param(old, f"{key}.{name}")["kind"] == "measures":
                return True
    return False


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

    if "model_path" in old_snapshot and old_snapshot["model_path"] != new_snapshot.get(
        "model_path"
    ):
        _note("model_path", "breaking", "model path changed")

    # 2. SLO gate
    if (old_snapshot.get("slo") or {}) != (new_snapshot.get("slo") or {}):
        _note("slo", "breaking", "SLO gate thresholds changed")

    # A lineage claim alone cannot make different workloads comparable.
    old_doc = (old_snapshot.get("evaluation") or {}).get("benchmark")
    new_doc = (new_snapshot.get("evaluation") or {}).get("benchmark")
    if old_doc and new_doc and _workload_changed(old_doc, new_doc):
        _note("benchmark", "breaking", "benchmark modules or workload parameters changed")

    # 3. Benchmark config hash vs accepted lineage
    old_hash = str(old_snapshot.get("benchmark_config_hash") or "")
    new_hash = str(new_snapshot.get("benchmark_config_hash") or "")
    new_accepted = set(new_snapshot.get("accepted_benchmark_hashes") or [])
    if new_hash:
        new_accepted.add(new_hash)
    if old_hash != new_hash:
        if old_hash and new_hash and old_hash in new_accepted:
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

    previous = (old_snapshot.get("evaluation") or {}).get("metrics") or {}
    current = (new_snapshot.get("evaluation") or {}).get("metrics") or {}
    if previous != current:
        def bounds(rules):
            return {key: (rule.get("min"), rule.get("max")) for key, rule in rules.items()
                    if rule.get("min") is not None or rule.get("max") is not None}
        if bounds(previous) != bounds(current) or (
            old_snapshot.get("direction") != new_snapshot.get("direction")
        ):
            _note("metrics", "rejudge", "metric limits or ranking direction changed")
        else:
            changed.append("metrics")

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


def metric_keys(document: dict) -> list[str]:
    from autotune_hub.templates import modules_by_key

    keys = []
    for module, definition in modules_by_key(document).items():
        names = [c["key"] for c in definition.get("metric_configs") or [] if c.get("key")]
        if "total_tpm" in names and "total_tpm_card_norm" not in names:
            names.append("total_tpm_card_norm")
        keys.extend(f"{module}.{name}" for name in names)
    return keys


def categories(spec: dict) -> dict[str, str]:
    """Keep category independent of the benchmark role and ranking choice."""
    keys = set(spec.get("quality_floors", {})) | set(spec.get("metrics", {}))
    keys.add(spec.get("ranking_metric", ""))
    keys.update(metric_keys(spec.get("benchmark", {})))
    keys.update(c["key"] for c in spec.get("columns", []) if c.get("key"))
    result = {}
    for key in sorted(keys):
        if not key:
            continue
        kind = spec.get("metrics", {}).get(key, {}).get("category")
        module, _, name = key.replace("/", ".", 1).partition(".")
        family = module.split("#")[0]
        if kind:
            result[key] = kind
        elif name.startswith("accuracy"):
            result[key] = "quality"
        elif any(word in name for word in ("tpm", "tps", "ttft", "uptime", "_ms", "rate",
                                           "concurrency", "cases_per_hour", "latency")):
            result[key] = "performance"
        elif family == "opencompass" or key in spec.get("quality_floors", {}):
            result[key] = "quality"
    return result
