from types import SimpleNamespace

from autotune_arena.sync import judge


def test_saved_snapshot_holds_original_metric_and_quality_floor():
    slot = SimpleNamespace(pinned_revision_id="v0", pinned_snapshot={
        "ranking_metric": "bfcl_v4.total_tpm_card_norm",
        "quality_floors": {"bfcl_v4.accuracy": 0.9},
    })
    run = SimpleNamespace(evidence={"cards": 4}, metrics={
        "bfcl_v4.c1.valid": 1, "bfcl_v4.c4.valid": 1,
        "bfcl_v4.c1.accuracy": 0.95, "bfcl_v4.c1.total_tpm": 800,
        "bfcl_v4.c4.accuracy": 0.8, "bfcl_v4.c4.total_tpm": 2000,
    })
    assert judge(run, slot)
    assert run.judged_objective == 1600
    assert run.scoring_revision_id == "v0"
    assert run.judgement["selected"] == {"bfcl_v4.reported_concurrency": 1}


def test_incomplete_legacy_slo_cannot_pass_a_rejudge():
    slot = SimpleNamespace(pinned_revision_id="v1", pinned_snapshot={
        "ranking_metric": "perf_guidellm_sweep.total_tpm_card_norm",
        "slo": {"ttft_ms": 500, "ttft_percentile": "p50", "min_request_output_tps": 20},
    })
    run = SimpleNamespace(evidence={}, metrics={
        "perf_guidellm_sweep.total_tpm_card_norm": 120,
    })
    assert not judge(run, slot)
    assert run.judgement["status"] == "insufficient_evidence"
    assert set(run.judgement["missing"]) == {"ttft_ms@p50", "request_output_tps"}


def test_managed_track_uses_only_instance_limits():
    slot = SimpleNamespace(pinned_revision_id="v2", pinned_snapshot={
        "ranking_metric": "bfcl_v4/total_token_rate",
        "slo": {"ttft_ms": 500},
        "required_instances": ["bfcl_v4"],
        "evaluation": {
            "benchmark": {"measurement_only": True},
            "metrics": {"bfcl_v4/accuracy": {"min": .8}},
        },
    })
    point = {
        "id": "c1", "axes": {"case_concurrency": 1}, "phase": "measure",
        "status": "completed", "readings": [
            {"id": "accuracy", "value": .9}, {"id": "total_token_rate", "value": 100},
        ],
    }
    report = {"module": "bfcl_v4", "measurement": {"version": 1, "points": [point]}}
    run = SimpleNamespace(evidence={"reports": [report]}, metrics={})
    assert judge(run, slot)
    assert set(run.judgement["limits"]) == {"bfcl_v4/accuracy"}
