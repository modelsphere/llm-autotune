"""The judgement and the archival measures view can refer to different levels."""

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
    assert Reader(raw, [report], 2).get("output_tpm") == 6000


def test_missing_target_cannot_borrow_a_different_level_or_an_archived_scalar():
    raw, report = grid()
    raw["output_tpm"] = 777
    del raw[f"{SWEEP}.c2.output_tps_mean"]
    for key in ("output_tpm", f"{SWEEP}/output_tpm", f"{SWEEP}/output_token_rate"):
        v = judge(key, raw, [report])
        assert v["selected"][SWEEP]["concurrency"] == 2
        assert v["value"] is None and v["status"] == "insufficient_evidence"
        assert v["missing"] == [key]


def test_all_slo_failures_and_unversioned_diagnostics_keep_their_old_meaning():
    raw, report = grid()
    report["params"].update(slo_max_ttft_ms=50, slo_ttft_percentile="p50")
    for c in (2, 8):
        raw[f"{SWEEP}.c{c}.meets_slo"] = 0
    verdict = judge("output_tpm", raw, [report])
    assert verdict["selected"] == {} and verdict["status"] == "unqualified"
    assert verdict["value"] is None
    assert Reader(raw, [report], 2).get("concurrency") == 2
    report["params"] = {}
    raw[f"{SWEEP}.c8.meets_slo"] = 1
    archived = judge("output_tpm", raw, [report])
    assert archived["selected"] == {} and archived["value"] == 6000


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
