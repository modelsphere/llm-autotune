"""The guarded LLMBench binding behind a track.

Creation goes through LLMBench's YAML import; the platform then locks what it
made. The guard: nothing is locked or adopted unless the benchmark was
created by the account the platform runs as, for this very track (the marker
in the description). Binding an existing benchmark never mutates it.
"""

import hashlib
import json
import re

import httpx
import pytest
import yaml
from app.plugin_api import LLMBenchClient

from autotune_hub.benchmark_binding import (
    BenchmarkBinder,
    BindingError,
    BindingRefused,
    marker_for,
)

ME = {"id": 14, "username": "AUTO_TUNE", "role": "admin"}


def _field(content: bytes, key: str) -> str:
    """One top-level YAML scalar out of the uploaded file body."""
    return re.search(rb"^" + key.encode() + rb": (.+)$", content, re.M).group(1).decode().strip()


def _create(fake, track_id=7):
    return binder_over(fake).create(
        slug="bh-t", yaml_text=YAML.format(marker=marker_for(track_id)), track_id=track_id
    )


class FakeLLMBench:
    """Enough of LLMBench to create, read and lock a benchmark."""

    def __init__(self, existing=None, knows_all_pass=True, module_params=(
        "input_tokens", "output_tokens", "slo_max_ttft_ms", "sample_cap_gpqa",
        "requests_per_concurrency", "warmup_fraction",
    )):
        self.module_params = module_params
        self.benchmarks = dict(existing or {})
        self.calls = []
        self.next_id = 100
        self.knows_all_pass = knows_all_pass

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        self.calls.append((method, path))
        if path == "/auth/me":
            return httpx.Response(200, json=ME)
        if path == "/benchmarks/admin/benchmarks/import" and method == "POST":
            doc = yaml.safe_load(request.content.split(b"\r\n\r\n", 1)[1].split(b"\r\n--")[0])
            slug = doc["slug"]
            description = _field(request.content, "description").strip("'\"")
            if slug in self.benchmarks:
                return httpx.Response(409, json={"detail": f"Slug '{slug}' already exists"})
            bench = {"id": self.next_id, "slug": slug, "config_hash": "abc12345",
                     "is_locked": False, "status": "active", "created_by_user_id": ME["id"],
                     "description": description, "modules": []}
            bench.update(description=doc["description"], export_modules=doc["modules"],
                         version=doc["version"], group_tags=doc["group_tags"])
            self.next_id += 1
            self.benchmarks[slug] = bench
            return httpx.Response(201, json=bench)
        if path.endswith("/seal") and method == "PUT":
            pk = int(path.split("/")[-2])
            bench = next(b for b in self.benchmarks.values() if b["id"] == pk)
            assert request.url.params["expected_config_hash"] == bench["config_hash"]
            bench.update(sealed_digest="b" * 64, is_locked=True)
            return httpx.Response(200, json=bench)
        m = re.match(r"^/benchmarks/admin/benchmarks/(\d+)/lock$", path)
        if m and method == "PUT":
            bench = next(b for b in self.benchmarks.values() if b["id"] == int(m.group(1)))
            bench["is_locked"] = not bench["is_locked"]
            return httpx.Response(200, json=bench)
        m = re.match(r"^/benchmarks/admin/benchmarks/(\d+)/export$", path)
        if m and method == "GET":
            bench = next(b for b in self.benchmarks.values() if b["id"] == int(m.group(1)))
            return httpx.Response(200, text=yaml.safe_dump(
                {"slug": bench["slug"], "modules": bench.get("export_modules") or [],
                 "name": "N", "description": bench["description"],
                 "version": bench.get("version", "v0"),
                 "group_tags": bench.get("group_tags", []), "status": bench["status"]}))
        m = re.match(r"^/benchmarks/admin/benchmarks/(\d+)$", path)
        if m and method == "PUT":
            bench = next(b for b in self.benchmarks.values() if b["id"] == int(m.group(1)))
            if bench.get("is_locked") and "modules" in (json.loads(request.content)):
                return httpx.Response(423, json={"detail": "locked"})
            body = json.loads(request.content)
            if "modules" in body:
                bench["export_modules"] = [
                    {"module_name": m_["module_name"], "params": m_["params_json"],
                     "metric_configs": m_["metric_configs"], "weight": m_["weight"],
                     "order_index": m_["order_index"]}
                    for m_ in body["modules"]
                ]
                bench["config_hash"] = "f100f100"
            if "contest_benchmark_id" in body:
                bench["contest_benchmark_id"] = body["contest_benchmark_id"] or None
            # An LLMBench that predates the all-pass gate DROPS the unknown
            # field and still answers 200 — its update schema ignores extras.
            if self.knows_all_pass and "only_forward_when_all_pass" in body:
                bench["only_forward_when_all_pass"] = body["only_forward_when_all_pass"]
            return httpx.Response(200, json=bench)
        m = re.match(r"^/modules/([^/]+)$", path)
        if m and method == "GET":
            if self.module_params is None:
                return httpx.Response(404, json={"detail": "Module not found"})
            return httpx.Response(200, json={
                "name": m.group(1),
                "params_schema": {"properties": {k: {} for k in self.module_params}},
            })
        m = re.match(r"^/benchmarks/([^/]+)$", path)
        if m and method == "GET":
            bench = self.benchmarks.get(m.group(1))
            if bench is None:
                return httpx.Response(404, json={"detail": "Benchmark not found"})
            return httpx.Response(200, json=bench)
        return httpx.Response(500, text=f"unexpected {method} {path}")


