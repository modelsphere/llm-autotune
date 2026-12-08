"""BFCL workloads keep accuracy calibration separate from performance telemetry."""

import copy
from types import SimpleNamespace

import pytest

from autotune_hub import board
from autotune_hub.api.tracks import _quality_scores
from autotune_hub.schemas import TrackScenario
from autotune_hub.templates import (
    Gate,
    TemplateError,
    apply_floors,
    apply_gate,
    check_template,
    fill,
    load_template,
    seed_templates,
    summarize,
)


def measurement(*, accuracy=0.8, passed=True, extra_bounds=()):
    return SimpleNamespace(
        id=1, submission_id=1, run_id=1, name="baseline", version=1, engine="sglang",
        gpu_type="A100", gpu_count=2, objective_value=None, score=0.8,
        feasible=passed, passed=passed, benchmark_slug="bfcl", measured_at=None,
        metrics={"bfcl_v4.accuracy": accuracy, "bfcl_v4.total_tpm": 12000,
                 "bfcl_v4.ttft_p90_ms": 123, "bfcl_v4.ttft_coverage": 1.0},
        module_reports=[{
            "module": "bfcl_v4", "module_name": "bfcl_v4", "passed": passed,
            "params": {"task_set": "bfcl-v4-tool-use-v1", "concurrency": 2},
            "bounds": [{"metric": "accuracy", "role": "redline", "min": 0.9,
                        "max": None, "actual": accuracy, "ok": accuracy >= 0.9},
                       *extra_bounds],
        }],
    )


def test_bfcl_scenario_serializes_and_ranks_without_sweep_fields():
    m = measurement()
    m.metrics.update({
        "bfcl_v4.ttft_p50_ms": 90,
        "bfcl_v4.request_output_tps": 21,
        "bfcl_v4.uptime": 0.995,
    })
    scenarios = board.scenarios_of(m.metrics, m.module_reports, "p50")
    scenario = TrackScenario.model_validate(scenarios[0])
    assert scenario.kind == "bfcl"
    assert scenario.accuracy == 0.8 and scenario.case_concurrency == 2
    assert scenario.total_tpm == 12000 and scenario.ttft_ms == 90
    assert scenario.request_output_tps == 21 and scenario.uptime == 0.995
    assert board.scenarios_of(m.metrics, m.module_reports, "p99")[0]["ttft_ms"] is None
    assert scenario.ttft_coverage == 1 and scenario.cache_usage_coverage is None
    assert board.unranked_reason(m, scenarios, 12000, "bfcl_v4.total_tpm") == ""


def test_only_accuracy_is_calibrated_and_only_accuracy_failures_can_be_overridden():
    m = measurement(passed=False, extra_bounds=[
        {"metric": "ttft_coverage", "role": "redline", "min": 0.9, "ok": True},
        {"metric": "passed_cases_per_hour", "role": "redline", "min": 10, "ok": True},
    ])
    assert list(_quality_scores(m)) == ["bfcl_v4.accuracy"]
    assert board.quality_only_failures(m) == ["bfcl_v4.accuracy"]
    floors = {"bfcl_v4.accuracy": 0.75}
    assert board.unranked_reason(m, [], 12000, "bfcl_v4.total_tpm", quality_floors=floors) == ""
    assert board.quality_of(m.metrics, m.module_reports, quality_floors=floors)[0]["ok"]
    m.module_reports[0]["bounds"][1]["ok"] = False
    assert not board.quality_only_failures(m)
    assert "did not pass" in board.unranked_reason(
        m, [], 12000, "bfcl_v4.total_tpm", quality_floors=floors,
    )


def test_missing_accuracy_and_missing_ranking_telemetry_cannot_rank():
    m = measurement()
    del m.metrics["bfcl_v4.total_tpm"]
    assert board.value_of(m, "bfcl_v4.total_tpm") is None
    del m.metrics["bfcl_v4.accuracy"]
    assert "missing accuracy" in board.below_floor(m, {"bfcl_v4.accuracy": 0.7})


def test_bfcl_normalized_ranking_uses_gpu_count_for_historical_measurements():
    m = measurement()
    metric = "bfcl_v4.total_tpm_card_norm"
    assert board.value_of(m, metric) == 48000
    m.gpu_count = 16
    assert board.value_of(m, metric) == 6000
    m.gpu_count = 0
    assert board.value_of(m, metric) is None


@pytest.mark.parametrize(("machines", "expected"), [
    (2, 6000), (None, 12000), (0, None), (-1, None), (float("inf"), None),
    (float("nan"), None),
])
def test_bfcl_normalizes_historical_tpm_by_total_gpus(machines, expected):
    m = measurement()
    m.gpu_count = 8
    m.machine_count = machines
    assert board.value_of(m, "bfcl_v4.total_tpm_card_norm") == expected


