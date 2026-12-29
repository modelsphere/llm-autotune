"""Vitals (plan P3), ported from TuningAgent's control plane: every row and
every rollup must read as the original does (tests/fixtures/vitals: generated
cases and the original's answers), and a workspace serves them."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from app.evaluation.base import EvalOutcome
from app.workspaces.vitals import VitalsRun, config_rollup, is_clean, vitals_row
from tests.test_workspaces import ByConfig, _ticks, _workspace, stack  # noqa: F401

FIXTURES = Path(__file__).parent / "fixtures" / "vitals"


def test_rows_and_rollups_read_as_the_original():
    cases = json.loads((FIXTURES / "cases.json").read_text())
    expected = json.loads((FIXTURES / "expected.json").read_text())
    for case, want in zip(cases["cases"], expected["rows"], strict=True):
        got = json.loads(json.dumps(vitals_row(case["score"], case["client"], case["engine"],
                                               case["disturbed"])))
        assert got == want, case
    for roll, want in zip(cases["rolls"], expected["rolls"], strict=True):
        runs = [VitalsRun(str(r["benchmark"]), r["config"],
                          datetime.fromtimestamp(r["started"] / 1000, UTC), r["row"])
                for r in roll["runs"]]
        assert json.loads(json.dumps(config_rollup(runs, roll["config"], roll["start"]))) == want


def test_a_gap_is_flagged_with_its_evidence_and_a_missing_input_is_not_a_pass():
    row = vitals_row(1e6, {"e2e_p90_ms": 9000, "ttft_p90_ms": 3000, "measured_requests": 500},
                     {"e2e_seconds": {"p90": 4.0, "count": 500}, "ttft_seconds": {"p90": 1.0}})
    assert [f["flag"] for f in row["flags"]] == ["gap"] and not is_clean(row)
    assert row["flags"][0]["evidence"]["e2e_ratio"] == 2.25
    bare = vitals_row(1e6, {}, None)
    assert bare["flags"] == [] and len(bare["not_checked"]) == 4 and is_clean(bare)


class Faulty(ByConfig):
    """Runs of the second config lose requests."""

    def poll(self, ref) -> EvalOutcome:
        out = super().poll(ref)
        errors = 3 if self.refs[ref] == 120.0 else 0
        out.metrics.update({"replay.error_requests": errors, "replay.measured_requests": 1000,
                            "replay.e2e_p90_ms": 2000.0, "replay.ttft_p90_ms": 300.0})
        return out


async def test_a_workspace_serves_each_run_s_vitals_and_each_config_against_the_start(stack):  # noqa: F811
    http, sup, factory, configs = stack
    sup.bench = Faulty()
    ws = await _workspace(http, configs)
    wid = ws["id"]
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 1)
    agent = {"Authorization":
             f"Bearer {(await http.post(f'/workspaces/{wid}/agent/token')).json()['token']}"}
    jobs = [(await http.post(f"/workspaces/{wid}/jobs", json={"config": c},
                             headers=agent)).json()["id"]
            for c in (configs[0], configs[0], configs[2], configs[1])]
    _ticks(sup, 24)
    one = (await http.get(f"/jobs/{jobs[3]}/vitals", headers=agent)).json()
    assert one["job"] == jobs[3] and [f["flag"] for f in one["flags"]] == ["errors"]
    assert one["client"]["e2e_p90_s"] == 2.0
    assert any(n.startswith("gap: no engine figures") for n in one["not_checked"])
    whole = (await http.get(f"/workspaces/{wid}/vitals", headers=agent)).json()
    assert [r["job"] for r in whole["runs"]] == jobs
    by = {c["config"]: c for c in whole["configs"]}
    assert by[configs[0]]["start"] and by[configs[0]]["clean_runs"] == 2
    assert by[configs[1]]["flagged"] == 1 and by[configs[1]]["clean_runs"] == 0
    other = by[configs[2]]["vs_start_same_window"]
    assert other["screening"] and other["change_pct"] == 0.0
    assert other["says"].endswith("no difference shown")