def binder_over(handler, attempts=1) -> BenchmarkBinder:
    client = LLMBenchClient(
        base_url="http://t", api_key="k",
        transport=httpx.MockTransport(handler), sleep=lambda _s: None,
    )
    client._max_attempts = attempts
    return BenchmarkBinder(client)


YAML = "name: N\nslug: bh-t\ndescription: 'x [{marker}]'\nstatus: active\nmodules: []\n"


def _catalog_bench():
    catalog = {
        "version": 1, "definitions": [],
        "instances": [{"module_name": "legacy", "instance": "legacy", "axes": {},
                       "capabilities": None, "benchmark_module_id": 11}],
    }
    payload = json.dumps(catalog, sort_keys=True, separators=(",", ":")).encode()
    return dict(id=100, slug="example", config_hash="foo", sealed_digest="a" * 64, is_locked=True,
                modules=[dict(id=11, order_index=0, module_name="legacy")],
                metric_catalog=catalog, metric_catalog_digest=hashlib.sha256(payload).hexdigest())


async def test_catalog_follows_exact_revision_even_after_replacement():
    from unittest.mock import AsyncMock

    from autotune_hub.api.tracks import _apply_binding, _record_replacement, revision_metric_catalog
    from autotune_hub.models import BaselineTrack, TrackRevision
    from autotune_hub.revisions import track_revision_id, track_snapshot

    bench = _catalog_bench()
    fake = FakeLLMBench({"example": bench})
    binding = binder_over(fake).bind_existing("example")
    track = BaselineTrack(slug="t", ranking_metric="legacy.score")
    _apply_binding(track, {"ok": True, "binding": binding})
    snap = track_snapshot(track)
    rev = TrackRevision(id=track_revision_id(snap), document=snap)
    assert track.metric_catalog["metric_catalog_digest"] == bench["metric_catalog_digest"]
    assert "metric_catalog" not in track.benchmark_ref()
    old = _create(FakeLLMBench())
    _record_replacement(track, {"binding": old})
    assert not track.metric_catalog
    session = AsyncMock()
    session.get.return_value = rev
    answer = await revision_metric_catalog(rev.id, session=session)
    assert answer["catalog_receipt"] == binding.metric_catalog
    assert answer["catalog_receipt"]["benchmark_digest"] == bench["sealed_digest"]
    bench["metric_catalog_digest"] = "bad"
    with pytest.raises(BindingRefused, match="catalog"):
        binder_over(fake).bind_existing("example")


