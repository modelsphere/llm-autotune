"""Unit tests for Arena's pluggable 3-stage scoring engine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from autotune_arena.models import (
    ArenaEnrollment,
    ArenaRun,
    ArenaRunStatus,
    ArenaTournament,
    ArenaTrackSlot,
    EnrollmentStatus,
    TrackSlotStatus,
)
from autotune_arena.scoring import rank_tournament


def _fixture():
    t = ArenaTournament(
        id=1,
        slug="spring-open",
        name="Spring Open",
        scoring={
            "normalizer": "ratio_to_reference",
            "aggregator": "geometric_mean",
            "failure_policy": "clamp_1x",
            "min_track_coverage": 1.0,
        },
    )
    slots = [
        ArenaTrackSlot(
            id=1,
            tournament_id=1,
            track_slug="track-a",
            weight=1.0,
            status=TrackSlotStatus.ACTIVE.value,
            pinned_revision_id="rev-a",
            pinned_snapshot={"ranking_metric": "throughput"},
            pinned_reference_value=100.0,
        ),
        ArenaTrackSlot(
            id=2,
            tournament_id=1,
            track_slug="track-b",
            weight=1.0,
            status=TrackSlotStatus.ACTIVE.value,
            pinned_revision_id="rev-b",
            pinned_snapshot={"ranking_metric": "ttft_ms@p50"},  # minimize!
            pinned_reference_value=200.0,
        ),
    ]
    now = datetime.now(UTC)
    enrs = [
        ArenaEnrollment(
            id=1,
            tournament_id=1,
            agent_kind="alpha",
            agent_version="1.0",
            owner="alice",
            status=EnrollmentStatus.ACTIVE.value,
            enrolled_at=now,
        ),
        ArenaEnrollment(
            id=2,
            tournament_id=1,
            agent_kind="beta",
            agent_version="1.0",
            owner="bob",
            status=EnrollmentStatus.ACTIVE.value,
            enrolled_at=now + timedelta(minutes=1),
        ),
        ArenaEnrollment(
            id=3,
            tournament_id=1,
            agent_kind="gamma",
            agent_version="1.0",
            owner="carol",
            status=EnrollmentStatus.ACTIVE.value,
            enrolled_at=now + timedelta(minutes=2),
        ),
    ]
    runs = [
        # alpha: 1.5x on track-a (150/100), 2.0x on track-b (200/100 min) -> geo=sqrt(3)=1.732051
        ArenaRun(
            id=1,
            tournament_id=1,
            enrollment_id=1,
            track_slot_id=1,
            status=ArenaRunStatus.COMPLETED.value,
            pinned_revision_id="rev-a",
            raw_objective=150.0,
            reference_value=100.0,
            feasible=True,
            usage={"gpu_hours": 10.0, "llm_cost_usd": 2.0},
        ),
        ArenaRun(
            id=2,
            tournament_id=1,
            enrollment_id=1,
            track_slot_id=2,
            status=ArenaRunStatus.COMPLETED.value,
            pinned_revision_id="rev-b",
            raw_objective=100.0,
            reference_value=200.0,
            feasible=True,
            usage={"gpu_hours": 10.0, "llm_cost_usd": 3.0},
        ),
        # beta: 1.5x on track-a, FAILED on track-b -> clamped to 1.0x -> geo=sqrt(1.5)=1.224745
        ArenaRun(
            id=3,
            tournament_id=1,
            enrollment_id=2,
            track_slot_id=1,
            status=ArenaRunStatus.COMPLETED.value,
            pinned_revision_id="rev-a",
            raw_objective=150.0,
            reference_value=100.0,
            feasible=True,
            usage={"gpu_hours": 4.0, "llm_cost_usd": 1.0},
        ),
        ArenaRun(
            id=4,
            tournament_id=1,
            enrollment_id=2,
            track_slot_id=2,
            status=ArenaRunStatus.FAILED.value,
            pinned_revision_id="rev-b",
            raw_objective=None,
            reference_value=200.0,
            feasible=False,
            usage={"gpu_hours": 2.0, "llm_cost_usd": 0.5},
        ),
        # gamma: only completed track-a (1.8x) -> provisional (coverage=0.5 < 1.0)
        ArenaRun(
            id=5,
            tournament_id=1,
            enrollment_id=3,
            track_slot_id=1,
            status=ArenaRunStatus.COMPLETED.value,
            pinned_revision_id="rev-a",
            raw_objective=180.0,
            reference_value=100.0,
            feasible=True,
            usage={"gpu_hours": 5.0, "llm_cost_usd": 1.0},
        ),
    ]
    return t, slots, enrs, runs


def test_geo_mean_failure_clamp_provisional_and_efficiency():
    t, slots, enrs, runs = _fixture()
    board = rank_tournament(t, slots, enrs, runs)
    rows = board["rows"]
    assert [r["agent"] for r in rows] == ["alpha@1.0", "beta@1.0", "gamma@1.0"]
    assert rows[0]["rank"] == 1
    assert pytest.approx(rows[0]["score"], rel=1e-4) == 1.732051
    assert rows[0]["usage"]["gpu_hours"] == 20.0
    assert rows[0]["usage"]["llm_cost_usd"] == 5.0
    assert rows[0]["efficiency"]["gain_per_gpu_hour"] > 0
    assert rows[0]["efficiency"]["gain_per_usd"] > 0

    assert rows[1]["rank"] == 2
    assert rows[1]["tracks"]["track-b"]["normalized_score"] == 1.0
    assert pytest.approx(rows[1]["score"], rel=1e-4) == 1.224745
    assert rows[2]["rank"] is None
    assert rows[2]["provisional"] is True
    assert pytest.approx(rows[2]["score"], rel=1e-4) == 1.341641

    # Exclude provisional
    board_strict = rank_tournament(t, slots, enrs, runs, include_provisional=False)
    assert [r["agent"] for r in board_strict["rows"]] == ["alpha@1.0", "beta@1.0"]


def test_pluggable_normalizers_and_aggregators():
    t, slots, enrs, runs = _fixture()

    # pct_gain + weighted_mean
    b1 = rank_tournament(
        t,
        slots,
        enrs,
        runs,
        scoring_override={"normalizer": "pct_gain", "aggregator": "weighted_mean"},
    )
    assert b1["rows"][0]["agent"] == "alpha@1.0"
    assert pytest.approx(b1["rows"][0]["score"], abs=1e-3) == 75.0  # avg(50%, 100%)

    # points aggregator
    b2 = rank_tournament(t, slots, enrs, runs, scoring_override={"aggregator": "points"})
    assert b2["rows"][0]["agent"] == "alpha@1.0"
    assert b2["rows"][0]["score"] > b2["rows"][1]["score"]

    for agg in ("pairwise_win_rate", "points"):
        full = rank_tournament(t, slots, enrs, runs, scoring_override={"aggregator": agg})
        strict = rank_tournament(
            t, slots, enrs, runs, scoring_override={"aggregator": agg}, include_provisional=False
        )
        assert full["rows"][:2] == strict["rows"]
        if agg == "pairwise_win_rate":
            assert [row["score"] for row in full["rows"]] == [0.75, 0.25, None]

    # sota_gap_closed normalizer
    b4 = rank_tournament(
        t,
        slots,
        enrs,
        runs,
        scoring_override={"normalizer": "sota_gap_closed", "aggregator": "weighted_mean"},
    )
    assert b4["rows"][0]["agent"] == "alpha@1.0"
    assert b4["rows"][0]["tracks"]["track-b"]["normalized_score"] == 1.0


def test_tie_breaker_prefers_lower_gpu_hours():
    t, slots, enrs, runs = _fixture()
    # Make beta match alpha's exact scores on both tracks, but with fewer GPU-hours!
    runs[3].status = ArenaRunStatus.COMPLETED.value
    runs[3].raw_objective = 100.0
    runs[3].feasible = True
    board = rank_tournament(t, slots, enrs, runs, include_provisional=False)
    assert board["rows"][0]["agent"] == "beta@1.0"  # 6 GPU-h beats 20 GPU-h on exact score tie
    assert board["rows"][1]["agent"] == "alpha@1.0"


def test_withdrawn_agent_remains_ranked_with_status():
    t, slots, enrs, runs = _fixture()
    enrs[1].status = EnrollmentStatus.WITHDRAWN.value
    board = rank_tournament(t, slots, enrs, runs)
    by_agent = {r["agent"]: r for r in board["rows"]}
    assert "beta@1.0" in by_agent
    assert by_agent["beta@1.0"]["status"] == "withdrawn"
    assert by_agent["beta@1.0"]["rank"] == 2
    assert by_agent["beta@1.0"]["tracks"]["track-a"]["raw_objective"] == 150.0
    assert by_agent["alpha@1.0"]["rank"] == 1
