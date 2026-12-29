"""The pair a report and a catalog entry compare: one rule for both."""

from autotune_hub.pair import named_baseline, pair_of


def _row(mid, run, name, *, rank=None, value=None, passed=True, stale=False, ref=False):
    return {"measurement_id": mid, "run_id": run, "name": name, "rank": rank,
            "value": value, "passed": passed, "stale_benchmark": stale,
            "is_reference": ref, "unranked_reason": "" if rank else "misses the SLO"}


def test_only_a_name_that_starts_with_baseline_is_the_baseline():
    assert named_baseline("baseline")
    assert named_baseline("Baseline tp8")
    assert named_baseline("基线配置")
    assert not named_baseline("optimized (baseline + fp8 KV)")


def test_the_confirmed_baseline_wins_and_the_winner_is_the_board_leader():
    rows = [_row(1, 11, "baseline", rank=2, value=1.0),
            _row(2, 12, "cookbook", rank=3, value=0.9, ref=True),
            _row(3, 13, "optimized", rank=1, value=2.0)]
    pair = pair_of(rows)
    assert (pair["baseline_run_id"], pair["optimized_run_id"]) == (12, 13)
    assert "confirmed" in pair["baseline_why"]


def test_without_a_confirmed_one_the_newest_current_baseline_is_taken():
    rows = [_row(1, 11, "baseline", value=1.0),
            _row(4, 14, "baseline v2", value=1.1, stale=True),
            _row(2, 12, "baseline rerun", value=1.05),
            _row(3, 13, "optimized (baseline + eagle)", rank=1, value=2.0)]
    pair = pair_of(rows)
    assert (pair["baseline_run_id"], pair["optimized_run_id"]) == (12, 13)


def test_when_nothing_ranks_the_best_passed_current_entry_is_the_optimized_one():
    rows = [_row(1, 11, "baseline", value=1.0),
            _row(2, 12, "a", value=3.0, stale=True),
            _row(3, 13, "b", value=2.0),
            _row(4, 14, "c", value=2.5, passed=False)]
    pair = pair_of(rows)
    assert pair["optimized_run_id"] == 13
    assert "none besides the baseline ranks" in pair["optimized_why"]
    assert pair_of(rows, "perf.ttft_p50_ms")["optimized_run_id"] == 13


def test_a_track_without_a_baseline_says_so():
    pair = pair_of([_row(1, 11, "optimized", rank=1, value=2.0)])
    assert pair["baseline_run_id"] is None and "no entry whose name" in pair["baseline_why"]
    assert pair["optimized_run_id"] == 11


def test_an_entry_marked_as_the_baseline_beats_one_merely_named_so():
    marked = {**_row(1, 11, "cookbook tp8", value=1.0), "is_baseline": True}
    rows = [marked, _row(2, 12, "baseline old", value=0.9),
            _row(3, 13, "optimized", rank=1, value=2.0)]
    pair = pair_of(rows)
    assert pair["baseline_run_id"] == 11 and "marked" in pair["baseline_why"]
    assert pair["optimized_run_id"] == 13
