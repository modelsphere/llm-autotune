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
        scoring_override={
            "normalizer": "sota_gap_closed",
            "aggregator": "weighted_mean",
            "failure_policy": "zero",
        },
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


def test_coverage_threshold_uses_the_same_fraction_for_rank_and_provisional_rows():
    t, _, enrs, _ = _fixture()
    t.scoring["min_track_coverage"] = 0.28
    slots = [
        ArenaTrackSlot(id=i, track_slug=f"track-{i}", weight=1.0, status="active",
                       pinned_revision_id="rev", pinned_reference_value=100.0)
        for i in range(1, 26)
    ]
    runs = [
        ArenaRun(id=i, enrollment_id=1, track_slot_id=i, pinned_revision_id="rev",
                 status="completed" if i == 1 else "failed", raw_objective=150.0, feasible=i == 1)
        for i in range(1, 8)
    ]

    # Seven out of 25 is exactly 28%, yet 0.28 * 25 rounds up above seven.
    row = rank_tournament(t, slots, enrs[:1], runs, include_provisional=False)["rows"][0]
    assert row["coverage"] == 0.28 and row["feasible_tracks"] == 1
    assert not row["provisional"] and row["rank"] == 1
    assert row["tracks"]["track-1"]["track_rank"] == 1
    below = rank_tournament(t, slots, enrs[:1], runs[:-1])["rows"][0]
    assert below["provisional"] and below["rank"] is None
    assert not rank_tournament(t, slots, enrs[:1], runs[:-1], include_provisional=False)["rows"]

    t.scoring_version = 1
    assert rank_tournament(t, slots, enrs[:1], runs)["rows"][0]["rank"] is None
    preview = rank_tournament(t, slots, enrs[:1], runs, scoring_override=t.scoring)
    assert preview["rows"][0]["rank"] == 1


def test_strict_zero_never_falls_back_to_arithmetic_and_legacy_is_readable():
    from autotune_arena.scoring import _weighted_geo

    t, slots, enrs, runs = _fixture()
    t.scoring["failure_policy"] = "zero"
    runs[0].raw_objective = runs[2].raw_objective = 400
    runs[1].raw_objective = 1000
    rows = rank_tournament(t, slots, enrs[:2], runs[:4])["rows"]
    assert [row["score"] for row in rows] == pytest.approx([0.894427, 0])
    assert rows[1]["completed_tracks"] == 2 and rows[1]["rank"] == 2
    t.scoring_version = 1
    old = rank_tournament(t, slots, enrs[:2], runs[:4])["rows"]
    assert [row["score"] for row in old] == pytest.approx([2, .894427])
    assert old[0]["agent"] == rows[1]["agent"]
    assert _weighted_geo([(4, 1), (0, 0)]) == 4
    with pytest.raises(ValueError):
        _weighted_geo([(-1, 1)])


@pytest.mark.parametrize("invalid", [
    {"failure_policy":"exclude"}, {"normalizer":"pct_gain", "aggregator":"geometric_mean"},
    {"normalizer":"track_rank", "aggregator":"pairwise_win_rate"},
    {"normalizer":"track_rank", "aggregator":"weighted_mean", "failure_policy":"clamp_1x"},
    {"tie_breakers":["enrolled_at"]}, {"tie_breakers":["id"]}, {"tie_breakers":["gpu_hours"]*2},
    {"min_track_coverage": True}, {"min_track_coverage": float("nan")}, {"bad": 1},
])
def test_invalid_combinations_fail_at_runtime_and_on_input(invalid):
    from app.plugin_api import ApiError

    from autotune_arena import scoring
    t, slots, enrs, runs = _fixture()
    with pytest.raises(ApiError):
        scoring.validate_scoring(invalid)
    with pytest.raises(ApiError):
        rank_tournament(t, slots, enrs, runs, scoring_override=invalid)


@pytest.mark.parametrize("agg", ["geometric_mean", "weighted_mean", "points", "pairwise_win_rate"])
def test_shared_ranks_with_no_cost_rules_do_not_depend_on_enrollment_order(agg):
    t, slots, enrs, runs = _fixture()
    runs[3].status, runs[3].feasible, runs[3].raw_objective = "completed", True, 100.0
    t.scoring.update(aggregator=agg, tie_breakers=[])
    for order in [enrs, enrs[::-1]]:
        rows = rank_tournament(t, slots, order, runs)["rows"]
        assert [row["rank"] for row in rows] == [1, 1, None]
        assert rows[0]["score"] == rows[1]["score"]
        for row in rows[:2]:
            assert row["tracks"]["track-a"]["track_rank"] == 1
            assert row["tracks"]["track-b"]["track_rank"] == 1


