"""Benchmarks in three forms: a spec, a spec with params, LLMBench YAML."""

from __future__ import annotations

import copy

import httpx
import pytest
import yaml

from app.api.v1 import benchmarks as route
from app.core.auth import Principal, get_principal
from app.db.models import User
from app.ledger.benchmarks import (
    apply_params,
    compile_benchmark,
    differences,
    module_keys,
    to_spec,
)
from app.main import app

SPEC = {
    "kind": "sweep",
    "concurrencies": [1, 8],
    "more": [{"kind": "sweep", "input_tokens": 8192, "concurrencies": [4]}],
    "quality": {"tasks": ["gpqa_diamond"], "questions": 50},
}


class FakeClient:
    """LLMBench as far as module schemas go."""

    def module_defaults(self, name):
        return {"params_schema": {"properties": {"max_seconds": {}, "input_tokens": {}}}}


def _held(doc):
    """`doc` as LLMBench returns it: params_json, metric_configs_json, float weights."""
    held = copy.deepcopy(doc)
    for m in held["modules"]:
        m["params_json"] = m.pop("params")
        m["metric_configs_json"] = m.pop("metric_configs")
        m["weight"] = float(m["weight"])
    return held


def test_a_spec_compiles_and_reads_back_as_itself():
    compiled = compile_benchmark({"spec": SPEC})
    assert compiled.problems == []
    assert module_keys(compiled.doc) == [
        "perf_guidellm_sweep", "perf_guidellm_sweep#2", "opencompass",
    ]
    back = to_spec(compiled.doc)
    assert back == compiled.spec, "a spec's own document reads back as that spec"


def test_yaml_is_taken_as_it_is_and_read_back_when_a_spec_can_say_it():
    doc = compile_benchmark({"spec": SPEC}).doc
    taken = compile_benchmark({"llmbench_yaml": yaml.safe_dump(doc)})
    assert taken.doc == doc and taken.spec is not None
    custom = copy.deepcopy(doc)
    custom["modules"][0]["metric_configs"].append({"key": "itl_p50_ms", "role": "score",
                                                   "weight": 1.0})
    assert to_spec(custom) is None, "a spec cannot say another evaluation"
    other = copy.deepcopy(doc)
    other["modules"][0]["module_name"] = "perf_vllm_bench"
    assert to_spec(other) is None


def test_params_set_a_module_by_its_key_and_make_another_benchmark():
    plain = compile_benchmark({"spec": SPEC})
    tuned = compile_benchmark({
        "spec": SPEC, "params": {"perf_guidellm_sweep#2.max_seconds": 900},
    }, client=FakeClient())
    assert tuned.problems == []
    assert tuned.doc["modules"][1]["params"]["max_seconds"] == 900
    assert tuned.doc["modules"][0]["params"]["max_seconds"] == 600, "only the named instance"
    assert tuned.doc["slug"] != plain.doc["slug"] and tuned.doc["slug"].startswith(
        plain.doc["slug"]
    )


def test_a_param_must_name_a_module_and_a_parameter_it_takes():
    doc = compile_benchmark({"spec": SPEC}).doc
    problems = apply_params(doc, {"perf_vllm.max_seconds": 1, "opencompass.nope": 2},
                            client=FakeClient())
    assert [p["path"] for p in problems] == ["/params/opencompass.nope",
                                            "/params/perf_vllm.max_seconds"]
    assert "takes no parameter 'nope'" in problems[0]["message"]
    assert "runs perf_guidellm_sweep" in problems[1]["message"]


def test_a_document_is_the_benchmark_llmbench_holds_field_by_field():
    doc = compile_benchmark({"spec": SPEC}).doc
    assert differences(doc, _held(doc)) == []
    moved = _held(doc)
    moved["modules"][2]["params_json"]["sample_cap_gpqa"] = 60
    assert differences(doc, moved) == ["module 2 (opencompass) params differs"]
    assert differences(doc, {**_held(doc), "version": "2"})[0].startswith("version")
    # LLMBench's read adds its module's display rows; they are not stored or hashed.
    shown = _held(doc)
    shown["modules"][0]["metric_configs"] = [
        *(shown["modules"][0].pop("metric_configs_json", None) or []),
        {"key": "ttft_ms_p99", "role": "display"}]
    assert differences(doc, shown) == []
    judged = _held(doc)
    judged["modules"][0]["metric_configs_json"] = [{"key": "x", "role": "score", "weight": 1}]
    assert differences(doc, judged) == ["module 0 (perf_guidellm_sweep) metric_configs differs"]


# -- the routes -----------------------------------------------------------------------

