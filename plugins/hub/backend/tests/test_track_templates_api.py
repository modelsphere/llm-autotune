# ruff: noqa: F811 — `stack` is the shared fixture, imported so pytest finds it
"""Track templates live in the database: seeded from the deprecated files,
created and edited from the Hub's Templates tab, flagged listed / default,
and a track's benchmark is made from them. A save is refused when no track
could be created from it."""

import pytest
import yaml

from autotune_hub.api import templates as templates_api
from autotune_hub.templates import SEED_DEFAULT, seed_names, seed_templates
from tests.test_baseline_tracks_api import (  # noqa: F401 — the fixture
    FakeBinder,
    _open_track,
    stack,
)

SWEEP_PARAMS = {
    "search_mode", "concurrencies", "input_tokens", "output_tokens", "max_seconds",
    "request_timeout", "warmup_seconds", "slo_min_request_output_tps", "slo_max_ttft_ms",
    "slo_ttft_percentile", "slo_max_ttft_p99_ms", "search_max_concurrency", "probe_seconds",
    "max_total_seconds", "requests_per_concurrency", "probe_requests_per_concurrency",
    "bisect_by_total_tps", "warmup_fraction", "cooldown_fraction", "probe_warmup_fraction",
    "probe_cooldown_fraction", "level_settle_seconds", "level_drain_max_seconds",
    "search_granularity", "report_level", "fixed_level", "processor_path", "dataset_path",
}


class SchemaBinder(FakeBinder):
    """LLMBench's live module schemas: the sweep's params, nothing else known."""

    def module_param_names(self, module_name):
        return SWEEP_PARAMS if module_name == "perf_guidellm_sweep" else None


@pytest.fixture(autouse=True)
def _schemas(monkeypatch):
    monkeypatch.setattr(templates_api, "BenchmarkBinder", SchemaBinder)


def _sweep_yaml(**params) -> str:
    return yaml.safe_dump({
        "name": "My sweep", "slug": "my-sweep", "description": "", "status": "active",
        "modules": [{
            "module_name": "perf_guidellm_sweep", "weight": 1.0, "order_index": 0,
            "params": {
                "search_mode": "auto", "concurrencies": None, "input_tokens": 8000,
                "output_tokens": 500, "slo_max_ttft_ms": 60000,
                "slo_min_request_output_tps": 10, "request_timeout": 600,
                "probe_seconds": 900, "max_seconds": 1800, "max_total_seconds": 21600,
                "requests_per_concurrency": 20, "probe_requests_per_concurrency": 10,
                "bisect_by_total_tps": True, **params,
            },
            "metric_configs": [{"key": "uptime", "role": "redline", "min_val": 0.99}],
        }],
    }, sort_keys=False)


async def test_a_saved_template_is_listed_with_its_sweep_knobs_and_a_track_uses_it(stack):
    http, _, as_user = stack
    denied = await http.put("/api/baseline-hub/track-templates/my-sweep",
                            json={"yaml": _sweep_yaml()}, headers=as_user)
    assert denied.status_code == 403

    r = await http.put("/api/baseline-hub/track-templates/my-sweep",
                       json={"yaml": _sweep_yaml()})
    assert r.status_code == 200, r.text
    saved = r.json()
    assert saved["listed"] is True and saved["default"] is False
    assert saved["updated_by"] == "admin"
    (mod,) = saved["template"]["modules"]
    assert mod["search_mode"] == "auto" and mod["concurrencies"] == ""
    assert mod["knobs"]["request_timeout"] == 600
    assert mod["knobs"]["probe_requests_per_concurrency"] == 10
    assert mod["knobs"]["bisect_by_total_tps"] is True

    listed = (await http.get("/api/baseline-hub/track-templates", headers=as_user)).json()
    assert any(t["name"] == "my-sweep" for t in listed)

    track = await _open_track(http, template="my-sweep")
    assert track["status"] == "open"
    (_, _, created) = FakeBinder.created[-1]
    assert "input_tokens: 8000" in created and "bisect_by_total_tps: true" in created
    detail = (await http.get("/api/baseline-hub/track-templates/my-sweep")).json()
    assert detail["used_by"] == ["qwen-a100"]

    # A track that is not retired keeps a template with no file from going.
    r = await http.delete("/api/baseline-hub/track-templates/my-sweep")
    assert r.status_code == 409 and "qwen-a100" in r.text


