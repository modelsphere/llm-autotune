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
def test_report_cli_preserves_bfcl_case_semantics(cli, tmp_path, monkeypatch, capsys, comparable):
    scenario = {"key": "bfcl_v4", "kind": "bfcl", "label": "BFCL", "levels": [
        {"concurrency": 6, "metrics": {"total_tpm": 6000}}],
        "best_level": {"case_concurrency": 6}, "metrics": {"total_tpm": 6000}}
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
    assert "6,000 TPM @ case concurrency 6" in output
    assert ("best overall:" in output) == comparable
    brief = json.loads((tmp_path / "report/comparison.json").read_text())
    assert brief["baseline"]["results"]["scenarios"][0]["levels"]
    assert "_bfcl_benchmarks" not in brief


@pytest.mark.parametrize("difference", [
    "case_selection", "stale", "gate", "max_generation_tokens", "bfcl_revision", "protocol_hash",
])
@pytest.mark.parametrize("force", [True, False])
def test_bfcl_cli_enforces_report_protocol(cli, tmp_path, monkeypatch, force, difference):
    key = "bfcl_v4"

    def run(rid):
        return {"label": f"run {rid}", "run_id": rid, "position": rid - 1,
                "results": {"status": "measured", "scenarios": [
                    {"key": key, "kind": "bfcl", "label": "BFCL"}]},
                "deltas": {"scenarios": []}, "deltas_vs_previous": {}}

    base, attempt = run(1), run(2)
    base_benchmark = {"modules": [{"key": key, "params": {"case_selection": "head"}}]}
    attempt_benchmark = base_benchmark
    if difference == "case_selection":
        attempt_benchmark = {"modules": [{"key": key, "params": {"case_selection": "tail"}}]}
    elif difference == "stale":
        base["launch"] = {"origin": {"extensions": {
            "bfcl_report_ranking": {"stale_benchmark": True, "eligible": False}}}}
    elif difference != "gate":
        attempt_benchmark = {"modules": [{"key": key, "params": {
            difference: 4096 if difference == "max_generation_tokens" else "recorded",
        }}]}
    else:
        attempt["results"]["verdicts"] = [
            {"module": key, "role": "redline", "metric": "ttft_p99_ms", "max": 100}]
    doc = {"baseline": base, "attempts": [attempt], "benchmark": base_benchmark,
           "reasons": [], "comparable": True, "series": [{"lines": []}],
           "best": {"overall": {"run_id": 2, "label": "run 2", "by": "total_tpm"}}}
    blocks = [{"block": "chart", "type": "bfcl", "params": {}, "description": "",
               "markdown": "shared curve"}]
    blocks.append({"block": "command", "type": "", "params": {"config": "baseline"},
                   "markdown": "baseline command", "description": ""})
    responses = {"comparison": doc, "benchmark": attempt_benchmark, "report-blocks": blocks}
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
    assert body["comparison_reasons"] == brief["reasons"]


@pytest.mark.parametrize(("scan", "combined", "other_difference", "expected"), [
    (True, False, {}, set()),
    (False, False, {}, set()),
    (True, True, {}, {"concurrency_grid", "max_total_seconds", "protocol_hash"}),
    (True, False, {"case_selection": "tail"}, {"case_selection"}),
    (True, False, {"max_total_seconds": 1500}, {"max_total_seconds"}),
    (True, False, {"bfcl_revision": "new"}, {"bfcl_revision"}),
    (False, False, {"protocol_hash": "new-handler"}, {"protocol_hash"}),
])
def test_bfcl_concurrency_comparison(cli, scan, combined, other_difference, expected):
    key = "bfcl_v4"
    scenarios = [{"key": key, "kind": "bfcl"}]
    if combined:
        scenarios.append({"key": "perf", "kind": "sweep"})
    results = {"status": "measured", "scenarios": scenarios}
    baseline = {"run_id": 1, "results": results}
    attempt = {"run_id": 2, "results": results}
    params = {
        1: {"concurrency_grid": [1, 2]} if scan else {"concurrency": 2},
        2: {"concurrency_grid": [4, 8, 16]} if scan else {"concurrency": 8},
    }
    if combined:
        for rid in params:
            params[rid]["protocol_hash"] = str(rid)
    if "protocol_hash" in other_difference:
        params[1]["protocol_hash"] = "old-handler"
    params[2].update(other_difference)
    benchmarks = {rid: {"modules": [{"key": key, "params": values}]}
                  for rid, values in params.items()}
    doc = {"baseline": baseline, "attempts": [attempt], "comparable": True}
    cli.add_protocol_reasons(doc, benchmarks, [key])
    assert {reason["field"] for reason in doc["reasons"]} == expected
    assert doc["comparable"] is (not expected)