def test_created_track_records_catalog_from_seal_response():
    fake = FakeLLMBench()

    def handler(request):
        response = fake(request)
        if request.url.path.endswith("/seal"):
            sealed = response.json()
            fixture = _catalog_bench()
            for key in ("modules", "metric_catalog", "metric_catalog_digest"):
                sealed[key] = fixture[key]
            return httpx.Response(200, json=sealed)
        return response

    binding = _create(handler)
    assert binding.metric_catalog["benchmark_digest"] == binding.digest
    assert binding.metric_catalog["metric_catalog"] == _catalog_bench()["metric_catalog"]


def test_create_imports_the_yaml_then_locks_what_it_made():
    fake = FakeLLMBench()
    binding = _create(fake)
    assert (binding.benchmark_id, binding.slug, binding.config_hash) == (100, "bh-t", "abc12345")
    assert binding.managed and binding.locked and not binding.adopted
    assert fake.benchmarks["bh-t"]["is_locked"] is True
    assert ("POST", "/benchmarks/admin/benchmarks/import") in fake.calls
    assert ("PUT", "/benchmarks/admin/benchmarks/100/seal") in fake.calls


def test_a_slug_clash_with_someone_elses_benchmark_is_refused_untouched():
    fake = FakeLLMBench({"bh-t": {"id": 5, "slug": "bh-t", "config_hash": "zzz", "is_locked": False,
                                  "status": "active", "created_by_user_id": 99,
                                  "description": f"theirs [{marker_for(7)}]"}})
    with pytest.raises(BindingRefused, match="not created by this platform"):
        _create(fake)
    assert not any(m == "PUT" for m, _ in fake.calls)
    assert fake.benchmarks["bh-t"]["is_locked"] is False


def test_our_own_marker_is_required_even_when_the_creator_matches():
    fake = FakeLLMBench({"bh-t": {"id": 5, "slug": "bh-t", "config_hash": "zzz", "is_locked": False,
                                  "status": "active", "created_by_user_id": ME["id"],
                                  "description": f"made for another track [{marker_for(71)}]"}})
    with pytest.raises(BindingRefused):
        _create(fake)
    assert not any(m == "PUT" for m, _ in fake.calls)


def test_a_retry_adopts_the_benchmark_made_earlier_for_this_track_and_finishes_locking():
    fake = FakeLLMBench({"bh-t": {"id": 5, "slug": "bh-t", "config_hash": "h5", "is_locked": False,
                                  "status": "active", "created_by_user_id": ME["id"],
                                  "description": f"ours [{marker_for(7)}]"}})
    binding = _create(fake)
    assert binding.adopted and binding.locked and binding.benchmark_id == 5
    assert binding.document["description"] == fake.benchmarks["bh-t"]["description"]
    assert fake.benchmarks["bh-t"]["is_locked"] is True


def test_an_already_locked_benchmark_is_not_toggled_back_open():
    fake = FakeLLMBench({"bh-t": {"id": 5, "slug": "bh-t", "config_hash": "h5", "is_locked": True,
                                  "status": "active", "created_by_user_id": ME["id"],
                                  "description": f"ours [{marker_for(7)}]"}})
    fake.benchmarks["bh-t"]["sealed_digest"] = "c" * 64
    binding = _create(fake)
    assert binding.locked
    assert not any(m == "PUT" for m, _ in fake.calls)
    assert fake.benchmarks["bh-t"]["is_locked"] is True


