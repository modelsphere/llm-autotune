import copy

import pytest
from sqlalchemy import JSON, Column, Integer, MetaData, String, Table, create_engine, select

from app.evaluation.history_v1 import backfill, convert_history
from app.evaluation.track_metrics import comparison, evaluate_track
from app.evaluation.track_rules import compile_limits, compile_measurement


def point(pid, c, rate, accuracy=0.9, phase="measure"):
    return {
        "id": pid,
        "axes": {"concurrency": c},
        "phase": phase,
        "status": "completed",
        "readings": [
            {"id": "total_token_rate", "value": rate},
            {"id": "ttft", "stat": "p50", "value": 100 * c},
            {"id": "output_token_rate_per_slot", "value": 15},
            {"id": "accuracy", "value": accuracy},
        ],
    }


def test_sweep_auto_grid_peak_fixed_and_missing_confirmation():
    key = "perf_guidellm_sweep"
    params = {
        "search_mode": "grid",
        "slo_max_ttft_ms": 200,
        "slo_ttft_percentile": "p50",
        "slo_min_request_output_tps": 15,
    }
    measured = {"version": 1, "points": [point(1, 2, 10), point(2, 8, 20)]}
    report = {"module": key, "measurement": measured, "params": params}

    def run():
        return evaluate_track({key + ".total_tpm": 999}, [report], 8, key + ".total_tpm", {})

    assert run()["value"] == 600
    params["report_level"] = "fixed"
    params["fixed_level"] = 4
    assert run()["value"] is None and run()["status"] == "insufficient_evidence"
    params["report_level"] = "peak"
    assert run()["value"] == 1200 and run()["status"] == "unqualified"
    params["search_mode"] = "auto"
    measured["points"] = [point(1, 1, 110, phase="probe"), point(2, 2, 5, phase="confirm")]
    measured["extension"] = {"final_confirmation_point_id": None}
    assert run()["value"] is None
    measured["extension"]["final_confirmation_point_id"] = 2
    assert run()["value"] == 300
    params["slo_max_ttft_p99_ms"] = 500
    with pytest.raises(ValueError, match="conflicts"):
        compile_measurement({"modules": [{"module_name": key, "params": params}]})


@pytest.mark.parametrize("mode", ["grid", "auto"])
@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize(("caps", "expected"), [
    ({"slo_max_ttft_ms": 900}, 900),
    ({"slo_max_ttft_p99_ms": 500}, 500),
    ({"slo_max_ttft_p99_ms": 500, "slo_max_ttft_ms": 500}, 500),
    # LLMBench serializes this default even when only the old cap was supplied.
    ({"slo_max_ttft_p99_ms": 500, "slo_max_ttft_ms": 120000}, 500),
    ({"slo_max_ttft_p99_ms": 900, "slo_max_ttft_ms": 500}, 900),
])
def test_recorded_sweep_uses_the_cap_llmbench_executed(mode, structured, caps, expected):
    key = "perf_guidellm_sweep"
    params = {"search_mode": mode, "slo_ttft_percentile": "p50", **caps}
    report = {"module": key, "params": params}
    raw = {}
    if structured:
        measured = {"version": 1, "points": [point(1, 1, 10), point(2, 8, 20)]}
        if mode == "auto":
            measured["points"][0]["phase"] = "probe"
            measured["points"][1]["phase"] = "confirm"
            measured["extension"] = {"final_confirmation_point_id": 2}
        report["measurement"] = measured
    else:
        for c, rate in ((1, 10), (8, 20)):
            raw[f"{key}.c{c}.ttft_p50_ms"] = 100 * c
            raw[f"{key}.c{c}.total_tps_mean"] = rate
            raw[f"{key}.c{c}.request_output_tps"] = 15
        if mode == "auto":
            raw[key + ".reported_concurrency"] = 8
            raw[key + ".c8.confirmed"] = 1
    before = copy.deepcopy((raw, report))
    verdict = evaluate_track(raw, [report], 1, key + ".total_tpm", {})
    assert (raw, report) == before
    assert verdict["limits"][key + ".ttft_p50_ms"] == {"max": expected}
    if mode == "auto":
        assert verdict["selected"][key]["concurrency"] == 8
        assert verdict["status"] == ("unqualified" if expected < 800 else "qualified")
    else:
        assert verdict["selected"][key]["concurrency"] == (1 if expected < 800 else 8)
        assert verdict["status"] == "qualified"


