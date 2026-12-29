"""The manual target and one-off job must agree with the same sealed capabilities."""

import pytest
from llm_metric_schema import MetricCatalog, registry
from sqlalchemy import select

from app.api.v1 import jobs
from app.db.models import Job, Target, TargetRevision
from app.evaluation.llmbench import LLMBenchClient
from tests.test_jobs import FakeLLMBench, _target_for_job, http  # noqa: F401

TARGET = {
    "model": {"hf_id": "qwen"}, "card_type": "H100", "benchmark": "managed",
    "objective": "bfcl_v4.total_tpm",
}


@pytest.fixture
def sealed(monkeypatch):
    catalog = MetricCatalog.model_validate({
        "definitions": [
            registry()["total_token_rate"], registry()["accuracy"], registry()["ttft"],
            dict(id="opencompass.avg_at_k", name="Accuracy", category="quality", unit="ratio",
                 type="float", direction="higher", description="Task accuracy.",
                 dimensions={"task": "string"}),
        ],
        "instances": [
            dict(instance="bfcl_v4", module_name="bfcl_v4", benchmark_module_id=7,
                 capabilities=[dict(id="total_token_rate"), dict(id="accuracy"),
                               dict(id="ttft", statistics=["p99"])]),
            dict(instance="perf_guidellm_sweep", module_name="perf_guidellm_sweep",
                 benchmark_module_id=8, capabilities=[dict(id="total_token_rate")]),
            dict(instance="opencompass", module_name="opencompass", benchmark_module_id=9,
                 capabilities=[dict(id="opencompass.avg_at_k",
                                    dimensions={"task": ["gpqa_diamond", "custom_next"]})]),
            dict(instance="replay", module_name="replay", benchmark_module_id=10, capabilities=[
                dict(id="total_token_rate", dimensions={"window": ["steady", "full_run"]})]),
        ],
    })
    held = dict(
        id=89, slug="managed", config_hash="1234", sealed_digest="a" * 64,
        is_locked=True, measurement_only=True, metric_catalog=catalog.model_dump(mode="json"),
        metric_catalog_digest=catalog.digest(),
        modules=[dict(id=i.benchmark_module_id, module_name=i.module_name, order_index=n,
                      params_json={"private": "never-store", "steady_state_only": n == 3})
                 for n, i in reversed(list(enumerate(catalog.instances)))],
    )
    calls = []

    def read(self, slug):
        calls.append(slug)
        return held

    for cls in (LLMBenchClient, FakeLLMBench):
        monkeypatch.setattr(cls, "get_benchmark", read)
    return held, calls


@pytest.mark.parametrize(("change", "path"), [
    ({"objective": "unavailable_typo.nonexistent"}, "/objective/metric"),
    ({"objective": "bfcl_v4.total_tpmm"}, "/objective/metric"),
    ({"objective": "bfcl_v4#2/accuracy"}, "/objective/metric"),
    ({"quality": [{"task": "bfcl_v4.typo"}]}, "/quality/0/task"),
    ({"objective": {"metric": {"instance": "bfcl_v4", "id": "ttft", "stat": "p50"}}},
     "/objective/metric"),
    ({"redlines": [{"metric": "bfcl_v4.bogus", "op": ">=", "value": .5}]},
     "/redlines/0/metric"),
])
async def test_refuse_unknown_metric_before_creating_a_target(http, sealed, change, path):  # noqa: F811
    client, factory, _ = http
    response = await client.post("/api/v1/targets", json={**TARGET, **change})
    assert response.status_code == 422
    assert response.json()["error"]["problems"][0]["path"] == path
    assert sealed[1] == ["managed"]
    async with factory() as session:
        assert await session.scalar(select(Target)) is None


ACCURACY = {"metric": "bfcl_v4/accuracy[overall]", "op": ">=", "value": 0.8}
OFFSET = {**ACCURACY, "relative_to": "production", "value": -0.05}