class FakeLLMBench:
    held: dict = {}

    def __init__(self, *a, **k):
        pass

    def whoami(self):
        return {"id": 7}

    def get_benchmark(self, slug):
        return copy.deepcopy(self.held.get(slug))

    def import_benchmark(self, text):
        doc = yaml.safe_load(text)
        held = {**_held(doc), "created_by_user_id": 7, "is_locked": False,
                "config_hash": f"h{len(self.held)}", "id": len(self.held) + 1}
        self.held[doc["slug"]] = held
        return held

    def seal_benchmark(self, benchmark_id, config_hash):
        held = next(b for b in self.held.values() if b["id"] == benchmark_id)
        assert held["config_hash"] == config_hash
        held["sealed_digest"] = "f" * 64
        return held

    def lock_benchmark(self, benchmark_id):
        held = next(b for b in self.held.values() if b["id"] == benchmark_id)
        held["is_locked"] = True
        return held

    def module_defaults(self, name):
        return {}


@pytest.fixture
def http(monkeypatch):
    FakeLLMBench.held = {}
    monkeypatch.setattr(route, "LLMBenchClient", FakeLLMBench)
    app.dependency_overrides[get_principal] = lambda: Principal(
        user=User(id=1, username="admin", role="admin"), actor="admin")
    yield httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    app.dependency_overrides.clear()


async def test_two_forms_of_one_benchmark_are_one_benchmark(http):
    by_spec = await http.post("/api/v1/benchmarks", json={"spec": SPEC})
    assert by_spec.status_code == 200, by_spec.text
    out = by_spec.json()
    assert out["status"] == "locked" and out["benchmark_hash"] == "h0"
    assert [m["kind"] for m in out["modules"]] == ["sweep", "sweep", "quality"]
    by_yaml = await http.post("/api/v1/benchmarks", json={"llmbench_yaml": out["llmbench_yaml"]})
    assert by_yaml.status_code == 200, by_yaml.text
    assert by_yaml.json()["benchmark_hash"] == "h0", "the same document, the same benchmark"
    read = (await http.get(f"/api/v1/benchmarks/{out['id']}")).json()
    assert read["spec"] == out["spec"] and read["benchmark_hash"] == "h0"


async def test_a_bad_param_or_another_benchmark_under_the_slug_is_refused(http):
    bad = await http.post("/api/v1/benchmarks",
                          json={"spec": SPEC, "params": {"nope.max_seconds": 1}})
    assert bad.status_code == 422
    assert bad.json()["error"]["problems"][0]["path"] == "/params/nope.max_seconds"
    first = (await http.post("/api/v1/benchmarks", json={"spec": SPEC})).json()
    doc = yaml.safe_load(first["llmbench_yaml"])
    doc["modules"][0]["params"]["max_seconds"] = 1
    clash = await http.post("/api/v1/benchmarks", json={"llmbench_yaml": yaml.safe_dump(doc)})
    assert clash.status_code == 409 and clash.json()["error"]["problems"]
    missing = await http.get("/api/v1/benchmarks/none-such")
    assert missing.status_code == 404


def test_measurement_only_yaml_does_not_turn_into_a_native_spec():
    doc = compile_benchmark({"spec": SPEC}).doc
    doc["measurement_only"] = True
    for module in doc["modules"]:
        module.update(metric_configs=[], weight=0, skip_if_prev_failed=False)
    held = {**_held(doc), "id": 123, "config_hash": "abc", "is_locked": True}
    assert not differences(doc, held)
    assert differences(doc, {**held, "measurement_only": False}) == ["measurement_only differs"]
    info = route._out(held, FakeClient())
    assert info["measurement_only"] is True and info["spec"] is None
    assert yaml.safe_load(info["llmbench_yaml"])["measurement_only"] is True
    doc["measurement_only"] = "false"
    assert compile_benchmark({"llmbench_yaml": yaml.safe_dump(doc)}).problems


@pytest.mark.parametrize("kind", ["replay", "sweep"])
def test_workspace_spec_collects_without_importing_native_defaults(kind):
    class MeasurementClient:
        def module_defaults(self, name):
            pytest.fail("the Workspace must not inherit LLMBench score or redlines")

    body = {"spec": {"kind": kind, "quality": {"tasks": ["gpqa_diamond"]}}}
    native = compile_benchmark(body).doc
    compiled = compile_benchmark(body, MeasurementClient(), workspace_measurement=True)
    doc = compiled.doc
    assert doc["measurement_only"] and doc["slug"] != native["slug"]
    assert compiled.spec is None and not compiled.problems
    assert all(not m.get("metric_configs") and not m["weight"] for m in doc["modules"])
    assert doc["modules"][1]["params"]["selected_benchmarks"] == ["gpqa_diamond"]
    assert not native.get("measurement_only") and native["modules"][0]["metric_configs"]
