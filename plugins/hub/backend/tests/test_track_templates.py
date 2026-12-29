"""Benchmark templates: LLMBench's own export YAML with the gate filled in.

The template is the file; the fill touches identity, the three SLO params of
every module that has them, the deprecated TTFT override (which would
silently win) and the TTFT redline at the gate's percentile — and nothing
else, so what LLMBench receives is what an admin would have exported.
"""

import copy

import pytest
import yaml

from autotune_hub.templates import (
    Gate,
    TemplateError,
    apply_floors,
    apply_params,
    fill,
    grid_report_levels,
    list_templates,
    load_template,
    seed_names,
    seed_template,
    seed_templates,
    summarize_doc,
    to_yaml,
)


def test_sweep_v1_ships_with_two_scenarios_that_take_the_gate():
    assert "sweep-v1" in seed_names()
    summary = next(t for t in list_templates(seed_templates()) if t["name"] == "sweep-v1")
    scenarios = [(m["key"], m["input_tokens"], m["output_tokens"]) for m in summary["modules"]]
    assert scenarios == [
        ("perf_guidellm_sweep", 50000, 1500), ("perf_guidellm_sweep#2", 40000, 300),
    ]
    assert all(m["kind"] == "sweep" and m["takes_gate"] for m in summary["modules"])
    assert all(m["search_mode"] == "auto" for m in summary["modules"])
    assert [m["max_concurrency"] for m in summary["modules"]] == [64, 64]


def test_guidellm_simple_is_one_fixed_level_for_a_quick_dev_check():
    (mod,) = seed_template("guidellm-simple")["modules"]
    p = mod["params"]
    assert (p["input_tokens"], p["output_tokens"]) == (50000, 1500)
    assert (p["search_mode"], p["concurrencies"]) == ("grid", "4")
    assert (p["report_level"], p["fixed_level"]) == ("fixed", 4)


def test_fill_writes_identity_and_gate_and_nothing_else():
    template = seed_template("sweep-v1")
    before = copy.deepcopy(template)
    # The reliability floor is the template's to set and a gate change must not
    # move it — so it is read from the file, not written down here. (It has
    # already been 0.9, 1.0 and 0.99; the assertion is about what `fill` does
    # to it, which is nothing.)
    shipped_uptime = next(
        mc["min_val"] for mc in template["modules"][0]["metric_configs"]
        if mc["key"] == "uptime"
    )
    gate = Gate(ttft_ms=45000, ttft_percentile="p90", min_request_output_tps=20)
    doc, applied = fill(template, slug="bh-qwen-a100", name="N", description="D", gate=gate)

    assert template == before  # never mutates the loaded template
    assert (doc["slug"], doc["name"], doc["description"], doc["status"]) == (
        "bh-qwen-a100", "N", "D", "active",
    )
    for mod in doc["modules"]:
        p = mod["params"]
        assert p["slo_max_ttft_ms"] == 45000
        assert p["slo_ttft_percentile"] == "p90"
        assert p["slo_min_request_output_tps"] == 20
        assert p["slo_max_ttft_p99_ms"] is None
        # template constants stay exactly as exported
        assert p["probe_seconds"] == 900 and p["max_seconds"] == 300
        redlines = {mc["key"]: mc for mc in mod["metric_configs"] if mc["role"] == "redline"}
        # Exactly the gate, plus uptime — nothing else judges an entry.
        assert set(redlines) == {"ttft_p90_ms", "request_output_tps", "uptime"}
        assert redlines["ttft_p90_ms"]["max_val"] == 45000
        assert redlines["request_output_tps"]["min_val"] == 20
        assert redlines["uptime"]["min_val"] == shipped_uptime
    assert sum("gate params" in a for a in applied) == 2

    # The YAML round-trips through the same loader LLMBench's import uses.
    assert yaml.safe_load(to_yaml(doc)) == doc