def test_standalone_tool_use_template_uses_its_own_rules():
    template = "bfcl-v4-tool-use-v1"
    texts = {row["name"]: row["yaml"] for row in seed_templates()}
    info = summarize(template, texts)
    assert not info["takes_gate"]
    assert info["ranking_metric"] == "bfcl_v4.total_tpm_card_norm"
    assert info["modules"][0]["kind"] == "bfcl"
    assert info["modules"][0]["cases_per_category"] == 20
    doc = load_template(template, texts)
    before = copy.deepcopy(doc)
    filled, changes = fill(doc, slug="bfcl", name="BFCL", description="test", gate=Gate())
    assert not changes and filled["modules"] == before["modules"]
    assert doc == before
    with pytest.raises(TemplateError, match="no module"):
        fill(doc, slug="bfcl", name="BFCL", description="test", gate=Gate(ttft_ms=8000))


def test_multi_turn_bfcl_applies_track_gate_and_preserves_accuracy_and_ranking():
    template = "bfcl-v4-multi-turn-long-context-v1"
    texts = {row["name"]: row["yaml"] for row in seed_templates()}
    info = summarize(template, texts)
    assert info["takes_gate"] and info["modules"][0]["takes_gate"]
    assert info["ranking_metric"] == "bfcl_v4.total_tpm_card_norm"

    raw_doc = load_template(template, texts)
    check_template(raw_doc)
    doc, _ = fill(raw_doc, slug="bfcl", name="BFCL", description="test",
                  gate=Gate(ttft_ms=8000, ttft_percentile="p50", min_request_output_tps=15))
    assert doc["modules"][0]["params"]["allow_request_failures"] is True
    assert doc["modules"][0]["params"]["case_selection"] == "head"
    metrics = {entry["key"]: entry for entry in doc["modules"][0]["metric_configs"]}
    assert metrics["ttft_p50_ms"]["max_val"] == 8000
    assert metrics["accuracy"]["role"] == "redline" and metrics["accuracy"]["min_val"] == 0.6
    assert metrics["request_output_tps"]["role"] == "redline"
    assert metrics["request_output_tps"]["min_val"] == 15
    assert metrics["uptime"]["role"] == "redline" and metrics["uptime"]["min_val"] == 0.99

    apply_gate(doc, Gate(ttft_ms=5000, ttft_percentile="mean", min_request_output_tps=20))
    assert metrics["ttft_p50_ms"]["role"] == "display"
    assert metrics["ttft_mean_ms"]["role"] == "redline"
    assert metrics["ttft_mean_ms"]["max_val"] == 5000
    assert metrics["request_output_tps"]["min_val"] == 20
    with pytest.raises(TemplateError, match="0.99"):
        apply_floors(doc, {"bfcl_v4.uptime": 0.98})


@pytest.mark.parametrize("template", ["sweep-bfcl-v1", "sweep-replay-bfcl-v1"])
def test_combined_templates_keep_the_performance_gate_and_bfcl_floor(template):
    texts = {row["name"]: row["yaml"] for row in seed_templates()}
    info = summarize(template, texts)
    assert info["takes_gate"] and info["ranking_metric"].startswith("perf_guidellm_sweep.")
    doc = load_template(template, texts)
    bfcl = copy.deepcopy(doc["modules"][-1])
    filled, _ = fill(doc, slug="combo", name="Combo", description="test",
                     gate=Gate(ttft_ms=8000, min_request_output_tps=15))
    assert filled["modules"][-1] == bfcl
    assert filled["modules"][0]["params"]["slo_max_ttft_ms"] == 8000


def test_repeated_bfcl_instances_keep_separate_accuracy_floors():
    m = measurement(passed=False)
    second = copy.deepcopy(m.module_reports[0])
    second["module"] = "bfcl_v4#2"
    m.module_reports.append(second)
    m.metrics["bfcl_v4#2.accuracy"] = 0.8
    assert set(_quality_scores(m)) == {"bfcl_v4.accuracy", "bfcl_v4#2.accuracy"}
    assert not board.passes_confirmed_floors(m, {"bfcl_v4.accuracy": 0.75})


@pytest.mark.parametrize("failure", [{"error": "missing required TTFT telemetry"},
                                     {"status": "failed"}])
def test_a_bfcl_execution_failure_cannot_be_rescued_by_accuracy_floors(failure):
    m = measurement(passed=False)
    m.module_reports[0].update(failure)
    assert not board.quality_only_failures(m)
    assert not board.passes_confirmed_floors(m, {"bfcl_v4.accuracy": 0.7})


