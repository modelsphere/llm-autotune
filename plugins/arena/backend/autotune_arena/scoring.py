"""Pluggable 3-stage scoring engine for TuningAgent Arena.

Normalizers: ratio_to_reference | pct_gain | sota_gap_closed | track_rank
Aggregators: geometric_mean | weighted_mean | points | pairwise_win_rate
Failure policies: clamp_1x | zero | exclude
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from app.plugin_api import direction as metric_direction

from autotune_arena.models import (
    ArenaEnrollment,
    ArenaRun,
    ArenaRunStatus,
    ArenaTournament,
    ArenaTrackSlot,
    EnrollmentStatus,
    TrackSlotStatus,
)

NORMALIZERS = ("ratio_to_reference", "pct_gain", "sota_gap_closed", "track_rank")
AGGREGATORS = ("geometric_mean", "weighted_mean", "points", "pairwise_win_rate")
FAILURE_POLICIES = ("clamp_1x", "zero", "exclude")
_POINTS_TABLE = (25.0, 18.0, 15.0, 12.0, 10.0, 8.0, 6.0, 4.0, 2.0, 1.0)


def default_scoring(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = dict(raw or {})
    return {
        "normalizer": cfg.get("normalizer") or "ratio_to_reference",
        "aggregator": cfg.get("aggregator") or "geometric_mean",
        "failure_policy": cfg.get("failure_policy") or "clamp_1x",
        "min_track_coverage": float(cfg.get("min_track_coverage", 1.0)),
        "tie_breakers": list(
            cfg.get("tie_breakers") or ["gpu_hours", "llm_cost_usd", "enrolled_at"]
        ),
    }


def _score_value(run: ArenaRun) -> float | None:
    return run.judged_objective if run.judgement else run.raw_objective


def slot_direction(slot: ArenaTrackSlot) -> str:
    snap = slot.pinned_snapshot or {}
    explicit = snap.get("direction")
    if explicit in ("maximize", "minimize"):
        return str(explicit)
    metric = str(snap.get("ranking_metric") or "")
    return metric_direction({"target_metric": metric}) if metric else "maximize"


def raw_ratio(
    raw_value: float | None,
    reference_value: float | None,
    *,
    direction: str = "maximize",
    feasible: bool | None = True,
    failure_policy: str = "clamp_1x",
) -> float | None:
    if not feasible or raw_value is None or reference_value is None or reference_value <= 0:
        return 1.0 if failure_policy == "clamp_1x" else (0.0 if failure_policy == "zero" else None)
    if direction == "minimize":
        if raw_value <= 0:
            return 1.0 if failure_policy == "clamp_1x" else 0.0
        ratio = reference_value / raw_value
    else:
        ratio = raw_value / reference_value
    return max(1.0, ratio) if failure_policy == "clamp_1x" else max(0.0, ratio)


def normalize_single(
    raw_value: float | None,
    reference_value: float | None,
    *,
    direction: str = "maximize",
    feasible: bool | None = True,
    normalizer: str = "ratio_to_reference",
    failure_policy: str = "clamp_1x",
    track_best: float | None = None,
    track_rank: int | None = None,
    track_count: int = 1,
) -> float | None:
    r = raw_ratio(
        raw_value,
        reference_value,
        direction=direction,
        feasible=feasible,
        failure_policy=failure_policy,
    )
    if r is None:
        return None
    if normalizer == "ratio_to_reference":
        return round(r, 6)
    if normalizer == "pct_gain":
        return round((r - 1.0) * 100.0, 4)
    if normalizer == "sota_gap_closed":
        if not feasible or raw_value is None or reference_value is None or track_best is None:
            return 0.0
        gap = (
            (reference_value - track_best)
            if direction == "minimize"
            else (track_best - reference_value)
        )
        got = (
            (reference_value - raw_value)
            if direction == "minimize"
            else (raw_value - reference_value)
        )
        if gap <= 0:
            return 1.0 if got >= 0 else 0.0
        return round(max(0.0, min(1.0, got / gap)), 6)
    if normalizer == "track_rank":
        if track_rank is None or track_count <= 0:
            return 0.0
        return round((track_count - track_rank + 1) / track_count, 6)
    return round(r, 6)


def _latest_valid_runs(
    runs: list[ArenaRun], slots_by_id: dict[int, ArenaTrackSlot]
) -> dict[tuple[int, int], ArenaRun]:
    chosen: dict[tuple[int, int], ArenaRun] = {}
    for run in sorted(runs, key=lambda r: r.id):
        if run.status in (ArenaRunStatus.INVALID.value, ArenaRunStatus.CANCELLED.value):
            continue
        slot = slots_by_id.get(run.track_slot_id)
        if slot is None:
            continue
        if (
            slot.pinned_revision_id
            and (run.scoring_revision_id or run.pinned_revision_id)
            and (run.scoring_revision_id or run.pinned_revision_id) != slot.pinned_revision_id
        ):
            continue
        chosen[(run.enrollment_id, run.track_slot_id)] = run
    return chosen


@dataclass
class _TrackEntry:
    enrollment_id: int
    raw: float | None
    ratio: float | None
    feasible: bool


def _weighted_geo(pairs: list[tuple[float, float]]) -> float | None:
    total_w = sum(w for _, w in pairs)
    if not pairs or total_w <= 0:
        return None
    if any(v <= 0 for v, _ in pairs):
        return round(sum(v * w for v, w in pairs) / total_w, 6)
    return round(math.exp(sum(w * math.log(v) for v, w in pairs) / total_w), 6)


def _weighted_mean(pairs: list[tuple[float, float]]) -> float | None:
    total_w = sum(w for _, w in pairs)
    if not pairs or total_w <= 0:
        return None
    return round(sum(v * w for v, w in pairs) / total_w, 6)


def rank_tournament(
    tournament: ArenaTournament,
    slots: list[ArenaTrackSlot],
    enrollments: list[ArenaEnrollment],
    runs: list[ArenaRun],
    *,
    include_provisional: bool = True,
    include_archived: bool = False,
    scoring_override: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = default_scoring({**(tournament.scoring or {}), **(scoring_override or {})})
    norm_kind, agg_kind, fail_pol = cfg["normalizer"], cfg["aggregator"], cfg["failure_policy"]
    min_cov, tie_breakers = float(cfg["min_track_coverage"]), list(cfg["tie_breakers"])

    active_slots = [s for s in slots if s.status == TrackSlotStatus.ACTIVE.value]
    slots_by_id = {s.id: s for s in active_slots}
    statuses = {EnrollmentStatus.ACTIVE.value, EnrollmentStatus.WITHDRAWN.value}
    if include_archived:
        statuses |= {EnrollmentStatus.ARCHIVED.value, EnrollmentStatus.SUPERSEDED.value}
    enr_list = [e for e in enrollments if e.status in statuses]
    latest = _latest_valid_runs(runs, slots_by_id)

    track_best: dict[int, float | None] = {}
    track_ranks: dict[int, dict[int, int]] = {}
    track_ratios: dict[int, dict[int, float]] = {}

    ranked_statuses = {EnrollmentStatus.ACTIVE.value, EnrollmentStatus.WITHDRAWN.value}
    # Visibility of provisional rows must never change points, opponents or SOTA.
    eligible = set()
    for enr in enr_list:
        finished = [
            run
            for slot in active_slots
            if (run := latest.get((enr.id, slot.id))) is not None
            and run.status in (ArenaRunStatus.COMPLETED.value, ArenaRunStatus.FAILED.value)
        ]
        if (
            enr.status in ranked_statuses
            and len(finished) >= min_cov * len(active_slots)
            and any(r.status == ArenaRunStatus.COMPLETED.value and r.feasible for r in finished)
        ):
            eligible.add(enr.id)
    for slot in active_slots:
        d = slot_direction(slot)
        entries: list[_TrackEntry] = []
        for enr in enr_list:
            if enr.id not in eligible:
                continue
            run = latest.get((enr.id, slot.id))
            if run is None or run.status not in (
                ArenaRunStatus.COMPLETED.value,
                ArenaRunStatus.FAILED.value,
            ):
                continue
            ok = run.status == ArenaRunStatus.COMPLETED.value and bool(run.feasible)
            ref = (
                run.reference_value
                if run.reference_value is not None
                else slot.pinned_reference_value
            )
            r = raw_ratio(_score_value(run), ref, direction=d, feasible=ok, failure_policy=fail_pol)
            entries.append(_TrackEntry(enr.id, _score_value(run), r, ok))
        feas_raws = [e.raw for e in entries if e.feasible and e.raw is not None]
        track_best[slot.id] = (
            (min(feas_raws) if d == "minimize" else max(feas_raws)) if feas_raws else None
        )
        ordered = sorted(
            [e for e in entries if e.ratio is not None],
            key=lambda e: (-float(e.ratio or 0.0), e.enrollment_id),
        )
        track_ranks[slot.id] = {e.enrollment_id: i + 1 for i, e in enumerate(ordered)}
        track_ratios[slot.id] = {
            e.enrollment_id: float(e.ratio) for e in ordered if e.ratio is not None
        }

    rows: list[dict[str, Any]] = []
    for enr in enr_list:
        cells: dict[str, dict[str, Any]] = {}
        w_scores: list[tuple[float, float]] = []
        w_ratios: list[tuple[float, float]] = []
        pts = 0.0
        done = feas = 0
        gpu_h = wall_h = llm_cost = 0.0
        llm_toks = 0

        for slot in active_slots:
            run = latest.get((enr.id, slot.id))
            w = float(slot.weight or 1.0)
            if run is None:
                cells[slot.track_slug] = {"status": "missing", "run_id": None}
                no_gain = normalize_single(
                    None,
                    slot.pinned_reference_value,
                    direction=slot_direction(slot),
                    feasible=False,
                    normalizer=norm_kind,
                    failure_policy="clamp_1x",
                )
                if no_gain is not None:
                    w_scores.append((no_gain, w))
                w_ratios.append((1.0, w))
                continue
            u = dict(run.usage or {})
            gpu_h += float(u.get("gpu_hours") or 0.0)
            wall_h += float(u.get("wall_clock_hours") or 0.0)
            llm_toks += int(
                (u.get("llm_input_tokens") or 0)
                + (u.get("llm_cached_input_tokens") or 0)
                + (u.get("llm_output_tokens") or 0)
            )
            llm_cost += float(u.get("llm_cost_usd") or 0.0)

            if run.status not in (ArenaRunStatus.COMPLETED.value, ArenaRunStatus.FAILED.value):
                cells[slot.track_slug] = {
                    "status": run.status,
                    "run_id": run.id,
                    "workspace_id": str(run.workspace_id) if run.workspace_id else None,
                    "error": run.error or "",
                }
                no_gain = normalize_single(
                    None,
                    slot.pinned_reference_value,
                    direction=slot_direction(slot),
                    feasible=False,
                    normalizer=norm_kind,
                    failure_policy="clamp_1x",
                )
                if no_gain is not None:
                    w_scores.append((no_gain, w))
                w_ratios.append((1.0, w))
                continue
            done += 1
            ok = run.status == ArenaRunStatus.COMPLETED.value and bool(run.feasible)
            if ok:
                feas += 1
            d = slot_direction(slot)
            ref = (
                run.reference_value
                if run.reference_value is not None
                else slot.pinned_reference_value
            )
            trank = track_ranks[slot.id].get(enr.id)
            norm = normalize_single(
                _score_value(run),
                ref,
                direction=d,
                feasible=ok,
                normalizer=norm_kind,
                failure_policy=fail_pol,
                track_best=track_best[slot.id],
                track_rank=trank,
                track_count=len(track_ranks[slot.id]),
            )
            ratio = raw_ratio(
                _score_value(run), ref, direction=d, feasible=ok, failure_policy=fail_pol
            )
            w = float(slot.weight or 1.0)
            if norm is not None:
                w_scores.append((norm, w))
            if ratio is not None:
                w_ratios.append((ratio, w))
            if trank is not None and trank <= len(_POINTS_TABLE) and ok:
                pts += _POINTS_TABLE[trank - 1] * w
            cells[slot.track_slug] = {
                "status": run.status,
                "run_id": run.id,
                "workspace_id": str(run.workspace_id) if run.workspace_id else None,
                "final_config_id": run.final_config_id,
                "feasible": ok,
                "raw_objective": run.raw_objective,
                "judged_objective": _score_value(run),
                "reference_value": ref,
                "ratio": round(ratio, 6) if ratio is not None else None,
                "normalized_score": norm,
                "track_rank": trank,
                "gpu_hours": round(float(u.get("gpu_hours") or 0.0), 4),
                "llm_cost_usd": round(float(u.get("llm_cost_usd") or 0.0), 6),
                "hub_handoff_status": run.hub_handoff_status,
                "hub_entry_id": run.hub_entry_id,
                "error": run.error or "",
            }

        cov = (done / len(active_slots)) if active_slots else 0.0
        provisional = cov < min_cov or done == 0
        if provisional and not include_provisional:
            continue

        if agg_kind == "weighted_mean":
            score = _weighted_mean(w_scores)
        elif agg_kind == "points":
            score = round(pts, 4) if done else None
        elif agg_kind == "pairwise_win_rate":
            score = None
        else:
            score = _weighted_geo(w_scores)

        geo_ratio = _weighted_geo(w_ratios)
        gain_pct = ((geo_ratio - 1.0) * 100.0) if geo_ratio is not None else None
        rows.append(
            {
                "enrollment_id": enr.id,
                "agent_kind": enr.agent_kind,
                "agent_version": enr.agent_version,
                "agent": f"{enr.agent_kind}@{enr.agent_version}",
                "owner": enr.owner or "",
                "status": enr.status,
                "score": score,
                "geo_mean_ratio": geo_ratio,
                "coverage": round(cov, 4),
                "completed_tracks": done,
                "feasible_tracks": feas,
                "total_tracks": len(active_slots),
                "provisional": provisional,
                "usage": {
                    "gpu_hours": round(gpu_h, 4),
                    "wall_clock_hours": round(wall_h, 4),
                    "llm_tokens": llm_toks,
                    "llm_cost_usd": round(llm_cost, 6),
                },
                "efficiency": {
                    "gain_pct": round(gain_pct, 4) if gain_pct is not None else None,
                    "gain_per_gpu_hour": (
                        round(gain_pct / gpu_h, 4) if gain_pct is not None and gpu_h > 0 else None
                    ),
                    "gain_per_usd": (
                        round(gain_pct / llm_cost, 4)
                        if gain_pct is not None and llm_cost > 0
                        else None
                    ),
                },
                "enrolled_at": enr.enrolled_at.isoformat() if enr.enrolled_at else "",
                "tracks": cells,
            }
        )

    if agg_kind == "pairwise_win_rate":
        for row in rows:
            eid = row["enrollment_id"]
            if eid not in eligible:
                continue
            wins = matches = 0.0
            for other in rows:
                oid = other["enrollment_id"]
                if oid == eid or oid not in eligible:
                    continue
                for slot in active_slots:
                    ra = track_ratios[slot.id].get(eid, 1.0)
                    rb = track_ratios[slot.id].get(oid, 1.0)
                    w = float(slot.weight or 1.0)
                    matches += w
                    wins += w if ra > rb else (0.5 * w if ra == rb else 0.0)
            row["score"] = round(wins / matches, 6) if matches > 0 else None

    def _sort_key(row: dict[str, Any]) -> tuple:
        historical = 1 if row["status"] not in ranked_statuses else 0
        parts: list[Any] = [
            historical,
            int(row["provisional"] or not row["feasible_tracks"]),
            1 if row["score"] is None else 0,
            -(row["score"] if row["score"] is not None else 0.0),
        ]
        for tb in tie_breakers:
            if tb == "gpu_hours":
                parts.append(row["usage"]["gpu_hours"])
            elif tb == "llm_cost_usd":
                parts.append(row["usage"]["llm_cost_usd"])
            elif tb == "enrolled_at":
                parts.append(row["enrolled_at"])
        parts.append(row["enrollment_id"])
        return tuple(parts)

    rows.sort(key=_sort_key)
    rank_num = 0
    for row in rows:
        if row["enrollment_id"] in eligible and row["score"] is not None:
            rank_num += 1
            row["rank"] = rank_num
        else:
            row["rank"] = None

    return {
        "tournament": tournament.slug,
        "scoring": cfg,
        "active_tracks": [
            {
                "slug": s.track_slug,
                "weight": s.weight,
                "pinned_revision_id": s.pinned_revision_id,
                "reference_value": s.pinned_reference_value,
            }
            for s in active_slots
        ],
        "rows": rows,
    }
