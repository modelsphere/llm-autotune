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
