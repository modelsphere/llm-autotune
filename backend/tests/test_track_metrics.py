from copy import deepcopy

import pytest

from app.evaluation.track_metrics import only_metric_rejection, target_verdict
from app.measures import Reader


def test_mixed_track_reselects_one_consistent_point_and_keeps_instances_separate():
    metrics = {
        "bfcl_v4.c1.valid": 1,
        "bfcl_v4.c1.accuracy": 0.95,
        "bfcl_v4.c1.total_tpm": 1000,
        "bfcl_v4.c4.valid": 1,
        "bfcl_v4.c4.accuracy": 0.8,
        "bfcl_v4.c4.total_tpm": 4000,
        "bfcl_v4#2.accuracy": 0.92,
        "opencompass.gpqa_diamond": 78,
        "perf_guidellm_sweep#2.ttft_p50_ms": 210,
        "perf_guidellm_sweep.total_tpm": 500,
    }
    reports = [{"module": "bfcl_v4", "status": "done", "passed": True, "bounds": []}]
    before = deepcopy((metrics, reports))
    doc = {
        "objective": {"metric": "bfcl_v4.total_tpm_card_norm"},
        "quality": [
            {"task": "bfcl_v4#2.accuracy", "floor": 0.9},
            {"task": "opencompass.gpqa_diamond", "floor": 0.75},
        ],
        "metric_rules": {"perf_guidellm_sweep#2.ttft_p50_ms": {"max": 210}},
    }
    reader = Reader(metrics, reports, 8)
    for floor, concurrency in ((0.8, 4), (0.9, 1), (0.8, 4)):
        doc["metric_rules"]["bfcl_v4.accuracy"] = {"min": floor}
        v = target_verdict(doc, reader)
        assert v["failures"] == {} and v["value"] == concurrency * 1000
        assert v["metrics"]["bfcl_v4.reported_concurrency"] == concurrency
        assert v["metrics"]["bfcl_v4.accuracy"] == metrics[f"bfcl_v4.c{concurrency}.accuracy"]
        assert (metrics, reports) == before
    doc["metric_rules"]["bfcl_v4.total_tpm_card_norm"] = {"max": 2000}
    assert target_verdict(doc, reader)["value"] == 1000
    doc["objective"]["metric"] = "perf_guidellm_sweep.total_tpm"
    assert target_verdict(doc, reader)["value"] == 500
    metrics.pop("bfcl_v4#2.accuracy")
    assert target_verdict(doc, reader)["missing"] == ["bfcl_v4#2.accuracy"]


@pytest.mark.parametrize("status", ["done", "canceled", "failed"])
def test_only_threshold_rejections_can_be_reconsidered(status):
    report = {
        "module": "opencompass",
        "status": status,
        "passed": False,
        "bounds": [
            {"role": "redline", "metric": "gpqa", "actual": 0.7, "min": 0.8, "ok": False},
        ],
    }
    reader = Reader({"opencompass.gpqa": 0.7}, [report])
    doc = {
        "objective": {"metric": "opencompass.gpqa"},
        "quality": [{"task": "opencompass.gpqa", "floor": 0.6}],
    }
    assert only_metric_rejection(doc, reader) is (status == "done")
    assert bool(target_verdict(doc, reader)["failures"]) is (status != "done")
    report["error"] = "service crashed"
    assert not only_metric_rejection(doc, reader)


def test_missing_scan_history_is_not_a_single_point():
    doc = {
        "objective": {"metric": "bfcl_v4.total_tpm_card_norm"},
        "metric_rules": {
            "bfcl_v4.total_tpm_card_norm": {"min": 1000},
            "bfcl_v4.accuracy": {"min": 0.7},
        },
    }
    metrics = {"bfcl_v4.total_tpm": 500, "bfcl_v4.accuracy": 0.85}
    scalar = target_verdict(doc, Reader(metrics, [], 4))
    assert scalar["value"] == 1000 and scalar["failures"] == {}
    metrics["bfcl_v4.sweep_points_completed"] = 3
    incomplete = target_verdict(doc, Reader(metrics, [], 4))
    assert incomplete["missing"] == ["bfcl_v4.levels"] and incomplete["failures"]