def test_scan_reselects_the_operating_point_after_accuracy_calibration():
    m = measurement()
    m.gpu_count = 8
    m.machine_count = 2
    m.metrics.update({
        "bfcl_v4.sweep_complete": 1, "bfcl_v4.reported_concurrency": 4,
        "bfcl_v4.c1.total_tpm": 1000, "bfcl_v4.c1.accuracy": 0.95,
        "bfcl_v4.c1.valid": 1, "bfcl_v4.c1.ttft_p90_ms": 100,
        "bfcl_v4.c4.total_tpm": 4000, "bfcl_v4.c4.accuracy": 0.85,
        "bfcl_v4.c4.valid": 1, "bfcl_v4.c4.ttft_p90_ms": 200,
    })
    m.module_reports[0]["bounds"][0]["min"] = 0.8
    m.metrics["bfcl_v4.total_tpm_card_norm"] = 16000
    selected = board.rejudge_bfcl(m, {"bfcl_v4.accuracy": 0.9})
    assert selected.metrics["bfcl_v4.reported_concurrency"] == 1
    assert selected.metrics["bfcl_v4.accuracy"] == 0.95
    assert board.value_of(selected, "bfcl_v4.total_tpm_card_norm") == 500
    assert selected.passed
    assert m.metrics["bfcl_v4.reported_concurrency"] == 4  # frozen row remains intact
    scenario = board.scenarios_of(
        selected.metrics, selected.module_reports, "p90", measurement=selected,
    )[0]
    assert len(scenario["levels"]) == 2
    assert scenario["tpm_card_norm"] == 500
    assert [level["metrics"]["total_tpm_card_norm"] for level in scenario["levels"]] == [500, 2000]
    del m.metrics["bfcl_v4.c1.ttft_p90_ms"]
    # The other point and the frozen representative have TTFT; the chosen point does not.
    chosen = board.rejudge_bfcl(m, {"bfcl_v4.accuracy": 0.9})
    assert "bfcl_v4.ttft_p90_ms" not in chosen.metrics
    m.metrics["bfcl_v4.sweep_complete"] = 0
    assert board.rejudge_bfcl(m).passed
    m.metrics["bfcl_v4.sweep_canceled"] = 1
    assert not board.rejudge_bfcl(m).passed


def test_scan_reselection_cannot_promote_a_point_that_missed_the_gate():
    m = measurement()
    m.module_reports[0]["bounds"].extend([
        {"metric": "ttft_p99_ms", "role": "redline", "max": 8000},
        {"metric": "request_output_tps", "role": "redline", "min": 15},
        {"metric": "uptime", "role": "redline", "min": 0.99},
    ])
    passing = {"accuracy": 0.95, "ttft_p99_ms": 8000, "request_output_tps": 15, "uptime": 0.99}
    for concurrency, overrides in (
        (1, {}),
        (2, {"ttft_p99_ms": 8001}),
        (3, {"request_output_tps": 14}),
        (4, {"uptime": 0.98}),
    ):
        point = {**passing, **overrides, "valid": 1, "total_tpm": concurrency * 1000}
        m.metrics.update({f"bfcl_v4.c{concurrency}.{key}": value for key, value in point.items()})
    floors = {"bfcl_v4.accuracy": 0.7}
    selected = board.rejudge_bfcl(m, floors)
    assert selected.passed and selected.metrics["bfcl_v4.reported_concurrency"] == 1

    del m.metrics["bfcl_v4.c1.uptime"]
    assert not board.rejudge_bfcl(m, floors).passed


@pytest.mark.parametrize("failure", [
    {"status": "failed"},
    {"error": "Could not persist BFCL artifacts"},
    {"error": "BFCL required benchmark metric unavailable: ttft_p90_ms"},
])
def test_scan_reselection_preserves_module_execution_failures(failure, monkeypatch):
    m = measurement(passed=False)
    m.metrics.update({
        "bfcl_v4.c1.total_tpm": 1000, "bfcl_v4.c1.accuracy": 0.95,
        "bfcl_v4.c1.valid": 1,
    })
    m.module_reports[0].update({"status": "done", "error": None, **failure})
    # The Hub must also be safe with a platform selector lacking this guard.
    monkeypatch.setattr(board, "select_bfcl_level",
                        lambda *_: board.bfcl_levels(m.metrics, "bfcl_v4")[0])
    before = copy.deepcopy(vars(m))
    selected = board.rejudge_bfcl(m, {"bfcl_v4.accuracy": 0.9})
    assert not selected.passed and not selected.feasible
    assert selected.module_reports == before["module_reports"]
    assert vars(m) == before
    assert board.unranked_reason(
        selected, [], 1000, "bfcl_v4.total_tpm", quality_floors={"bfcl_v4.accuracy": 0.7},
    )


def test_scan_migration_is_idempotent_and_preserves_existing_rows(monkeypatch):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, text

    path = Path(__file__).parents[1] / "autotune_hub/migrations/versions/006_bfcl_sweep.py"
    spec = importlib.util.spec_from_file_location("bfcl_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        for table in ("baseline_submissions", "baseline_measurements"):
            conn.execute(text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY, name TEXT)"))
            conn.execute(text(f"INSERT INTO {table} VALUES (1, 'existing')"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(conn)))
        migration.upgrade()
        migration.upgrade()
        for table in ("baseline_submissions", "baseline_measurements"):
            assert conn.execute(text(f"SELECT name, bfcl_sweep FROM {table}")).one() == (
                "existing", "{}")
        migration.downgrade()
        assert conn.execute(text("SELECT name FROM baseline_submissions")).scalar() == "existing"
    engine.dispose()
