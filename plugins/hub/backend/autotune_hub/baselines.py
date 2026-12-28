"""One confirmation path for both the admin API and Arena initialization."""

from datetime import UTC, datetime
from math import isfinite

from autotune_hub import board


def source(m):
    origin = m.source or {}
    return {
        "measurement_id": m.id,
        "submission_id": m.submission_id,
        "config_id": m.config_id,
        "run_id": m.run_id,
        "result_id": origin.get("measured_result_id"),
        "llmbench_submission_id": m.llmbench_submission_id,
        "track_revision": origin.get("track_revision"),
        "measurement_batch": origin.get("measurement_batch", 0),
        "config_status": origin.get("config_status", "unknown"),
        "benchmark_config_hash": m.benchmark_config_hash,
    }


def quality_keys(track):
    if not track.metric_choices:
        return {k for k, r in track.metric_rules.items() if r.get("category") == "quality"}
    return {
        key
        for item in track.metric_choices
        if item["category"] == "quality"
        and item["unit"] == "ratio"
        and item["direction"] == "higher"
        for key in (item["key"], *item["aliases"])
    }


def quality_update(track, changes):
    """Replace one logical minimum, including legacy spellings of the same reading."""
    keys = set(changes)
    if unknown := keys - quality_keys(track):
        raise ValueError(f"not a declared quality ratio: {sorted(unknown)}")
    replaced = set(keys)
    for item in track.metric_choices:
        names = {item["key"], *item["aliases"]}
        if len(keys & names) > 1:
            raise ValueError(f"duplicate quality floor for {item['key']}")
        if keys & names:
            replaced.update(names)
    rules = {
        k: {side: v for side, v in rule.items() if side != "min" or k not in replaced}
        for k, rule in track.metric_rules.items()
    }
    floors = {k: v for k, v in track.quality_floors.items() if k not in replaced}
    sources = {k: v for k, v in track.quality_sources.items() if k not in replaced}
    return rules, {**floors, **changes}, sources


def plan(track, m, *, metrics, floors, margin_points, actor):
    if (
        m.track_id != track.id
        or board.stale_benchmark(
            m,
            track.benchmark_config_hash,
            track.benchmark_config_hashes,
            track.measurement_batch or 0,
        )
        or board.benchmark_slug_differs(m, track.benchmark_slug, track.benchmark_origins)
    ):
        raise ValueError("reference is not comparable with this track")
    if not m.config_id or (m.source or {}).get("config_status") in ("conflict", "unverified"):
        raise ValueError("reference needs the verified config used by its measurement")
    if track.measurement_only and (
        not m.benchmark_config_hash
        or (m.source or {}).get("config_status") not in ("run", "result")
        or not any(r.get("measurement") for r in m.module_reports or [])
    ):
        raise ValueError("reference lacks measured point evidence")
    requested = set(metrics) | set(floors)
    # Freeze the calibration point without the selected minima. Other checks still apply.
    rules, existing, _ = quality_update(track, dict.fromkeys(requested))
    existing = {k: v for k, v in existing.items() if k not in requested}
    calibration = board.decision(
        m, track.ranking_metric, existing, rules, required_instances=track.required_instances
    )
    if calibration["failures"] or (
        not track.measurement_only and not m.passed and not board.quality_only_failures(m)
    ):
        raise ValueError("reference failed the remaining requirements")
    stamp = datetime.now(UTC).isoformat()
    scores, changes, sources = {}, {}, {}
    for key in sorted(requested):
        score = board.as_number(calibration["metrics"].get(key))
        if score is None or not isfinite(score):
            raise ValueError(f"missing calibration reading: {key}")
        floor = floors.get(key, max(0, round(score - margin_points / 100, 8)))
        if not isfinite(floor) or not 0 <= floor <= score <= 1:
            raise ValueError(f"invalid ratio floor or calibration for {key}")
        scores[key], changes[key] = score, floor
        sources[key] = {
            **source(m),
            "kind": "manual" if key in floors else "calibrated",
            "actor": actor,
            "at": stamp,
            "rule_revision": track.current_revision_id,
            "points": calibration["selected"],
            "score": score,
            "floor": floor,
            "margin_points": None if key in floors else margin_points,
        }
    final = board.decision(m, track.ranking_metric, {**existing, **changes}, rules)
    if final["failures"] or final["value"] is None:
        raise ValueError("no eligible reference point")
    ref = {
        **source(m),
        "name": m.name,
        "version": m.version,
        "scores": scores,
        "confirmed_by": actor,
        "confirmed_at": stamp,
        "margin_points": margin_points,
        "selected": final["selected"],
        "value_at_confirmation": final["value"],
        "rule_revision": track.current_revision_id,
    }
    return ref, changes, sources


def apply(track, ref, changes, sources):
    rules, floors, retained = quality_update(track, changes)
    track.quality_floors = floors
    track.quality_sources = {**retained, **sources}
    track.metric_rules = rules
    track.reference = ref