@pytest.mark.parametrize("eligible,winner", [([True, False], 1), ([False, False], None),
                                            ([True, True], 2)])
def test_cli_uses_hub_order_and_eligibility(cli, tmp_path, monkeypatch, eligible, winner):
    key = "bfcl_v4"
    metric = f"{key}.total_tpm_card_norm"

    def run(rid):
        return {"run_id": rid, "position": rid - 1, "label": str(rid),
                "results": {"scenarios": [{"key": key, "label": "BFCL", "kind": "bfcl"}],
                            "status": "measured"},
                "launch": {"origin": {"extensions": {"bfcl_report_ranking": {
                    "metric": metric, "value": rid * 100, "order": -rid * 100,
                    "eligible": eligible[rid - 1]}}}}, "deltas": {"scenarios": []}}

    doc = {"baseline": run(1), "attempts": [run(2)], "benchmark": {"modules": []},
           "best": {"overall": None}, "comparable": True}
    responses = {"comparison": doc, "benchmark": doc["benchmark"], "report-blocks": []}
    monkeypatch.setattr(cli, "_get", lambda path, **kw: responses[path.rsplit("/", 1)[1]])
    cli.cmd_compare(SimpleNamespace(out=str(tmp_path), baseline="1", attempts="2",
                                    series_metrics=None, force=False))
    overall = json.loads((tmp_path / "comparison.json").read_text())["best"]["overall"]
    assert (overall["run_id"] if overall else None) == winner
    if overall:
        assert (overall["value"], overall["by"]) == (100 * winner, metric)


@pytest.mark.parametrize("feasible,passed", [(False, True), (True, False), (True, True)])
@pytest.mark.parametrize("comparable", [True, False])
def test_cli_generic_winner_must_qualify(cli, tmp_path, monkeypatch, feasible, passed, comparable):
    key = "bfcl_v4"
    base = {"run_id": 1, "label": "base", "results": {
        "status": "measured", "feasible": feasible, "modules": [{"key": key, "passed": passed}],
        "scenarios": [{"key": key, "kind": "bfcl", "label": "BFCL"}]}}
    best = {"run_id": 1, "label": "base", "by": "total_tpm", "passed_only": True}
    doc = {"baseline": base, "attempts": [], "benchmark": {"modules": []},
           "best": {"overall": best}, "comparable": comparable}
    policy_doc = {**doc, "best": dict(doc["best"])}
    cli.apply_report_winner(policy_doc, [key])
    assert bool(policy_doc["best"]["overall"]) == (comparable and feasible and passed)
    monkeypatch.setattr(cli, "_get", lambda path, **kw: doc if path.endswith("comparison") else [])
    cli.cmd_compare(SimpleNamespace(out=str(tmp_path), baseline="1", attempts="",
                                    series_metrics=None, force=not comparable))
    assert bool(doc["best"].get("overall")) == (comparable and feasible and passed)


@pytest.mark.parametrize("direction", ["minimize", "maximize"])
def test_cli_reselects_winner_after_failed_campaign_floor(cli, direction):
    key = "bfcl_v4"
    metric = "bfcl_v4/total_tpm_per_gpu"

    def run(rid, value, feasible):
        return {"run_id": rid, "label": str(rid), "results": {
            "status": "measured", "passed": True, "feasible": feasible,
            "headline": {"ranking_metric": metric, "ranking_value": value},
            "modules": [{"key": key, "passed": True}],
            "scenarios": [{"key": key, "kind": "bfcl"}],
        }}

    doc = {
        "comparable": True, "baseline": run(1, 3000, True),
        "attempts": [run(2, 6000, False), run(3, 4500, True)],
        "benchmark": {"platform": {"objective": {"direction": direction}}},
        "best": {"overall": {"run_id": 2, "by": metric, "value": 6000, "passed_only": True}},
    }
    cli.apply_report_winner(doc, [key])
    assert doc["best"]["overall"]["run_id"] == (1 if direction == "minimize" else 3)


def test_standalone_skill_bundles_current_bfcl_policy():
    plugins = Path(__file__).parents[3]
    bundled = plugins / "hub/agent_skills/perf-report/scripts/bfcl_comparison.py"
    canonical = plugins / "autoreport/backend/autotune_autoreport/bfcl_comparison.py"
    assert bundled.read_bytes() == canonical.read_bytes()