def test_binding_an_existing_benchmark_reads_and_never_locks():
    fake = FakeLLMBench({"sweep-test": {"id": 64, "slug": "sweep-test", "config_hash": "72d67cc9",
                                        "is_locked": False, "status": "active",
                                        "created_by_user_id": 1, "description": ""}})
    binding = binder_over(fake).bind_existing("sweep-test")
    assert (binding.benchmark_id, binding.managed, binding.locked) == (64, False, False)
    assert fake.calls == [("GET", "/benchmarks/sweep-test")]
    with pytest.raises(BindingError, match="no benchmark"):
        binder_over(fake).bind_existing("nope")


def test_unreachable_and_refusing_platforms_become_binding_errors():
    def down(request):
        raise httpx.ConnectError("no route", request=request)

    with pytest.raises(BindingError, match="unreachable"):
        binder_over(down).create(slug="bh-t", yaml_text="slug: bh-t\n", track_id=1)

    def refuses(request):
        if request.url.path == "/auth/me":
            return httpx.Response(200, json=ME)
        return httpx.Response(400, json={"detail": "Unknown modules: {'x'}"})

    with pytest.raises(BindingError, match="Unknown modules"):
        binder_over(refuses).create(slug="bh-t", yaml_text="slug: bh-t\n", track_id=1)


def test_live_is_a_fact_not_a_verdict():
    fake = FakeLLMBench({"bh-t": {"id": 5, "slug": "bh-t", "config_hash": "h5", "is_locked": True,
                                  "status": "active", "created_by_user_id": 14, "description": ""}})
    assert binder_over(fake).live("bh-t") == {
        "id": 5, "config_hash": "h5", "is_locked": True, "status": "active",
    }
    assert binder_over(fake).live("gone") is None

    def down(request):
        raise httpx.ConnectError("no route", request=request)

    assert binder_over(down).live("bh-t") is None
    json.dumps(ME)  # keep the import honest


# -- the external contest board -------------------------------------------


def test_setting_the_board_writes_the_id_and_the_all_pass_gate():
    """LLMBench forwards anything that merely FINISHED by default. A track's
    board must never see a run that breached the gate, so the push carries
    both halves."""
    fake = FakeLLMBench()
    _create(fake)
    notes = binder_over(fake).set_contest(slug="bh-t", contest_benchmark_id=4913, track_id=7)
    assert notes == []
    assert fake.benchmarks["bh-t"]["contest_benchmark_id"] == 4913
    assert fake.benchmarks["bh-t"]["only_forward_when_all_pass"] is True


def test_an_llmbench_that_silently_drops_the_gate_is_reported_not_trusted():
    """A 200 is NOT evidence the gate took: an older LLMBench ignores the
    unknown field. Believing it would leave a board quietly accepting failures."""
    fake = FakeLLMBench(knows_all_pass=False)
    _create(fake)
    notes = binder_over(fake).set_contest(slug="bh-t", contest_benchmark_id=4913, track_id=7)
    assert len(notes) == 1 and "all-pass gate" in notes[0]
    assert fake.benchmarks["bh-t"]["contest_benchmark_id"] == 4913


def test_the_board_is_never_written_onto_someone_elses_benchmark():
    fake = FakeLLMBench({"sweep-test": {"id": 64, "slug": "sweep-test", "config_hash": "h",
                                        "is_locked": False, "status": "active",
                                        "created_by_user_id": 99, "description": ""}})
    with pytest.raises(BindingRefused, match="not created by this platform"):
        binder_over(fake).set_contest(slug="sweep-test", contest_benchmark_id=4913, track_id=7)
    assert not any(m == "PUT" for m, _ in fake.calls)


def test_unbinding_clears_the_board_with_llmbenchs_own_sentinel():
    fake = FakeLLMBench()
    _create(fake)
    binder = binder_over(fake)
    binder.set_contest(slug="bh-t", contest_benchmark_id=4913, track_id=7)
    assert binder.set_contest(slug="bh-t", contest_benchmark_id=None, track_id=7) == []
    assert fake.benchmarks["bh-t"]["contest_benchmark_id"] is None