def test_failure_missing_zero_reference_and_floor_are_distinct():
    t, slots, enrs, runs = _fixture()
    runs[0].raw_objective, runs[1].reference_value = 25, 0
    runs[2].status, runs[2].feasible = "failed", False
    rows = rank_tournament(t, slots, enrs, runs)["rows"]
    a, b, c = [next(row for row in rows if row["enrollment_id"] == i) for i in (1,2,3)]
    assert a["rank"] == 1 and a["feasible_tracks"] == 1
    assert a["tracks"]["track-a"]["ratio"] == 1
    assert a["tracks"]["track-a"]["measured_ratio"] == .25
    assert a["tracks"]["track-a"]["floor_applied"] is True
    assert b["coverage"] == 1 and b["feasible_tracks"] == 0 and b["rank"] is None
    assert c["coverage"] == .5 and c["rank"] is None
    t.scoring.update(min_track_coverage=.5, failure_policy="zero")
    rows = rank_tournament(t, slots, enrs, runs)["rows"]
    assert next(row for row in rows if row["enrollment_id"] == 3)["score"] == 0
    t.scoring.update(aggregator="weighted_mean", normalizer="pct_gain")
    row = next(r for r in rank_tournament(t, slots, enrs, runs)["rows"] if r["enrollment_id"] == 1)
    assert row["score"] == -87.5


def test_two_track_efficiency_uses_the_same_rounded_ratios_as_the_score():
    t, slots, enrs, runs = _fixture()
    # Two completed tracks, one below reference and one just above it.
    runs[0].raw_objective = 100.89872
    runs[1].raw_objective = 210
    enrs[0].status = "withdrawn"
    row = rank_tournament(t, slots, enrs[:1], runs)["rows"][0]
    assert row["rank"] == 1 and row["coverage"] == 1
    assert [c["ratio"] for c in row["tracks"].values()] == [1.008987, 1.0]
    assert row["geo_mean_ratio"] == row["score"] == 1.004483
    assert row["efficiency"]["gain_pct"] == 0.4483
    t.scoring_version = 1
    old = rank_tournament(t, slots, enrs[:1], runs)["rows"][0]
    assert old["geo_mean_ratio"] == 1.004484


@pytest.mark.parametrize("stale", ["value", "measurement"])
def test_conflicting_reference_cannot_improve_a_rank(stale):
    t, slots, enrs, runs = _fixture()
    run, slot = runs[2], slots[0]
    slot.pinned_reference_measurement_id = 41
    run.judged_objective = run.raw_objective
    run.judgement = {"reference_measurement_id": 40 if stale == "measurement" else 41}
    run.hub_handoff_status = "pending_approval"
    if stale == "value":
        run.reference_value = 1
    # The original tuning reference can legitimately differ after a rejudge.
    runs[0].evidence = {"reference_measurement_id": 40, "reference_value": 1}
    before = dict(run.judgement)
    for policy, floor in (("clamp_1x", 1), ("zero", 0)):
        a, b = rank_tournament(
            t, slots, enrs[:2], runs, scoring_override={"failure_policy": policy},
        )["rows"]
        assert a["rank"] == 1 and a["feasible_tracks"] == 2
        assert b["rank"] is None and b["coverage"] == 1 and b["feasible_tracks"] == 0
        cell = b["tracks"]["track-a"]
        assert cell["measured_ratio"] is None and cell["normalized_score"] == floor
        assert cell["reference_value"] == slot.pinned_reference_value
        assert "reference" in cell["failures"]["comparison"]
        assert cell["hub_handoff_status"] == "skipped"
    assert run.judgement == before
    assert run.hub_handoff_status == "pending_approval"
    t.scoring_version = 1
    old = rank_tournament(t, slots, enrs[:2], runs)["rows"]
    assert all(row["rank"] for row in old)