def test_fill_mirrors_the_gate_into_the_redline_at_its_percentile():
    doc, applied = fill(
        seed_template("sweep-v1"), slug="s", name="n", description="d",
        gate=Gate(ttft_ms=30000, ttft_percentile="p50", min_request_output_tps=15),
    )
    for mod in doc["modules"]:
        redline = next(mc for mc in mod["metric_configs"] if mc["key"] == "ttft_p50_ms")
        assert redline["max_val"] == 30000
    assert any("redline ttft_p50_ms" in a for a in applied)


def test_only_the_gate_and_uptime_ever_judge_an_entry():
    """A sweep reports TTFT, TPOT and ITL at three percentiles each. Holding an
    entry to nine ceilings made "why did this fail" a table-reading exercise, so
    everything but the gate is demoted to display — measured and shown, never a
    verdict."""
    for template in ("sweep-v1", "sweep-quality-v1"):
        doc, _ = fill(
            seed_template(template), slug="s", name="n", description="d",
            gate=Gate(ttft_ms=8000, ttft_percentile="p50", min_request_output_tps=20),
        )
        for mod in doc["modules"]:
            if "slo_max_ttft_ms" not in (mod.get("params") or {}):
                continue  # a quality suite keeps its own redlines
            redlines = {mc["key"] for mc in mod["metric_configs"] if mc["role"] == "redline"}
            assert redlines == {"ttft_p50_ms", "request_output_tps", "uptime"}, template
            demoted = {mc["key"]: mc for mc in mod["metric_configs"]
                       if mc["key"] in ("tpot_p99_ms", "itl_p50_ms", "ttft_p99_ms")}
            for key, entry in demoted.items():
                assert entry["role"] == "display", key
                assert entry["min_val"] is None and entry["max_val"] is None, key


def test_a_quality_suite_keeps_its_own_redlines_through_a_gate_change():
    """The gate is a latency rule; a GPQA floor is not, and must survive it."""
    doc, _ = fill(
        seed_template("sweep-quality-v1"), slug="s", name="n", description="d",
        gate=Gate(ttft_ms=8000, ttft_percentile="p50", min_request_output_tps=20),
    )
    quality = next(m for m in doc["modules"] if m["module_name"] == "opencompass")
    redlines = {mc["key"]: mc for mc in quality["metric_configs"] if mc["role"] == "redline"}
    assert redlines, "the quality suite lost every redline"
    assert redlines["gpqa_diamond"]["min_val"] == 0.6


def test_fill_refuses_a_template_no_module_of_which_takes_the_gate():
    bare = {"name": "x", "slug": "x", "modules": [{"module_name": "m", "params": {"foo": 1}}]}
    with pytest.raises(TemplateError, match="takes the SLO gate"):
        fill(bare, slug="s", name="n", description="d", gate=Gate(1000))


def test_fill_clears_the_deprecated_ttft_override_that_would_win():
    doc = {"modules": [{"module_name": "m", "order_index": 0,
                        "params": {"slo_max_ttft_ms": 1, "slo_max_ttft_p99_ms": 5},
                        "metric_configs": []}]}
    filled, applied = fill(doc, slug="s", name="n", description="d", gate=Gate(2000))
    assert filled["modules"][0]["params"]["slo_max_ttft_p99_ms"] is None
    assert any("cleared deprecated" in a for a in applied)


def test_bad_names_and_bad_percentiles_are_refused():
    texts = {"sweep-v1": "modules: []"}
    with pytest.raises(TemplateError, match="bad template name"):
        load_template("../etc/passwd", texts)
    with pytest.raises(TemplateError, match="no benchmark template"):
        load_template("does-not-exist", texts)
    with pytest.raises(TemplateError, match="percentile"):
        fill(seed_template("sweep-v1"), slug="s", name="n", description="d",
             gate=Gate(1000, ttft_percentile="p95"))