def test_conflicting_sweep_caps_still_reject_new_definitions_and_mismatched_rules():
    key = "perf_guidellm_sweep"
    params = {"search_mode": "grid", "slo_max_ttft_ms": 120000,
              "slo_max_ttft_p99_ms": 500, "slo_ttft_percentile": "p50"}
    with pytest.raises(ValueError, match="slo_max_ttft_p99_ms conflicts"):
        compile_measurement({"modules": [{"module_name": key, "params": params}]})
    report = {"module": key, "params": params,
              "measurement": {"version": 1, "points": [point(1, 1, 10)]}}
    verdict = evaluate_track({}, [report], 1, key + ".total_tpm", {},
                             {key + ".ttft_p50_ms": {"max": 120000}})
    assert verdict["status"] == "incomparable" and verdict["value"] is None


def test_implicit_rate_units_missing_samples_and_late_replay():
    r = {
        "module": "replay",
        "params": {"schedule": "timed"},
        "measurement": {
            "points": [
                {
                    "id": 1,
                    "axes": {},
                    "phase": "measure",
                    "status": "completed",
                    "readings": [
                        {"id": "equivalent_token_rate", "value": 5},
                        {"id": "replay.fell_behind", "value": True},
                        {
                            "id": "ttft",
                            "dimensions": {"input_length_bucket": "32k_64k"},
                            "stat": "p90",
                            "value": None,
                            "reason": "no_samples",
                        },
                    ],
                }
            ]
        },
    }
    key = "replay.ttft_32k_64k_p90_ms"
    v = evaluate_track({key: 1}, [r], 8, "replay.equivalent_tpm", {}, {key: {"max": 5}})
    assert v["missing"] == [key] and v["value"] == 300
    assert "replay.fell_behind" in v["failures"]
    assert v["selected"]["replay"]["missing"][key] == "no_samples"
    r["params"]["schedule"] = "closed"
    r["measurement"]["points"][0]["readings"] = []
    v = evaluate_track({"replay.equivalent_tpm": 300}, [r], 8, "replay.equivalent_tpm", {})
    assert v["value"] is None and v["missing"]


def test_intersection_and_invalid_denominators():
    with pytest.raises(ValueError):
        compile_limits({"x": 2}, {}, [{"metric": "x", "op": "<", "value": 2}])
    assert comparison(2, 4, "minimize") == {"gain": 0.5, "ratio": 2}
    for v, s in ((None, 2), (1, 0), (float("nan"), 2), (1, float("inf"))):
        assert comparison(v, s) == {"gain": None, "ratio": None}


def test_migration_is_idempotent_and_preserves_published_result():
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    engine = create_engine("sqlite://")
    with engine.begin() as db:
        t = Table(
            "results",
            MetaData(),
            Column("id", Integer, primary_key=True),
            Column("source", String),
            Column("raw", JSON),
            Column("metrics", JSON),
        )
        t.create(db)
        row = {
            "id": 3,
            "source": "llmbench",
            "raw": {"passed": True},
            "metrics": {
                "bfcl_v4.c4.accuracy": 0.95,
                "bfcl_v4.c4.total_tpm": 6000,
                "bfcl_v4.c4.valid": 1,
                "bfcl_v4.c4.custom": 22,
            },
        }
        db.execute(t.insert(), copy.deepcopy(row))
        op = Operations(MigrationContext.configure(db))
        backfill(op, "results")
        migrated = Table("results", MetaData(), autoload_with=db)
        out = db.execute(select(migrated)).mappings().one()
        backfill(op, "results")
        assert db.execute(select(migrated)).mappings().one() == out
        assert db.execute(select(t)).mappings().one() == row
        evidence = out["historical_evidence"]["instances"]["bfcl_v4"]
        assert evidence["points"][0]["concurrency"] == 4
        assert evidence["points"][0]["readings"][1]["value"] == 100
        assert "c4.custom" in evidence["unmapped"]
    auto = convert_history(
        "perf_guidellm_sweep", {"reported_concurrency": 8}, {"search_mode": "auto"}
    )
    assert auto["reported_concurrency"] == 8 and auto["confirmation"] == "unknown"
    assert auto["points"] == []