def test_single_track_improvement_is_monotone_for_every_accepted_formula():
    from app.plugin_api import ApiError

    from autotune_arena import scoring

    t, slots, enrs, runs = _fixture()
    count = 0
    for normalizer in scoring.NORMALIZERS:
        for aggregator in scoring.AGGREGATORS:
            for failure_policy in scoring.FAILURE_POLICIES:
                cfg = dict(
                    normalizer=normalizer, aggregator=aggregator, failure_policy=failure_policy
                )
                try:
                    scoring.validate_scoring(cfg)
                except ApiError:
                    continue
                count += 1
                scores = []
                for value in (None, 0.0, 10., 80., 100., 150., 180., 200., 500.):
                    runs[0].raw_objective = value
                    runs[0].feasible = value is not None
                    board = rank_tournament(t, slots, enrs, runs, scoring_override=cfg)
                    scores.append(
                        next(row["score"] for row in board["rows"] if row["enrollment_id"] == 1)
                    )
                assert scores == sorted(scores), (cfg, scores)
    assert count == 12


def test_unknown_legacy_options_remain_reviewable_and_unproven_runs_do_not_move_boards():
    from autotune_arena.scoring import upgrade_options, validate_scoring

    t, slots, enrs, runs = _fixture()
    t.scoring_version = 1
    t.scoring.update(normalizer="obsolete", failure_policy="ignore", old_setting=True)
    runs[0].pinned_revision_id = ""
    old = rank_tournament(t, slots, enrs, runs)
    proposed = upgrade_options(t.scoring)
    assert validate_scoring(proposed) == proposed and proposed["failure_policy"] == "zero"
    new = rank_tournament(t, slots, enrs, runs, scoring_override=proposed)
    assert next(r for r in old["rows"] if r["enrollment_id"] == 1)["completed_tracks"] == 2
    assert next(r for r in new["rows"] if r["enrollment_id"] == 1)["completed_tracks"] == 1
    assert t.scoring_version == 1


@pytest.mark.parametrize("status", ["cancelled", "invalid"])
def test_ignored_attempt_exposes_retry_without_altering_rank_or_cost(status):
    t, slots, enrs, runs = _fixture()
    attempt = ArenaRun(
        id=40, tournament_id=1, enrollment_id=1, track_slot_id=2,
        status=status, pinned_revision_id="rev-b",
        invalidated_reason="revision mismatch" if status == "invalid" else "",
        usage={"gpu_hours": 500},
    )
    board = rank_tournament(t, slots, enrs, runs)
    assert rank_tournament(t, slots, enrs, [*runs, attempt]) == board
    row = rank_tournament(t, slots, enrs[:1], [runs[0], attempt])["rows"][0]
    cell = row["tracks"]["track-b"]
    assert cell["run_id"] == 40 and cell["status"] == status
    assert cell["error"] == attempt.invalidated_reason
    assert row["coverage"] == 0.5 and row["usage"]["gpu_hours"] == 10


@pytest.mark.parametrize("status", ["scheduled", "running", "cancelled", "invalid", "missing"])
def test_waiting_for_evidence_cannot_outscore_a_provisional_result(status):
    t, slots, enrs, runs = _fixture()
    runs[0].raw_objective = 90
    runs[2].status = status
    attempts = runs[:1] if status == "missing" else [runs[0], runs[2]]
    partial, waiting = rank_tournament(t, slots, enrs[:2], attempts)["rows"]
    assert partial["agent_kind"] == "alpha" and partial["score"] == 1.0
    assert waiting["completed_tracks"] == 0 and waiting["score"] is None
    assert waiting["geo_mean_ratio"] is None and waiting["efficiency"]["gain_pct"] is None
    assert waiting["rank"] is None and partial["rank"] is None
    t.scoring_version = 1
    historical = rank_tournament(t, slots, enrs[:2], attempts)["rows"]
    assert all(row["score"] == 1.0 for row in historical)


@pytest.mark.parametrize(("start", "reference", "matches_start", "matches_reference"), [
    (8, 8, True, True),
    (8, 1, True, False),
    (1, 8, False, True),
    (1, 2, False, False),
    (None, None, None, None),
])
def test_same_config_comparisons_leave_ranks_and_scores_intact(
    start, reference, matches_start, matches_reference,
):
    t, slots, enrs, runs = _fixture()
    before = rank_tournament(t, slots, enrs, runs)
    slots[0].pinned_start_config_id = 8  # The current default must not replace dispatch evidence.
    slots[0].pinned_snapshot["reference_config_id"] = reference
    runs[0].evidence = {"start_config_id": start}
    runs[0].final_config_id = 8
    board = rank_tournament(t, slots, enrs, runs)
    cell = board["rows"][0]["tracks"]["track-a"]
    assert cell["matches_start_config"] is matches_start
    assert cell["matches_reference_config"] is matches_reference
    assert cell["measured_ratio"] == pytest.approx(1.5)
    for old, current in zip(before["rows"], board["rows"], strict=True):
        assert (old["score"], old["rank"]) == (current["score"], current["rank"])