def test_apply_floors_moves_or_promotes_exactly_the_named_metrics():
    """A floor confirmed from a baseline changes who passes, never what runs:
    the module's params and its other redlines are left as they were."""
    doc = seed_template("sweep-quality-v1")
    before = copy.deepcopy(doc)
    notes = apply_floors(doc, {
        "opencompass.gpqa_diamond": 0.874,   # an existing floor, moved
        "opencompass.ifeval": 0.75,          # display today, promoted
        "perf_guidellm_sweep.uptime": 1.0,   # the sweep's own bar, raised
    })
    assert notes == [
        "opencompass: redline gpqa_diamond >= 0.874",
        "opencompass: redline ifeval >= 0.75",
        "perf_guidellm_sweep: redline uptime >= 1",
    ]
    quality = next(m for m in doc["modules"] if m["module_name"] == "opencompass")
    by_key = {mc["key"]: mc for mc in quality["metric_configs"]}
    assert (by_key["gpqa_diamond"]["role"], by_key["gpqa_diamond"]["min_val"]) == ("redline", 0.874)
    assert (by_key["ifeval"]["role"], by_key["ifeval"]["min_val"]) == ("redline", 0.75)
    assert by_key["mmlu_pro"]["role"] == "display"
    sweep = next(m for m in doc["modules"] if m["module_name"] == "perf_guidellm_sweep")
    uptime = next(mc for mc in sweep["metric_configs"] if mc["key"] == "uptime")
    assert (uptime["role"], uptime["min_val"]) == ("redline", 1.0)
    # Params untouched, everywhere.
    assert [m["params"] for m in doc["modules"]] == [m["params"] for m in before["modules"]]
    # And the other redlines of the sweep are exactly as they were.
    kept = {mc["key"]: (mc["role"], mc.get("min_val"), mc.get("max_val"))
            for mc in sweep["metric_configs"] if mc["key"] != "uptime"}
    was = {mc["key"]: (mc["role"], mc.get("min_val"), mc.get("max_val"))
           for mc in before["modules"][0]["metric_configs"] if mc["key"] != "uptime"}
    assert kept == was


def test_apply_floors_addresses_a_repeated_module_by_its_instance_key():
    doc = seed_template("sweep-v1")  # two runs of perf_guidellm_sweep

    def up(m):
        return next(mc for mc in m["metric_configs"] if mc["key"] == "uptime")["min_val"]

    untouched = up(sorted(doc["modules"], key=lambda m: m["order_index"])[0])
    apply_floors(doc, {"perf_guidellm_sweep#2.uptime": 0.95})
    first, second = sorted(doc["modules"], key=lambda m: m["order_index"])

    # The floor lands on the SECOND run and only there; the first keeps
    # whatever the template ships, whatever that currently is.
    assert up(second) == 0.95 and up(first) == untouched


def test_apply_params_writes_what_the_module_carries_and_what_it_only_just_grew():
    """A knob LLMBench added after this benchmark was exported has no entry to
    move, so it is added — that is the whole point of the endpoint. Redlines
    and every other module are left alone.

    The starting values are taken from the file rather than written down here:
    this is the mechanism that MOVES those numbers, so pinning them would make
    every future move fail a test about something else.
    """
    doc = seed_template("sweep-quality-v1")
    sweep = next(m for m in doc["modules"] if m["module_name"] == "perf_guidellm_sweep")
    was = sweep["params"]["requests_per_concurrency"]
    del sweep["params"]["warmup_fraction"]  # a benchmark exported before the knob existed
    before = copy.deepcopy(doc)

    notes = apply_params(doc, {
        "perf_guidellm_sweep.requests_per_concurrency": 32,   # already there: moved
        "perf_guidellm_sweep.warmup_fraction": 0.1,           # absent: added
    })
    assert notes == [
        f"perf_guidellm_sweep: requests_per_concurrency = 32 (was {was!r})",
        "perf_guidellm_sweep: warmup_fraction = 0.1 (was '<unset>')",
    ]
    assert sweep["params"]["requests_per_concurrency"] == 32
    assert sweep["params"]["warmup_fraction"] == 0.1
    assert sweep["params"]["input_tokens"] == 50000  # nothing else moved
    assert sweep["metric_configs"] == before["modules"][0]["metric_configs"]
    quality = next(m for m in doc["modules"] if m["module_name"] == "opencompass")
    assert quality == next(m for m in before["modules"] if m["module_name"] == "opencompass")


