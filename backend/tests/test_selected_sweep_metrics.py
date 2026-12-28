"""Explicit diagnostic points stay available without selecting a second operating level."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from app.evaluation.track_metrics import target_verdict
from app.measures import Reader

SWEEP = "perf_guidellm_sweep"


def grid(module=SWEEP):
    raw = {}
    for c, output, ttft, uptime in ((2, 50, 110, 1), (8, 100, 890, 0.7)):
        row = {"total_tps_mean": 160, "output_tps_mean": output, "ttft_p50_ms": ttft,
               "uptime": uptime, "meets_slo": 1, "request_output_tps": output / c}
        raw.update({f"{module}.c{c}.{k}": v for k, v in row.items()})
    return raw, {"module": module, "params": {"search_mode": "grid"}}


def judge(metric, raw, reports, **rules):
    doc = {"objective": {"metric": metric, "direction": "maximize"}, **rules}
    return target_verdict(doc, Reader(raw, reports, 2))


@pytest.mark.parametrize(("key", "expected"), [
    ("output_tpm", 3000), ("output_tpm:operating", 3000), ("output_tpm_per_gpu", 1500),
    ("input_tpm", 6600), ("request_output_tps", 25), ("ttft_ms@p50", 110),
    ("uptime", 1), ("concurrency", 2), ("output_tpm:c8", 6000),
])
def test_legacy_names_read_the_selected_point_unless_explicit(key, expected):
    raw, report = grid()
    before = deepcopy((raw, report))
    for metric in (key, f"{SWEEP}/{key}"):
        result = judge(metric, raw, [report])
        assert result["selected"][SWEEP]["concurrency"] == 2
        assert result["status"] == "qualified" and result["value"] == expected
    assert (raw, report) == before
    assert Reader(raw, [report], 2).get("output_tpm") is None
    view = Reader(result["metrics"], result["reports"], 2)
    assert view.get("output_tpm") == 3000 and view.get("output_tpm:c8") == 6000


def test_missing_target_cannot_borrow_a_different_level_or_an_archived_scalar():
    raw, report = grid()
    raw["output_tpm"] = 777
    del raw[f"{SWEEP}.c2.output_tps_mean"]
    for key in ("output_tpm", f"{SWEEP}/output_tpm", f"{SWEEP}/output_token_rate"):
        v = judge(key, raw, [report])
        assert v["selected"][SWEEP]["concurrency"] == 2
        assert v["value"] is None and v["status"] == "insufficient_evidence"
        assert v["missing"] == [key]


def test_failed_and_unversioned_scans_do_not_invent_a_selection():
    raw, report = grid()
    report["params"].update(slo_max_ttft_ms=50, slo_ttft_percentile="p50")
    for c in (2, 8):
        raw[f"{SWEEP}.c{c}.meets_slo"] = 0
    verdict = judge("output_tpm", raw, [report])
    assert verdict["selected"] == {} and verdict["status"] == "unqualified"
    assert verdict["value"] is None
    assert Reader(raw, [report], 2).get("concurrency") is None
    assert Reader(raw, [report], 2).get("concurrency:c2") == 2
    report["params"] = {}
    raw[f"{SWEEP}.c8.meets_slo"] = 1
    archived = judge("output_tpm", raw, [report])
    assert archived["selected"] == {} and archived["value"] is None
    assert archived["status"] == "insufficient_evidence"
    assert judge("output_tpm:c8", raw, [report])["value"] == 6000


def test_legacy_peak_keeps_the_reading_but_fails_the_module_when_uptime_misses():
    raw, report = grid()
    raw[f"{SWEEP}.c8.total_tps_mean"] = 200
    report["params"]["report_level"] = "peak"
    report["passed"] = True
    verdict = judge("output_tpm", raw, [report], metric_rules={f"{SWEEP}.uptime": {"min": 0.99}})
    assert verdict["selected"][SWEEP]["concurrency"] == 8
    assert verdict["value"] == 6000 and verdict["status"] == "unqualified"
    assert verdict["reports"][0]["passed"] is False
    assert report["passed"] is True


def test_structured_peak_rejects_a_higher_diagnostic_point_for_all_implicit_names():
    points = [
        {"id": c, "axes": {"concurrency": c}, "phase": "measure", "status": "completed",
         "readings": [
             {"id": "total_token_rate", "value": total},
             {"id": "output_token_rate", "value": output},
             {"id": "ttft", "stat": "p50", "value": 100},
             {"id": "output_token_rate_per_slot", "value": output / c},
         ]}
        for c, total, output in ((2, 160, 50), (8, 180, 100))
    ]
    report = {"module": SWEEP, "params": {"search_mode": "grid", "report_level": "peak",
              "slo_ttft_percentile": "p50"}, "measurement": {"version": 1, "points": points},
              "point_diagnostics": {"8": {"collection_issues": ["missing samples"]}}}
    for metric, expected in (
        ("output_tpm", 3000), (f"{SWEEP}/output_tpm", 3000), (f"{SWEEP}.output_tpm", 3000),
        (f"{SWEEP}/output_token_rate", 50), (f"{SWEEP}/output_tpm_per_gpu", 1500),
        (f"{SWEEP}/output_tpm:peak", 6000),
    ):
        verdict = judge(metric, {}, [report])
        assert verdict["selected"][SWEEP]["concurrency"] == 2
        assert verdict["value"] == expected and verdict["status"] == "qualified"
        assert verdict["metrics"][f"{SWEEP}.c8.valid"] == 0


def test_multiple_sweeps_use_the_named_instance_or_the_main_one():
    raw, first = grid()
    other, second = grid(SWEEP + "#2")
    other[f"{SWEEP}#2.c2.output_tps_mean"] = 20
    raw.update(other)
    assert judge("output_tpm", raw, [first, second])["value"] == 3000
    assert judge(f"{SWEEP}#2/output_tpm", raw, [first, second])["value"] == 1200


def test_workspace_objective_aggregates_the_selected_rates(monkeypatch):
    from app.workspaces import core

    metric = f"{SWEEP}/output_tpm"
    doc = {"benchmark": {}, "objective": {"metric": metric, "direction": "maximize"}}
    ws = SimpleNamespace(target_revision="r1", search={})
    row = SimpleNamespace(id=3, config_id=4, dataset=core.VALIDATION, declared=None,
                          final_check_status=None, annotations={})
    jobs = [SimpleNamespace(id=i, config_id=4, dataset=row.dataset, mode="measure", final=False)
            for i in (1, 2)]
    session = SimpleNamespace(get=lambda *_: SimpleNamespace(config_hash="abc"))

    def measured(_, job):
        raw, report = grid()
        raw[f"{SWEEP}.c2.output_tps_mean"] = 20 * job.id
        return SimpleNamespace(id=job.id, run_id=job.id, metrics=raw, report=report, raw={},
                               benchmark_hash="frozen", passed=True, created_at=None)

    monkeypatch.setattr(core, "target_document", lambda *_: doc)
    monkeypatch.setattr(core, "_jobs", lambda *_: jobs)
    monkeypatch.setattr(core, "_measured", measured)
    monkeypatch.setattr(core, "_reader", lambda _, r: Reader(r.metrics, [r.report], 2))
    result = core.result_out(session, ws, row, start_mean=900)
    assert result["feasible"] is True
    assert [d["value"] for d in result["decisions"]] == [1200, 2400]
    assert result["metrics"][metric]["mean"] == result["objective"]["mean"] == 1800
    assert result["objective"]["gain"] == 1


@pytest.mark.parametrize(("name", "minimum", "expected"), [
    ("output_tpm", 5000, 6000), ("output_tpm:operating", 5000, 6000),
    ("ttft_ms@p50", 800, 890), ("concurrency", 4, 8),
])
def test_old_sweep_limits_check_each_candidate_before_selection(name, minimum, expected):
    raw, report = grid()
    raw[f"{SWEEP}.c2.total_tps_mean"] = 200
    limit = f"{SWEEP}/{name}"
    v = judge(f"{SWEEP}/output_token_rate", raw, [report],
              redlines=[{"metric": limit, "op": ">=", "value": minimum}])
    assert v["status"] == "qualified" and v["value"] == 100
    assert v["selected"][SWEEP]["concurrency"] == 8
    assert v["checked"][limit] == expected
    assert v["rejected"][SWEEP][0]["level"] == 2
    assert limit not in v["metrics"]


def test_legacy_limit_preserves_missing_vs_failing_and_never_accepts_a_typo():
    raw, report = grid()
    metric = f"{SWEEP}/output_tpm"
    v = judge("total_tpm", raw, [report], metric_rules={metric: {"min": 6001}})
    assert v["status"] == "unqualified" and v["selected"] == {} and v["value"] is None
    for c in (2, 8):
        del raw[f"{SWEEP}.c{c}.output_tps_mean"]
    for key in (metric, f"{SWEEP}/total_tpmm", f"{SWEEP}/ttft_ms@p17"):
        v = judge("total_tpm", raw, [report], metric_rules={key: {"min": 0}})
        assert v["status"] == "insufficient_evidence" and not v["selected"]
        assert v["value"] is None and key not in v["metrics"]


def test_structured_constraint_uses_point_units_and_respects_unavailable_output():
    points = [
        {"id": c, "axes": {"concurrency": c}, "phase": "measure", "status": "completed",
         "readings": [
             {"id": "total_token_rate", "value": 200 if c == 2 else 150},
             {"id": "output_token_rate", "value": rate},
             {"id": "ttft", "stat": "p50", "value": 100},
             {"id": "output_token_rate_per_slot", "value": 15},
         ]}
        for c, rate in ((2, 30), (8, 120))
    ]
    report = {"module": SWEEP, "params": {"search_mode": "grid", "slo_ttft_percentile": "p50"},
              "measurement": {"version": 1, "points": points}}
    rules = {f"{SWEEP}/output_tpm": {"min": 6000}, f"{SWEEP}/output_token_rate": {"min": 100}}
    v = judge("output_tpm", {}, [report], metric_rules=rules)
    assert v["selected"][SWEEP]["concurrency"] == 8 and v["status"] == "qualified"
    assert v["checked"][f"{SWEEP}/output_token_rate"] == 120
    assert v["checked"][f"{SWEEP}/output_tpm"] == v["value"] == 7200
    points[1]["readings"][1].update(value=None, reason="collection_failed")
    v = judge("output_tpm", {}, [report], metric_rules={f"{SWEEP}/output_tpm": {"min": 6000}})
    assert not v["selected"] and v["value"] is None
    assert v["rejected"][SWEEP][1]["limits"][f"{SWEEP}/output_tpm"] == "was not reported"
    points[0]["readings"][1].update(value=None, reason="collection_failed")
    v = judge("output_tpm", {}, [report], metric_rules={f"{SWEEP}/output_tpm": {"min": 6000}})
    assert v["status"] == "insufficient_evidence" and v["value"] is None
    assert not v["selected"]