def test_target_references_and_instance_identity():
    from app.workspaces.targets import TargetRefused, _objective, _redlines

    ref = {"instance": "bfcl_v4#2", "id": "accuracy"}
    assert _objective({"metric": ref})["metric"] == "bfcl_v4#2/accuracy"
    assert (
        _redlines([{"metric": ref, "op": ">=", "value": 0.8}])[0]["metric"] == "bfcl_v4#2/accuracy"
    )
    with pytest.raises(TargetRefused):
        _objective({"metric": {"id": "accuracy"}})


def test_unknown_task_and_latency_are_never_rescaled_as_quality():
    values = {
        "opencompass.ttft_mean_ms": 42,
        "opencompass.new_raw": 45,
        "opencompass.gpqa_diamond": 87,
    }
    v = evaluate_track(
        values, [], 8, "opencompass.ttft_mean_ms", {}, {k: {"max": 0.9} for k in values}
    )
    assert v["checked"] == {**values, "opencompass.gpqa_diamond": 0.87}
    assert set(v["failures"]) == {"opencompass.ttft_mean_ms", "opencompass.new_raw"}


def test_managed_measurement_must_include_all_sealed_instances():
    raw = {"bfcl_v4.total_tpm": 2000}
    result = evaluate_track(raw, [], 8, "bfcl_v4.total_tpm", {}, required_instances=["bfcl_v4"])
    assert result["value"] is None and result["status"] == "insufficient_evidence"
    assert "bfcl_v4.measurement" in result["missing"]


def test_metric_display_uses_the_requested_units_and_preserves_ref():
    from app.evaluation.track_rules import metric_displays

    choice = {
        "name": "Output throughput",
        "unit": "token/s",
        "ref": {"id": "output_token_rate", "instance": "a", "dimensions": {"window": "full_run"}},
        "key": "a/output_token_rate",
        "aliases": {
            "a.output_tps": 1,
            "a.output_tpm": 60,
            "a.output_tpm_card_norm": None,
            "a/output_tpm_per_gpu": None,
            "a.unknown": None,
            "a.ambiguous": 1,
        },
    }
    other = {
        "name": "Schedule lag",
        "unit": "ms",
        "ref": {"id": "schedule_lag", "instance": "a", "stat": "p99"},
        "key": "a/schedule_lag@p99",
        "aliases": {"a.schedule_lag_p99_s": 0.001, "a.ambiguous": 1},
    }
    wanted = [choice["key"], *choice["aliases"], *other["aliases"], "a.old"]
    info = metric_displays([choice, other], wanted)
    assert {k: v["unit"] for k, v in info.items()} == {
        "a/output_token_rate": "token/s",
        "a.output_tps": "token/s",
        "a.output_tpm": "token/min",
        "a.output_tpm_card_norm": "TPM@8",
        "a/output_tpm_per_gpu": "token/min/GPU",
        "a.schedule_lag_p99_s": "s",
    }
    assert info["a.schedule_lag_p99_s"]["ref"]["stat"] == "p99"
    assert info["a.output_tpm"]["ref"]["dimensions"] == {"window": "full_run"}
    assert choice["unit"] == "token/s"


@pytest.mark.parametrize("name", ["input", "output"])
def test_quickstart_legacy_sweep_promotes_only_the_selected_rate(name):
    module = "perf_guidellm_sweep"
    metric = f"{module}.{name}_tps"
    mean = f"{module}.c4.{name}_tps_mean"
    raw = {
        metric: 990,  # Representative from another level must never leak through.
        f"{module}.c1.total_tps_mean": 51,
        f"{module}.c1.{name}_tps_mean": 25,
        f"{module}.c4.total_tps_mean": 7200,
        f"{module}.c4.request_output_tps": 465.7,
        mean: 1862.8,
    }
    report = {"module": module, "params": {"search_mode": "grid"}, "status": "done"}
    result = evaluate_track(raw, [report], 0, metric, {})
    assert result["selected"][module]["point_id"] == "c4"
    assert result["status"] == "qualified" and result["value"] == 1862.8
    assert raw[metric] == 990
    del raw[mean]
    missing = evaluate_track(raw, [report], 0, metric, {})
    assert missing["status"] == "insufficient_evidence" and missing["value"] is None