@pytest.mark.parametrize(("change", "path", "field"), [
    ({"redlines": [ACCURACY, OFFSET]}, "/redlines/1/relative_to", "value"),
    ({"redlines": [{**ACCURACY, "factor": 0.95}]}, "/redlines/0/factor", "value"),
    ({"objective": {"metric": TARGET["objective"], "redlines": [OFFSET]}},
     "/objective/redlines/0/relative_to", "value"),
    ({"quality": [{"task": "gpqa_diamond", "relative_to": "production", "floor": -0.05}]},
     "/quality/0/relative_to", "floor"),
    ({"quality": [{"task": "gpqa_diamond", "factor": 0}]}, "/quality/0/factor", "floor"),
])
async def test_relative_thresholds_cannot_be_silently_dropped(
    http, sealed, change, path, field,  # noqa: F811
):
    client, factory, _ = http
    url = "/api/v1/targets"
    create = await client.post(url, json={**TARGET, **change})
    assert create.status_code == 422, create.text
    async with factory() as session:
        assert await session.scalar(select(Target)) is None
    made = await client.post(url, json=TARGET)
    assert made.status_code == 201, made.text
    url += "/" + made.json()["id"]
    patch = await client.patch(url, json=change)
    for response in (create, patch):
        assert response.status_code == 422, response.text
        error = response.json()["error"]
        assert error["code"] == "invalid" and "absolute" in error["message"]
        assert error["problems"][0]["path"] == path
        assert field in error["problems"][0]["message"]
    assert (await client.get(url)).json()["revision"] == 1


async def test_absolute_target_limits_and_history_remain_readable(http, sealed):  # noqa: F811
    client, factory, _ = http
    created = await client.post("/api/v1/targets", json=TARGET)
    url = "/api/v1/targets/" + created.json()["id"]
    async with factory() as session:
        rev = await session.scalar(select(TargetRevision))
        rev.document = {**rev.document, "redlines": [OFFSET]}
        await session.commit()
    assert (await client.get(url)).json()["redlines"] == [OFFSET]
    # Updating something else must not turn the inherited offset into an absolute floor.
    assert (await client.patch(url, json={"images": ["v2"]})).status_code == 422
    absolute = [{**ACCURACY, "relative_to": None, "factor": None},
                {"metric": "bfcl_v4.first_token_p99_ms", "op": "<=", "value": 500}]
    quality = [{"task": "gpqa_diamond", "floor": 0.6}]
    changed = await client.patch(url, json={"redlines": absolute, "quality": quality})
    assert changed.status_code == 200 and changed.json()["revision"] == 2
    assert changed.json()["quality"] == quality
    assert [(r["op"], r["value"]) for r in changed.json()["redlines"]] == [(">=", 0.8), ("<=", 500)]
    assert (await client.get(url + "?revision=1")).json()["redlines"] == [OFFSET]


async def test_legacy_target_is_rechecked_before_a_new_job_only(http, sealed):  # noqa: F811
    client, factory, cid = http
    held, calls = sealed
    raw, digest = held.pop("metric_catalog"), held.pop("metric_catalog_digest")
    bad = {**TARGET, "objective": "unavailable_typo.nonexistent"}
    target = await client.post("/api/v1/targets", json=bad)
    assert target.status_code == 201
    tid = target.json()["id"]
    job = {"config": cid, "pool_id": 1, "benchmark": "managed",
           "target": {"id": tid, "revision": 1}}
    headers = {"Idempotency-Key": "historical"}
    old = await client.post("/api/v1/jobs", json=job, headers=headers)
    assert old.status_code == 202
    held.update(metric_catalog=raw, metric_catalog_digest=digest)
    retry = await client.post("/api/v1/jobs", json=job, headers=headers)
    assert retry.json()["id"] == old.json()["id"] and calls == ["managed"] * 2
    rejected = await client.post("/api/v1/jobs", json=job)
    assert rejected.status_code == 422
    assert rejected.json()["error"]["problems"][0]["path"] == "/target/revision"
    assert "unavailable_typo.nonexistent" in rejected.json()["error"]["message"]
    assert calls == ["managed"] * 3
    async with factory() as session:
        assert len((await session.scalars(select(Job))).all()) == 1