def test_re_binding_a_track_to_its_own_benchmark_keeps_it_managed():
    """Binding is read-only for somebody else's benchmark — but a track
    re-bound to the one the platform made FOR IT must not lose the right to
    re-gate or contest-bind what it owns."""
    fake = FakeLLMBench()
    _create(fake, track_id=7)
    binding = binder_over(fake).bind_existing("bh-t", track_id=7)
    assert binding.managed is True
    assert "made for this track" in binding.notes[0]


def test_binding_someone_elses_benchmark_is_still_unmanaged_even_with_a_track_id():
    fake = FakeLLMBench({"theirs": {"id": 9, "slug": "theirs", "config_hash": "h",
                                    "is_locked": False, "status": "active",
                                    "created_by_user_id": 99, "description": ""}})
    binding = binder_over(fake).bind_existing("theirs", track_id=7)
    assert binding.managed is False


def _quality_bench(locked=True):
    return {
        "id": 64, "slug": "bh-t", "config_hash": "abc12345", "is_locked": locked,
        "status": "active", "created_by_user_id": ME["id"],
        "description": f"x [{marker_for(7)}]", "modules": [],
        "export_modules": [
            {"module_name": "perf_guidellm_sweep", "order_index": 0, "weight": 1.0,
             "params": {"input_tokens": 50000, "output_tokens": 1500,
                        "slo_max_ttft_ms": 60000},
             "metric_configs": [{"key": "uptime", "role": "redline", "min_val": 0.9,
                                 "max_val": None}]},
            {"module_name": "opencompass", "order_index": 1, "weight": 0.0,
             "params": {"sample_cap_gpqa": 20},
             "metric_configs": [{"key": "gpqa_diamond", "role": "redline",
                                 "min_val": 0.6, "max_val": None}]},
        ],
    }


def test_replacing_the_gate_does_not_copy_an_old_slo_into_the_new_description():
    from autotune_hub.templates import Gate

    original = _quality_bench()
    old_text = f"Gate: TTFT p50 ≤ 60000 ms, ≥ 1 tok/s per request. [{marker_for(7)}]"
    original["description"] = old_text
    fake = FakeLLMBench(existing={"bh-t": original})
    binder = binder_over(fake)
    binder.reapply_gate(
        slug="bh-t", track_id=7,
        gate=Gate(ttft_ms=5500, ttft_percentile="p50", min_request_output_tps=1),
    )
    created = fake.benchmarks[binder.written_binding.slug]
    assert created["export_modules"][0]["params"]["slo_max_ttft_ms"] == 5500
    assert "TTFT" not in created["description"] and "per request" not in created["description"]
    assert f"[{marker_for(7)}]" in created["description"]
    assert binder.written_binding.document["description"] == created["description"]
    assert fake.benchmarks["bh-t"]["description"] == old_text
    assert fake.benchmarks["bh-t"]["export_modules"][0]["params"]["slo_max_ttft_ms"] == 60000
    assert fake.benchmarks["bh-t"]["is_locked"]


def test_set_floors_publishes_a_sibling_without_unlocking_the_original():
    fake = FakeLLMBench(existing={"bh-t": _quality_bench()})
    binder = binder_over(fake)
    config_hash, notes = binder.set_floors(
        slug="bh-t", floors={"opencompass.gpqa_diamond": 0.874}, track_id=7
    )
    assert config_hash == "abc12345"
    assert notes == ["opencompass: redline gpqa_diamond >= 0.874"]
    bench = next(v for k, v in fake.benchmarks.items() if k != "bh-t")
    assert fake.benchmarks["bh-t"] == _quality_bench()
    assert bench["id"] != 64 and bench["sealed_digest"]
    assert bench["group_tags"] == ["llm-autotune/track-7"]
    assert bench["version"] == "v1"
    assert bench["is_locked"] is True
    quality = bench["export_modules"][1]
    assert quality["metric_configs"][0]["min_val"] == 0.874
    # The other module went back exactly as exported: params and redline kept.
    sweep = bench["export_modules"][0]
    assert sweep["params"]["slo_max_ttft_ms"] == 60000
    assert sweep["metric_configs"][0]["min_val"] == 0.9
    lock_calls = [c for c in fake.calls if c[1].endswith("/lock")]
    assert not lock_calls


