"""Core consumes sealed definitions. No imports from LLMBench's service or modules."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from llm_metric_schema import MetricCatalog, registry

from app.api.v1 import benchmarks, install
from app.evaluation.benchmark_pin import selected
from app.measures.capabilities import checked_metric_catalog, checked_preview, metric_options


def receipt():
    catalog = MetricCatalog.model_validate({
        "version": 1,
        "definitions": [
            registry()["ttft"].model_copy(update={"name": "Original label"}),
            dict(id="probe.coverage", name="Coverage", type="float", unit="ratio",
                 category="custom", direction=None, description="Fraction sampled."),
        ],
        "instances": [
            dict(instance="replay", benchmark_module_id=7, module_name="replay",
                 capabilities=[dict(id="ttft", statistics=["mean", "p99"]),
                               dict(id="ttft", statistics=["mean"],
                                    dimensions={"input_length_bucket": ["32k_64k"]})]),
            dict(instance="replay#2", benchmark_module_id=8, module_name="replay",
                 capabilities=[dict(id="probe.coverage")]),
        ],
    })
    return dict(id=12, slug="frozen", sealed_digest="d" * 64, is_locked=True,
                metric_catalog=catalog.model_dump(mode="json"),
                metric_catalog_digest=catalog.digest(),
                modules=[dict(id=i, order_index=i, module_name="replay") for i in (8, 7)])


def test_catalog_preserves_labels_and_unfamiliar_extensions_but_rejects_conflicts():
    held = receipt()
    doc = checked_metric_catalog(held)
    assert doc["benchmark_id"] == 12
    assert "metric_catalog" not in selected(doc)
    catalog = doc["metric_catalog"]
    assert metric_options(catalog, "replay")["definitions"][0]["name"] == "Original label"
    assert metric_options(catalog, "replay#2")["definitions"][0]["id"] == "probe.coverage"
    assert checked_metric_catalog({}) is None
    assert checked_metric_catalog({"metric_catalog": None, "metric_catalog_digest": None}) is None
    held["metric_catalog"]["definitions"][0]["unit"] = "s"
    held["metric_catalog_digest"] = MetricCatalog.model_validate(held["metric_catalog"]).digest()
    with pytest.raises(ValueError, match="conflicting definition"):
        checked_metric_catalog(held)


@pytest.mark.parametrize("corrupt", [
    {"metric_catalog_digest": None}, {"metric_catalog": None}, {"id": None}, {"is_locked": False},
    {"sealed_digest": None}, {"metric_catalog_digest": "x"}, {"modules": []},
    {"modules": [dict(id=i, order_index=10-i, module_name="replay") for i in (8, 7)]},
])
def test_reject_bad_receipt(corrupt):
    with pytest.raises(ValueError):
        checked_metric_catalog({**receipt(), **corrupt})


def test_validate_ref_and_query_instance(monkeypatch):
    held = receipt()
    monkeypatch.setattr(benchmarks, "LLMBenchClient",
                        lambda: SimpleNamespace(get_benchmark=lambda slug: held))
    app = FastAPI()
    app.include_router(benchmarks.router, prefix="/api/v1")
    install(app)
    app.dependency_overrides[benchmarks.get_principal] = lambda: SimpleNamespace(
        managed=False, is_agent=False)
    app.dependency_overrides[benchmarks.get_async_session] = lambda: None
    client = TestClient(app)
    path = "/api/v1/benchmarks/frozen/metrics"
    assert client.get(path, params={"instance": "replay#2"}).json()["benchmark_module_id"] == 8
    assert client.get(path, params={"instance": "replay#3"}).status_code == 404
    ref = dict(instance="replay", id="ttft", stat="p99", dimensions={})
    assert client.post(path + "/validate", json=ref).json() == ref
    ref["dimensions"] = {"input_length_bucket": "32k_64k"}
    failure = client.post(path + "/validate", json=ref)
    assert failure.status_code == 422
    problem = failure.json()["error"]["problems"][0]
    assert problem["path"] == "/stat" and problem["ref"] == ref
    held["metric_catalog"]["version"] = 999
    assert client.get(path, params={"instance": "replay"}).status_code == 502
    held.pop("metric_catalog")
    held.pop("metric_catalog_digest")
    assert client.post(path + "/validate", json=ref).status_code == 404


def test_preview_has_no_database_ids_or_private_inputs():
    held = receipt()
    modules = held["modules"]
    raw = dict(metric_catalog=held["metric_catalog"], preview_digest="f" * 64)
    with pytest.raises(ValueError):
        checked_preview(raw, modules)
    for item in raw["metric_catalog"]["instances"]:
        item["benchmark_module_id"] = None
    assert checked_preview({**raw, "params_json": "private"}, modules) == raw