async def test_manual_target_and_job_keep_compatible_metric_spellings(http, sealed):  # noqa: F811
    client, _, cid = http
    metrics = [
        "total_tpm_per_gpu", "bfcl_v4/total_tpm_per_gpu", "bfcl_v4.total_tpm_card_norm",
        "bfcl_v4.c4.total_tpm", "bfcl_v4.reported_concurrency", "bfcl_v4/accuracy[overall]",
        "bfcl_v4.first_token_p99_ms", {"instance": "bfcl_v4", "id": "ttft", "stat": "p99"},
        "perf_guidellm_sweep.total_tps_mean", "perf_guidellm_sweep/total_tpm_per_gpu:peak",
        "perf_guidellm_sweep/total_tpm",
        "perf_guidellm_sweep.c4.total_tps_mean", "perf_guidellm_sweep.c4.meets_slo",
        "bfcl_v4.sweep_complete", "replay.total_tpm_full_run", "replay/total_token_rate",
        "opencompass.gpqa_diamond", "opencompass/accuracy[gpqa_diamond]", "gpqa_diamond",
        "accuracy[custom_next]",
    ]
    created = await client.post("/api/v1/targets", json={
        **TARGET, "quality": [{"task": "gpqa_diamond", "floor": .5}],
        "redlines": [{"metric": m, "op": ">=", "value": 0} for m in metrics],
    })
    assert created.status_code == 201, created.text
    assert "metric_catalog" not in created.text and "never-store" not in created.text
    tid = created.json()["id"]
    queued = await client.post("/api/v1/jobs", json={
        "config": cid, "pool_id": 1, "benchmark": "managed", "target": {"id": tid, "revision": 1},
    })
    assert queued.status_code == 202, queued.text
    assert "metric_catalog" not in queued.text and "never-store" not in queued.text
    assert sealed[1] == ["managed"] * 2
    patch = await client.patch(f"/api/v1/targets/{tid}", json={
        "benchmark": "managed", "objective": "bfcl_v4.total_tpmm"})
    assert patch.status_code == 422
    assert (await client.get(f"/api/v1/targets/{tid}")).json()["revision"] == 1
    local = await client.patch(f"/api/v1/targets/{tid}", json={"objective": "bfcl_v4.accuracy"})
    assert local.status_code == 200 and sealed[1] == ["managed"] * 3


@pytest.mark.parametrize("mode", ["unsealed", "native", "incomplete", "corrupt"])
async def test_only_verified_complete_catalogs_can_refute_a_metric(http, sealed, mode):  # noqa: F811
    client, _, _ = http
    held, _ = sealed
    if mode == "unsealed":
        del held["sealed_digest"]
    elif mode == "native":
        held["measurement_only"] = False
    elif mode == "incomplete":
        held["metric_catalog"]["instances"][1]["capabilities"] = None
        partial = MetricCatalog.model_validate(held["metric_catalog"])
        held["metric_catalog_digest"] = partial.digest()
    else:
        held["metric_catalog_digest"] = "x"
    response = await client.post("/api/v1/targets", json={**TARGET, "objective": "external.task"})
    if mode == "corrupt":
        assert response.status_code == 502 and response.json()["error"]["code"] == "invalid_catalog"
        assert "never-store" not in response.text
    else:
        assert response.status_code == 201, response.text


async def test_published_target_keeps_the_track_contract(http, monkeypatch, sealed):  # noqa: F811
    client, _, _ = http
    locked = jobs._locked
    body = await _target_for_job(http, monkeypatch, track=True, objective={"metric": "entry.x"})
    monkeypatch.setattr(jobs, "_locked", locked)
    queued = await client.post("/api/v1/jobs", json=body)
    assert queued.status_code == 202, queued.text
    assert queued.json()["benchmark_pin"]["track_revision"] == "rev-a"
    assert sealed[1] == ["managed"]