def test_set_floors_refuses_to_rewrite_an_unexpected_benchmark_version():
    fake = FakeLLMBench(existing={"bh-t": _quality_bench()})
    with pytest.raises(BindingRefused, match="changed since it was recorded"):
        binder_over(fake).set_floors(
            slug="bh-t", floors={"opencompass.gpqa_diamond": 0.874}, track_id=7,
            expected_config_hash="an-old-hash",
        )
    assert all(method != "PUT" for method, _ in fake.calls)


def test_set_params_rewrites_only_the_named_module_and_adds_a_brand_new_knob():
    fake = FakeLLMBench(existing={"bh-t": _quality_bench()})
    config_hash, notes = binder_over(fake).set_params(
        slug="bh-t",
        params={"perf_guidellm_sweep.requests_per_concurrency": 20,
                "perf_guidellm_sweep.warmup_fraction": 0.1},
        track_id=7,
    )
    assert config_hash == "abc12345"
    assert notes == [
        "perf_guidellm_sweep: requests_per_concurrency = 20 (was '<unset>')",
        "perf_guidellm_sweep: warmup_fraction = 0.1 (was '<unset>')",
    ]
    bench = next(v for k, v in fake.benchmarks.items() if k != "bh-t")
    assert fake.benchmarks["bh-t"] == _quality_bench()
    assert bench["id"] != 64 and bench["sealed_digest"]
    assert bench["group_tags"] == ["llm-autotune/track-7"]
    assert bench["version"] == "v1"
    assert bench["is_locked"] is True
    sweep = bench["export_modules"][0]
    assert sweep["params"]["warmup_fraction"] == 0.1
    assert sweep["params"]["input_tokens"] == 50000        # untouched
    assert sweep["metric_configs"][0]["min_val"] == 0.9    # redlines untouched
    assert bench["export_modules"][1]["params"] == {"sample_cap_gpqa": 20}


def test_a_param_this_llmbench_has_never_heard_of_is_refused_not_dropped():
    """LLMBench's params model ignores extras and answers 200, so a typo would
    look applied and change nothing. The module schema is what catches it."""
    fake = FakeLLMBench(existing={"bh-t": _quality_bench()})
    with pytest.raises(BindingError, match="warmpu_fraction"):
        binder_over(fake).set_params(
            slug="bh-t", params={"perf_guidellm_sweep.warmpu_fraction": 0.1}, track_id=7
        )
    assert not any(m == "PUT" for m, _ in fake.calls)

    # An LLMBench too old to describe its modules cannot rule anything out;
    # the write goes ahead rather than blocking a change it cannot judge.
    quiet = FakeLLMBench(existing={"bh-t": _quality_bench()}, module_params=None)
    config_hash, _ = binder_over(quiet).set_params(
        slug="bh-t", params={"perf_guidellm_sweep.warmup_fraction": 0.1}, track_id=7
    )
    assert config_hash == "abc12345"


def test_set_params_is_never_written_onto_someone_elses_benchmark():
    theirs = _quality_bench()
    theirs["created_by_user_id"] = 999
    fake = FakeLLMBench(existing={"bh-t": theirs})
    with pytest.raises(BindingRefused):
        binder_over(fake).set_params(
            slug="bh-t", params={"perf_guidellm_sweep.warmup_fraction": 0.1}, track_id=7
        )
    assert not any(m == "PUT" for m, _ in fake.calls)


