"""Insights (plan P3): noise, directions and the figures beside each score,
ported from TuningAgent's control plane. The rules must classify every flag
as the original does (tests/fixtures/directions: the engines' flag lists and
the original's answer for each), and a workspace reads the same facts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.db.models import EngineVocabulary
from app.evaluation.base import EvalOutcome, EvalStatus
from app.workspaces import core, insights
from tests.test_workspaces import METRIC, ByConfig, _ticks, _workspace, stack  # noqa: F401

FIXTURES = Path(__file__).parent / "fixtures" / "directions"


def test_every_flag_lands_where_the_original_puts_it():
    expected = json.loads((FIXTURES / "expected.json").read_text())
    assert len(expected) > 700
    differ = {f: (want, insights.rule_direction(f)) for f, want in expected.items()
              if insights.rule_direction(f) != want}
    assert differ == {}


@pytest.mark.parametrize("flag,direction", [
    ("--mem-fraction-static", "memory and KV cache"), ("tp", "parallel layout"),
    ("--attention-backend", "kernels and backends"), ("env.SGLANG_FP8_GEMM", "precision"),
    ("speculative_algorithm", "speculative decoding"), ("served-model-name", "not tuning"),
    ("some_new_switch", "unclassified"),
])
def test_a_flag_s_direction(flag, direction):
    assert insights.direction_of(flag) == direction
    assert insights.direction_of(flag, {insights.normal_flag(flag): "host side"}) == "host side"


def test_run_figures_read_what_the_benchmark_reported():
    figures = insights.run_figures({
        "replay.throughput_resample_p05_change_pct": -1.5,
        "replay.throughput_resample_p95_change_pct": 1.25,
        "replay.throughput_resample_requests": 900,
        "replay.recorded_length_score_factor": 1.1, "replay.fixed_output_lengths": 1,
        "replay.output_length_match_rate": 0.98})
    assert figures == {"range_within_run": {"low_pct": -1.5, "high_pct": 1.25, "requests": 900},
                       "recorded_length": {"factor": 1.1, "requests": None},
                       "fixed_output_lengths": True, "output_length_match_rate": 0.98}
    assert insights.run_figures({}) == {}


class Noisy(ByConfig):
    """Each run a little different, with the replay's own figures."""

    def poll(self, ref) -> EvalOutcome:
        value = self.refs[ref] * (1 + 0.01 * (int(ref[1:]) % 3))
        return EvalOutcome(status=EvalStatus.PASSED, metrics={
            METRIC: value, "perf_guidellm_sweep.ttft_p99_ms": 300.0,
            "replay.throughput_resample_p05_change_pct": -2.0,
            "replay.throughput_resample_p95_change_pct": 2.0,
            "replay.recorded_length_score_factor": 1.5},
            raw={"status": "done", "benchmark_config_hash": "abcd1234"})


async def test_a_workspace_reads_its_noise_directions_and_reference_figures(
    stack, monkeypatch,  # noqa: F811
):
    http, sup, factory, configs = stack
    sup.bench = Noisy()
    with factory() as s:
        s.add(EngineVocabulary(engine="sglang", image="img:1", entries=[
            {"kind": "flag", "name": "mem-fraction-static"}, {"kind": "flag", "name": "tp"},
            {"kind": "flag", "name": "cuda-graph-max-bs"}, {"kind": "flag", "name": "odd-knob"},
        ]))
        s.commit()
    ws = await _workspace(http, configs)
    wid = ws["id"]
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 1)
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    plan = [configs[0], configs[0], configs[1], configs[1], configs[2]]
    jobs = [(await http.post(f"/workspaces/{wid}/jobs", json={"config": c}, headers=agent)).json()
            for c in plan]
    _ticks(sup, 30)

    noise = (await http.get(f"/workspaces/{wid}/insights/noise", headers=agent)).json()
    assert noise["start"]["config"] == configs[0] and noise["start"]["runs"] == 2
    assert noise["start"]["cv"] > 0 and noise["start"]["range_within_run"]["low_pct"] == -2.0
    assert noise["configs_measured_twice"] == 2 and noise["between_runs_cv"] > 0

    job = (await http.get(f"/jobs/{jobs[3]['id']}", headers=agent)).json()
    assert job["objective"]["metric"] == METRIC and job["objective"]["value"] > 100
    ref = job["for_reference"]
    spread = ref["spread between runs of this config"]
    assert spread["runs"] == 2 and spread["jobs"] == [jobs[2]["id"], jobs[3]["id"]]
    assert ref["range within this run"]["high_pct"] == 2.0
    assert ref["score at recorded output lengths"]["factor"] == 1.5
    once = (await http.get(f"/jobs/{jobs[4]['id']}", headers=agent)).json()["for_reference"]
    assert once["spread between runs of this config"]["runs"] == 1
    listed = (await http.get(f"/workspaces/{wid}/jobs", headers=agent)).json()["items"]
    assert [j["for_reference"] is not None for j in listed] == [True] * 5

    results = (await http.get(f"/workspaces/{wid}/results", headers=agent)).json()["items"]
    best = next(r for r in results if r["config"]["id"] == configs[1])
    await http.post(f"/workspaces/{wid}/results/{best['id']}/declare", json={"as": "best"},
                    headers=agent)
    # A later result on another dataset for the same config must not overwrite
    # the main search gain in the direction summary.
    other = {**best, "dataset": "other", "objective": {"gain": 0.9}}
    with monkeypatch.context() as patch:
        patch.setattr(core, "results", lambda *_: [*results, other])
        found = (await http.get(f"/workspaces/{wid}/insights/directions", headers=agent)).json()
    assert found["image"] == "img:1"
    groups = {g["name"]: g for g in found["groups"]}
    memory = groups["memory and KV cache"]
    assert memory["tried"] and memory["configs"] == 2 and memory["runs"] == 3
    assert memory["flags"] == ["mem_fraction_static"] and memory["flags_tried"] == 1
    assert memory["best_gain"] == pytest.approx(best["objective"]["gain"])
    assert "CUDA graphs and compilation" in found["untried"]
    assert "MoE experts" not in found["untried"], "the image has no flag for it"
    assert found["unclassified"] == 1 and found["unclassified_flags"] == ["odd_knob"]
    assert found["best"]["config"] == configs[1] and found["best"]["config_runs"] == 2
    assert any(line.startswith("Directions measured") for line in found["lines"])

    bad = await http.put(f"/workspaces/{wid}/insights/directions",
                         json={"directions": {"odd-knob": "vibes"}}, headers=agent)
    assert bad.status_code == 422
    saved = await http.put(f"/workspaces/{wid}/insights/directions",
                           json={"directions": {"odd-knob": "host side"}}, headers=agent)
    assert saved.json() == {"image": "img:1", "saved": 1}
    again = (await http.get(f"/workspaces/{wid}/insights/directions", headers=agent)).json()
    assert again["unclassified"] == 0
    assert {g["name"]: g for g in again["groups"]}["host side"]["flags"] == ["odd_knob"]
