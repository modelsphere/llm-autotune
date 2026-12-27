"""Exercise the standalone report helper with the Agent API's scenario shapes."""

import json
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "agent_skills/perf-report/scripts/autotune_report.py"


@pytest.mark.parametrize("comparable", [True, False])
def test_compare_handles_case_concurrency_and_missing_chart_levels(tmp_path, capsys, comparable):
    compare = runpy.run_path(str(SCRIPT))["cmd_compare"]

    def run(i):
        return {
            "run_id": i, "label": f"Run {i}",
            "results": {"status": "measured", "scenarios": [
                {"key": "bfcl_v4", "kind": "bfcl", "label": "BFCL",
                 "metrics": {"total_tpm": 1000 * i},
                 "best_level": {"case_concurrency": i, "total_tps_per_machine": 99}},
                {"key": "perf_guidellm_sweep", "kind": "sweep", "label": "GuideLLM",
                 "levels": [{"concurrency": 8}],
                 "best_level": {"concurrency": 8 if i == 1 else None, "total_tps_per_machine": 77}},
                {"key": "bfcl_v4#2", "kind": "bfcl", "label": "No usable point",
                 "metrics": {}, "best_level": {}},
            ]},
        }

    deltas = {"scenarios": [{"key": "bfcl_v4", "metrics": {"total_tpm": {"pct": 100}},
                             "best_level": {"total_tps_per_machine": {"pct": 0}}}]}
    doc = {"baseline": run(1), "attempts": [{**run(2), "position": 1, "deltas": deltas}],
           "best": {}, "comparable": comparable, "reasons": []}
    compare.__globals__["_get"] = lambda path, **kw: doc if path.endswith("comparison") else []
    args = SimpleNamespace(out=tmp_path, baseline="1", attempts="2", force=False, series_metrics="")
    compare(args)
    text = capsys.readouterr().out
    assert "1,000 TPM @ case concurrency 1" in text
    assert "2,000 TPM @ case concurrency 2" in text
    assert ("(+100.00%)" in text) is comparable
    assert "99 tok/s" not in text and "(+0.00%)" not in text
    assert "77 tok/s @ c8" in text and "cNone" not in text
    assert "No usable point): —" in text
    assert json.loads((tmp_path / "comparison.json").read_text()) == doc
    assert (tmp_path / "blocks.md").is_file()
