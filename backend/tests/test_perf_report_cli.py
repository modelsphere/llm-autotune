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


@pytest.mark.parametrize("value", [0, None])
def test_run_command_reads_only_the_supplied_run(monkeypatch, capsys, value):
    main = runpy.run_path(str(SCRIPT))["main"]
    calls = []

    def get(path):
        calls.append(path)
        return {"run_id": 107, "results": {"status": "measured", "headline": {
            "ranking_metric": "bfcl_v4.total_tpm", "ranking_value": value,
        }}}

    monkeypatch.setitem(main.__globals__, "_get", get)
    monkeypatch.setattr("sys.argv", [str(SCRIPT), "run", "107"])
    main()
    assert calls == ["/api/agent/v1/runs/107"]
    assert capsys.readouterr().out.strip() == (
        f"run 107  measured  bfcl_v4.total_tpm={'—' if value is None else value}"
    )


@pytest.mark.parametrize("pinned", [True, False])
def test_check_and_save_reuse_the_same_comparison_digest(tmp_path, monkeypatch, pinned):
    cli = runpy.run_path(str(SCRIPT))
    doc = {"baseline": {"run_id": 41}, "attempts": [{"run_id": 47}]}
    if pinned:
        doc["snapshot_digest"] = "b" * 64
    comparison = tmp_path / "comparison.json"
    comparison.write_text(json.dumps(doc))
    markdown = tmp_path / "report.md"
    markdown.write_text("The report")
    calls = []

    def request(method, path, *, body):
        calls.append((method, path, body))
        return {"id": 1, "url": "/reports/1", "lang": "en", "blocks": 0, "comparable": True}

    main = cli["main"]
    monkeypatch.setitem(main.__globals__, "_request", request)
    monkeypatch.setenv("AUTOTUNE_URL", "http://test")
    args = ["--comparison", str(comparison), "--markdown", str(markdown)]
    for cmd in (["check"], ["save", "--title", "Validation"]):
        monkeypatch.setattr("sys.argv", [str(SCRIPT), *cmd, *args])
        main()
    assert [c[:2] for c in calls] == [
        ("POST", "/api/agent/v1/reports?dry_run=true"), ("POST", "/api/agent/v1/reports"),
    ]
    for _, _, body in calls:
        if pinned:
            assert body["comparison_digest"] == doc["snapshot_digest"]
        else:
            assert "comparison_digest" not in body


def test_custom_series_do_not_submit_an_incompatible_digest(tmp_path, capsys):
    compare = runpy.run_path(str(SCRIPT))["cmd_compare"]
    doc = {
        "baseline": {"run_id": 1, "label": "Baseline", "results": {"scenarios": []}},
        "attempts": [], "comparable": True, "best": {}, "snapshot_digest": "c" * 64,
    }
    compare.__globals__["_get"] = lambda path, **kw: doc if path.endswith("comparison") else []
    compare(SimpleNamespace(out=tmp_path, baseline="1", attempts="2", force=False,
                            series_metrics="total_tps"))
    assert "snapshot_digest" not in json.loads((tmp_path / "comparison.json").read_text())
    assert "without --series-metrics" in capsys.readouterr().err