def test_apply_params_will_not_smuggle_the_gate_in_as_a_loose_param():
    """The gate is mirrored on the track. Writing it from here would leave the
    board advertising a rule the benchmark no longer runs."""
    doc = seed_template("sweep-quality-v1")
    with pytest.raises(TemplateError, match="belongs to the track's gate"):
        apply_params(doc, {"perf_guidellm_sweep.slo_max_ttft_ms": 30000})
    with pytest.raises(TemplateError, match="no module 'nope'"):
        apply_params(doc, {"nope.warmup_fraction": 0.1})


def test_apply_floors_refuses_a_floor_that_would_bind_nothing():
    doc = seed_template("sweep-quality-v1")
    with pytest.raises(TemplateError, match="no module 'nope'"):
        apply_floors(doc, {"nope.gpqa_diamond": 0.5})
    with pytest.raises(TemplateError, match="does not report 'made_up'"):
        apply_floors(doc, {"opencompass.made_up": 0.5})


def test_a_floor_cannot_be_set_on_the_gate_s_own_redlines():
    """`apply_gate` writes the TTFT ceiling and the tok/s floor, and demotes
    every other redline on a gated module. A floor set on one of those from
    here would leave the track advertising an SLO its benchmark no longer runs
    — and would be wiped by the next gate change anyway."""
    doc = seed_template("sweep-quality-v1")
    for metric in ("ttft_p50_ms", "ttft_p99_ms", "request_output_tps"):
        with pytest.raises(TemplateError, match="gate"):
            apply_floors(copy.deepcopy(doc), {f"perf_guidellm_sweep.{metric}": 1})

    # uptime is NOT the gate's: apply_gate skips it on purpose, so the
    # reliability floor stays the track's to move. (It has already been 0.9,
    # 1.0 and 0.99 that way.)
    moved = apply_floors(doc, {"perf_guidellm_sweep.uptime": 0.995})
    assert moved == ["perf_guidellm_sweep: redline uptime >= 0.995"]


def test_sweep_replay_quality_gates_both_sweeps_and_leaves_the_replay_its_own_rules():
    template = seed_template("sweep-replay-quality-v1")
    doc, _ = fill(template, slug="t", name="t", description="d",
                  gate=Gate(ttft_ms=8000, ttft_percentile="p50", min_request_output_tps=15))
    sweep, sweep8k, replay, quality = sorted(doc["modules"], key=lambda m: m["order_index"])
    for mod in (sweep, sweep8k):
        assert mod["params"]["slo_max_ttft_ms"] == 8000
        assert mod["params"]["search_mode"] == "auto"
    assert (sweep["params"]["input_tokens"], sweep["params"]["output_tokens"]) == (50000, 1500)
    assert (sweep8k["params"]["input_tokens"], sweep8k["params"]["output_tokens"]) == (8000, 1000)
    # the replay is the template's, untouched by the gate — and carries no judge secret
    assert replay["module_name"] == "replay_tencent"
    assert replay == next(m for m in template["modules"] if m["module_name"] == "replay_tencent")
    assert replay["params"]["judge_enable"] is False
    assert replay["params"]["judge_api_key"] == ""
    assert quality["module_name"] == "opencompass"

    summary = next(t for t in list_templates(seed_templates())
                   if t["name"] == "sweep-replay-quality-v1")
    # What the new-track form draws: each test by its kind, not as a sweep.
    sweep_a, sweep_b, replay_s, quality_s = summary["modules"]
    assert [m["kind"] for m in summary["modules"]] == ["sweep", "sweep", "replay", "quality"]
    assert (sweep_b["input_tokens"], sweep_b["output_tokens"], sweep_b["max_concurrency"]) == (
        8000, 1000, 256)
    assert (replay_s["dataset"], replay_s["concurrency"], replay_s["max_samples"]) == (
        "qwen36-autotune-triggered", 8, 200)
    assert not replay_s["takes_gate"] and len(replay_s["limits"]) > 3
    assert quality_s["benchmarks"] == [{"name": "gpqa_diamond", "sample_cap": 0}]
    assert quality_s["limits"] == [{"metric": "gpqa_diamond", "min": 0.6, "max": None}]


