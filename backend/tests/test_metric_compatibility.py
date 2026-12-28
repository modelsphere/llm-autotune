"""Frozen consumer examples for the transition to a typed catalog."""
import json
from pathlib import Path

import pytest

from app.measures import Reader, measures_of, value


def test_replay_request_rate_was_never_aggregate_tpm():
    raw = json.loads((Path(__file__).parent / "data/measures/replay.json").read_text())["metrics"]
    assert raw["replay.output_tps_mean"] == pytest.approx(58.652178)
    assert raw["replay.output_tpm"] == pytest.approx(89063.97021)
    scenarios = measures_of(raw)
    assert value("replay/request_output_tps@mean", scenarios) == raw["replay.output_tps_mean"]
    assert value("replay/output_tpm", scenarios) == raw["replay.output_tpm"]


def test_report_keeps_the_unit_of_the_stored_objective():
    key = "perf_guidellm_sweep.total_tpm_card_norm"
    raw = {key: 1600, "perf_guidellm_sweep.c4.total_tps_mean": 20,
           "perf_guidellm_sweep.c4.meets_slo": 1}
    reader = Reader(raw, cards=6)
    assert reader.get(key) == 1600
    assert reader.get("perf_guidellm_sweep/total_tpm_per_gpu:c4") == 200
    assert reader.get("perf_guidellm_sweep/total_tpm_per_gpu") is None


def test_legacy_opencompass_unknown_number_is_not_safe_to_migrate_as_a_score():
    # Refitting four prompts gives no evidence of 4% accuracy.
    scenario, = measures_of({"opencompass.refit_samples": 4})
    assert "accuracy[refit_samples]" not in scenario.operating
    assert Reader({"opencompass.refit_samples": 4}).get("opencompass.refit_samples") == 4