async def test_the_seeded_templates_are_in_the_database_with_their_flags(stack):
    http, _, as_user = stack
    everything = (await http.get("/api/baseline-hub/track-templates?all=true")).json()
    assert [t["name"] for t in everything] == seed_names()
    assert [t["name"] for t in everything if t["default"]] == [SEED_DEFAULT]
    offered = (await http.get("/api/baseline-hub/track-templates", headers=as_user)).json()
    assert {t["name"] for t in everything} - {t["name"] for t in offered} == {
        "sweep8k-backfill-v1", "sweep8k-replay-backfill-v1"}
    # A shipped template is an ordinary row: edited in place…
    shipped = next(r["yaml"] for r in seed_templates() if r["name"] == "sweep-v1")
    edited = shipped.replace("search_max_concurrency: 64", "search_max_concurrency: 128", 1)
    r = await http.put("/api/baseline-hub/track-templates/sweep-v1", json={"yaml": edited})
    assert r.status_code == 200, r.text
    assert r.json()["template"]["modules"][0]["max_concurrency"] == 128
    # …and deleted like any other.
    assert (await http.delete("/api/baseline-hub/track-templates/sweep-v1")).status_code == 204
    assert (await http.get("/api/baseline-hub/track-templates/sweep-v1")).status_code == 404


async def test_one_default_listed_and_a_create_naming_none_uses_it(stack):
    http, _, _ = stack
    await http.put("/api/baseline-hub/track-templates/my-sweep", json={"yaml": _sweep_yaml()})
    # The default is never unlisted, never deleted, never simply switched off.
    assert (await http.patch(f"/api/baseline-hub/track-templates/{SEED_DEFAULT}",
                             json={"listed": False})).status_code == 422
    assert (await http.patch(f"/api/baseline-hub/track-templates/{SEED_DEFAULT}",
                             json={"default": False})).status_code == 422
    assert (await http.delete(f"/api/baseline-hub/track-templates/{SEED_DEFAULT}")
            ).status_code == 409

    r = await http.patch("/api/baseline-hub/track-templates/my-sweep", json={"default": True})
    assert r.status_code == 200 and r.json()["default"] is True
    everything = (await http.get("/api/baseline-hub/track-templates?all=true")).json()
    assert [t["name"] for t in everything if t["default"]] == ["my-sweep"]
    defaults = (await http.get("/api/baseline-hub/track-defaults")).json()
    assert defaults["template"] == "my-sweep"

    track = await _open_track(http, template="")
    assert track["template"] == "my-sweep"
    (_, _, created) = FakeBinder.created[-1]
    assert "input_tokens: 8000" in created

    # Unlisting hides a template from the form but keeps it resolvable.
    r = await http.patch("/api/baseline-hub/track-templates/sweep-v1", json={"listed": False})
    assert r.status_code == 200 and r.json()["listed"] is False
    offered = (await http.get("/api/baseline-hub/track-templates")).json()
    assert "sweep-v1" not in [t["name"] for t in offered]


async def test_a_save_is_refused_for_what_no_track_could_use(stack):
    http, _, _ = stack
    put = lambda text, name="x": http.put(  # noqa: E731
        f"/api/baseline-hub/track-templates/{name}", json={"yaml": text})

    r = await put("modules: [")
    assert r.status_code == 422 and "not valid YAML" in r.text
    r = await put("name: x\n")
    assert r.status_code == 422 and "modules" in r.text
    no_gate = _sweep_yaml().replace("slo_max_ttft_ms", "zz").replace(
        "slo_min_request_output_tps", "yy")
    r = await put(no_gate)
    assert r.status_code == 422 and "gate" in r.text
    # LLMBench would ignore a misspelt param in silence; the save refuses it.
    r = await put(_sweep_yaml(probe_requests_per_concurency=5))
    assert r.status_code == 422 and "probe_requests_per_concurency" in r.text
    r = await put(_sweep_yaml(), name="Bad Name")
    assert r.status_code == 422


async def test_check_previews_without_saving_and_warns_instead_of_refusing(stack):
    http, _, _ = stack
    r = await http.post("/api/baseline-hub/track-templates/check?name=draft",
                        json={"yaml": _sweep_yaml(typo_param=1)})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and "typo_param" in body["warnings"][0]
    assert body["template"]["modules"][0]["knobs"]["max_total_seconds"] == 21600

    r = await http.post("/api/baseline-hub/track-templates/check", json={"yaml": "x: ["})
    assert r.json()["ok"] is False and "YAML" in r.json()["error"]
    assert (await http.get("/api/baseline-hub/track-templates/draft")).status_code == 404


def test_every_shipped_template_would_pass_a_save():
    from autotune_hub.templates import check_template, seed_template

    for name in seed_names():
        check_template(seed_template(name))


# --- sync a track's params from a template ------------------------------------

def _sync_template(**sweep) -> str:
    """Shaped like FakeBinder.doc (the track's live benchmark): same modules,
    same metrics — only params differ."""
    return yaml.safe_dump({
        "name": "T", "slug": "t", "description": "", "status": "active",
        "modules": [
            {"module_name": "perf_guidellm_sweep", "weight": 1.0, "order_index": 0,
             "params": {"input_tokens": 50000, "requests_per_concurrency": 10,
                        "slo_max_ttft_ms": 1, "search_mode": "auto", **sweep},
             "metric_configs": [{"key": "output_tps", "role": "score"}]},
            {"module_name": "opencompass", "weight": 0.0, "order_index": 1,
             "params": {"sample_cap_gpqa": 100, "avg_k_gpqa": 1, "force_temperature": True},
             "metric_configs": [{"key": "gpqa_diamond", "role": "redline", "min_val": 0.6}]},
        ],
    }, sort_keys=False)


