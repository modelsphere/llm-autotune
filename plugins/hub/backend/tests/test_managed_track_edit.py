"""A module's task set controls which measurements survive a Track edit."""

import json
from copy import deepcopy
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from llm_metric_schema import MetricCatalog, registry

from autotune_hub.api import tracks
from autotune_hub.models import BaselineTrack
from autotune_hub.templates import seed_template
from tests.test_baseline_tracks_api import _open_track, stack  # noqa: F401
from tests.test_track_binding import FakeLLMBench, binder_over

TOOL_USE = "bfcl-v4-tool-use-v1"
LONG_CONTEXT = "bfcl-v4-multi-turn-long-context-v1"


class TaskBench(FakeLLMBench):
    preview_digest = "a" * 64
    drop_at_seal = False

    def catalog(self, modules, sealed=False):
        instances = []
        for index, module in enumerate(modules, 1):
            task = (module.get("params_json") or module.get("params"))["task_set"]
            if sealed and self.drop_at_seal and index == 2:
                task = LONG_CONTEXT
            category = "parallel" if task == TOOL_USE else "multi_turn_long_context"
            instances.append({
                "instance": "bfcl_v4" if index == 1 else "bfcl_v4#2",
                "module_name": "bfcl_v4", "benchmark_module_id": index if sealed else None,
                "axes": {"case_concurrency": "integer"},
                "capabilities": [
                    {"id": "total_token_rate"}, {"id": "accuracy"},
                    {"id": "accuracy", "dimensions": {"task": [category]}},
                ],
            })
        return MetricCatalog(
            definitions=[registry()[k] for k in ("accuracy", "total_token_rate")],
            instances=instances,
        )

    def __call__(self, request):
        path = request.url.path
        if path.endswith("/metric-preview"):
            catalog = self.catalog(json.loads(request.content)["modules"])
            return httpx.Response(200, json={
                "measurement_only": True, "preview_digest": self.preview_digest,
                "metric_catalog": catalog.model_dump(mode="json"),
            })
        response = super().__call__(request)
        if path.endswith("/export"):
            doc = yaml.safe_load(response.text)
            return httpx.Response(200, text=yaml.safe_dump({**doc, "measurement_only": True}))
        if path.endswith("/import") and response.status_code == 201:
            bench = self.benchmarks[response.json()["slug"]]
            bench.update(measurement_only=True, config_hash=str(bench["id"]))
            return httpx.Response(201, json=bench)
        if path.endswith("/seal"):
            assert request.url.params["expected_preview_digest"] == self.preview_digest
            bench = self.benchmarks[response.json()["slug"]]
            modules = bench["export_modules"]
            catalog = self.catalog(modules, sealed=True)
            bench.update(
                modules=[dict(m, id=i) for i, m in enumerate(modules, 1)],
                metric_catalog=catalog.model_dump(mode="json"),
                metric_catalog_digest=catalog.digest(),
            )
            return httpx.Response(200, json=bench)
        return response