def test_set_floors_is_never_written_onto_someone_elses_benchmark():
    theirs = _quality_bench()
    theirs["created_by_user_id"] = 999
    fake = FakeLLMBench(existing={"bh-t": theirs})
    with pytest.raises(BindingRefused):
        binder_over(fake).set_floors(slug="bh-t", floors={"opencompass.gpqa_diamond": 0.8},
                                     track_id=7)
    assert not any(m == "PUT" for m, _ in fake.calls)


def test_repeated_edit_reuses_only_the_exact_sibling():
    fake = FakeLLMBench(existing={"bh-t": _quality_bench()})
    binder = binder_over(fake)
    change = {"perf_guidellm_sweep.requests_per_concurrency": 20}
    for _ in range(2):
        binder.set_params(slug="bh-t", params=change, track_id=7)
    assert len(fake.benchmarks) == 2 and binder.written_binding.adopted
    fake.benchmarks[binder.written_binding.slug]["export_modules"][0]["params"]["input_tokens"] = 1
    with pytest.raises(BindingRefused, match="different definition"):
        binder.set_params(slug="bh-t", params=change, track_id=7)


def test_measurement_only_needs_preview_and_seal_confirmation():
    fake = FakeLLMBench()
    doc = yaml.safe_load(YAML.format(marker=marker_for(7)))
    doc.update(measurement_only=True, modules=[dict(module_name="bfcl_v4", params={})])
    capabilities = {"preview_digest": "c" * 64}

    def handler(request):
        if request.url.path.endswith("/metric-preview"):
            assert json.loads(request.content)["measurement_only"]
            return httpx.Response(200, json=capabilities)
        if request.url.path.endswith("/seal"):
            assert request.url.params["expected_preview_digest"] == capabilities["preview_digest"]
        return fake(request)

    binder = binder_over(handler)
    args = dict(slug="bh-t", yaml_text=yaml.safe_dump(doc), track_id=7)
    with pytest.raises(BindingRefused, match="support"):
        binder.create(**args)
    assert not fake.benchmarks
    capabilities["measurement_only"] = True
    with pytest.raises(BindingRefused, match="measurement mode"):
        binder.create(**args)
    assert not fake.benchmarks["bh-t"]["is_locked"]
    fake.benchmarks.clear()

    def supporting(request):
        response = handler(request)
        if request.url.path.endswith("/import"):
            bench = fake.benchmarks["bh-t"]
            bench["measurement_only"] = True
            return httpx.Response(201, json=bench)
        return response

    binder = binder_over(supporting)
    assert binder.create(**args).locked
    with pytest.raises(BindingRefused, match="cannot forward"):
        binder.set_contest(slug="bh-t", contest_benchmark_id=4913, track_id=7)


@pytest.mark.parametrize(
    "template,gated",
    [
        ("bfcl-v4-tool-use-v1", False),
        ("bfcl-v4-multi-turn-long-context-v1", True),
    ],
)
def test_managed_gate_replacement_uses_track_contract(monkeypatch, template, gated):
    from app.plugin_api import compile_measurement

    from autotune_hub.benchmark_binding import Binding
    from autotune_hub.templates import Gate, TemplateError, fill, seed_template

    before = Gate(ttft_ms=2000, ttft_percentile="p90", min_request_output_tps=12)
    after = Gate(ttft_ms=3300, ttft_percentile="p99", min_request_output_tps=8)
    filled, _ = fill(
        seed_template(template),
        slug="t",
        name="t",
        description="",
        gate=before if gated else Gate(),
    )
    export, rules = compile_measurement(filled)
    binder = BenchmarkBinder()
    bench = {"id": 3, "config_hash": "abc", "is_locked": True}
    monkeypatch.setattr(binder, "_open", lambda **kw: (bench, export))
    monkeypatch.setattr(binder, "live", lambda slug: bench)

    def create(slug, yaml_text, track_id):
        return Binding(4, slug, "def", True, "active", True, document=yaml.safe_load(yaml_text))

    monkeypatch.setattr(binder, "create", create)
    if not gated:
        with pytest.raises(TemplateError, match="no module"):
            binder.reapply_gate(slug="t", track_id=9, gate=after, rules=rules)
        assert binder.written_binding is None
        return
    binder.reapply_gate(slug="t", track_id=9, gate=after, rules=rules)
    binding = binder.written_binding
    assert binding.generated_rules["bfcl_v4.request_output_tps"]["min"] == 8
    assert binding.generated_rules["bfcl_v4.ttft_p99_ms"]["max"] == 3300
    assert "bfcl_v4.ttft_p90_ms" not in binding.generated_rules
    module = binding.document["modules"][0]
    assert not module.get("metric_configs")
    assert "ttft_p99_ms" in module["params"]["required_metrics"]