def test_a_replay_reads_as_a_scenario_on_the_board_and_not_as_quality():
    from autotune_hub import board

    reports = [
        {"module": "replay_tencent", "module_name": "replay_tencent",
         "params": {"concurrency": 8}, "passed": False,
         "bounds": [{"metric": "uptime", "role": "redline", "min": 0.99, "actual": 0.9,
                     "ok": False}]},
        {"module": "opencompass", "module_name": "opencompass", "params": {}, "passed": True,
         "bounds": []},
    ]
    metrics = {
        "replay_tencent.total_tpm_card_norm": 900.0,
        "replay_tencent.output_tpm_card_norm": 100.0,
        "replay_tencent.output_tps_mean": 42.0,
        "replay_tencent.ttft_p50_ms": 800.0,
    }
    (s,) = board.scenarios_of(metrics, reports, "p50")
    assert (s["kind"], s["label"], s["concurrency"], s["request_output_tps"]) == (
        "replay", "replay", 8.0, 42.0)
    # The renderer cannot reconstruct a missing measurement from two summary cells.
    assert s["input_tpm_card_norm"] is None and s["ttft_ms"] == 800.0
    metrics["replay_tencent.input_tpm_card_norm"] = 800.0
    assert board.scenarios_of(metrics, reports, "p50")[0]["input_tpm_card_norm"] == 800.0
    assert s["meets_gate"] is None
    assert [q["key"] for q in board.quality_of(metrics, reports)] == ["opencompass"]


def test_timed_replay_ranks_before_bfcl_when_equivalent_tpm_is_reported():
    replay = {"module_name": "replay", "params": {"dataset_source": "fixed", "schedule": "timed"},
              "metric_configs": [{"key": "equivalent_tpm", "role": "display"}]}
    doc = {"modules": [replay, {"module_name": "bfcl_v4"}]}
    assert summarize_doc("compare", doc)["ranking_metric"] == "replay.equivalent_tpm"
    replay["metric_configs"] = []
    assert summarize_doc("compare", doc)["ranking_metric"] == "bfcl_v4.total_tpm_card_norm"


def test_grid_reporting_metadata_identifies_each_explicit_sweep_and_never_guesses():
    def sweep(**params):
        return {"module_name": "perf_guidellm_sweep", "params": params}

    doc = {"measurement_only": True, "modules": [
        sweep(search_mode="auto", report_level="slo_best"),
        sweep(search_mode="grid", report_level="peak"),
        sweep(search_mode="grid"),
        sweep(search_mode="grid", report_level="fixed", fixed_level=8),
        sweep(search_mode="grid", report_level="slo_best"),
        sweep(search_mode="grid", report_level=None),
        sweep(search_mode="grid", report_level="unknown"),
        sweep(concurrencies="4,8"),
        {"module_name": "bfcl_v4", "params": {"search_mode": "grid"}},
    ]}
    assert grid_report_levels(doc) == {
        "perf_guidellm_sweep#2": "peak",
        "perf_guidellm_sweep#3": "default",
        "perf_guidellm_sweep#4": "fixed",
        "perf_guidellm_sweep#5": "slo_best",
    }
    doc["measurement_only"] = False
    assert grid_report_levels(doc) == {}
