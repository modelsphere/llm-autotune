"""The same frozen workloads must compare the same way in every consumer."""

from dataclasses import replace

import pytest

from app.evaluation.measurement_comparison import (
    MeasurementEvidence,
    compare_measurements,
    protocol_differences,
)

BFCL = {"task_set": "tools", "case_selection": "head", "cases_per_category": 4}
SWEEP = {"input_tokens": 800, "output_tokens": 32, "concurrencies": [1, 2]}


def evidence(**modules):
    return MeasurementEvidence(
        [{"module": key, "params": params} for key, params in modules.items()],
        slug="v0", config_hash="old", track_id=42, batch=2,
    )


def compare(a, b, reference=100):
    return compare_measurements(a, b, reference=reference, value=150, direction="maximize")


def test_bfcl_handoff_requires_a_known_track_batch_and_frozen_workload():
    a = evidence(bfcl_v4={**BFCL, "concurrency_grid": [1, 2]})
    b = replace(evidence(bfcl_v4={**BFCL, "concurrency_grid": [2, 4]}),
                slug="v1", config_hash="new")
    assert compare(a, b) == {"gain": 0.5, "ratio": 1.5, "reason": ""}
    for candidate in (
        replace(b, batch=3), replace(b, track_id=None), replace(b, track_id=7),
        replace(b, config_hash=""), replace(b, reports=evidence(bfcl_v4=BFCL).reports),
        replace(b, reports=evidence(bfcl_v4={**BFCL, "concurrency": 2}).reports),
        replace(b, reports=[]),
    ):
        row = compare(a, candidate)
        assert row["reason"] and row["gain"] is row["ratio"] is None
    assert compare(a, b, reference=0)["reason"] == "Invalid reference value"


@pytest.mark.parametrize("field", ["search_mode", "slo_max_ttft_ms", "probe_seconds"])
def test_sweep_search_conditions_and_repeated_modules(field):
    def sweep(value):
        return evidence(**{"perf_guidellm_sweep": SWEEP,
                           "perf_guidellm_sweep#2": {**SWEEP, field: value}})
    a, b = sweep(1), sweep(2)
    assert not protocol_differences(a, sweep(1.0))
    diff, = protocol_differences(a, b)
    assert (diff["module"], diff["field"]) == ("perf_guidellm_sweep#2", field)
    assert compare(a, b)["gain"] is None
    assert compare(a, evidence(perf_guidellm_sweep=SWEEP))["gain"] is None


def test_mixed_bfcl_and_replay_require_same_plan_and_frozen_dataset():
    def mixed(concurrency, path, build):
        return replace(evidence(bfcl_v4={**BFCL, "concurrency": concurrency},
                                replay={"schedule": "as_is", "dataset_path": path}),
                       dataset_build_id=build)
    a = mixed(2, "pin1", "data")
    assert compare(a, mixed(2, "pin2", "data"))["gain"] == 0.5
    for item in (mixed(1, "pin2", "data"), mixed(2, "pin1", "new"), mixed(2, "pin1", "")):
        assert compare(a, item)["gain"] is None
    assert compare(mixed(2, "pin1", ""), mixed(2, "pin2", ""))["gain"] is None


def test_module_credentials_are_never_echoed_by_a_mismatch():
    a = evidence(opencompass={"judge_api_key": "secret1"})
    b = evidence(opencompass={"judge_api_key": "secret2"})
    assert "secret" not in str(protocol_differences(a, b))


def test_measurements_require_matching_objective_unit_direction_and_dataset_pin():
    a = replace(evidence(replay={"schedule": "timed", "dataset_path": "/pin/a"}),
                metric="replay.e2e_p50_ms", direction="minimize", unit="ms",
                dataset_sha256="a" * 64)
    b = replace(a, reports=evidence(replay={"schedule": "timed", "dataset_path": "/pin/b"}).reports,
                dataset_sha256="a" * 16)
    ok = compare_measurements(a, b, reference=100, value=80, direction="minimize")
    assert ok == {"gain": 0.2, "ratio": 1.25, "reason": ""}
    assert compare(a, b)["gain"] is None  # Caller cannot silently invert the objective.
    for changed, code in (
        (dict(unit="s"), "ranking_unit_differs"),
        (dict(unit=""), "ranking_unit_differs"),
        (dict(direction="maximize"), "ranking_objective_differs"),
        (dict(dataset_sha256="b" * 16), "dataset_differs"),
        (dict(dataset_sha256=""), "dataset_differs"),
    ):
        other = replace(b, **changed)
        assert protocol_differences(a, other)[0]["code"] == code
        out = compare_measurements(a, other, reference=100, value=80, direction="minimize")
        assert out["gain"] is out["ratio"] is None and out["reason"]


@pytest.mark.parametrize("reference", [0, None, float("inf"), float("nan")])
def test_invalid_reference_is_distinct_from_missing_candidate(reference):
    a = evidence(perf_guidellm_sweep=SWEEP)
    assert compare(a, a, reference)["reason"] == "Invalid reference value"
    out = compare_measurements(a, a, reference=1, value=None, direction="maximize")
    assert out["reason"] == "No qualified measurement"


@pytest.mark.parametrize(("left", "right"), [(0, 0), (1, 1), (1, 0), (0, 1)])
def test_batch_compatibility_is_symmetric(left, right):
    row = evidence(perf_guidellm_sweep=SWEEP)
    result = compare(replace(row, batch=left), replace(row, batch=right))
    if left == right:
        assert result["gain"] == 0.5
    else:
        assert result["gain"] is result["ratio"] is None
        assert "different Track batches" in result["reason"]


def test_repeated_replay_cannot_borrow_the_first_instances_dataset():
    from app.evaluation.llmbench import module_reports

    def pair(path, build="", sha=""):
        reports = module_reports({"runs": [
            {"module_name": "replay", "metrics_json": {"dataset_id": "one"}},
            {"module_name": "replay", "params_json": {"dataset_path": path, "schedule": "timed"},
             "metrics_json": {"dataset_id": build, "dataset_sha256": sha}},
        ]})
        return MeasurementEvidence(reports, dataset_build_id="one")

    base = pair("a", "two", "a" * 64)
    assert compare(base, pair("b", "two", "a" * 16))["gain"] == 0.5
    for changed in (pair("a", "three", "a" * 64), pair("a", "two", "b" * 64), pair("a")):
        issue = protocol_differences(base, changed)[0]
        assert (issue["module"], issue["code"]) == ("replay#2", "dataset_differs")
        assert compare(base, changed)["gain"] is None
    assert compare(pair("a"), pair("b"))["gain"] is None


@pytest.mark.parametrize(("module", "key", "value"), [
    ("opencompass", "datasets", ["gsm8k"]),
    ("opencompass", "selected_benchmarks", ["gsm8k"]),
    ("bfcl_v4", "stream_idle_timeout_seconds", None),
    ("bfcl_v4", "max_infra_failure_rate", None),
])
def test_raw_mixed_protocol_fields_reach_the_comparison(module, key, value):
    from app.evaluation.llmbench import module_reports

    def mixed(extra):
        reports = module_reports({"runs": [
            {"module_name": "perf_guidellm_sweep", "params_json": SWEEP},
            {"module_name": module, "params_json": {"allow_request_failures": True, **extra}},
        ]})
        return MeasurementEvidence(reports)

    issue, = protocol_differences(mixed({}), mixed({key: value}))
    assert (issue["module"], issue["field"]) == (module, key)
