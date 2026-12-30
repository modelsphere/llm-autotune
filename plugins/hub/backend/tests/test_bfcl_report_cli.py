"""The report CLI reads the BFCL operating point without sweep-only fields."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def cli(monkeypatch):
    path = Path(__file__).parents[2] / "agent_skills/perf-report/scripts/autotune_report.py"
    monkeypatch.syspath_prepend(str(path.parent))
    spec = importlib.util.spec_from_file_location("bfcl_report_cli", path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


@pytest.mark.parametrize("comparable", [True, False])
@pytest.mark.parametrize("concurrency", [6, None])
def test_report_cli_preserves_bfcl_case_semantics(
    cli, tmp_path, monkeypatch, capsys, comparable, concurrency,
):
    scenario = {"key": "bfcl_v4", "kind": "bfcl", "label": "BFCL", "levels": [
        {"concurrency": 6, "metrics": {"total_tpm": 6000}}],
        "best_level": {"case_concurrency": concurrency}, "metrics": {"total_tpm": 6000}}
    doc = {"baseline": {"label": "baseline", "run_id": 1, "results": {"scenarios": [scenario],
                        "status": "measured", "modules": [{"key": "bfcl_v4", "passed": True}]}},
           "attempts": [], "comparable": comparable, "reasons": [],
           "benchmark": {"modules": []},
           "best": {"overall": {"passed_only": True, "label": "Baseline", "run_id": 1,
                                "by": "bfcl_v4.total_tpm"}}}
    monkeypatch.setattr(cli, "_get", lambda path, **kwargs:
                        doc if path.endswith("comparison") else [])
    cli.cmd_compare(SimpleNamespace(out=str(tmp_path / "report"), baseline="1", attempts="",
                                    force=not comparable, series_metrics=None))
    output = capsys.readouterr().out
    assert "6,000 TPM" in output
    assert (" @ case concurrency 6" in output) == bool(concurrency)
    assert ("best overall:" in output) == comparable
    brief = json.loads((tmp_path / "report/comparison.json").read_text())
    assert brief["baseline"]["results"]["scenarios"][0]["levels"]
    assert "_bfcl_benchmarks" not in brief


@pytest.mark.parametrize("force", [True, False])
def test_bfcl_cli_uses_server_protocol_reasons(cli, tmp_path, monkeypatch, force):
    key = "bfcl_v4"

    def run(rid):
        return {"label": f"run {rid}", "run_id": rid, "position": rid - 1,
                "results": {"status": "measured", "scenarios": [
                    {"key": key, "kind": "bfcl", "label": "BFCL"}]},
                "deltas": {"scenarios": []}, "deltas_vs_previous": {}}

    doc = {"baseline": run(1), "attempts": [run(2)], "benchmark": {"modules": []},
           "reasons": [{"code": "bfcl_gate_differs", "module": key}],
           "comparable": False, "series": [{"lines": []}], "snapshot_digest": "server",
           "best": {"overall": None}}
    blocks = [{"block": "chart", "type": "bfcl", "params": {}, "description": "",
               "markdown": "shared curve"}]
    blocks.append({"block": "command", "type": "", "params": {"config": "baseline"},
                   "markdown": "baseline command", "description": ""})
    responses = {"comparison": doc, "report-blocks": blocks}
    monkeypatch.setattr(cli, "_get", lambda path, **kw: responses[path.rsplit("/", 1)[1]])
    args = SimpleNamespace(out=str(tmp_path), baseline="1", attempts="2", force=force,
                           series_metrics=None)
    if not force:
        with pytest.raises(SystemExit, match="NOT COMPARABLE"):
            cli.cmd_compare(args)
        assert not (tmp_path / "comparison.json").exists()
        return
    cli.cmd_compare(args)
    brief = json.loads((tmp_path / "comparison.json").read_text())
    assert not brief["comparable"] and brief["reasons"]
    assert not brief["best"] and not brief["series"]
    assert "deltas" not in brief["attempts"][0]
    blocks_md = (tmp_path / "blocks.md").read_text()
    assert "shared curve" not in blocks_md and "baseline command" in blocks_md
    md = tmp_path / "report.md"
    md.write_text("Diagnostic")
    body = cli._report_body(SimpleNamespace(comparison=tmp_path / "comparison.json", markdown=md,
                                             lang="en", labels=""))
    assert "comparison_reasons" not in body  # the server snapshot already contains the reasons
    assert body["comparison_digest"] == "server"


@pytest.mark.parametrize("winner", [1, 2, None])
def test_cli_preserves_core_winner_and_snapshot_without_local_benchmark_reads(
    cli, tmp_path, monkeypatch, winner,
):
    def run(rid):
        return {"run_id": rid, "position": rid - 1, "label": str(rid),
                "results": {"scenarios": [{"key": "bfcl_v4", "label": "BFCL", "kind": "bfcl"}],
                            "status": "measured"},
                "deltas": {"scenarios": []}}

    overall = ({"run_id": winner, "label": str(winner), "by": "bfcl_v4.total_tpm",
                "value": 100, "passed_only": True} if winner else None)
    doc = {"baseline": run(1), "attempts": [run(2)], "benchmark": {"modules": []},
           "best": {"overall": overall}, "comparable": True, "snapshot_digest": "server"}
    responses = {"comparison": doc, "report-blocks": []}
    monkeypatch.setattr(cli, "_get", lambda path, **kw: responses[path.rsplit("/", 1)[1]])
    cli.cmd_compare(SimpleNamespace(out=str(tmp_path), baseline="1", attempts="2",
                                    series_metrics=None, force=False))
    brief = json.loads((tmp_path / "comparison.json").read_text())
    assert brief["best"]["overall"] == overall
    assert brief["snapshot_digest"] == "server"
