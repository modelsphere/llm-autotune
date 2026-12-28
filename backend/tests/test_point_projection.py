"""Contract across the catalogue, the judgement, stored-name views and report facts."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from llm_metric_schema import MetricCatalog, registry

from app.agent.loader import RunBundle
from app.agent.overlay import RunOverlay
from app.agent.parts import highest_slo_concurrency, results_part
from app.evaluation.point_values import SWEEP, ref_key
from app.evaluation.scenarios import scenarios_of
from app.evaluation.track_metrics import evaluate_track
from app.evaluation.track_rules import metric_choices
from app.measures import Reader


def report(key, params, readings):
    return dict(
        module=key,
        module_name=key,
        params=params,
        status="done",
        measurement={
            "version": 1,
            "points": [
                dict(
                    id=1,
                    axes={"concurrency": 4},
                    phase="measure",
                    status="completed",
                    readings=readings,
                )
            ],
        },
    )


def bundle(module, target, metrics):
    overlay = RunOverlay(metrics=metrics, module_reports=[module], cards=2, ranking_metric=target)
    # Stored native verdicts do not prove eligibility under a new judgement.
    result = SimpleNamespace(
        metrics=metrics,
        raw={},
        constraints=[],
        score=None,
        passed=True,
        feasible=True,
        objective_value=99,
    )
    return RunBundle(
        SimpleNamespace(id=42, env_snapshot={}, gpu_indices=[0, 1]),
        None,
        None,
        None,
        result,
        overlay,
    )


def rate(name, value, window="full_run"):
    return dict(id=name + "_token_rate", dimensions={"window": window}, value=value)


def test_stored_projections_without_reports_keep_missing_readings_per_instance():
    name = "perf_guidellm"
    r = report(name, {}, [
        dict(id="output_token_rate", value=2),
        dict(id="total_token_rate", value=10),
        dict(id="input_token_rate", value=None, reason="collection_failed"),
    ])
    d = evaluate_track({}, [r], 2, "output_tpm", {})
    stored = {**d["metrics"], name + "#2.total_tps_mean": 20, name + "#2.output_tps_mean": 3}
    view = Reader(stored, cards=2)
    assert view.get(name + "/input_tpm") is None
    assert view.get(name + "#2/input_tpm") == 17 * 60
    assert evaluate_track(stored, [], 2, name + "/input_tpm", {})["value"] is None


@pytest.mark.parametrize("total, output, expected", [
    (20000, 600, 19400), (600, 600, 0), (None, 600, None), (500, 600, None),
])
@pytest.mark.parametrize("name", [SWEEP + "#2", "perf_guidellm"])
def test_archived_guide_uses_sustained_input_for_rules_and_reports(name, total, output, expected):
    r = dict(module=name, params=dict(input_tokens=100, output_tokens=10), passed=True)
    target = name + ".input_tpm_card_norm"
    raw = {
        name + ".total_tpm_card_norm": total,
        name + ".output_tpm_card_norm": output,
        target: 36000,
    }
    decision = evaluate_track(raw, [r], 2, target, {})
    assert decision["value"] == expected
    assert scenarios_of(raw, [r], "p50")[0]["input_tpm_card_norm"] == expected
    assert raw[target] == 36000


def test_sweep_summary_preserves_structured_input_and_explicit_gaps():
    r = report(SWEEP, dict(input_tokens=100, output_tokens=10), [])
    raw = {SWEEP + ".total_tpm_card_norm": 20, SWEEP + ".output_tpm_card_norm": 6}
    assert scenarios_of(raw, [r], "p50")[0]["input_tpm_card_norm"] is None
    raw[SWEEP + ".input_tpm_card_norm"] = 12
    assert scenarios_of(raw, [r], "p50")[0]["input_tpm_card_norm"] == 12
    del r["measurement"]
    raw[SWEEP + "/input_token_rate"] = 1
    assert scenarios_of(raw, [r], "p50")[0]["input_tpm_card_norm"] == 12


@pytest.mark.parametrize("score", [0.65, 65.0])
def test_legacy_gpqa_floor_uses_its_own_task_only(score):
    raw = {"opencompass.gpqa": score, "opencompass.gpqa_diamond": 0.95}
    ref = "opencompass/accuracy[gpqa]"
    assert Reader(raw).get(ref) == 0.65
    assert evaluate_track(raw, [], 1, ref, {"gpqa": 0.6})["status"] == "qualified"
    assert evaluate_track(raw, [], 1, ref, {"gpqa": 0.7})["status"] == "unqualified"
    del raw["opencompass.gpqa"]
    assert "accuracy[gpqa]" not in Reader(raw).scenarios[0].supports
    assert evaluate_track(raw, [], 1, ref, {"gpqa": 0.6})["status"] == "insufficient_evidence"


def test_auto_with_only_a_native_summary_has_no_confirmation():
    params = dict(search_mode="auto", input_tokens=10, output_tokens=5)
    r = dict(module=SWEEP, module_name=SWEEP, params=params, status="done", passed=True)
    raw = {SWEEP + ".reported_concurrency": 4, SWEEP + ".total_tpm": 100}
    part = results_part(bundle(r, SWEEP + ".total_tpm", raw))
    assert part.objective_value is part.headline.ranking_value is None
    assert part.headline.reported_concurrency is None
    assert part.scenarios[0].best_level == {}
    assert not part.feasible and not any(view.operating for view in part.measures)


def test_closed_replay_uses_one_projected_total_across_rule_report_and_diagnostic_views():
    readings = [
        rate("input", 10),
        rate("output", 20),
        rate("cached_input", 2),
        rate("uncached_input", 8),
        dict(id="e2e_latency", stat="p90", value=90),
    ]
    r = report("replay", {"schedule": "closed", "concurrency": 4}, readings)
    before = deepcopy(r)
    expected = {
        "replay.input_tpm": 600,
        "replay.output_tpm": 1200,
        "replay.total_tpm": 1800,
        "replay/total_tpm": 1800,
        "replay/total_tpm_per_gpu": 900,
        "replay.total_tpm_card_norm": 7200,
        "replay/total_token_rate": 30,
        "replay.cached_input_tpm": 120,
        "replay.uncached_input_tpm": 480,
        "replay/uncached_input_tpm": 480,
        "replay.total_time_p90_ms": 90,
        "replay/e2e_latency_ms@p90": 90,
    }
    for key, value in expected.items():
        d = evaluate_track({}, [r], 2, key, {}, {key: {"min": value, "max": value}})
        assert d["status"] == "qualified" and d["checked"][key] == d["value"] == value
        assert Reader(d["metrics"], d["reports"], 2).get(key) == value
    part = results_part(bundle(r, "replay.total_tpm", {"replay.total_tpm": 1}))
    assert part.objective_value == part.headline.ranking_value == 1800
    (sc,) = part.scenarios
    assert sc.summary["input_tpm_card_norm"] == 2400
    assert sc.best_level["total_tps_per_gpu"] == 15
    assert not {"cached_tpm", "uncached_tpm", "e2e_p90_ms"} & sc.metrics.keys()
    assert r == before


def test_catalogue_and_judgement_agree_on_matching_replay_windows_and_missing_reasons():
    dims = {"window": ["full_run", "steady_state"]}
    ids = ["input_token_rate", "output_token_rate"]
    cat = MetricCatalog.model_validate(
        dict(
            version=1,
            definitions=[registry()[n] for n in ids],
            instances=[
                dict(
                    instance="replay",
                    module_name="replay",
                    capabilities=[dict(id=n, dimensions=dims) for n in ids],
                )
            ],
        )
    ).model_dump(mode="json")
    before = deepcopy(cat)
    params = {"steady_state_only": True, "schedule": "closed"}
    doc = {"modules": [{"module_name": "replay", "params": params}]}
    choices = metric_choices(cat, doc)
    totals = [c for c in choices if c["ref"]["id"] == "total_token_rate"]
    assert len(totals) == 2 and cat == before
    missing = dict(rate("input", None, "steady_state"), reason="no_steady_window")
    rows = [rate("input", 3), rate("output", 4), rate("output", 10, "steady_state"), missing]
    r = report("replay", params, rows)
    d = evaluate_track({"replay.total_tpm": 1}, [r], 2, "replay.total_tpm", {})
    assert d["value"] is None and d["status"] == "insufficient_evidence"
    assert d["selected"]["replay"]["missing"]["replay.total_tpm"] == "no_steady_window"
    assert d["metrics"]["replay.total_tpm_full_run"] == 420
    assert "replay.total_tpm" not in d["metrics"]
    missing.update(value=0)
    missing.pop("reason")
    d = evaluate_track({}, [r], 2, "replay.total_tpm", {})
    assert d["value"] == 600
    for choice in totals:
        assert choice["key"] == ref_key(choice["ref"])
        assert {choice["key"], *choice["aliases"]} <= d["metrics"].keys()
    # Cross-window pairs can never substantiate a total.
    del rows[1:2]
    rows.pop()
    d = evaluate_track({}, [r], 2, "replay.total_tpm", {})
    assert not any("total_token_rate" in k or "total_tpm" in k for k in d["metrics"])


def test_timed_replay_keeps_equivalent_throughput_separate():
    r = report(
        "replay",
        {"schedule": "timed", "concurrency": 4},
        [
            dict(id="equivalent_token_rate", value=30),
            dict(id="schedule_lag", stat="p99", value=250),
            dict(id="e2e_latency", stat="p90", value=100),
            dict(id="replay.fell_behind", value=False),
        ],
    )
    r["measurement"]["points"][0]["axes"] = {}
    d = evaluate_track({}, [r], 2, "replay.equivalent_tpm", {})
    assert d["value"] == 1800 and d["metrics"]["replay.e2e_p90_ms"] == 100
    assert "replay.total_tpm" not in d["metrics"]
    view = Reader(d["metrics"], d["reports"], 2)
    assert view.get("replay/e2e_latency_ms@p90") == 100
    assert view.get("replay/total_tpm") is view.get("replay/concurrency") is None
    part = results_part(bundle(r, "replay.equivalent_tpm", {}))
    sc, = part.scenarios
    assert part.headline.reported_concurrency is sc.summary["concurrency"] is None
    assert sc.summary["schedule"] == "timed" and not sc.best_level
    assert sc.summary["equivalent_tpm"] == 1800 and sc.summary["schedule_lag_p99_s"] == 0.25
    assert sc.summary["fell_behind"] is False and part.feasible
    r["measurement"]["points"][0]["readings"][-1]["value"] = True
    assert not results_part(bundle(r, "replay.equivalent_tpm", {})).feasible


def test_bfcl_rate_and_distinct_first_token_times_are_preserved():
    r = report("bfcl_v4", {}, [
        dict(id="ttft", stat="p90", value=381),
        dict(id="bfcl.answer_ttft", stat="p90", value=29755),
        dict(id="bfcl.passed_cases_per_hour", value=0),
    ])
    point = r["measurement"]["points"][0]
    point["axes"] = {"case_concurrency": 4}
    verdict = evaluate_track({}, [r], 1, "bfcl_v4.passed_cases_per_hour", {})
    assert verdict["value"] == 0 and verdict["status"] == "qualified"
    assert verdict["metrics"]["bfcl_v4.first_token_p90_ms"] == 381
    assert verdict["metrics"]["bfcl_v4.ttft_p90_ms"] == 29755
    point["readings"].pop()
    assert evaluate_track({"bfcl_v4.passed_cases_per_hour": 9}, [r], 1,
                          "bfcl_v4.passed_cases_per_hour", {})["value"] is None


@pytest.mark.parametrize("confirmed", [True, False])
@pytest.mark.parametrize("structured", [True, False])
def test_report_and_export_cannot_elect_a_probe(confirmed, structured):
    params = dict(
        input_tokens=96,
        output_tokens=48,
        search_mode="auto",
        slo_ttft_percentile="p50",
        slo_max_ttft_ms=500,
    )
    r = dict(module=SWEEP, module_name=SWEEP, params=params, status="done", passed=True)
    raw = {SWEEP + ".reported_concurrency": 1, SWEEP + ".search_probes": 2}
    points = []
    for c in (1, 2):
        point = {
            "total_tps_mean": 100 * c,
            "output_tps_mean": 80 * c,
            "ttft_p50_ms": 300,
            "request_output_tps": 80,
            "meets_slo": 1,
        }
        raw.update({f"{SWEEP}.c{c}.{k}": v for k, v in point.items()})
        points.append(
            dict(
                id=c,
                phase="probe",
                status="completed",
                axes={"concurrency": c},
                readings=[
                    dict(id="total_token_rate", value=100 * c),
                    dict(id="output_token_rate", value=80 * c),
                    dict(id="ttft", stat="p50", value=300),
                    dict(id="output_token_rate_per_slot", value=80),
                ],
            )
        )
    if confirmed:
        raw[SWEEP + ".c1.confirmed"] = 1
        points.append(dict(deepcopy(points[0]), id=3, phase="confirm"))
    if structured:
        r["measurement"] = dict(
            version=1,
            points=points,
            extension={
                "final_confirmation_point_id": 3 if confirmed else None,
                "stop_reason": "converged" if confirmed else "confirmation_failed",
            },
        )
    run = bundle(r, SWEEP + ".total_tpm", raw)
    before = deepcopy((r, raw))
    part = results_part(run)
    (sc,) = part.scenarios
    assert part.feasible is part.passed is confirmed
    assert highest_slo_concurrency(run) == (1 if confirmed else None)
    if confirmed:
        assert part.headline.reported_concurrency == sc.best_level["concurrency"] == 1
        assert sc.summary["selected_point_id"] == (3 if structured else "c1")
        assert part.objective_value == part.headline.ranking_value == 6000
        assert part.measures[0].operating_level == "c1"
        # No backfill of missing typed input evidence from total minus output.
        if structured:
            assert sc.best_level["input_tps_per_gpu"] is None
    else:
        assert not sc.best_level and sc.summary["selection_status"] == "insufficient_evidence"
        assert part.headline.ranking_value is part.objective_value is None
        assert all(not view.operating for view in part.measures)
    assert (r, raw) == before