def test_config_comparisons_respect_scoring_revision_and_missing_evidence():
    t, slots, enrs, runs = _fixture()
    run, slot = runs[0], slots[0]
    slot.pinned_snapshot["reference_config_id"] = 8
    run.evidence = {"start_config_id": 8}
    run.final_config_id = 8

    def cell():
        board = rank_tournament(t, slots, enrs, runs)
        return next(row for row in board["rows"] if row["enrollment_id"] == 1)["tracks"]["track-a"]

    run.reference_value = 110
    assert cell()["matches_reference_config"] is None
    run.reference_value = 100
    run.pinned_revision_id = "rev-earlier"
    run.scoring_revision_id = slot.pinned_revision_id
    assert cell()["matches_reference_config"] is True
    assert cell()["matches_start_config"] is True
    run.evidence = {}
    assert cell()["matches_start_config"] is None
    run.final_config_id = None
    assert cell()["matches_reference_config"] is None


@pytest.mark.parametrize("order", [[0, 1, 2], [2, 0, 1], [1, 2, 0]])
def test_unknown_usd_skips_the_whole_tie_group_and_preserves_gpu_order(order):
    t, slots, enrs, runs = _fixture()
    runs[4].raw_objective = 150.0
    runs[4].usage = {"llm_cost_usd": None, "gpu_hours": 10.0, "llm_input_tokens": 100}
    t.scoring["tie_breakers"] = ["llm_cost_usd", "gpu_hours"]
    rows = rank_tournament(t, slots[:1], [enrs[i] for i in order], runs)["rows"]
    ranks = {row["agent_kind"]: row["rank"] for row in rows}
    assert ranks == {"alpha": 2, "beta": 1, "gamma": 2}
    assert all(row["llm_cost_tie_skipped"] for row in rows)
    unknown = next(row for row in rows if row["agent_kind"] == "gamma")
    assert unknown["usage"]["llm_cost_usd"] is None
    assert unknown["usage"]["llm_tokens"] == 100
    assert unknown["efficiency"]["gain_per_usd"] is None
    assert unknown["tracks"]["track-a"]["llm_cost_usd"] is None


def test_unknown_cost_does_not_disable_usd_for_another_gpu_group_or_prior_boards():
    t, slots, enrs, runs = _fixture()
    runs[4].raw_objective = 150.0
    runs[0].usage["gpu_hours"] = 4.0
    runs[4].usage = {"gpu_hours": 5.0, "llm_cost_usd": None}
    t.scoring["tie_breakers"] = ["gpu_hours", "llm_cost_usd"]
    rows = rank_tournament(t, slots[:1], enrs, runs)["rows"]
    assert [r["agent_kind"] for r in rows] == ["beta", "alpha", "gamma"]
    assert [r["rank"] for r in rows] == [1, 2, 3]
    assert not any(r.get("llm_cost_tie_skipped") for r in rows)
    runs[4].usage["gpu_hours"] = 4.0
    t.scoring_version = 1
    assert rank_tournament(t, slots[:1], enrs, runs)["rows"][0]["agent_kind"] == "gamma"
    t.scoring_version = 2
    # Historical missing keys and explicit zero-dollar rates keep their old rank.
    for usage in [{"gpu_hours": 4.0}, {"gpu_hours": 4.0, "llm_cost_usd": 0.0}]:
        runs[4].usage = usage
        first = rank_tournament(t, slots[:1], enrs, runs)["rows"][0]
        assert first["agent_kind"] == "gamma"
        assert first["usage"]["llm_cost_usd"] == 0.0


def test_unknown_cost_prevents_partial_cost_totals_but_not_partial_token_counts():
    t, slots, enrs, runs = _fixture()
    runs[0].usage.update(llm_cost_usd=None, llm_cached_input_tokens=101)
    runs[1].usage.update(llm_input_tokens=19, llm_output_tokens=3)
    row = rank_tournament(t, slots, enrs, runs)["rows"][0]
    assert row["usage"]["llm_cost_usd"] is None
    assert row["usage"]["llm_tokens"] == 123
    assert row["usage"]["gpu_hours"] == 20.0
    assert row["efficiency"]["gain_per_usd"] is None
    assert row["tracks"]["track-b"]["llm_cost_usd"] == 3.0