async def test_sync_brings_a_track_to_its_template_through_the_params_editor(stack):
    http, _, _ = stack
    r = await http.put("/api/baseline-hub/track-templates/sync-me", json={
        "yaml": _sync_template(concurrencies=None, requests_per_concurrency=20)})
    assert r.status_code == 200, r.text
    await _open_track(http, template="sync-me")

    r = await http.post("/api/baseline-hub/tracks/qwen-a100/template-sync", json={})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["template"] == "sync-me"
    # Only params, and not the gate's: the template's slo_max_ttft_ms is the
    # track's gate after the fill, not a param to sync.
    assert body["params"] == {
        "perf_guidellm_sweep.requests_per_concurrency": 20,
        "perf_guidellm_sweep.search_mode": "auto",
        "perf_guidellm_sweep.concurrencies": None,
    }
    risk = {r["key"]: r["kind"] for r in body["risk"]}
    assert risk["perf_guidellm_sweep.requests_per_concurrency"] == "measures"
    assert risk["perf_guidellm_sweep.search_mode"] == "measures"
    assert risk["perf_guidellm_sweep.concurrencies"] == "inert"
    # Same metrics, same floors, same weights: nothing the sync leaves behind.
    assert body["notes"] == []

    # The two documents are what the params editor applies — same rollout.
    r = await http.post("/api/baseline-hub/params-rollout", json={
        "base_yaml": body["base_yaml"], "yaml": body["yaml"], "tracks": ["qwen-a100"],
        "dry_run": True})
    assert r.status_code == 200, r.text
    preview = r.json()
    assert preview["params"] == body["params"]
    assert {x["kind"] for x in preview["risk"]} == {"measures", "inert"}
    assert preview["measured_rows"] == 0


async def test_sync_refuses_a_template_of_another_shape(stack):
    http, _, _ = stack
    await http.put("/api/baseline-hub/track-templates/sync-me",
                   json={"yaml": _sync_template()})
    await _open_track(http, template="sync-me")
    other = _sweep_yaml()   # one module, not the benchmark's two
    await http.put("/api/baseline-hub/track-templates/other", json={"yaml": other})
    r = await http.post("/api/baseline-hub/tracks/qwen-a100/template-sync",
                        json={"template": "other"})
    assert r.status_code == 422 and "only replacing the benchmark" in r.text


def test_classify_params_kinds():
    from autotune_hub.templates import classify_param

    doc = yaml.safe_load(_sync_template())
    kind = lambda k: classify_param(doc, k)["kind"]  # noqa: E731
    assert kind("perf_guidellm_sweep.concurrencies") == "inert"     # auto mode
    assert kind("perf_guidellm_sweep.max_total_seconds") == "cap"
    assert kind("perf_guidellm_sweep.bisect_by_total_tps") == "measures"
    assert kind("opencompass.sample_cap_gpqa") == "measures"
    assert kind("opencompass.something_new") == "measures"           # unknown = cautious


def test_sync_keeps_the_tracks_own_floor_and_params_and_says_so():
    from autotune_hub.templates import Gate, template_sync

    current = yaml.safe_load(_sync_template(probe_seconds=900))
    current["modules"][1]["metric_configs"][0]["min_val"] = 0.85   # a confirmed floor
    template = yaml.safe_load(_sync_template())
    params, notes = template_sync(current, template, Gate(8000))
    assert params == {}
    assert any("gpqa_diamond" in n and "kept" in n for n in notes)
    assert any("probe_seconds" in n and "kept" in n for n in notes)


async def test_template_ranking_is_a_hub_default_and_can_be_overridden(stack):
    http, _, _ = stack
    metric = "perf_guidellm_sweep.uptime"
    text = f"ranking_metric: {metric}\n" + _sweep_yaml()
    root = "/api/baseline-hub"
    saved = await http.put(f"{root}/track-templates/ranked", json={"yaml": text, "default": True})
    assert saved.status_code == 200, saved.text
    assert saved.json()["template"]["ranking_metric"] == metric
    assert (await http.get(f"{root}/track-defaults")).json()["ranking_metric"] == metric
    track = await _open_track(http, template="ranked")
    assert track["ranking_metric"] == metric
    assert "ranking_metric" not in yaml.safe_load(FakeBinder.created[-1][2])
    override = "perf_guidellm_sweep.total_tpm_card_norm"
    manual = await _open_track(http, slug="manual", template="ranked", ranking_metric=override)
    assert manual["ranking_metric"] == override


@pytest.mark.parametrize("metric", ["foo", "missing.uptime", "[]", "null", "x" * 129])
async def test_template_rejects_invalid_ranking(stack, metric):
    http, _, _ = stack
    text = f"ranking_metric: {metric}\n" + _sweep_yaml()
    r = await http.put("/api/baseline-hub/track-templates/bad-ranking", json={"yaml": text})
    assert r.status_code == 422 and "ranking_metric" in r.text
