"""Pluggable 3-stage scoring engine for TuningAgent Arena.

Normalizers: ratio_to_reference | pct_gain | sota_gap_closed | track_rank
Aggregators: geometric_mean | weighted_mean | points | pairwise_win_rate
Failure policies: clamp_1x | zero. Only v1 boards can use exclude.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from app.plugin_api import ApiError, comparison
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
FAILURE_POLICIES = ("clamp_1x", "zero")
TIE_BREAKERS = ("gpu_hours", "llm_cost_usd")
# Points and pairwise compare ratios. Percentage changes can be negative.
COMBINATIONS = {
    "ratio_to_reference": AGGREGATORS,
    "pct_gain": ("weighted_mean",),
    "sota_gap_closed": ("weighted_mean",),
    "track_rank": ("weighted_mean",),
}
_POINTS_TABLE = (25.0, 18.0, 15.0, 12.0, 10.0, 8.0, 6.0, 4.0, 2.0, 1.0)


def default_scoring(raw: dict[str, Any] | None = None, *, legacy=False) -> dict[str, Any]:
    cfg = dict(raw or {})
    ties = cfg.get("tie_breakers", list(TIE_BREAKERS))
    if legacy:
        ties = cfg.get("tie_breakers") or [*TIE_BREAKERS, "enrolled_at"]
    return {
        "normalizer": cfg.get("normalizer") or "ratio_to_reference",
        "aggregator": cfg.get("aggregator") or "geometric_mean",
        "failure_policy": cfg.get("failure_policy") or "clamp_1x",
        "min_track_coverage": float(cfg.get("min_track_coverage", 1.0)),
        "tie_breakers": list(ties),
    }


def validate_scoring(raw):
    def invalid(key, message):
        raise ApiError(422, "invalid", message,
                       [{"path": "/scoring/" + key, "message": message}])

    if raw is not None and not isinstance(raw, dict):
        invalid("", "scoring must be an object")
    raw = raw or {}
    for key in raw.keys() - default_scoring().keys():
        invalid(key, "unknown scoring option")
    for key, options in (("normalizer", NORMALIZERS), ("aggregator", AGGREGATORS),
                         ("failure_policy", FAILURE_POLICIES)):
        if key in raw and raw[key] not in options:
            invalid(key, f"{key} must be one of {', '.join(options)}")
    coverage = raw.get("min_track_coverage", 1.0)
    if type(coverage) not in (float, int) or not 0 <= coverage <= 1:
        invalid("min_track_coverage", "min_track_coverage must be between zero and one")
    ties = raw.get("tie_breakers", [])
    if not isinstance(ties, list) or any(t not in TIE_BREAKERS for t in ties) or (
        len(set(ties)) != len(ties)
    ):
        invalid("tie_breakers", "Use each explicit resource cost at most once")
    cfg = default_scoring(raw)
    if cfg["aggregator"] not in COMBINATIONS[cfg["normalizer"]]:
        invalid("aggregator", "Only reference ratios support this aggregator")
    if cfg["normalizer"] in ("track_rank", "sota_gap_closed") and cfg["failure_policy"] != "zero":
        invalid("failure_policy", "Rank and gap scores require zero on failure")
    return cfg


def upgrade_options(raw):
    cfg = default_scoring(raw, legacy=True)
    if cfg["normalizer"] not in NORMALIZERS:
        cfg["normalizer"] = "ratio_to_reference"
    if cfg["failure_policy"] not in FAILURE_POLICIES:
        cfg["failure_policy"] = "zero"
    if not 0 <= cfg["min_track_coverage"] <= 1:
        cfg["min_track_coverage"] = 1
    cfg["tie_breakers"] = list(dict.fromkeys(t for t in cfg["tie_breakers"] if t in TIE_BREAKERS))
    if cfg["normalizer"] in ("track_rank", "sota_gap_closed"):
        cfg["failure_policy"] = "zero"
    if cfg["aggregator"] in ("points", "pairwise_win_rate"):
        cfg["normalizer"] = "ratio_to_reference"
    if cfg["aggregator"] not in COMBINATIONS.get(cfg["normalizer"], ()):
        cfg["aggregator"] = "weighted_mean"
    return validate_scoring(cfg)


def upgrade_reasons(old, new):
    reasons = [k for k in new if old.get(k) != new[k]]
    if new["aggregator"] == "geometric_mean":
        reasons.append("zero_product")
    if new["failure_policy"] == "zero":
        reasons.append("missing_scores_zero")
    return [*reasons, "qualified_tracks_only", "shared_ranks"]


def weight(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ApiError(422, "invalid", "Track weight must be a positive finite number")
    return float(value)


def reference_conflict(run: ArenaRun, slot: ArenaTrackSlot) -> bool:
    # Rejudging can change the scoring reference. The original dispatch
    # reference in run.evidence continues to describe the tuning environment.
    measured = (run.judgement or {}).get("reference_measurement_id")
    return (
        run.reference_value is not None and run.reference_value != slot.pinned_reference_value
    ) or (
        measured is not None and measured != slot.pinned_reference_measurement_id
    )


def _reference(run: ArenaRun, slot: ArenaTrackSlot, *, legacy: bool) -> float | None:
    if legacy and run.reference_value is not None:
        return run.reference_value
    return slot.pinned_reference_value


def _qualified(run, slot, legacy):
    if run.status != "completed" or not run.feasible:
        return False
    if legacy:
        return True
    if reference_conflict(run, slot):
        return False
    value = _score_value(run)
    ref = slot.pinned_reference_value
    return (value is not None and math.isfinite(value) and value >= 0
            and (slot_direction(slot) == "maximize" or value > 0)
            and ref is not None and math.isfinite(ref) and ref > 0
            and comparison(value, ref, slot_direction(slot))["ratio"] is not None)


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
    ratio = comparison(raw_value, reference_value, direction)["ratio"]
    if ratio is None or (direction == "minimize" and raw_value <= 0):
        return 1.0 if failure_policy=="clamp_1x" else 0.0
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


def _config_matches(run: ArenaRun, slot: ArenaTrackSlot) -> dict[str, bool | None]:
    """Compare the configuration used at dispatch and the reference used for scoring."""
    final = run.final_config_id if run.status == ArenaRunStatus.COMPLETED.value else None

    def same(config_id):
        if not final or type(config_id) is not int or config_id <= 0:
            return None
        return config_id == final

    revision = run.scoring_revision_id or run.pinned_revision_id
    reference = None
    if (revision and revision == slot.pinned_revision_id
            and slot.pinned_reference_value is not None
            and not reference_conflict(run, slot)):
        reference = (slot.pinned_snapshot or {}).get("reference_config_id")
    return {
        "matches_start_config": same((run.evidence or {}).get("start_config_id")),
        "matches_reference_config": same(reference),
    }


def matches_revision(run: ArenaRun, slot: ArenaTrackSlot, *, legacy: bool) -> bool:
    revision = run.scoring_revision_id or run.pinned_revision_id
    return (
        not slot.pinned_revision_id
        or (legacy and not revision)
        or revision == slot.pinned_revision_id
    )


def _latest_valid_runs(
    runs: list[ArenaRun], slots_by_id: dict[int, ArenaTrackSlot], *, legacy: bool
) -> dict[tuple[int, int], ArenaRun]:
    chosen: dict[tuple[int, int], ArenaRun] = {}
    for run in sorted(runs, key=lambda r: r.id):
        slot = slots_by_id.get(run.track_slot_id)
        if slot is None or not matches_revision(run, slot, legacy=legacy):
            continue
        key = (run.enrollment_id, run.track_slot_id)
        # Preserve a retry target without hiding a valid result from an earlier attempt.
        if run.status in (ArenaRunStatus.INVALID.value, ArenaRunStatus.CANCELLED.value):
            if key in chosen and chosen[key].status not in (
                ArenaRunStatus.INVALID.value, ArenaRunStatus.CANCELLED.value,
            ):
                continue
        chosen[key] = run
    return chosen


@dataclass
class _TrackEntry:
    enrollment_id: int
    raw: float | None
    ratio: float | None
    feasible: bool


def _weighted_geo(pairs: list[tuple[float, float]], *, legacy=False) -> float | None:
    if not legacy:
        if any(not math.isfinite(w) or w < 0 for _, w in pairs):
            raise ValueError("nonnegative finite weights required")
        pairs = [(v,w) for v,w in pairs if w > 0]
        if any(v < 0 or not math.isfinite(v) for v,_ in pairs):
            raise ValueError("geometric mean requires nonnegative finite inputs")
        if any(v == 0 for v,_ in pairs):
            return 0.0
    total_w = sum(w for _, w in pairs)
    if not pairs or total_w <= 0:
        return None
    if legacy and any(v <= 0 for v, _ in pairs):
        return round(sum(v * w for v, w in pairs) / total_w, 6)
    return round(math.exp(sum(w * math.log(v) for v, w in pairs) / total_w), 6)


def _weighted_mean(pairs: list[tuple[float, float]]) -> float | None:
    total_w = sum(w for _, w in pairs)
    if not pairs or total_w <= 0:
        return None
    return round(sum(v * w for v, w in pairs) / total_w, 6)


def reported_usd(usage: dict[str, Any], *, legacy: bool) -> float | None:
    # Legacy boards and attempts predating metering keep their stored interpretation.
    # New attempts explicitly record null when no dollar value could be determined.
    value = usage.get("llm_cost_usd", 0.0)
    if value is None and not legacy:
        return None
    return float(value or 0.0)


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
    legacy = tournament.scoring_version == 1 and scoring_override is None
    cfg = default_scoring(tournament.scoring, legacy=True) if legacy else validate_scoring(
        scoring_override if scoring_override is not None else tournament.scoring
    )
    norm_kind, agg_kind, fail_pol = cfg["normalizer"], cfg["aggregator"], cfg["failure_policy"]
    min_cov, tie_breakers = float(cfg["min_track_coverage"]), list(cfg["tie_breakers"])

    active_slots = [s for s in slots if s.status == TrackSlotStatus.ACTIVE.value]
    if not legacy:
        for slot in active_slots:
            weight(slot.weight)
    slots_by_id = {s.id: s for s in active_slots}
    statuses = {EnrollmentStatus.ACTIVE.value, EnrollmentStatus.WITHDRAWN.value}
    if include_archived:
        statuses |= {EnrollmentStatus.ARCHIVED.value, EnrollmentStatus.SUPERSEDED.value}
    enr_list = [e for e in enrollments if e.status in statuses]
    latest = _latest_valid_runs(runs, slots_by_id, legacy=legacy)

    track_best: dict[int, float | None] = {}
    track_ranks: dict[int, dict[int, int]] = {}
    track_ratios: dict[int, dict[int, float]] = {}

    ranked_statuses = {EnrollmentStatus.ACTIVE.value, EnrollmentStatus.WITHDRAWN.value}
    # Visibility of provisional rows must never change points, opponents or SOTA.
    eligible = set()
    progress: dict[int, tuple[int, float, bool]] = {}
    for enr in enr_list:
        finished = [
            run
            for slot in active_slots
            if (run := latest.get((enr.id, slot.id))) is not None
            and run.status in (ArenaRunStatus.COMPLETED.value, ArenaRunStatus.FAILED.value)
        ]
        done = len(finished)
        cov = done / len(active_slots) if active_slots else 0.0
        provisional = done == 0 or cov < min_cov
        progress[enr.id] = done, cov, provisional
        # Keep v1 standings reproducible until migration. Multiplying the threshold
        # can round it past a whole track, so v2 uses the same fraction as the row.
        covered = done >= min_cov * len(active_slots) if legacy else not provisional
        if (
            enr.status in ranked_statuses
            and covered
            and any(_qualified(r, slots_by_id[r.track_slot_id], legacy) for r in finished)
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
            ok = _qualified(run, slot, legacy)
            ref = _reference(run, slot, legacy=legacy)
            r = raw_ratio(_score_value(run), ref, direction=d, feasible=ok, failure_policy=fail_pol)
            entries.append(_TrackEntry(enr.id, _score_value(run), r, ok))
        feas_raws = [e.raw for e in entries if e.feasible and e.raw is not None]
        track_best[slot.id] = (
            (min(feas_raws) if d == "minimize" else max(feas_raws)) if feas_raws else None
        )
        ordered = sorted(
            [e for e in entries if e.ratio is not None and (legacy or e.feasible)],
            key=lambda e: (-float(e.ratio or 0.0), e.enrollment_id),
        )
        ranks = {}
        for i, entry in enumerate(ordered):
            if legacy or not i or entry.ratio != ordered[i-1].ratio:
                place = i + 1
            ranks[entry.enrollment_id] = place
        track_ranks[slot.id] = ranks
        track_ratios[slot.id] = {
            e.enrollment_id: float(e.ratio) for e in ordered if e.ratio is not None
        }

    rows: list[dict[str, Any]] = []
    for enr in enr_list:
        done, cov, provisional = progress[enr.id]
        if provisional and not include_provisional:
            continue
        cells: dict[str, dict[str, Any]] = {}
        w_scores: list[tuple[float, float]] = []
        w_ratios: list[tuple[float, float]] = []
        pts = 0.0
        feas = 0
        gpu_h = wall_h = 0.0
        llm_cost: float | None = 0.0
        llm_toks = 0

        for slot in active_slots:
            run = latest.get((enr.id, slot.id))
            w = float(slot.weight or 1.0)
            if run is None:
                cells[getattr(slot, "canonical_slug", slot.track_slug)] = {
                    "status": "missing",
                    "run_id": None,
                }
                no_gain = normalize_single(
                    None,
                    slot.pinned_reference_value,
                    direction=slot_direction(slot),
                    feasible=False,
                    normalizer=norm_kind,
                    failure_policy="clamp_1x" if legacy else fail_pol,
                )
                if no_gain is not None:
                    w_scores.append((no_gain, w))
                w_ratios.append((1.0 if legacy or fail_pol == "clamp_1x" else 0.0, w))
                continue
            # Cancelled and invalid attempts have the same scoring and cost as a missing run.
            ignored = run.status in (ArenaRunStatus.INVALID.value, ArenaRunStatus.CANCELLED.value)
            u = {} if ignored else dict(run.usage or {})
            gpu_h += float(u.get("gpu_hours") or 0.0)
            wall_h += float(u.get("wall_clock_hours") or 0.0)
            llm_toks += int(
                (u.get("llm_input_tokens") or 0)
                + (u.get("llm_cached_input_tokens") or 0)
                + (u.get("llm_output_tokens") or 0)
            )
            usd = reported_usd(u, legacy=legacy)
            llm_cost = None if usd is None or llm_cost is None else llm_cost + usd

            if run.status not in (ArenaRunStatus.COMPLETED.value, ArenaRunStatus.FAILED.value):
                cells[getattr(slot, "canonical_slug", slot.track_slug)] = {
                    "status": run.status,
                    "run_id": run.id,
                    "workspace_id": str(run.workspace_id) if run.workspace_id else None,
                    "error": run.error or run.invalidated_reason or "",
                    "pinned_revision_id": run.pinned_revision_id or None,
                }
                no_gain = normalize_single(
                    None,
                    slot.pinned_reference_value,
                    direction=slot_direction(slot),
                    feasible=False,
                    normalizer=norm_kind,
                    failure_policy="clamp_1x" if legacy else fail_pol,
                )
                if no_gain is not None:
                    w_scores.append((no_gain, w))
                w_ratios.append((1.0 if legacy or fail_pol == "clamp_1x" else 0.0, w))
                continue
            ok = _qualified(run, slot, legacy)
            if ok:
                feas += 1
            d = slot_direction(slot)
            ref = _reference(run, slot, legacy=legacy)
            failures = (run.judgement or {}).get("failures") or {}
            handoff = run.hub_handoff_status
            if not legacy and reference_conflict(run, slot):
                failures = {**failures, "comparison": "Conflicting pinned reference"}
                if handoff == "pending_approval":
                    handoff = "skipped"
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
                # Efficiency and the default score use the same six-place track ratios.
                w_ratios.append((ratio if legacy else round(ratio, 6), w))
            if trank is not None and trank <= len(_POINTS_TABLE) and ok:
                pts += _POINTS_TABLE[trank - 1] * w
            cells[getattr(slot, "canonical_slug", slot.track_slug)] = {
                "status": run.status,
                "run_id": run.id,
                "workspace_id": str(run.workspace_id) if run.workspace_id else None,
                "final_config_id": run.final_config_id,
                **_config_matches(run, slot),
                "feasible": ok,
                "pinned_revision_id": run.pinned_revision_id or None,
                "scoring_revision_id": run.scoring_revision_id or run.pinned_revision_id or None,
                "measured_ratio": comparison(_score_value(run), ref, d)["ratio"] if ok else None,
                "failures": failures,
                "judgement_history": list(run.judgement_history or []),
                "floor_applied": fail_pol == "clamp_1x" and (
                    not ok or (comparison(_score_value(run), ref, d)["ratio"] or 0) < 1
                ),
                "raw_objective": run.raw_objective,
                "judged_objective": _score_value(run),
                "reference_value": ref,
                "ratio": round(ratio, 6) if ratio is not None else None,
                "normalized_score": norm,
                "track_rank": trank,
                "gpu_hours": round(float(u.get("gpu_hours") or 0.0), 4),
                "llm_cost_usd": round(usd, 6) if usd is not None else None,
                "hub_handoff_status": handoff,
                "hub_entry_id": run.hub_entry_id,
                "error": run.error or "",
            }

        # A floor can fill gaps in a partial result, but a queued agent has
        # no measured score. Keep historical v1 boards reproducible.
        if not done and not legacy:
            score = None
        elif agg_kind == "weighted_mean":
            score = _weighted_mean(w_scores)
        elif agg_kind == "points":
            score = round(pts, 4) if done else None
        elif agg_kind == "pairwise_win_rate":
            score = None
        else:
            score = _weighted_geo(w_scores, legacy=legacy)

        geo_ratio = _weighted_geo(w_ratios, legacy=legacy) if done or legacy else None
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
                    "llm_cost_usd": round(llm_cost, 6) if llm_cost is not None else None,
                },
                "efficiency": {
                    "gain_pct": round(gain_pct, 4) if gain_pct is not None else None,
                    "gain_per_gpu_hour": (
                        round(gain_pct / gpu_h, 4) if gain_pct is not None and gpu_h > 0 else None
                    ),
                    "gain_per_usd": (
                        round(gain_pct / llm_cost, 4)
                        if gain_pct is not None and llm_cost is not None and llm_cost > 0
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
                    if not legacy:
                        # An absent, failed or unqualified entrant cannot beat a qualified one.
                        ra = track_ratios[slot.id].get(eid, -1.0)
                        rb = track_ratios[slot.id].get(oid, -1.0)
                    w = float(slot.weight or 1.0)
                    matches += w
                    wins += w if ra > rb else (0.5 * w if ra == rb else 0.0)
            row["score"] = round(wins / matches, 6) if matches > 0 else None

    def _sort_key(row: dict[str, Any], *, before_usd=False) -> tuple:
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
                if before_usd:
                    break
                if not row.get("llm_cost_tie_skipped"):
                    parts.append(row["usage"]["llm_cost_usd"])
            elif legacy and tb == "enrolled_at":
                parts.append(row["enrolled_at"])
        if legacy:
            parts.append(row["enrollment_id"])
        return tuple(parts)

    if not legacy and "llm_cost_usd" in tie_breakers:
        # Skip a missing comparison for the whole group tied up to this point.
        # Pairwise skipping can make the ordering non-transitive.
        groups: dict[tuple, list[dict[str, Any]]] = {}
        for row in rows:
            groups.setdefault(_sort_key(row, before_usd=True), []).append(row)
        for group in groups.values():
            if len(group) > 1 and any(r["usage"]["llm_cost_usd"] is None for r in group):
                for row in group:
                    row["llm_cost_tie_skipped"] = True
    rows.sort(key=_sort_key)
    rank_num, last_key, place = 0, None, None
    for row in rows:
        if row["enrollment_id"] in eligible and row["score"] is not None:
            rank_num += 1
            key = _sort_key(row)
            if key != last_key:
                place, last_key = rank_num, key
            row["rank"] = place
        else:
            row["rank"] = None

    return {
        "tournament": tournament.slug,
        "scoring": cfg,
        "scoring_version": 1 if legacy else 2,
        "active_tracks": [
            {
                "slug": getattr(s, "canonical_slug", s.track_slug),
                "track_id": s.track_id,
                "weight": s.weight,
                "pinned_revision_id": s.pinned_revision_id,
                "reference_value": s.pinned_reference_value,
            }
            for s in active_slots
        ],
        "rows": rows,
    }