@pytest.mark.parametrize("use", ["quality_floor", "metric_rule", "ranking"])
async def test_managed_edits_preserve_required_metrics_per_instance(
    stack, monkeypatch, use,  # noqa: F811
):
    http, factory, _ = stack
    fake = TaskBench(module_params=("task_set", "concurrency"))
    binder = binder_over(fake)
    monkeypatch.setattr(binder, "get", fake.benchmarks.get)
    monkeypatch.setattr(tracks, "BenchmarkBinder", lambda: binder)
    doc = seed_template(TOOL_USE)
    doc["modules"].append(dict(deepcopy(doc["modules"][0]), order_index=2))
    templates = {TOOL_USE: yaml.safe_dump(doc)}
    monkeypatch.setattr(tracks, "saved_templates", AsyncMock(return_value=templates))
    created = await _open_track(http, template=TOOL_USE, ranking_metric="bfcl_v4.total_tpm")
    assert created["status"] == "open"
    url = "/api/v1/hub/tracks/qwen-a100"
    key = "bfcl_v4#2.accuracy_parallel"
    floors = {key: 0.7} if use == "quality_floor" else {}
    if floors:
        current = await http.post(url + "/redlines", json={"floors": floors})
    elif use == "metric_rule":
        current = await http.patch(url, json={
            "metric_rules": {key: {"category": "quality", "min": 0.7}},
        })
    else:
        current = await http.patch(url, json={"ranking_metric": key})
    assert current.status_code == 200, current.text

    preview = url + "/changes/preview"
    apply = url + "/changes/apply"
    bad = {"params": {"params": {"bfcl_v4#2.task_set": LONG_CONTEXT}}}
    refused = await http.post(preview, json=bad)
    assert refused.status_code == 422 and key in refused.text

    # Changing the other instance preserves the requirement. A stale preview still fails.
    edit = {"params": {"params": {"bfcl_v4.task_set": LONG_CONTEXT}}}
    plan = (await http.post(preview, json=edit)).json()
    assert plan["fresh_measurement"]
    fake.preview_digest = "b" * 64
    stale = await http.post(apply, json={**edit, "preview_id": plan["preview_id"]})
    assert stale.status_code == 409 and len(fake.benchmarks) == 1
    plan = (await http.post(preview, json=edit)).json()
    updated = await http.post(apply, json={**edit, "preview_id": plan["preview_id"]})
    assert updated.status_code == 200, updated.text
    saved = updated.json()["track"]
    assert saved["measurement_batch"] == 1 and saved["quality_floors"] == floors
    assert saved["ranking_metric"] == current.json()["ranking_metric"]
    assert saved["metric_rules"] == current.json()["metric_rules"]

    # Even a consistent receipt for the wrong capability set cannot replace the live Track.
    edit = {"params": {"params": {"bfcl_v4#2.concurrency": 4}}}
    plan = (await http.post(preview, json=edit)).json()
    fake.drop_at_seal = True
    rejected = await http.post(apply, json={**edit, "preview_id": plan["preview_id"]})
    assert rejected.status_code == 502 and key in rejected.text
    async with factory() as db:
        track = await db.get(BaselineTrack, created["id"])
        assert track.current_revision_id == saved["current_revision_id"]
        assert track.measurement_batch == 1 and track.quality_floors == floors


async def test_replacement_rejects_missing_rank_metric_before_import(
    stack, monkeypatch,  # noqa: F811
):
    http, factory, _ = stack
    fake = TaskBench(module_params=("task_set", "concurrency"))
    binder = binder_over(fake)
    monkeypatch.setattr(binder, "get", fake.benchmarks.get)
    monkeypatch.setattr(tracks, "BenchmarkBinder", lambda: binder)
    created = await _open_track(http, template=TOOL_USE, ranking_metric="bfcl_v4.total_tpm")
    key = "bfcl_v4.accuracy_parallel"
    doc = seed_template(TOOL_USE)
    doc["ranking_metric"] = key
    doc["modules"][0]["params"]["task_set"] = LONG_CONTEXT
    monkeypatch.setattr(
        tracks, "saved_templates", AsyncMock(return_value={TOOL_USE: yaml.safe_dump(doc)})
    )
    payload = {"benchmark": {"mode": "create", "template": TOOL_USE}}
    preview = "/api/v1/hub/tracks/qwen-a100/changes/preview"
    refused = await http.post(preview, json=payload)
    assert refused.status_code == 422 and key in refused.text, refused.text

    fake.preview_digest = ""  # Invalid upstream evidence is still a gateway error.
    unavailable = await http.post(preview, json=payload)
    assert unavailable.status_code == 502, unavailable.text
    assert len(fake.benchmarks) == 1
    async with factory() as db:
        track = await db.get(BaselineTrack, created["id"])
        assert track.current_revision_id == created["current_revision_id"]
