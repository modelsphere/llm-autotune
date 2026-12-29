from autotune_hub.templates import seed_names, seed_template, summarize_doc


def test_legacy_templates_keep_eight_card_ranking_keys():
    names = set(seed_names())
    bfcl = {"bfcl-v4-tool-use-v1", "bfcl-v4-multi-turn-long-context-v1"}
    sweep = {"ascend-test", "ascend-test-2", "guidellm-simple", "sweep-bfcl-v1",
             "sweep-quality-v1", "sweep-replay-bfcl-v1", "sweep-replay-quality-v1",
             "sweep-v1", "sweep8k-backfill-v1", "sweep8k-replay-backfill-v1", "sweeps-quality-v1"}
    assert bfcl | sweep <= names
    for name in sorted(bfcl | sweep):
        template = summarize_doc(name, seed_template(name))
        module = "bfcl_v4" if name in bfcl else "perf_guidellm_sweep"
        assert template["ranking_metric"] == f"{module}.total_tpm_card_norm"