def test_binding_measurement_only_cannot_silently_fall_back_to_native():
    bench = {**_catalog_bench(), "measurement_only": True, "description": "", "status": "active"}
    fake = FakeLLMBench({"example": bench})
    binder = binder_over(fake)
    with pytest.raises(BindingRefused, match="export"):
        binder.bind_existing("example")
    del bench["metric_catalog"], bench["metric_catalog_digest"]
    with pytest.raises(BindingRefused, match="catalog"):
        binder.bind_existing("example")
    assert all(method == "GET" for method, _ in fake.calls)


def test_reused_slug_and_short_hash_do_not_keep_evidence_across_identities():
    from autotune_hub.publications import needs_fresh_evidence

    before = {"benchmark_slug": "example", "benchmark_config_hash": "feedface",
              "benchmark_id": 11, "evaluation": {"benchmark_digest": "a" * 64}}
    assert not needs_fresh_evidence(before, dict(before))
    assert needs_fresh_evidence(before, {**before, "benchmark_id": 12})
    assert needs_fresh_evidence(before, {**before, "evaluation": {"benchmark_digest": "b" * 64}})


def test_new_track_preview_keeps_bfcl_instances_and_rejects_an_inconsistent_catalog(monkeypatch):
    from llm_metric_schema import MetricCatalog, registry

    from autotune_hub.api import tracks
    from autotune_hub.schemas import DEFAULT_GATE, TrackMetricPreview
    from autotune_hub.templates import seed_template

    doc = seed_template("bfcl-v4-tool-use-v1")
    doc["modules"].append(dict(doc["modules"][0], order_index=1))
    raw = MetricCatalog(
        definitions=[registry()["accuracy"], registry()["total_token_rate"]],
        instances=[{
            "instance": name, "module_name": "bfcl_v4", "benchmark_module_id": None,
            "axes": {"case_concurrency": "integer"},
            "capabilities": [{"id": "accuracy"}, {"id": "total_token_rate"}],
        } for name in ("bfcl_v4", "bfcl_v4#2")],
    ).model_dump(mode="json")
    response = {"measurement_only": True, "metric_catalog": raw, "preview_digest": "a" * 64}

    def handler(request):
        assert request.method == "POST" and request.url.path.endswith("/metric-preview")
        body = json.loads(request.content)
        assert body["measurement_only"] and len(body["modules"]) == 2
        assert "slug" not in body
        return httpx.Response(200, json=response)

    binder = binder_over(handler)
    monkeypatch.setattr(tracks, "BenchmarkBinder", lambda: binder)
    preview = tracks.preview_track_metrics(
        TrackMetricPreview(template="mixed", gate=DEFAULT_GATE), {"mixed": yaml.safe_dump(doc)}
    )
    choices = preview["metric_choices"]
    assert len(choices) == 4 and len({item["key"] for item in choices}) == 4
    assert {item["ref"]["instance"] for item in choices} == {"bfcl_v4", "bfcl_v4#2"}
    raw["instances"].pop()
    with pytest.raises(BindingRefused, match="consistent"):
        binder.preview_measurement(doc)
