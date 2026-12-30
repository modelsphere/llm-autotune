"""Tracks: one board per (model, card type), rules fixed by an admin, entries
that are a pasted command and a verified image — nothing else accepted.
"""

import copy
import json
from datetime import UTC, datetime, timedelta
from itertools import count

import httpx
import pytest
import pytest_asyncio
import yaml
from app.core.auth import create_token
from app.db.base import get_async_session
from app.db.models import Cluster, Node, NodeState, Pool, User
from app.main import app
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from autotune_hub.api import submissions as hub_api
from autotune_hub.api import tracks as tracks_api
from autotune_hub.benchmark_binding import Binding, BindingError, BindingRefused
from autotune_hub.models import BaselineMeasurement, BaselineSubmission, BaselineTrack
from autotune_hub.templates import apply_floors, apply_params
from tests.db import create_all

_counter = count()


class FakeBinder:
    """Stands in for the LLMBench side: records what would be created."""

    created: list[tuple[str, int, str]] = []
    existing: set[str] = set()
    refuse = False
    live_hash = "abc12345"
    contest: list[tuple[str, int, int | None]] = []
    contest_notes: list[str] = []
    regated: list[tuple[str, int, dict]] = []
    regate_hash = "beef9999"

    @staticmethod
    def prepare_template(document):
        # This fixture represents the pre-manifest service and its native archived rows.
        return document, {}

    def __init__(self, client=None):
        pass

    def create(self, *, slug, yaml_text, track_id):
        if FakeBinder.refuse:
            raise BindingRefused(f"benchmark {slug!r} already exists and is not ours")
        FakeBinder.created.append((slug, track_id, yaml_text))
        return Binding(benchmark_id=64, slug=slug, config_hash="abc12345", locked=True,
                       status="active", managed=True)

    def bind_existing(self, slug, *, track_id=None):
        # Stands for a benchmark somebody made by hand — never ours, whatever
        # track asks for it.
        return Binding(benchmark_id=1, slug=slug, config_hash="h1", locked=False,
                       status="active", managed=False)

    def set_contest(self, *, slug, contest_benchmark_id, track_id):
        FakeBinder.contest.append((slug, track_id, contest_benchmark_id))
        return list(FakeBinder.contest_notes)

    def replacement(self, slug, config_hash, pk=65):
        self.written_binding = Binding(benchmark_id=pk, slug=slug, config_hash=config_hash,
                                       locked=True, managed=True, status="active")

    def reapply_gate(self, *, slug, gate, track_id, expected_config_hash=""):
        self.replacement(slug + "-v1", FakeBinder.regate_hash)
        FakeBinder.regated.append((slug, track_id, gate.to_dict()))
        return FakeBinder.regate_hash, [f"redline ttft_{gate.ttft_percentile}_ms"]

    floored: list[tuple[str, int, dict]] = []
    floor_hash = "f100f100"

    def set_floors(self, *, slug, floors, track_id, expected_config_hash=""):
        self.replacement(slug, FakeBinder.floor_hash, 64)
        FakeBinder.floored.append((slug, track_id, dict(floors)))
        return FakeBinder.floor_hash, [f"redline {k} >= {v:g}" for k, v in floors.items()]

    paramed: list[tuple[str, int, dict]] = []
    param_hash = "9a9a9a9a"

    def set_params(self, *, slug, params, track_id, expected_config_hash=""):
        self.replacement(slug, FakeBinder.param_hash, 64)
        FakeBinder.paramed.append((slug, track_id, dict(params)))
        return FakeBinder.param_hash, [f"{k} = {v!r}" for k, v in params.items()]

    # The export the params editor loads and every preview diffs against —
    # two modules, because the module INSTANCE KEY is how a param is addressed.
    doc = {
        "name": "N", "slug": "bh-qwen-a100", "description": "D",
        "version": "1", "status": "active",
        "modules": [
            {"module_name": "perf_guidellm_sweep", "weight": 1.0, "order_index": 0,
             "skip_if_prev_failed": False,
             "params": {"input_tokens": 50000, "requests_per_concurrency": 10,
                        "slo_max_ttft_ms": 60000},
             "metric_configs": [{"key": "output_tps", "role": "score"}]},
            {"module_name": "opencompass", "weight": 0.0, "order_index": 1,
             "skip_if_prev_failed": False,
             "params": {"sample_cap_gpqa": 100, "avg_k_gpqa": 1,
                        "force_temperature": True},
             "metric_configs": [{"key": "gpqa_diamond", "role": "redline",
                                 "min_val": 0.6}]},
        ],
    }

    def read(self, *, slug, track_id):
        return copy.deepcopy(FakeBinder.doc)

    def preview_params(self, *, slug, params, track_id):
        # The real one runs apply_params on this track's OWN export, so the
        # "(was …)" in a preview is that track's value, not the editor's.
        return apply_params(copy.deepcopy(FakeBinder.doc), params)

    def get(self, slug):
        """Which slugs LLMBench already holds — what _free_slug probes."""
        taken = {made[0] for made in FakeBinder.created} | FakeBinder.existing
        return {"id": 64, "slug": slug, "config_hash": "abc12345"} if slug in taken else None

    def verified_export(self, slug, benchmark_id, config_hash):
        return {**copy.deepcopy(self.doc), "slug": slug}

    def live(self, slug):
        return {"id": 64, "config_hash": FakeBinder.live_hash, "is_locked": True,
                "status": "active"}

    def modules(self, slug):
        return [
            {"key": "perf_guidellm_sweep", "module_name": "perf_guidellm_sweep",
             "order_index": 0, "weight": 1.0, "is_scenario": True,
             "metrics": [{"key": "output_tps", "role": "score",
                          "min_val": None, "max_val": None}]},
            {"key": "opencompass", "module_name": "opencompass", "order_index": 1,
             "weight": 0.0, "is_scenario": False,
             "metrics": [{"key": "gpqa_diamond", "role": "redline",
                          "min_val": 0.7, "max_val": None},
                         {"key": "ifeval", "role": "display",
                          "min_val": None, "max_val": None}]},
        ]


@pytest_asyncio.fixture
async def stack(monkeypatch):
    monkeypatch.setattr(
        "autotune_hub.benchmark_binding.BenchmarkBinder.get",
        lambda self, slug: {"id": 64, "slug": slug, "config_hash": "abc12345"},
    )
    FakeBinder.created = []
    FakeBinder.existing = set()
    FakeBinder.refuse = False
    FakeBinder.contest = []
    FakeBinder.contest_notes = []
    FakeBinder.regated = []
    FakeBinder.regate_hash = "beef9999"
    FakeBinder.floored = []
    FakeBinder.floor_hash = "f100f100"
    FakeBinder.paramed = []
    FakeBinder.param_hash = "9a9a9a9a"
    FakeBinder.live_hash = "abc12345"
    monkeypatch.setattr(tracks_api, "BenchmarkBinder", FakeBinder)
    monkeypatch.setattr(hub_api, "_benchmark_catalog", lambda: None)

    name = f"bt_{next(_counter)}"
    db = f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true"
    engine = create_async_engine(db)
    async with engine.begin() as conn:
        await conn.run_sync(create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_session] = _session
    async with factory() as session:
        session.add(User(id=1, username="admin", password_hash="x", role="admin"))
        session.add(User(id=2, username="dev", password_hash="x", role="user"))
        cl = Cluster(id=1, name="ssh-default", driver="ssh_docker")
        session.add(cl)
        await session.flush()
        pool = Pool(id=1, name="pool-a100", cluster_id=cl.id, gpu_type="A100")
        session.add(pool)
        await session.flush()
        session.add(Node(name="gpu-5", pool_id=pool.id, host="10.0.0.5", ssh_user="root",
                         gpu_count=8))
        await session.commit()
        admin_token = create_token(await session.get(User, 1))
        user_token = create_token(await session.get(User, 2))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {admin_token}"
        yield http, factory, {"Authorization": f"Bearer {user_token}"}

    app.dependency_overrides.clear()
    await engine.dispose()


IMAGE = "registry.corp.example.com/inference/sglang:v0.5.15-cu129"


def _track(**overrides) -> dict:
    return {
        "slug": "qwen-a100",
        "name": "Qwen3.8-27B · A100",
        "model_name": "Qwen/Qwen3.8-27B",
        "served_model_name": "Qwen3.8-27B",
        "model_path": "/mnt/disk0/models/Qwen3.8-27B-FP8",
        "precision": "fp8",
        "gpu_type": "A100",
        "images": [{"engine": "sglang", "image": IMAGE, "label": "sglang 0.5.15"}],
        "gate": {"ttft_ms": 60000, "ttft_percentile": "p50", "min_request_output_tps": 15},
        **overrides,
    }


COMMAND = (
    "docker run -d --gpus all -e SGLANG_X=1 -v /somewhere/else:/model "
    f"{IMAGE} sglang serve --model-path /model --served-model-name whatever "
    "--tp-size 2 --mem-fraction-static 0.85"
)


async def _open_track(http, **overrides) -> dict:
    r = await http.post("/api/baseline-hub/tracks", json=_track(**overrides))
    assert r.status_code == 201, r.text
    return r.json()


async def test_hub_index_reads_only_membership_and_paged_legacy_summaries(stack):
    http, factory, as_user = stack
    track = await _open_track(http)
    other = await _open_track(http, slug="second", name="Second track")
    async with factory() as session:
        def submission(name, track_id, creator):
            return BaselineSubmission(
                name=name, served_model_name="model", model_path="/model", engine="sglang",
                image=IMAGE,
                track_id=track_id, created_by=creator, status="measured", engine_args={"tp": 2},
            )

        free = submission("free-form", None, 1)
        orphan = submission("orphaned", 999, 1)
        session.add_all([
            free, orphan, submission("dev entry", track["id"], 2),
            submission("dev retry", track["id"], 2), submission("admin entry", other["id"], 1),
        ])
        await session.flush()
        session.add_all([
            BaselineMeasurement(submission_id=orphan.id, served_model_name="model",
                                passed=False, objective_value=1),
            BaselineMeasurement(submission_id=orphan.id, served_model_name="model",
                                passed=True, objective_value=2, metrics={"extra": 42}),
        ])
        await session.commit()

    base = "/api/baseline-hub"
    assert (await http.get(f"{base}/my-track-slugs", headers=as_user)).json() == {
        "track_slugs": [track["slug"]],
    }
    assert (await http.get(f"{base}/my-track-slugs")).json() == {"track_slugs": [other["slug"]]}
    count_response = await http.get(f"{base}/legacy-submission-count", headers=as_user)
    assert count_response.json() == {"count": 2}
    response = await http.get(f"{base}/legacy-submissions", params={"limit": 1}, headers=as_user)
    assert response.status_code == 200, response.text
    page = response.json()
    row, = page["items"]
    assert row["id"] == page["next_cursor"] == orphan.id
    assert "engine_args" not in row
    assert row["latest_measurement"] == {"passed": True, "objective_value": 2, "score": None}
    second = (await http.get(f"{base}/legacy-submissions", params={"before": orphan.id})).json()
    assert [row["id"] for row in second["items"]] == [free.id]
    assert second["next_cursor"] is None
    options = await http.get(f"{base}/submission-options", params={"q": f"#{free.id}"})
    assert options.json() == [
        {"id": free.id, "name": free.name, "version": 1, "status": "measured"},
    ]
    scoped = await http.get(
        f"{base}/submission-options", params={"track_id": track["id"], "q": "DEV"},
    )
    assert [item["name"] for item in scoped.json()] == ["dev retry", "dev entry"]
    detail = await http.get(f"{base}/submissions/{free.id}")
    assert detail.json()["engine_args"] == {"tp": 2}


async def test_only_admins_open_tracks_and_the_benchmark_is_made_from_the_template(stack):
    http, _, as_user = stack
    denied = await http.post("/api/baseline-hub/tracks", json=_track(), headers=as_user)
    assert denied.status_code == 403

    track = await _open_track(http)
    assert track["status"] == "open"
    assert track["benchmark_slug"] == "bh-qwen-a100"
    assert track["benchmark_locked"] and track["benchmark_managed"]
    assert track["benchmark_config_hash"] == "abc12345"
    assert track["gate_text"] == "TTFT p50 ≤ 60000 ms, ≥ 15 tok/s per request"
    assert track["ranking_metric"] == "perf_guidellm_sweep.total_tpm_card_norm"

    slug, track_id, yaml_text = FakeBinder.created[0]
    assert slug == "bh-qwen-a100" and track_id == track["id"]
    assert "slo_max_ttft_ms: 60000.0" in yaml_text
    assert "slo_min_request_output_tps: 15.0" in yaml_text
    assert "Gate:" not in yaml_text and "per request" not in yaml_text
    assert f"autotune-baseline-hub track:{track['id']}" in yaml_text
    # The default template is the sweep + the quality floor, and the floor
    # rides into the created benchmark untouched by the gate.
    assert "input_tokens: 50000" in yaml_text
    assert "module_name: opencompass" in yaml_text
    assert "key: gpqa_diamond" in yaml_text and "min_val: 0.6" in yaml_text
    # Sampling is count-based; the durations are backstops, not the budget.
    assert "requests_per_concurrency: 10" in yaml_text and "max_seconds: 1800" in yaml_text

    listed = (await http.get("/api/baseline-hub/tracks", headers=as_user)).json()
    assert [t["slug"] for t in listed] == ["qwen-a100"]
    templates = (await http.get("/api/baseline-hub/track-templates", headers=as_user)).json()
    names = [t["name"] for t in templates]
    assert names == sorted(names) and "sweep-quality-v1" in names
    default = next(t for t in templates if t["name"] == "sweep-quality-v1")
    assert [m["module_name"] for m in default["modules"]] == [
        "perf_guidellm_sweep", "opencompass"
    ]
    # One-off repair templates are not offered for a new track, and the
    # form's default is the API's own.
    assert not any("backfill" in n for n in names)
    defaults = (await http.get("/api/baseline-hub/track-defaults", headers=as_user)).json()
    assert [t["name"] for t in templates if t["default"]] == [defaults["template"]]
    assert defaults["gate"]["ttft_ms"] == 8000 and defaults["max_run_minutes"] == 900


async def test_machine_registration_gates_entries_not_track_creation(stack):
    http, factory, as_user = stack
    track = await _open_track(http, gpu_type="H100")
    assert track["status"] == "open"
    url = "/api/baseline-hub/tracks/" + track["slug"]
    assert (await http.get(url, headers=as_user)).json()["has_registered_machine"] is False
    body = {"name": "test", "command": COMMAND}
    blocked = await http.post(url + "/submissions", json=body, headers=as_user)
    assert blocked.status_code == 409 and "H100" in blocked.json()["detail"]
    async with factory() as session:
        session.add(Node(name="new", host="10.0.0.6", ssh_user="root", gpu_count=8,
                         pool=Pool(cluster_id=1, name="h100", gpu_type="H100")))
        await session.commit()
    assert (await http.get(url, headers=as_user)).json()["has_registered_machine"] is True
    accepted = await http.post(url + "/submissions", json=body, headers=as_user)
    assert accepted.status_code == 201
    async with factory() as session:
        machine = await session.scalar(select(Node).where(Node.name == "new"))
        await session.delete(machine)
        await session.commit()
    assert (await http.get(url, headers=as_user)).json()["has_registered_machine"] is False
    retry = f"/api/baseline-hub/submissions/{accepted.json()['id']}/resubmit"
    assert (await http.post(retry, json={}, headers=as_user)).status_code == 409


async def test_duplicate_track_images_are_rejected(stack):
    http, _, _ = stack
    dup = await http.post("/api/baseline-hub/tracks", json=_track(images=[
        {"engine": "sglang", "image": IMAGE}, {"engine": "sglang", "image": IMAGE}]))
    assert dup.status_code == 422


async def test_a_refused_benchmark_leaves_a_draft_that_can_retry(stack):
    http, _, _ = stack
    FakeBinder.refuse = True
    track = await _open_track(http)
    assert track["status"] == "draft"
    assert "not ours" in track["benchmark_error"]
    assert track["benchmark_slug"] == ""

    blocked = await http.post(
        "/api/baseline-hub/tracks/qwen-a100/submissions",
        json={"name": "try", "command": COMMAND},
    )
    assert blocked.status_code == 409
    assert "not ready" in blocked.json()["detail"]

    FakeBinder.refuse = False
    retried = (await http.post("/api/baseline-hub/tracks/qwen-a100/retry-benchmark")).json()
    assert retried["status"] == "open" and retried["benchmark_error"] == ""


async def test_binding_an_existing_benchmark_is_recorded_as_unmanaged(stack):
    http, _, _ = stack
    track = await _open_track(http, bind_benchmark_slug="sweep-test")
    assert track["status"] == "open"
    assert track["benchmark_slug"] == "sweep-test"
    assert track["benchmark_managed"] is False and track["template"] == ""
    assert FakeBinder.created == []


async def test_an_entry_is_a_command_and_a_verified_image_and_nothing_else(stack):
    http, _, as_user = stack
    track = await _open_track(http)
    r = await http.post(
        "/api/baseline-hub/tracks/qwen-a100/submissions",
        json={"name": "cookbook", "command": COMMAND, "notes": "as pasted"},
        headers=as_user,
    )
    assert r.status_code == 201, r.text
    entry = r.json()
    assert entry["track_id"] == track["id"] and entry["track_slug"] == "qwen-a100"
    # everything the track fixes came from the track, not the paste
    assert entry["model_path"] == "/mnt/disk0/models/Qwen3.8-27B-FP8"
    assert entry["served_model_name"] == "Qwen3.8-27B"
    assert entry["image"] == IMAGE and entry["engine"] == "sglang"
    assert entry["gpu_type"] == "A100" and entry["precision"] == "fp8"
    assert entry["benchmark_slug"] == "bh-qwen-a100"
    assert entry["objective"] == {"target_metric": "perf_guidellm_sweep.total_tpm_card_norm"}
    # what the paste contributed
    assert entry["gpu_count"] == 2 and entry["cards"] == 2
    # the parser keeps values as the strings the shell saw; cards still count
    assert entry["engine_args"] == {"tp": "2", "mem_fraction_static": "0.85"}
    assert entry["extra_env"] == {"SGLANG_X": "1"}
    assert entry["extra_volumes"] == {}
    assert entry["created_by_name"] == "dev"
    assert entry["config_id"], "an entry points at the shared config it declares"

    detail = (await http.get("/api/baseline-hub/tracks/qwen-a100", headers=as_user)).json()
    assert detail["entry_count"] == 1 and detail["measured_count"] == 0
    assert [e["id"] for e in detail["entries"]] == [entry["id"]]
    assert detail["board"] == []


async def test_entries_are_held_to_the_verified_images_and_the_cards_that_exist(stack):
    http, _, _ = stack
    await _open_track(http)
    base = "/api/baseline-hub/tracks/qwen-a100/submissions"

    near_miss = await http.post(base, json={
        "name": "x", "image": "docker.io/lmsysorg/sglang:v0.5.15-cu129",
        "engine_args": {"tp": 1},
    })
    assert near_miss.status_code == 422
    assert "did you mean " + IMAGE in near_miss.json()["detail"]

    unknown = await http.post(base, json={"name": "x", "image": "vllm/vllm:latest",
                                          "engine_args": {"tp": 1}})
    assert unknown.status_code == 422 and "not a verified image" in unknown.json()["detail"]

    none = await http.post(base, json={"name": "x", "engine_args": {"tp": 1}})
    assert none.status_code == 422 and "pick one of" in none.json()["detail"]

    too_wide = await http.post(base, json={"name": "x", "image": IMAGE, "engine_args": {"tp": 16}})
    assert too_wide.status_code == 422
    assert "occupies 16 cards" in too_wide.json()["detail"]

    over_weights = await http.post(base, json={
        "name": "x", "image": IMAGE, "engine_args": {"tp": 1},
        "extra_volumes": {"/my/weights": "/model"},
    })
    assert over_weights.status_code == 422 and "/model" in over_weights.json()["detail"]

    no_config = await http.post(base, json={"name": "x", "image": IMAGE})
    assert no_config.status_code == 422


async def test_an_entry_can_span_two_nodes_with_the_world_split_evenly(stack):
    http, _, _ = stack
    await _open_track(http)
    base = "/api/baseline-hub/tracks/qwen-a100/submissions"

    ok = await http.post(base, json={
        "name": "pp2", "image": IMAGE, "engine_args": {"tp": 4, "pp": 2},
        "machine_count": 2,
    })
    assert ok.status_code == 201, ok.text
    body = ok.json()
    assert body["machine_count"] == 2
    assert body["gpu_count"] == 4, "gpu_count is the PER-MACHINE ask"
    assert body["cards"] == 8, "the config's world is still tp×dp×pp"

    uneven = await http.post(base, json={
        "name": "x", "image": IMAGE, "engine_args": {"tp": 3}, "machine_count": 2,
    })
    assert uneven.status_code == 422
    assert "does not divide" in uneven.json()["detail"]


def _measurement(sub_id, track_id, name, *, tpm, tpm2=5900.0, meets=True, meets2=True,
                 passed=True, breach=None, gpu_count=2, gpqa=0.92):
    bounds = [] if breach is None else [breach]
    return BaselineMeasurement(
        submission_id=sub_id, track_id=track_id, name=name, version=1,
        served_model_name="Qwen3.8-27B", engine="sglang", image=IMAGE, precision="fp8",
        gpu_type="A100", gpu_count=gpu_count, benchmark_slug="bh-qwen-a100",
        target_metric="perf_guidellm_sweep.total_tpm_card_norm",
        metrics={
            "perf_guidellm_sweep.total_tpm_card_norm": tpm,
            "perf_guidellm_sweep.output_tpm_card_norm": tpm * 0.03,
            # What guidellm calls the input rate: a mean over each request's
            # prefill window, inflated by overlap. The board must not use it.
            "perf_guidellm_sweep.input_tpm_card_norm": tpm * 1.8,
            "perf_guidellm_sweep.reported_concurrency": 6,
            "perf_guidellm_sweep.request_output_tps": 16.9,
            "perf_guidellm_sweep.ttft_p50_ms": 41200,
            "perf_guidellm_sweep.reported_level_meets_slo": meets,
            "perf_guidellm_sweep#2.total_tpm_card_norm": tpm2,
            "perf_guidellm_sweep#2.output_tpm_card_norm": tpm2 * 0.01,
            "perf_guidellm_sweep#2.reported_concurrency": 1,
            "perf_guidellm_sweep#2.request_output_tps": 12.8,
            "perf_guidellm_sweep#2.ttft_p50_ms": 38900,
            "perf_guidellm_sweep#2.reported_level_meets_slo": meets2,
            "opencompass.gpqa_diamond": gpqa,
            "opencompass.ifeval": 0.81,
        },
        module_reports=[
            {"module": "perf_guidellm_sweep", "module_name": "perf_guidellm_sweep",
             "params": {"input_tokens": 50000, "output_tokens": 1500}, "passed": passed,
             "bounds": bounds},
            {"module": "perf_guidellm_sweep#2", "module_name": "perf_guidellm_sweep",
             "params": {"input_tokens": 40000, "output_tokens": 300}, "passed": True,
             "bounds": []},
            {"module": "opencompass", "module_name": "opencompass",
             "params": {"sample_cap_gpqa": 50}, "passed": True,
             "bounds": [{"metric": "gpqa_diamond", "role": "redline", "min": 0.7,
                         "max": None, "actual": gpqa, "ok": gpqa >= 0.7}]},
        ],
        benchmark_config_hash="abc12345",
        score=100.0, objective_value=tpm, feasible=passed, passed=passed,
        engine_args={"tp": 2, "mem_fraction_static": 0.85},
        launch_command=f"docker run -d --name autotune-run-{sub_id} {IMAGE}",
    )


async def test_the_board_ranks_only_entries_that_pass_and_meet_the_gate_everywhere(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    ids = []
    for name in ("A", "B", "C", "D"):
        r = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": name, "image": IMAGE, "engine_args": {"tp": 2}})
        ids.append(r.json()["id"])
    async with factory() as session:
        session.add(_measurement(ids[0], track["id"], "A", tpm=21100.0))
        session.add(_measurement(ids[1], track["id"], "B", tpm=24400.0, gpu_count=1))
        session.add(_measurement(ids[2], track["id"], "C", tpm=30000.0, meets2=False))
        session.add(_measurement(ids[3], track["id"], "D", tpm=40000.0, passed=False, breach={
            "metric": "ttft_p99_ms", "role": "redline", "min": None, "max": 120000,
            "actual": 130000, "ok": False}))
        await session.commit()

    detail = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    board = detail["board"]
    assert [(r["name"], r["rank"]) for r in board] == [("B", 1), ("A", 2), ("D", None), ("C", None)]
    assert board[0]["value"] == 24400.0 and board[0]["gpu_count"] == 1  # cards are a column
    assert board[2]["unranked_reason"] == "did not pass: ttft_p99_ms 130000 > 120000"
    assert board[3]["unranked_reason"] == "gate missed in 40k + 300 (c1: 12.8 tok/s per request)"
    assert [s["label"] for s in board[0]["scenarios"]] == ["50k + 1.5k", "40k + 300"]
    assert board[0]["scenarios"][0]["tpm_card_norm"] == 24400.0
    assert board[0]["scenarios"][0]["meets_gate"] is True
    assert board[0]["submitted_by"] == "admin"
    # The leader is meant to be copied: its whole config rides on the row.
    assert board[0]["engine_args"] == {"tp": 2, "mem_fraction_static": 0.85}
    assert board[0]["launch_command"].startswith("docker run -d")
    assert detail["leader"]["name"] == "B" and detail["measured_count"] == 4

    listed = (await http.get("/api/baseline-hub/tracks")).json()
    assert listed[0]["leader"]["value"] == 24400.0 and listed[0]["entry_count"] == 4


async def test_adopt_attaches_the_legacy_rows_that_match(stack):
    http, factory, _ = stack
    track = await _open_track(http, bind_benchmark_slug="sweep-test")
    legacy = (await http.post("/api/baseline-hub/submissions", json={
        "name": "before tracks", "served_model_name": "Qwen3.8-27B",
        "model_path": "/mnt/disk0/models/Qwen3.8-27B-FP8", "engine": "sglang", "image": IMAGE,
        "engine_args": {"tp": 2}, "gpu_type": "A100", "gpu_count": 2,
        "benchmark_slug": "sweep-test",
    })).json()
    assert legacy["track_id"] is None
    other = (await http.post("/api/baseline-hub/submissions", json={
        "name": "other model", "served_model_name": "glm-5", "model_path": "/m",
        "engine": "sglang", "image": IMAGE, "engine_args": {"tp": 2}, "gpu_type": "A100",
        "gpu_count": 2, "benchmark_slug": "sweep-test",
    })).json()
    async with factory() as session:
        m = _measurement(legacy["id"], None, "before tracks", tpm=1000.0)
        m.benchmark_slug = "sweep-test"
        session.add(m)
        await session.commit()

    adopted = (await http.post("/api/baseline-hub/tracks/qwen-a100/adopt-submissions")).json()
    assert adopted == {"submissions": 1, "measurements": 1}
    again = (await http.post("/api/baseline-hub/tracks/qwen-a100/adopt-submissions")).json()
    assert again == {"submissions": 0, "measurements": 0}

    detail = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert [e["id"] for e in detail["entries"]] == [legacy["id"]]
    assert detail["board"][0]["name"] == "before tracks"
    untouched = (await http.get(f"/api/baseline-hub/submissions/{other['id']}")).json()
    assert untouched["track_id"] is None
    assert detail["id"] == track["id"]


async def test_a_new_version_stays_inside_its_track(stack):
    http, _, as_user = stack
    await _open_track(http)
    entry = (await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                             json={"name": "v1", "image": IMAGE, "engine_args": {"tp": 2}},
                             headers=as_user)).json()
    base = f"/api/baseline-hub/submissions/{entry['id']}/resubmit"

    fixed = await http.post(base, json={"model_path": "/elsewhere"}, headers=as_user)
    assert fixed.status_code == 422 and "fixed by track" in fixed.json()["detail"]
    bad_image = await http.post(base, json={"image": "vllm/vllm:latest"}, headers=as_user)
    assert bad_image.status_code == 422

    v2 = (await http.post(base, json={"engine_args": {"tp": 2, "chunked_prefill_size": 512}},
                          headers=as_user)).json()
    assert v2["version"] == 2 and v2["track_id"] == entry["track_id"]
    assert v2["track_slug"] == "qwen-a100" and v2["supersedes_id"] == entry["id"]

    await http.post("/api/baseline-hub/tracks/qwen-a100/retire")
    retired = await http.post(base, json={}, headers=as_user)
    assert retired.status_code == 409 and "retired" in retired.json()["detail"]
    new_entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                                json={"name": "late", "image": IMAGE, "engine_args": {"tp": 1}})
    assert new_entry.status_code == 409
    reopened = (await http.post("/api/baseline-hub/tracks/qwen-a100/reopen")).json()
    assert reopened["status"] == "open"


async def test_parse_in_track_mode_reports_what_the_track_overrode(stack):
    http, _, as_user = stack
    await _open_track(http)
    parsed = (await http.post("/api/baseline-hub/parse",
                              json={"command": COMMAND, "track": "qwen-a100"},
                              headers=as_user)).json()
    assert parsed["model_path"] == "/mnt/disk0/models/Qwen3.8-27B-FP8"
    assert parsed["served_model_name"] == "Qwen3.8-27B"
    assert parsed["track"]["image_verified"] is True
    assert parsed["track"]["image_suggestion"] == ""
    assert any(r.startswith("model path /somewhere/else") for r in parsed["track"]["replaced"])
    assert any(r.startswith("served model name whatever") for r in parsed["track"]["replaced"])
    assert parsed["cards"] == 2

    mirror = COMMAND.replace("registry.corp.example.com/inference/", "docker.io/lmsysorg/")
    near = (await http.post("/api/baseline-hub/parse",
                            json={"command": mirror, "track": "qwen-a100"})).json()
    assert near["track"]["image_verified"] is False
    assert near["track"]["image_suggestion"] == IMAGE

    missing = await http.post("/api/baseline-hub/parse", json={"command": COMMAND, "track": "nope"})
    assert missing.status_code == 404


async def test_free_form_submissions_are_admin_only_now(stack):
    http, _, as_user = stack
    body = {"name": "x", "served_model_name": "m", "model_path": "/m", "engine": "sglang",
            "image": IMAGE, "engine_args": {"tp": 1}, "gpu_type": "A100", "gpu_count": 1}
    denied = await http.post("/api/baseline-hub/submissions", json=body, headers=as_user)
    assert denied.status_code == 403
    assert (await http.post("/api/baseline-hub/submissions", json=body)).status_code == 200


async def test_the_live_benchmark_check_notices_drift(stack):
    http, _, _ = stack
    await _open_track(http)
    same = (await http.get("/api/baseline-hub/tracks/qwen-a100/benchmark")).json()
    assert same["drifted"] is False and same["live"]["config_hash"] == "abc12345"
    FakeBinder.live_hash = "deadbeef"
    moved = (await http.get("/api/baseline-hub/tracks/qwen-a100/benchmark")).json()
    assert moved["drifted"] is True and moved["recorded_config_hash"] == "abc12345"


async def test_track_edits_touch_only_what_does_not_change_the_measurement(stack):
    http, _, _ = stack
    await _open_track(http)
    edited = (await http.patch("/api/baseline-hub/tracks/qwen-a100", json={
        "cookbook_url": "https://docs.sglang.ai/cookbook/qwen",
        "images": [{"engine": "sglang", "image": IMAGE},
                   {"engine": "vllm", "image": "vllm/vllm-openai:v0.11"}],
        "max_run_minutes": 200,
    })).json()
    assert edited["cookbook_url"].endswith("/qwen") and len(edited["images"]) == 2
    assert edited["max_run_minutes"] == 200
    assert edited["slo"]["ttft_ms"] == 60000  # the gate is not on the update surface


async def test_the_benchmark_can_be_replaced_but_the_rows_it_measured_stop_ranking(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "A", "image": IMAGE, "engine_args": {"tp": 2}})
    async with factory() as session:
        session.add(_measurement(entry.json()["id"], track["id"], "A", tpm=21100.0))
        await session.commit()

    path = "/api/baseline-hub/tracks/qwen-a100/benchmark"
    unconfirmed = await http.post(path, json={"mode": "create"})
    assert unconfirmed.status_code == 409
    assert "stop ranking" in unconfirmed.json()["detail"]

    # The replacement takes the next name; the old benchmark is left alone.
    changed = await http.post(path, json={"mode": "create", "confirm": True})
    assert changed.status_code == 200, changed.text
    assert changed.json()["benchmark_slug"] == "bh-qwen-a100-v2"
    assert [made[0] for made in FakeBinder.created] == ["bh-qwen-a100", "bh-qwen-a100-v2"]

    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    assert board[0]["rank"] is None
    assert board[0]["unranked_reason"] == (
        "measured under bh-qwen-a100, not the track's bh-qwen-a100-v2"
    )
    listed = (await http.get("/api/baseline-hub/tracks")).json()
    assert listed[0]["leader"] is None


async def test_rebinding_the_same_benchmark_needs_no_confirmation(stack):
    """How an admin accepts a drift: re-read the live benchmark, keep the board."""
    http, factory, _ = stack
    track = await _open_track(http, bind_benchmark_slug="sweep-test")
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "A", "image": IMAGE, "engine_args": {"tp": 2}})
    async with factory() as session:
        m = _measurement(entry.json()["id"], track["id"], "A", tpm=21100.0)
        m.benchmark_slug = "sweep-test"
        m.benchmark_config_hash = "h1"  # the version the bound benchmark reads
        session.add(m)
        await session.commit()

    again = await http.post("/api/baseline-hub/tracks/qwen-a100/benchmark",
                            json={"mode": "bind", "bind_benchmark_slug": "sweep-test"})
    assert again.status_code == 200, again.text
    assert again.json()["benchmark_slug"] == "sweep-test"
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    assert board[0]["rank"] == 1


async def test_a_refused_benchmark_change_leaves_the_track_as_it_was(stack):
    http, _, as_user = stack
    await _open_track(http)
    FakeBinder.refuse = True
    refused = await http.post("/api/baseline-hub/tracks/qwen-a100/benchmark",
                              json={"mode": "create", "confirm": True})
    assert refused.status_code == 502
    track = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert track["status"] == "open" and track["benchmark_slug"] == "bh-qwen-a100"
    assert "not ours" in track["benchmark_error"]

    denied = await http.post("/api/baseline-hub/tracks/qwen-a100/benchmark",
                             json={"mode": "create"}, headers=as_user)
    assert denied.status_code == 403


async def test_the_board_reports_the_sustained_input_rate_not_the_prefill_mean(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "A", "image": IMAGE, "engine_args": {"tp": 2}})
    async with factory() as session:
        session.add(_measurement(entry.json()["id"], track["id"], "A", tpm=20000.0))
        await session.commit()

    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    scenario = board[0]["scenarios"][0]
    assert scenario["output_tpm_card_norm"] == 600.0
    # total minus output, not the 36000 the sweep reports as its input rate.
    assert scenario["input_tpm_card_norm"] == 19400.0


async def test_a_track_can_be_renamed_when_its_name_was_wrong(stack):
    """A track named without its quantization needs a way back — slug
    included, since the URL carried the mistake too. Its model does not
    change: the Hugging Face id is fixed when the track is made."""
    http, _, as_user = stack
    track = await _open_track(http, slug="qwen-a100")
    assert track["model_name"] == track["hf_model_id"] == "Qwen/Qwen3.8-27B"

    denied = await http.patch("/api/baseline-hub/tracks/qwen-a100",
                              json={"slug": "qwen-fp8-a100"}, headers=as_user)
    assert denied.status_code == 403

    renamed = (await http.patch("/api/baseline-hub/tracks/qwen-a100", json={
        "slug": "qwen-fp8-a100",
        "name": "Qwen3.8-27B-FP8 · A100",
        "served_model_name": "Qwen3.8-27B-FP8",
    })).json()
    assert renamed["slug"] == "qwen-fp8-a100"
    assert renamed["served_model_name"] == "Qwen3.8-27B-FP8"
    # The benchmark keeps the slug it was created under: renaming here never
    # renames anything on LLMBench.
    assert renamed["benchmark_slug"] == "bh-qwen-a100"
    alias = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert alias["slug"] == renamed["slug"] and alias["id"] == renamed["id"]
    assert (await http.get("/api/baseline-hub/tracks/qwen-fp8-a100")).status_code == 200

    same = await http.patch("/api/baseline-hub/tracks/qwen-fp8-a100",
                            json={"model_name": "Qwen/Qwen3.8-27B"})
    assert same.status_code == 200, "sending the id it has changes nothing"
    moved = await http.patch("/api/baseline-hub/tracks/qwen-fp8-a100",
                             json={"model_name": "Qwen/Qwen3.8-27B-FP8"})
    assert moved.status_code == 409 and "fixed when the track was made" in moved.json()["detail"]

    second = await _open_track(http, slug="other-a100", name="Other")
    clash = await http.patch(f"/api/baseline-hub/tracks/{second['slug']}",
                             json={"slug": "qwen-fp8-a100"})
    assert clash.status_code == 409


async def test_a_track_is_made_for_a_hugging_face_model(stack):
    """The model is named by its Hugging Face id, not by the weights folder."""
    http, factory, _ = stack
    folder = await http.post("/api/baseline-hub/tracks", json=_track(model_name="Qwen3.8-27B-FP8"))
    assert folder.status_code == 422

    # A track made before ids were required shows none, and takes one once.
    async with factory() as session:
        session.add(BaselineTrack(
            slug="old-a100", name="Old", status="open", model_name="Qwen3.8-27B",
            served_model_name="Qwen3.8-27B", model_path="/m", gpu_type="A100",
            images=[{"engine": "sglang", "image": IMAGE}], slo={}))
        await session.commit()
    old = (await http.get("/api/baseline-hub/tracks/old-a100")).json()
    assert old["model_name"] == "Qwen3.8-27B" and old["hf_model_id"] == ""
    set_once = (await http.patch("/api/baseline-hub/tracks/old-a100",
                                 json={"model_name": "Qwen/Qwen3.8-27B"})).json()
    assert set_once["hf_model_id"] == "Qwen/Qwen3.8-27B"
    again = await http.patch("/api/baseline-hub/tracks/old-a100",
                             json={"model_name": "Qwen/Other"})
    assert again.status_code == 409


async def test_quality_gates_become_board_columns_without_being_configured(stack):
    """A benchmark that adds a quality suite shows whether it passed. The
    board compares speed among configs that are all still correct, so the
    verdict is the cell; the scores live on the measurement."""
    http, factory, _ = stack
    track = await _open_track(http)
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "A", "image": IMAGE, "engine_args": {"tp": 2}})
    async with factory() as session:
        session.add(_measurement(entry.json()["id"], track["id"], "A", tpm=21100.0))
        await session.commit()

    row = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"][0]
    assert [(q["kind"], q["key"], q["value"], q["ok"]) for q in row["quality"]] == [
        ("module", "opencompass", None, True)
    ]

    # An admin can name the columns instead — including a display metric that
    # gates nothing and would never appear on its own.
    named = await http.patch("/api/baseline-hub/tracks/qwen-a100", json={"board_columns": [
        {"key": "opencompass.ifeval", "label": "IFEval"},
        {"key": "opencompass.gpqa_diamond", "label": ""},
    ]})
    assert named.status_code == 200
    row = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"][0]
    assert [(q["kind"], q["label"], q["value"]) for q in row["quality"]] == [
        ("metric", "IFEval", 0.81), ("metric", "gpqa_diamond", 0.92)
    ]
    assert row["quality"][1]["min"] == 0.7 and row["quality"][1]["ok"] is True

    # [] means "back to automatic", not "no columns".
    back = await http.patch("/api/baseline-hub/tracks/qwen-a100", json={"board_columns": []})
    assert back.status_code == 200 and back.json()["board_columns"] == []
    row = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"][0]
    assert [(q["kind"], q["key"]) for q in row["quality"]] == [("module", "opencompass")]


async def test_the_live_benchmark_offers_its_metrics_for_the_column_picker(stack):
    http, _, _ = stack
    await _open_track(http)
    live = (await http.get("/api/baseline-hub/tracks/qwen-a100/benchmark")).json()
    quality = [m for m in live["modules"] if not m["is_scenario"]]
    assert [m["key"] for m in live["modules"]] == ["perf_guidellm_sweep", "opencompass"]
    assert [(m["key"], m["role"]) for m in quality[0]["metrics"]] == [
        ("gpqa_diamond", "redline"), ("ifeval", "display")
    ]


async def test_a_failed_quality_suite_says_which_number_missed(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "A", "image": IMAGE, "engine_args": {"tp": 2}})
    async with factory() as session:
        m = _measurement(entry.json()["id"], track["id"], "A", tpm=21100.0, gpqa=0.41)
        m.module_reports[2]["passed"] = False
        m.passed = False
        session.add(m)
        await session.commit()

    row = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"][0]
    cell = row["quality"][0]
    assert cell["ok"] is False and cell["detail"] == "gpqa_diamond 0.41 < 0.7"


async def test_a_benchmark_edited_in_place_stops_its_old_rows_from_ranking(stack):
    """The slug cannot tell two versions apart — the config hash can. A row
    measured under the benchmark as it read yesterday is still a real
    measurement, but it is not comparable with today's."""
    http, factory, _ = stack
    track = await _open_track(http)
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "A", "image": IMAGE, "engine_args": {"tp": 2}})
    async with factory() as session:
        session.add(_measurement(entry.json()["id"], track["id"], "A", tpm=21100.0))
        await session.commit()
    assert (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"][0]["rank"] == 1

    # Someone edits the benchmark by hand: same slug, new hash. Re-binding it
    # records what it reads now — and the old row stops ranking, with the two
    # hashes named.
    FakeBinder.live_hash = "def67890"
    rebound = await http.post("/api/baseline-hub/tracks/qwen-a100/benchmark",
                              json={"mode": "bind", "bind_benchmark_slug": "bh-qwen-a100"})
    assert rebound.status_code == 200
    async with factory() as session:
        t = await session.get(BaselineTrack, track["id"])
        t.benchmark_config_hash = "def67890"
        await session.commit()

    row = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"][0]
    assert row["rank"] is None
    assert row["stale_benchmark"] is True
    assert row["unranked_reason"] == (
        "measured under bh-qwen-a100 @ abc12345; it now reads def67890"
    )


async def test_a_row_with_no_recorded_hash_cannot_cross_measurement_batches(stack):
    """Unverified historical evidence stays visible on the old batch."""
    http, factory, _ = stack
    track = await _open_track(http)
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "A", "image": IMAGE, "engine_args": {"tp": 2}})
    async with factory() as session:
        m = _measurement(entry.json()["id"], track["id"], "A", tpm=21100.0)
        m.benchmark_config_hash = ""
        session.add(m)
        t = await session.get(BaselineTrack, track["id"])
        t.benchmark_config_hash = "def67890"
        await session.commit()

    row = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"][0]
    assert row["rank"] is None and row["stale_benchmark"] is True


# -- the external contest board -------------------------------------------
#
# LLMBench decides contest forwarding from the BENCHMARK, so a track's board id
# is only real once it has been written onto the benchmark over there. These
# tests are about that push happening exactly when it should.


async def test_a_track_without_a_contest_board_never_calls_llmbench_about_one(stack):
    http, _, _ = stack
    track = await _open_track(http)
    assert track["contest_benchmark_id"] is None
    assert track["contest_error"] == ""
    assert FakeBinder.contest == []


async def test_a_contest_board_named_at_creation_is_pushed_onto_the_benchmark(stack):
    http, _, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    assert track["contest_benchmark_id"] == 4913
    assert track["contest_error"] == ""
    assert FakeBinder.contest == [("bh-qwen-a100", track["id"], 4913)]


async def test_an_admin_can_bind_and_unbind_the_board_after_the_fact(stack):
    http, _, as_user = stack
    track = await _open_track(http)
    slug = track["slug"]

    denied = await http.patch(
        f"/api/baseline-hub/tracks/{slug}",
        json={"contest_benchmark_id": 4913},
        headers=as_user,
    )
    assert denied.status_code == 403

    bound = await http.patch(
        f"/api/baseline-hub/tracks/{slug}", json={"contest_benchmark_id": 4913}
    )
    assert bound.status_code == 200
    assert bound.json()["contest_benchmark_id"] == 4913
    assert FakeBinder.contest[-1] == ("bh-qwen-a100", track["id"], 4913)

    # 0 unbinds — and it has to REACH LLMBench, which holds the binding.
    cleared = await http.patch(
        f"/api/baseline-hub/tracks/{slug}", json={"contest_benchmark_id": 0}
    )
    assert cleared.status_code == 200
    assert cleared.json()["contest_benchmark_id"] is None
    assert FakeBinder.contest[-1] == ("bh-qwen-a100", track["id"], None)


async def test_a_replacement_benchmark_gets_the_board_written_onto_it_too(stack):
    """The board lives on the benchmark, so a track that swaps benchmarks would
    silently stop forwarding if the push did not follow it."""
    http, _, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    FakeBinder.contest = []

    changed = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/benchmark",
        json={"mode": "create", "template": "sweep-v1", "confirm": True},
    )
    assert changed.status_code == 200, changed.text
    new_slug = changed.json()["benchmark_slug"]
    assert new_slug != "bh-qwen-a100"  # the old one keeps its rows
    assert FakeBinder.contest == [(new_slug, track["id"], 4913)]


async def test_a_board_cannot_be_set_on_a_benchmark_the_platform_did_not_create(stack):
    """Binding a hand-made benchmark is read-only, always. The admin's id would
    otherwise sit on our row doing nothing at all."""
    http, _, _ = stack
    track = await _open_track(
        http, bind_benchmark_slug="sweep-test", contest_benchmark_id=4913
    )
    assert track["benchmark_managed"] is False
    assert FakeBinder.contest == []
    assert "did not create" in track["contest_error"]
    assert "sweep-test" in track["contest_error"]


async def test_an_llmbench_that_cannot_gate_on_all_modules_passing_says_so(stack):
    """Until LLMBench ships the all-pass gate it accepts the board id and drops
    the flag silently. The admin has to learn that from the track."""
    http, _, _ = stack
    FakeBinder.contest_notes = [
        "bound to the contest board, but this LLMBench did not accept the all-pass "
        "gate — until it does, an entry that FAILS the gate is still forwarded"
    ]
    track = await _open_track(http, contest_benchmark_id=4913)
    assert track["contest_benchmark_id"] == 4913
    assert "did not accept the all-pass gate" in track["contest_error"]


# -- the entrant's own contest token ---------------------------------------


async def _entry_token(factory, submission_id: int) -> str:
    from app.core.secrets import decrypt_secret

    from autotune_hub.models import BaselineSubmission

    async with factory() as session:
        sub = await session.get(BaselineSubmission, submission_id)
        return decrypt_secret(sub.contest_api_token_enc)


async def test_an_entry_is_forwarded_under_the_token_its_submitter_typed(stack):
    http, factory, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND, "contest_api_token": "ct_typed"},
    )
    assert r.status_code == 201, r.text
    assert await _entry_token(factory, r.json()["id"]) == "ct_typed"


async def test_a_saved_token_is_the_shortcut_for_not_retyping_it(stack):
    http, factory, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    await http.put("/api/auth/me/contest-token", json={"token": "ct_saved"})

    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND},
    )
    assert r.status_code == 201, r.text
    assert await _entry_token(factory, r.json()["id"]) == "ct_saved"


async def test_a_typed_token_wins_over_the_saved_one(stack):
    http, factory, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    await http.put("/api/auth/me/contest-token", json={"token": "ct_saved"})

    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND, "contest_api_token": "ct_typed"},
    )
    assert await _entry_token(factory, r.json()["id"]) == "ct_typed"


async def test_remembering_a_token_saves_it_for_next_time(stack):
    http, _, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    before = await http.get("/api/auth/me/contest-token")
    assert before.json()["has_contest_token"] is False

    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND,
              "contest_api_token": "ct_typed", "remember_contest_token": True},
    )
    assert r.status_code == 201, r.text
    after = await http.get("/api/auth/me/contest-token")
    assert after.json()["has_contest_token"] is True


async def test_a_typed_token_is_not_saved_unless_asked(stack):
    http, _, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND, "contest_api_token": "ct_typed"},
    )
    assert (await http.get("/api/auth/me/contest-token")).json()["has_contest_token"] is False


async def test_clearing_a_saved_token_does_not_rewrite_an_entry_in_flight(stack):
    """The entry keeps the token it was submitted with. Anything else would
    change how a running entry is forwarded, hours after it was entered."""
    http, factory, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    await http.put("/api/auth/me/contest-token", json={"token": "ct_saved"})
    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND},
    )
    entry = r.json()["id"]

    await http.delete("/api/auth/me/contest-token")
    assert await _entry_token(factory, entry) == "ct_saved"


async def test_an_entry_with_no_token_anywhere_is_accepted_and_simply_not_forwarded(stack):
    """A track with a contest board still measures and ranks entrants who do
    not want to be posted there."""
    http, factory, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND},
    )
    assert r.status_code == 201, r.text
    assert await _entry_token(factory, r.json()["id"]) == ""


async def test_the_entry_response_never_carries_the_token_back(stack):
    http, _, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND, "contest_api_token": "ct_typed"},
    )
    assert "ct_typed" not in r.text


async def test_a_new_version_keeps_being_forwarded_like_the_one_it_supersedes(stack):
    """A resubmission is the same entrant entering again; losing the token
    would silently drop the new version off the contest board."""
    http, factory, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    first = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND, "contest_api_token": "ct_typed"},
    )
    again = await http.post(
        f"/api/baseline-hub/submissions/{first.json()['id']}/resubmit",
        json={"notes": "v2"},
    )
    assert again.status_code == 200, again.text
    assert "ct_typed" not in again.text
    assert await _entry_token(factory, again.json()["id"]) == "ct_typed"


# -- changing the gate -----------------------------------------------------
#
# Gate changes publish a sealed sibling with a fresh measurement batch.
# An external contest binding must first be removed.


NEW_GATE = {"ttft_ms": 8000, "ttft_percentile": "p50", "min_request_output_tps": 20}


async def test_changing_the_gate_binds_the_new_sealed_benchmark(stack):
    http, _, _ = stack
    track = await _open_track(http)
    assert track["benchmark_config_hash"] == "abc12345"

    changed = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/gate", json={"gate": NEW_GATE}
    )
    assert changed.status_code == 200, changed.text
    body = changed.json()
    assert body["slo"] == {"ttft_ms": 8000, "ttft_percentile": "p50",
                           "min_request_output_tps": 20}
    assert body["gate_text"] == "TTFT p50 ≤ 8000 ms, ≥ 20 tok/s per request"
    assert body["benchmark_slug"] == "bh-qwen-a100-v1"
    assert body["benchmark_id"] == 65
    assert body["benchmark_config_hash"] == "beef9999"
    assert FakeBinder.regated == [("bh-qwen-a100", track["id"], NEW_GATE)]


async def test_a_gate_change_needs_confirmation_once_rows_were_measured(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    async with factory() as session:
        session.add(
            BaselineMeasurement(
                track_id=track["id"], submission_id=1, name="e1", version=1,
                served_model_name="Qwen3.8-27B-FP8", model_path="/m", engine="sglang",
                image=IMAGE, gpu_type="A100", gpu_count=2, benchmark_slug="bh-qwen-a100",
                passed=True, metrics={}, target_metric="perf_guidellm_sweep.total_tpm_card_norm",
            )
        )
        await session.commit()

    refused = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/gate", json={"gate": NEW_GATE}
    )
    assert refused.status_code == 409
    assert "stop ranking" in refused.json()["detail"]
    assert FakeBinder.regated == []  # LLMBench was not touched

    forced = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/gate",
        json={"gate": NEW_GATE, "confirm": True},
    )
    assert forced.status_code == 200, forced.text
    assert len(FakeBinder.regated) == 1


async def test_re_applying_the_same_gate_needs_no_confirmation(stack):
    """How a benchmark somebody edited by hand is put back."""
    http, factory, _ = stack
    track = await _open_track(http)
    async with factory() as session:
        session.add(
            BaselineMeasurement(
                track_id=track["id"], submission_id=1, name="e1", version=1,
                served_model_name="Q", model_path="/m", engine="sglang", image=IMAGE,
                gpu_type="A100", gpu_count=2, benchmark_slug="bh-qwen-a100",
                passed=True, metrics={}, target_metric="x",
            )
        )
        await session.commit()

    same = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/gate",
        json={"gate": {"ttft_ms": 60000, "ttft_percentile": "p50",
                       "min_request_output_tps": 15}},
    )
    assert same.status_code == 200, same.text
    assert len(FakeBinder.regated) == 1


async def test_the_gate_of_a_benchmark_the_platform_did_not_create_is_not_ours_to_change(stack):
    http, _, _ = stack
    track = await _open_track(http, bind_benchmark_slug="sweep-test")
    refused = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/gate",
        json={"gate": NEW_GATE, "confirm": True},
    )
    assert refused.status_code == 409
    assert "not created by the platform" in refused.json()["detail"]
    assert FakeBinder.regated == []


async def test_only_admins_change_a_gate(stack):
    http, _, as_user = stack
    track = await _open_track(http)
    denied = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/gate",
        json={"gate": NEW_GATE}, headers=as_user,
    )
    assert denied.status_code == 403


# -- the name an entry is published under ----------------------------------


async def _entry_contributor(factory, submission_id: int) -> str:
    from autotune_hub.models import BaselineSubmission

    async with factory() as session:
        return (await session.get(BaselineSubmission, submission_id)).contributor


async def test_an_entry_is_published_under_the_name_its_submitter_typed(stack):
    http, factory, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND, "contributor": "Example Inference Team"},
    )
    assert r.status_code == 201, r.text
    assert await _entry_contributor(factory, r.json()["id"]) == "Example Inference Team"


async def test_a_saved_contributor_is_the_shortcut_for_not_retyping_it(stack):
    http, factory, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    await http.put("/api/auth/me/contributor", json={"contributor": "Team Alpha"})
    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND},
    )
    assert await _entry_contributor(factory, r.json()["id"]) == "Team Alpha"


async def test_with_nothing_saved_an_entry_is_published_under_the_username(stack):
    """Never blank: LLMBench skips forwarding entirely on an empty
    contributor, so there is always a name."""
    http, factory, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND},
    )
    assert await _entry_contributor(factory, r.json()["id"]) == "admin"


async def test_a_typed_contributor_is_only_saved_when_asked(stack):
    http, _, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND, "contributor": "Once Off"},
    )
    assert (await http.get("/api/auth/me")).json()["contributor"] == ""

    await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e2", "command": COMMAND, "contributor": "Team Alpha",
              "remember_contributor": True},
    )
    assert (await http.get("/api/auth/me")).json()["contributor"] == "Team Alpha"


async def test_changing_your_saved_name_does_not_rename_an_entry_in_flight(stack):
    http, factory, _ = stack
    track = await _open_track(http, contest_benchmark_id=4913)
    await http.put("/api/auth/me/contributor", json={"contributor": "Team Alpha"})
    r = await http.post(
        f"/api/baseline-hub/tracks/{track['slug']}/submissions",
        json={"name": "e1", "command": COMMAND},
    )
    entry = r.json()["id"]
    await http.put("/api/auth/me/contributor", json={"contributor": "Team Beta"})
    assert await _entry_contributor(factory, entry) == "Team Alpha"


# -- confirming a baseline ---------------------------------------------------
#
# The quality floor cannot be known before the first sound entry is measured,
# and setting it from that entry used to move the benchmark's hash and throw
# the entry off its own board. Confirming keeps the old hash comparable and
# derives the floors from the entry's scores.


async def _three_rows(http, factory, track):
    """The baseline (gpqa 0.92), a sound tune (0.90) and a degraded one (0.80)."""
    ids = {}
    for name, tpm, gpqa in (("base", 20000.0, 0.92), ("tune", 22000.0, 0.90),
                            ("fast-but-dumb", 25000.0, 0.80)):
        entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                                json={"name": name, "image": IMAGE, "engine_args": {"tp": 2}})
        async with factory() as session:
            m = _measurement(entry.json()["id"], track["id"], name, tpm=tpm, gpqa=gpqa)
            session.add(m)
            await session.commit()
            ids[name] = m.id
    return ids


async def test_a_dry_run_plans_the_floors_and_says_who_drops(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    ids = await _three_rows(http, factory, track)

    plan = await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                           json={"measurement_id": ids["base"], "dry_run": True})
    assert plan.status_code == 200, plan.text
    body = plan.json()
    # 0.92 less 5 points, less the epsilon, from the floor the benchmark
    # already held at 0.7.
    assert body["floors"] == [
        {"key": "opencompass.gpqa_diamond", "score": 0.92, "previous_min": 0.7,
         "floor": 0.869999}
    ]
    assert [(d["name"], d["reason"]) for d in body["drops"]] == [
        ("fast-but-dumb", "below the confirmed quality floor: gpqa_diamond 0.8 < 0.869999")
    ]
    assert body["track"] is None
    assert FakeBinder.floored == []  # nothing written
    # Nothing on the track moved either — the degraded row still leads.
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    assert board[0]["name"] == "fast-but-dumb" and board[0]["rank"] == 1


async def test_confirming_writes_the_floors_and_invalidates_nothing(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    ids = await _three_rows(http, factory, track)

    done = await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                           json={"measurement_id": ids["base"]})
    assert done.status_code == 200, done.text
    # Written onto the benchmark, in place.
    assert FakeBinder.floored == [
        ("bh-qwen-a100", track["id"], {"opencompass.gpqa_diamond": 0.869999})
    ]
    t = done.json()["track"]
    assert t["benchmark_slug"] == "bh-qwen-a100" and t["benchmark_id"] == 64
    # New hash current, old hash kept as comparable.
    assert t["benchmark_config_hash"] == "f100f100"
    assert t["benchmark_config_hashes"] == ["abc12345"]
    assert t["quality_floors"] == {"opencompass.gpqa_diamond": 0.869999}
    assert t["reference"]["measurement_id"] == ids["base"]
    assert t["reference"]["scores"] == {"opencompass.gpqa_diamond": 0.92}
    assert t["reference"]["margin_points"] == 5.0
    assert t["reference"]["confirmed_by"] == "admin"

    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    by = {r["name"]: r for r in board}
    # Not stale — the rows measured under the old hash still compare.
    assert all(r["stale_benchmark"] is False for r in board)
    # The sound tune leads, the baseline is second and flagged, the degraded
    # one is off the ranking with the floor it now misses on the row.
    assert by["tune"]["rank"] == 1
    assert by["base"]["rank"] == 2 and by["base"]["is_reference"] is True
    assert by["fast-but-dumb"]["rank"] is None
    assert by["fast-but-dumb"]["unranked_reason"] == (
        "below the confirmed quality floor: gpqa_diamond 0.8 < 0.869999"
    )
    cell = by["fast-but-dumb"]["quality"][0]
    assert cell["ok"] is False and cell["detail"] == "gpqa_diamond 0.8 < 0.869999 (confirmed floor)"
    # A passing row's cell still reads as the benchmark judged it.
    assert by["tune"]["quality"][0]["ok"] is True

    # Later rows carry the new hash and rank alongside the old ones.
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "later", "image": IMAGE, "engine_args": {"tp": 2}})
    async with factory() as session:
        m = _measurement(entry.json()["id"], track["id"], "later", tpm=23000.0, gpqa=0.9)
        m.benchmark_config_hash = "f100f100"
        session.add(m)
        await session.commit()
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    assert [r["name"] for r in board if r["rank"]] == ["later", "tune", "base"]


async def test_the_margin_and_the_floors_can_be_set_by_hand(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    ids = await _three_rows(http, factory, track)

    # A wider margin, and a display-only score promoted to a floor by hand.
    done = await http.post("/api/baseline-hub/tracks/qwen-a100/reference", json={
        "measurement_id": ids["base"], "margin_points": 10,
        "floors": {"opencompass.ifeval": 0.75},
    })
    assert done.status_code == 200, done.text
    assert [(f["key"], f["floor"], f["previous_min"]) for f in done.json()["floors"]] == [
        ("opencompass.gpqa_diamond", 0.819999, 0.7), ("opencompass.ifeval", 0.75, None),
    ]
    assert FakeBinder.floored[0][2] == {"opencompass.gpqa_diamond": 0.819999,
                                        "opencompass.ifeval": 0.75}


async def test_a_baseline_has_to_be_sound_and_comparable(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    ids = await _three_rows(http, factory, track)

    # A floor above the baseline's own score would un-rank the baseline.
    silly = await http.post("/api/baseline-hub/tracks/qwen-a100/reference", json={
        "measurement_id": ids["base"], "floors": {"opencompass.gpqa_diamond": 0.95},
    })
    assert silly.status_code == 422 and "un-rank it" in silly.json()["detail"]

    # A metric the run never reported cannot be floored from it.
    unknown = await http.post("/api/baseline-hub/tracks/qwen-a100/reference", json={
        "measurement_id": ids["base"], "floors": {"opencompass.mmlu_pro": 0.5},
    })
    assert unknown.status_code == 422

    # A row that failed the benchmark is no baseline.
    async with factory() as session:
        m = await session.get(BaselineMeasurement, ids["tune"])
        m.passed = False
        await session.commit()
    failed = await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                             json={"measurement_id": ids["tune"]})
    assert failed.status_code == 409 and "did not pass" in failed.json()["detail"]

    # Nor is a row from a version of the benchmark the track no longer compares with.
    async with factory() as session:
        m = await session.get(BaselineMeasurement, ids["fast-but-dumb"])
        m.benchmark_config_hash = "0ld0ld00"
        await session.commit()
    stale = await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                            json={"measurement_id": ids["fast-but-dumb"]})
    assert stale.status_code == 409 and "no longer compares" in stale.json()["detail"]

    # Somebody else's row, a benchmark that is not ours, a non-admin.
    missing = await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                              json={"measurement_id": 9999})
    assert missing.status_code == 404
    assert FakeBinder.floored == []


async def test_only_admins_confirm_and_only_on_a_managed_benchmark(stack):
    http, factory, user = stack
    track = await _open_track(http)
    ids = await _three_rows(http, factory, track)
    denied = await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                             json={"measurement_id": ids["base"]}, headers=user)
    assert denied.status_code == 403

    bound = await _open_track(http, slug="hand", name="hand", bind_benchmark_slug="sweep-test")
    assert bound["benchmark_managed"] is False
    refused = await http.post("/api/baseline-hub/tracks/hand/reference",
                              json={"measurement_id": ids["base"]})
    assert refused.status_code == 409 and "not created by the platform" in refused.json()["detail"]


async def test_a_gate_change_after_confirmation_starts_the_lineage_over(stack):
    """A moved gate moves the sweep's own search: nothing older compares, the
    lineage included. A same-gate re-apply, by contrast, keeps it."""
    http, factory, _ = stack
    track = await _open_track(http)
    ids = await _three_rows(http, factory, track)
    await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                    json={"measurement_id": ids["base"]})

    same = await http.post("/api/baseline-hub/tracks/qwen-a100/gate", json={"gate": {
        "ttft_ms": 60000, "ttft_percentile": "p50", "min_request_output_tps": 15}})
    assert same.status_code == 200, same.text
    assert same.json()["benchmark_config_hash"] == "beef9999"
    assert same.json()["benchmark_config_hashes"] == ["abc12345", "f100f100"]
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    assert [r["name"] for r in board if r["rank"]] == ["tune", "base"]

    FakeBinder.regate_hash = "cafe0001"
    moved = await http.post("/api/baseline-hub/tracks/qwen-a100/gate",
                            json={"gate": NEW_GATE, "confirm": True})
    assert moved.status_code == 200, moved.text
    assert moved.json()["benchmark_config_hashes"] == []
    # The floors and the reference stay: they are still on the benchmark.
    assert moved.json()["quality_floors"] == {"opencompass.gpqa_diamond": 0.869999}
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    assert all(r["rank"] is None and r["stale_benchmark"] for r in board)


async def test_a_replacement_benchmark_forgets_the_confirmation(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    ids = await _three_rows(http, factory, track)
    await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                    json={"measurement_id": ids["base"]})
    FakeBinder.existing = {"bh-qwen-a100"}
    replaced = await http.post("/api/baseline-hub/tracks/qwen-a100/benchmark",
                               json={"mode": "create", "confirm": True})
    assert replaced.status_code == 200, replaced.text
    body = replaced.json()
    assert body["benchmark_slug"] == "bh-qwen-a100-v2"
    assert body["benchmark_config_hashes"] == []
    assert body["quality_floors"] == {} and body["reference"] == {}


async def test_a_redline_can_be_moved_without_invalidating_anything(stack):
    """The uptime bar, say: everyone's rule rather than this model's. Rows
    keep their own frozen verdicts — nothing is re-judged."""
    http, factory, _ = stack
    track = await _open_track(http)
    ids = await _three_rows(http, factory, track)

    moved = await http.post("/api/baseline-hub/tracks/qwen-a100/redlines",
                            json={"floors": {"perf_guidellm_sweep.uptime": 1.0}})
    assert moved.status_code == 200, moved.text
    assert FakeBinder.floored == [
        ("bh-qwen-a100", track["id"], {"perf_guidellm_sweep.uptime": 1.0})
    ]
    body = moved.json()
    assert body["benchmark_config_hash"] == "f100f100"
    assert body["benchmark_config_hashes"] == ["abc12345"]
    assert body["quality_floors"] == {}  # not a confirmed floor; nothing re-judged
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    assert [r["name"] for r in board if r["rank"]] == ["fast-but-dumb", "tune", "base"]

    # Moving it again does not duplicate the lineage entry.
    FakeBinder.floor_hash = "f200f200"
    again = await http.post("/api/baseline-hub/tracks/qwen-a100/redlines",
                            json={"floors": {"perf_guidellm_sweep.uptime": 0.99}})
    assert again.json()["benchmark_config_hashes"] == ["abc12345", "f100f100"]

    empty = await http.post("/api/baseline-hub/tracks/qwen-a100/redlines", json={"floors": {}})
    assert empty.status_code == 422
    assert ids  # rows untouched


async def test_sharper_sampling_keeps_the_board_and_a_real_change_does_not(stack):
    """A level sampled longer measures the same thing more accurately, so the
    admin may declare it comparable and nothing drops. Anything else is a new
    workload: the rows stay visible and stop ranking, gate-style."""
    http, factory, _ = stack
    track = await _open_track(http)
    ids = await _three_rows(http, factory, track)

    sharper = await http.post("/api/baseline-hub/tracks/qwen-a100/params", json={
        "params": {"perf_guidellm_sweep.requests_per_concurrency": 20,
                   "perf_guidellm_sweep.warmup_fraction": 0.1},
        "comparable": True,
        "note": "per-level probe was too short to be repeatable",
    })
    assert sharper.status_code == 200, sharper.text
    assert FakeBinder.paramed == [(
        "bh-qwen-a100", track["id"],
        {"perf_guidellm_sweep.requests_per_concurrency": 20,
         "perf_guidellm_sweep.warmup_fraction": 0.1},
    )]
    body = sharper.json()
    assert body["benchmark_config_hash"] == "9a9a9a9a"
    assert body["benchmark_config_hashes"] == ["abc12345"]
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    assert [r["name"] for r in board if r["rank"]] == ["fast-but-dumb", "tune", "base"]

    # Not declared comparable, and rows exist: the un-ranking needs saying out loud.
    FakeBinder.param_hash = "9b9b9b9b"
    blocked = await http.post("/api/baseline-hub/tracks/qwen-a100/params", json={
        "params": {"perf_guidellm_sweep.input_tokens": 4000}})
    assert blocked.status_code == 409
    assert "stop ranking" in blocked.json()["detail"]
    assert len(FakeBinder.paramed) == 1  # nothing was written on the way to the refusal

    changed = await http.post("/api/baseline-hub/tracks/qwen-a100/params", json={
        "params": {"perf_guidellm_sweep.input_tokens": 4000}, "confirm": True})
    assert changed.status_code == 200, changed.text
    assert changed.json()["benchmark_config_hashes"] == []
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    assert all(r["rank"] is None and r["stale_benchmark"] for r in board)
    assert ids


async def test_params_need_a_benchmark_the_platform_owns(stack):
    http, _, _ = stack
    await _open_track(http)
    empty = await http.post("/api/baseline-hub/tracks/qwen-a100/params", json={"params": {}})
    assert empty.status_code == 422

    bound = await _open_track(http, slug="hand", name="hand",
                              bind_benchmark_slug="sweep-test")
    assert bound["benchmark_managed"] is False
    refused = await http.post("/api/baseline-hub/tracks/hand/params", json={
        "params": {"perf_guidellm_sweep.warmup_fraction": 0.1}, "comparable": True})
    assert refused.status_code == 409
    assert not FakeBinder.paramed


async def test_moving_a_confirmed_floor_moves_the_copy_the_board_judges_on(stack):
    """`quality_floors` is the board's copy of a confirmed floor. A redline
    move that left it behind would have the board re-judging rows against a
    number the benchmark no longer holds."""
    http, factory, _ = stack
    track = await _open_track(http)
    ids = await _three_rows(http, factory, track)
    await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                    json={"measurement_id": ids["base"]})
    before = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert before["quality_floors"] == {"opencompass.gpqa_diamond": 0.869999}

    moved = await http.post("/api/baseline-hub/tracks/qwen-a100/redlines", json={
        "floors": {"opencompass.gpqa_diamond": 0.8, "perf_guidellm_sweep.uptime": 0.99},
    })
    assert moved.status_code == 200, moved.text
    body = moved.json()
    # The confirmed floor followed; uptime did NOT join it — the board must not
    # start re-judging rows against a floor no baseline ever confirmed.
    assert body["quality_floors"] == {"opencompass.gpqa_diamond": 0.8}
    assert body["reference"]["measurement_id"] == ids["base"]  # what was confirmed stands
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    ranked = [r["name"] for r in board if r["rank"]]
    assert "fast-but-dumb" in ranked  # 0.8 lets the row the 0.87 floor had dropped back in


def test_the_floor_sits_just_under_the_score_a_question_count_can_land_on():
    """5 points under 17/20 must let a later 16/20 pass, and 0.9 − 0.05 in a
    float is 0.8500000000000001 — the epsilon is what keeps 17/20 passing."""
    from autotune_hub.api.tracks import floor_below

    assert floor_below(0.85, 5) == 0.799999
    assert 16 / 20 >= floor_below(0.85, 5)
    assert 17 / 20 >= floor_below(0.90, 5)
    assert 16 / 20 < floor_below(0.90, 5)
    assert floor_below(0.92, 0) == 0.919999


async def test_the_gate_s_redlines_are_not_the_redlines_endpoint_s_to_move(stack):
    http, _, _ = stack
    await _open_track(http)

    for metric in ("ttft_p50_ms", "request_output_tps"):
        refused = await http.post("/api/baseline-hub/tracks/qwen-a100/redlines",
                                  json={"floors": {f"perf_guidellm_sweep.{metric}": 20}})
        # 422, not the 502 a binder-level refusal would give: the caller asked
        # for the wrong endpoint, LLMBench did nothing wrong.
        assert refused.status_code == 422, refused.text
        assert "gate" in refused.json()["detail"]
    assert FakeBinder.floored == []

    moved = await http.post("/api/baseline-hub/tracks/qwen-a100/redlines",
                            json={"floors": {"perf_guidellm_sweep.uptime": 0.995}})
    assert moved.status_code == 200, moved.text
    assert FakeBinder.floored == [
        ("bh-qwen-a100", 1, {"perf_guidellm_sweep.uptime": 0.995}),
    ]


# ------------------------------------------------- the mini params editor


async def _edited(http, slug="qwen-a100", **params):
    """The track's export, and a copy of it with `params` set on opencompass —
    what the editor hands back: the document it loaded and the edited one."""
    loaded = await http.get(f"/api/baseline-hub/tracks/{slug}/benchmark/yaml")
    assert loaded.status_code == 200, loaded.text
    import yaml as _yaml
    doc = _yaml.safe_load(loaded.json()["yaml"])
    for key, value in params.items():
        doc["modules"][1]["params"][key] = value
    return loaded.json()["yaml"], _yaml.safe_dump(doc, sort_keys=False)


async def test_the_editor_loads_the_export_because_nothing_else_carries_params(stack):
    http, _, as_user = stack
    await _open_track(http)

    denied = await http.get("/api/baseline-hub/tracks/qwen-a100/benchmark/yaml",
                            headers=as_user)
    assert denied.status_code == 403

    loaded = await http.get("/api/baseline-hub/tracks/qwen-a100/benchmark/yaml")
    assert loaded.status_code == 200, loaded.text
    body = loaded.json()
    assert body["slug"] == "bh-qwen-a100" and body["config_hash"] == "abc12345"
    # The summary view deliberately has no params; this one is why it can.
    assert "sample_cap_gpqa: 100" in body["yaml"]
    summary = (await http.get("/api/baseline-hub/tracks/qwen-a100/benchmark")).json()
    assert "params" not in summary["modules"][0]


async def test_a_dry_run_shows_what_moves_and_writes_nothing(stack):
    http, _, _ = stack
    await _open_track(http)
    base, edited = await _edited(http, sample_cap_gpqa=0, avg_k_gpqa=4)

    preview = await http.post("/api/baseline-hub/params-rollout", json={
        "base_yaml": base, "yaml": edited, "tracks": ["qwen-a100"],
        "comparable": True, "dry_run": True,
    })
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["dry_run"] is True
    assert body["params"] == {"opencompass.sample_cap_gpqa": 0, "opencompass.avg_k_gpqa": 4}
    assert body["tracks"][0]["applied"] == [
        "opencompass: sample_cap_gpqa = 0 (was 100)",
        "opencompass: avg_k_gpqa = 4 (was 1)",
    ]
    assert FakeBinder.paramed == []  # a dry run touches LLMBench not at all


async def test_one_edit_reaches_several_tracks_as_a_diff_not_a_document(stack):
    http, _, _ = stack
    await _open_track(http)
    await _open_track(http, slug="glm-a100", model_name="zai-org/GLM-5.3")
    base, edited = await _edited(http, sample_cap_gpqa=0)

    rolled = await http.post("/api/baseline-hub/params-rollout", json={
        "base_yaml": base, "yaml": edited,
        "tracks": ["qwen-a100", "glm-a100"], "comparable": True,
        "note": "GPQA variance was deciding pass/fail",
    })
    assert rolled.status_code == 200, rolled.text
    body = rolled.json()
    assert [t["slug"] for t in body["tracks"]] == ["qwen-a100", "glm-a100"]
    assert all(t["ok"] for t in body["tracks"])
    assert body["stopped_at"] == ""
    # THE POINT: what each track got is the change, not the loaded document —
    # so no track's own identity, gate or floors travelled with it.
    assert [p for _, _, p in FakeBinder.paramed] == [
        {"opencompass.sample_cap_gpqa": 0}, {"opencompass.sample_cap_gpqa": 0},
    ]
    assert [s for s, _, _ in FakeBinder.paramed] == ["bh-qwen-a100", "bh-glm-a100"]
    # comparable: every target keeps its old hash in its own lineage.
    assert all(t["benchmark_config_hashes"] == ["abc12345"] for t in body["tracks"])


async def test_a_redline_or_a_gate_edit_is_refused_by_name(stack):
    http, _, _ = stack
    await _open_track(http)
    import yaml as _yaml
    base = (await http.get(
        "/api/baseline-hub/tracks/qwen-a100/benchmark/yaml")).json()["yaml"]

    def edit(mutate):
        doc = _yaml.safe_load(base)
        mutate(doc)
        return _yaml.safe_dump(doc, sort_keys=False)

    def post(text):
        return http.post("/api/baseline-hub/params-rollout", json={
            "base_yaml": base, "yaml": text, "tracks": ["qwen-a100"],
            "comparable": True,
        })

    def set_floor(doc):
        doc["modules"][1]["metric_configs"][0]["min_val"] = 0.9
    floor = await post(edit(set_floor))
    assert floor.status_code == 422
    assert "Redlines" in floor.json()["detail"]

    def set_weight(doc):
        doc["modules"][1]["weight"] = 0.5
    weight = await post(edit(set_weight))
    assert weight.status_code == 422 and "scoring" in weight.json()["detail"]

    def set_gate(doc):
        doc["modules"][0]["params"]["slo_max_ttft_ms"] = 45000
    gate = await post(edit(set_gate))
    assert gate.status_code == 422 and "under Gate" in gate.json()["detail"]

    def rename(doc):
        doc["slug"] = "something-else"
    renamed = await post(edit(rename))
    assert renamed.status_code == 422 and "identity" in renamed.json()["detail"]

    def drop_module(doc):
        doc["modules"].pop()
    dropped = await post(edit(drop_module))
    assert dropped.status_code == 422 and "add or remove modules" in dropped.json()["detail"]

    unchanged = await post(base)
    assert unchanged.status_code == 422 and "nothing changed" in unchanged.json()["detail"]

    assert FakeBinder.paramed == []  # not one of them reached LLMBench


async def test_a_rollout_stops_where_it_broke(stack, monkeypatch):
    http, _, _ = stack
    await _open_track(http)
    await _open_track(http, slug="glm-a100", model_name="zai-org/GLM-5.3")
    await _open_track(http, slug="ds-a100", model_name="deepseek-ai/DeepSeek-V4")
    base, edited = await _edited(http, sample_cap_gpqa=0)

    def explode(self, *, slug, params, track_id, expected_config_hash=""):
        self.replacement(slug, FakeBinder.param_hash, 64)
        if slug == "bh-glm-a100":
            raise BindingError("LLMBench refused the new params (503)")
        FakeBinder.paramed.append((slug, track_id, dict(params)))
        return FakeBinder.param_hash, ["opencompass: sample_cap_gpqa = 0 (was 100)"]

    monkeypatch.setattr(FakeBinder, "set_params", explode)
    rolled = await http.post("/api/baseline-hub/params-rollout", json={
        "base_yaml": base, "yaml": edited,
        "tracks": ["qwen-a100", "glm-a100", "ds-a100"], "comparable": True,
    })
    assert rolled.status_code == 200, rolled.text
    body = rolled.json()
    assert body["stopped_at"] == "glm-a100"
    # The one before it is written and kept; the one after was never attempted.
    assert [(t["slug"], t["ok"]) for t in body["tracks"]] == [
        ("qwen-a100", True), ("glm-a100", False),
    ]
    assert "503" in body["tracks"][1]["error"]
    assert [s for s, _, _ in FakeBinder.paramed] == ["bh-qwen-a100"]
    kept = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert kept["benchmark_config_hash"] == "9a9a9a9a"
    untouched = (await http.get("/api/baseline-hub/tracks/ds-a100")).json()
    assert untouched["benchmark_config_hash"] == "abc12345"


async def test_un_ranking_several_boards_needs_saying_out_loud_once(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    await _open_track(http, slug="glm-a100", model_name="zai-org/GLM-5.3")
    await _three_rows(http, factory, track)
    base, edited = await _edited(http, sample_cap_gpqa=0)

    body = {"base_yaml": base, "yaml": edited,
            "tracks": ["qwen-a100", "glm-a100"]}
    blocked = await http.post("/api/baseline-hub/params-rollout", json=body)
    assert blocked.status_code == 409
    assert "stop ranking" in blocked.json()["detail"]
    assert FakeBinder.paramed == []  # nothing written on the way to the refusal

    confirmed = await http.post("/api/baseline-hub/params-rollout",
                                json={**body, "confirm": True})
    assert confirmed.status_code == 200, confirmed.text
    assert all(t["benchmark_config_hashes"] == [] for t in confirmed.json()["tracks"])
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    assert all(r["rank"] is None and r["stale_benchmark"] for r in board)


async def test_a_track_can_be_pinned_to_one_machine_of_its_card_type(stack):
    http, _, _ = stack
    track = await _open_track(http)
    assert track["pool_id"] is None and track["pinned_node_ids"] == []
    # The fixture's node gpu-5 is an A100 box in pool-a100; the track is A100.
    nodes = (await http.get("/api/v1/nodes")).json()["items"]
    a100 = next(n for n in nodes if n["gpu_type"] == "A100")
    r = await http.patch(f"/api/baseline-hub/tracks/{track['slug']}",
                         json={"pool_id": a100["pool_id"], "pinned_node_ids": [a100["id"]]})
    assert r.status_code == 200, r.text
    assert r.json()["pool_id"] == a100["pool_id"]
    assert r.json()["pinned_node_ids"] == [a100["id"]]
    assert r.json()["pinned_node_names"] == [a100["name"]]
    # A pool/node of another card type is refused: the pin would queue every entry forever.
    p_h100 = (await http.post("/api/v1/pools", json={
        "name": "pool-h100", "cluster_id": 1, "gpu_type": "H100",
    })).json()
    n_h100 = (await http.post("/api/v1/nodes", json={
        "name": "gpu-h9", "pool_id": p_h100["id"], "host": "10.0.0.9", "ssh_user": "root",
        "gpu_count": 8,
    })).json()
    r = await http.patch(f"/api/baseline-hub/tracks/{track['slug']}",
                         json={"pool_id": p_h100["id"], "pinned_node_ids": [n_h100["id"]]})
    assert r.status_code == 422, r.text
    # Clearing pool_id + pinned_node_ids unpins.
    r = await http.patch(f"/api/baseline-hub/tracks/{track['slug']}",
                         json={"pool_id": None, "pinned_node_ids": []})
    assert r.status_code == 200
    assert r.json()["pool_id"] is None and r.json()["pinned_node_ids"] == []


async def test_moving_the_weights_keeps_queued_entries_on_their_original_pin(stack):
    http, _, _ = stack
    track = await _open_track(http)
    entry = await http.post(f"/api/baseline-hub/tracks/{track['slug']}/submissions",
                            json={"name": "queued", "command": COMMAND})
    assert entry.status_code == 201, entry.text
    r = await http.patch(f"/api/baseline-hub/tracks/{track['slug']}",
                         json={"model_path": "/data/models/moved"})
    assert r.status_code == 200, r.text
    assert r.json()["model_path"] == "/data/models/moved"
    sub = (await http.get(f"/api/baseline-hub/submissions/{entry.json()['id']}")).json()
    assert sub["model_path"] == track["model_path"]
    assert r.json()["measurement_batch"] == track["measurement_batch"] + 1


async def _llmservice_pool(factory, gpu_type="A100"):
    """A k8s node of the track's card type on an LLMService cluster: where a
    recipe runs as written."""
    async with factory() as s:
        s.add(Cluster(id=5, name="pool", driver="k8s", workload_kind="llmservice"))
        await s.flush()
        p = Pool(name=f"k8s-{gpu_type.lower()}", cluster_id=5, gpu_type=gpu_type)
        s.add(p)
        await s.flush()
        s.add(Node(name="pool-a100", pool_id=p.id, host="pool", ssh_user="", gpu_count=8))
        await s.commit()


async def test_a_tuned_run_enters_a_track_with_its_exact_config(stack):
    from app.db.models import Campaign, Candidate, Run

    http, factory, as_user = stack
    track = await _open_track(http)
    tuned_image = "harbor.example/sglang:tuned"
    args = {"tp": 2, "mem_fraction_static": 0.88, "speculative_algorithm": "EAGLE"}
    async with factory() as s:
        s.add(Campaign(id=40, owner_id=1, name="tune", engine="sglang", image=tuned_image,
                       model_path=track["model_path"] + "/", served_model_name="q",
                       search_space={"base": {"tp": 2}}, extra_env={"A": "1"}))
        s.add(Candidate(id=400, campaign_id=40, config=args, config_hash="h"))
        s.add(Run(id=4000, campaign_id=40, candidate_id=400, node_id=1, pool_id=1,
                  status="succeeded", gpu_indices=[0, 1], service_port=28200))
        await s.commit()

    options = (await http.get("/api/baseline-hub/runs/4000/tracks")).json()
    assert options == [{"slug": "qwen-a100", "name": track["name"], "image": tuned_image,
                        "image_verified": False}]
    # A run is entered as the recipe it ran: only an LLMService cluster runs one.
    nowhere = await http.post("/api/baseline-hub/runs/4000/enter",
                              json={"track": "qwen-a100", "name": "tuned"})
    assert nowhere.status_code == 422 and "LLMService" in nowhere.json()["detail"]
    await _llmservice_pool(factory)
    # Someone else is told to ask an admin; the admin's entry adds the image.
    refused = await http.post("/api/baseline-hub/runs/4000/enter", headers=as_user,
                              json={"track": "qwen-a100", "name": "tuned"})
    assert refused.status_code == 422 and "an admin" in refused.json()["detail"]
    entered = await http.post("/api/baseline-hub/runs/4000/enter",
                              json={"track": "qwen-a100", "name": "tuned"})
    assert entered.status_code == 201, entered.text
    sub = entered.json()
    # The same flags, env and image the entry of flags had before, now as a recipe.
    assert sub["image"] == tuned_image and sub["gpu_count"] == 2
    assert sub["engine_args"]["mem_fraction_static"] == 0.88
    assert sub["engine_args"]["speculative_algorithm"] == "EAGLE"
    # The campaign's env, with the platform defaults the run really had.
    assert sub["extra_env"]["A"] == "1"
    assert sub["recipe"] and sub["recipe_source"] == "run 4000"
    assert sub["source"]["kind"] == "run" and sub["source"]["run_id"] == 4000
    assert sub["config_hash"] == sub["source"]["config_hash"]
    after = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert tuned_image in [i["image"] for i in after["images"]]


async def test_a_run_enters_with_its_own_image_and_files(stack):
    """A policy's launch may name its own image and mount files (contract
    1.9): the entry is what that run ran, not its campaign's settings."""
    from app.db.models import Campaign, Candidate, Run

    http, factory, _ = stack
    track = await _open_track(http)
    await _llmservice_pool(factory)
    files = {"/opt/moe/E=256,N=256.json": '{"1": {"BLOCK_SIZE_M": 16}}'}
    async with factory() as s:
        s.add(Campaign(id=41, owner_id=1, name="tune", engine="sglang",
                       image="harbor.example/sglang:old",
                       model_path=track["model_path"], served_model_name="q",
                       search_space={"base": {"tp": 2}}))
        s.add(Candidate(id=410, campaign_id=41, config={"tp": 2}, config_hash="h"))
        s.add(Run(id=4100, campaign_id=41, candidate_id=410, node_id=1, pool_id=1,
                  status="succeeded", gpu_indices=[0, 1], service_port=28200,
                  image=IMAGE, files=files))
        await s.commit()

    entered = await http.post("/api/baseline-hub/runs/4100/enter",
                              json={"track": "qwen-a100", "name": "with a table"})
    assert entered.status_code == 201, entered.text
    sub = entered.json()
    assert sub["image"] == IMAGE, "the run's own image, not the campaign's"
    path = "/opt/moe/E=256,N=256.json"
    assert list(sub["files"]) == [path] and sub["files"][path]["bytes"] == len(files[path])
    assert sub["config_hash"].startswith("sha256:")


async def test_files_need_a_recipe_entry(stack):
    http, _, _ = stack
    await _open_track(http)
    refused = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                              json={"name": "x", "image": IMAGE, "engine_args": {"tp": 2},
                                    "files": {"/opt/a.json": "1"}})
    assert refused.status_code == 422 and "recipe" in refused.json()["detail"]
    bad = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                          json={"name": "x", "image": IMAGE, "engine_args": {"tp": 2},
                                "files": {"opt/a.json": "1"}})
    assert bad.status_code == 422


async def test_a_baseline_that_missed_only_the_placeholder_quality_floor_can_be_confirmed(stack):
    # Laguna: the template's GPQA floor (0.7 here) sat above what the model
    # scores, so every entry failed only on it and none could be confirmed.
    http, factory, _ = stack
    track = await _open_track(http)
    ids = {}
    for name, tpm, gpqa in (("baseline", 20000.0, 0.58), ("tuned", 24000.0, 0.60)):
        entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                                json={"name": name, "image": IMAGE, "engine_args": {"tp": 2},
                                      "is_baseline": name == "baseline"})
        assert entry.json()["is_baseline"] is (name == "baseline")
        async with factory() as session:
            m = _measurement(entry.json()["id"], track["id"], name, tpm=tpm, gpqa=gpqa,
                             passed=False)
            m.is_baseline = name == "baseline"
            session.add(m)
            await session.commit()
            ids[name] = m.id
    before = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert all(r["rank"] is None for r in before["board"])

    done = await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                           json={"measurement_id": ids["baseline"]})
    assert done.status_code == 200, done.text
    assert done.json()["floors"][0]["floor"] == 0.529999
    after = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert [(r["name"], r["rank"], r["unranked_reason"]) for r in after["board"]] == [
        ("tuned", 1, ""), ("baseline", 2, "")]
    pair = after["pair"]
    assert "confirmed" in pair["baseline_why"]


async def test_a_throughput_failure_still_cannot_be_a_baseline(stack):
    http, factory, _ = stack
    track = await _open_track(http)
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "b", "image": IMAGE, "engine_args": {"tp": 2}})
    async with factory() as session:
        m = _measurement(entry.json()["id"], track["id"], "b", tpm=1.0, passed=False, breach={
            "metric": "ttft_p50_ms", "role": "redline", "min": None, "max": 8000,
            "actual": 9000, "ok": False})
        session.add(m)
        await session.commit()
        mid = m.id
    refused = await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                              json={"measurement_id": mid})
    assert refused.status_code == 409 and "throughput" in refused.json()["detail"]


async def test_the_track_says_where_its_weights_are_and_can_check_again(stack, monkeypatch):
    from autotune_hub import weights
    from autotune_hub.models import TrackWeights

    http, factory, _ = stack
    track = await _open_track(http)
    detail = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert [(w["node"], w["state"]) for w in detail["weights"]] == [("gpu-5", "checking")]
    async with factory() as session:
        session.add(TrackWeights(track_id=track["id"], node_id=1, model_path=track["model_path"],
                                 present=True, nodes=[{"node": "gpu-5", "present": True,
                                                       "detail": "exists"}]))
        await session.commit()
    detail = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert detail["weights"][0]["state"] == "present"
    assert detail["weights"][0]["nodes"][0]["detail"] == "exists"
    again = await http.post("/api/baseline-hub/tracks/qwen-a100/weights/check")
    assert again.status_code == 200 and again.json()[0]["state"] == "checking"

    # Before a track exists, the form asks each machine of the card type now.
    monkeypatch.setattr(weights, "probe", lambda info, driver, cluster, image, path: [
        {"node": info.name, "present": False, "detail": f"{path} is not on {info.host}"}])
    found = await http.post("/api/baseline-hub/weights-check",
                            json={"model_path": "/data/x", "gpu_type": "A100"})
    assert found.status_code == 200, found.text
    assert [(w["node"], w["state"]) for w in found.json()] == [("gpu-5", "absent")]


async def test_an_entrys_preflight_walks_the_whole_way_step_by_step(stack, monkeypatch):
    from app.plugin_api import preflight as pf

    from autotune_hub import weights
    from autotune_hub.api import tracks as tracks_api

    http, factory, as_user = stack
    await _open_track(http)
    async with factory() as session:
        (await session.get(Node, 1)).state = NodeState.AVAILABLE.value
        await session.commit()

    monkeypatch.setattr(weights, "probe", lambda info, driver, cluster, image, path: [
        {"node": "a", "present": True, "detail": "exists", "cards": 0},
        {"node": "b", "present": True, "detail": "exists", "cards": 8},
        {"node": "c", "present": False, "detail": f"{path} is not on c", "cards": 8}])
    monkeypatch.setattr(tracks_api, "_benchmark_check", lambda track: {
        "key": "benchmark", "label": "Benchmark", "status": "pass", "detail": "ok",
        "hint": "", "group": ""})
    pulled = []

    class FakeDriver:
        name = "k8s"

        def preflight(self, info, *, image, model_path, widest_candidate_cards):
            assert model_path == ""  # do not re-probe an arbitrary node of this pool
            pulled.append((info.name, image, widest_candidate_cards))
            return [pf.Check("image", "Container image", pf.PASS, f"pulled {image}")]

    monkeypatch.setattr(tracks_api, "get_driver", lambda *a, **k: FakeDriver())
    base = "/api/baseline-hub/tracks/qwen-a100/preflight"

    bad = (await http.post(base, json={"command": COMMAND.replace(IMAGE, "nope:1")},
                           headers=as_user)).json()
    assert bad["ok"] is False and bad["runs_on"] == []
    assert bad["steps"][0]["status"] == "fail"
    assert "not a verified image" in bad["steps"][0]["detail"]

    good = (await http.post(base, json={"command": COMMAND}, headers=as_user)).json()
    assert good["ok"] is True, good
    assert good["runs_on"] == ["gpu-5"]
    by_key = {s["key"]: s for s in good["steps"]}
    assert [s["key"] for s in good["steps"]][:2] == ["entry", "benchmark"]
    assert by_key["ready:1"]["status"] == "pass" and by_key["ready:1"]["group"] == "gpu-5"
    assert by_key["cards:1"]["status"] == "pass"
    assert by_key["weights:1"]["status"] == "warn"
    assert "runs go to b only" in by_key["weights:1"]["detail"]
    assert by_key["image:1"]["detail"] == f"pulled {IMAGE}"
    assert pulled == [("gpu-5", IMAGE, 2)]

    # The track alone, with its own image; streamed, each check starts and ends.
    events = []
    async with http.stream("POST", base + "?stream=true", json={}, headers=as_user) as r:
        async for line in r.aiter_lines():
            if line.strip():
                events.append(json.loads(line))
    assert events[0] == {"event": "start", "key": "entry", "label": "Track", "group": ""}
    assert events[-1]["event"] == "done" and events[-1]["ok"] is True
    started = {e["key"] for e in events if e["event"] == "start"}
    ended = {e["key"] for e in events if e["event"] in ("step", "end")}
    assert started <= ended


async def test_submitting_an_entry_asks_again_where_the_weights_are(stack):
    from autotune_hub.models import TrackWeights

    http, factory, as_user = stack
    track = await _open_track(http)
    async with factory() as session:
        session.add(TrackWeights(
            track_id=track["id"], node_id=1, model_path=track["model_path"], present=False,
            nodes=[{"node": "gpu-5", "present": False}],
            checked_at=datetime.now(UTC) - timedelta(minutes=5)))
        await session.commit()
    r = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                        json={"name": "e", "command": COMMAND}, headers=as_user)
    assert r.status_code == 201, r.text
    async with factory() as session:
        assert (await session.execute(select(TrackWeights))).scalars().all() == []


async def test_bfcl_track_creation_and_benchmark_switch_use_matching_rules(stack):
    http, _, _ = stack
    response = await http.post("/api/baseline-hub/tracks", json=_track(
        template="bfcl-v4-tool-use-v1"))
    assert response.status_code == 201, response.text
    track = response.json()
    assert track["status"] == "open"
    assert track["slo"]["ttft_ms"] == track["slo"]["min_request_output_tps"] == 0
    assert track["ranking_metric"] == "bfcl_v4.total_tpm_card_norm"
    assert "module_name: bfcl_v4" in FakeBinder.created[-1][2]
    assert "slo_max_ttft_ms" not in FakeBinder.created[-1][2]
    response = await http.post("/api/baseline-hub/tracks/qwen-a100/benchmark", json={
        "mode": "create", "template": "sweep-bfcl-v1"})
    assert response.status_code == 200, response.text
    assert response.json()["slo"]["ttft_ms"] == 8000
    assert response.json()["ranking_metric"] == "perf_guidellm_sweep.total_tpm_card_norm"
    response = await http.post("/api/baseline-hub/tracks/qwen-a100/benchmark", json={
        "mode": "create", "template": "bfcl-v4-tool-use-v1"})
    assert response.status_code == 200, response.text
    assert response.json()["slo"]["ttft_ms"] == 0
    assert response.json()["ranking_metric"] == "bfcl_v4.total_tpm_card_norm"


async def test_switching_gated_sweep_to_gated_bfcl_keeps_slo_and_updates_ranking(stack):
    http, _, _ = stack
    original = await _open_track(http, template="sweep-bfcl-v1", gate={
        "ttft_ms": 5000, "ttft_percentile": "p99", "min_request_output_tps": 12,
    })
    response = await http.post("/api/baseline-hub/tracks/qwen-a100/benchmark", json={
        "mode": "create", "template": "bfcl-v4-multi-turn-long-context-v1",
    })
    assert response.status_code == 200, response.text
    assert response.json()["slo"] == original["slo"]
    assert response.json()["ranking_metric"] == "bfcl_v4.total_tpm_card_norm"


async def test_gated_bfcl_uptime_below_minimum_returns_422(stack, monkeypatch):
    http, _, _ = stack
    await _open_track(http, template="bfcl-v4-multi-turn-long-context-v1")
    doc = yaml.safe_load(FakeBinder.created[-1][2])

    def set_floors(self, *, slug, floors, track_id, expected_config_hash=""):
        self.replacement(slug, FakeBinder.floor_hash, 64)
        notes = apply_floors(doc, floors)
        return FakeBinder.floor_hash, notes

    monkeypatch.setattr(FakeBinder, "set_floors", set_floors)
    url = "/api/baseline-hub/tracks/qwen-a100/redlines"
    bad = await http.post(url, json={"floors": {"bfcl_v4.uptime": 0.98}})
    assert bad.status_code == 422, bad.text
    assert "gated BFCL uptime must be at least 0.99" in bad.json()["detail"]
    good = await http.post(url, json={"floors": {"bfcl_v4.uptime": 0.99}})
    assert good.status_code == 200, good.text


@pytest.mark.parametrize("sibling", [False, True])
async def test_bfcl_board_and_reference_calibration_roundtrip(stack, monkeypatch, sibling):
    from tests.test_track_binding import FakeLLMBench, _quality_bench, binder_over, marker_for

    http, factory, _ = stack
    track = (await http.post("/api/baseline-hub/tracks", json=_track(
        template="bfcl-v4-tool-use-v1"))).json()
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions", json={
        "name": "baseline", "image": IMAGE, "engine_args": {"tp": 2}})
    assert entry.status_code == 201, entry.text
    from tests.test_bfcl import measurement

    sample = measurement(passed=False)
    async with factory() as session:
        m = _measurement(entry.json()["id"], track["id"], "baseline", tpm=12000, gpqa=0.8)
        if sibling:
            # Exercise the real copy-and-seal path. The test Bench assigns abc12345
            # to a new import, so give the original benchmark a distinct hash.
            previous = await session.get(BaselineTrack, track["id"])
            previous.benchmark_config_hash = m.benchmark_config_hash = "oldhash1"
            await session.flush()
            batch = previous.measurement_batch
            m.source = {"measurement_batch": batch}
            slug = previous.benchmark_slug
            original = {
                **_quality_bench(), "slug": slug, "config_hash": m.benchmark_config_hash,
                "description": f"BFCL [{marker_for(track['id'])}]",
                "export_modules": yaml.safe_load(FakeBinder.created[0][2])["modules"],
            }
            fake = FakeLLMBench(existing={slug: original})
            binder = binder_over(fake)
            monkeypatch.setattr(binder, "get", fake.benchmarks.get)
            monkeypatch.setattr(tracks_api, "BenchmarkBinder", lambda: binder)
        m.metrics = sample.metrics
        m.module_reports = sample.module_reports
        m.passed = m.feasible = False
        m.objective_value = 12000
        session.add(m)
        await session.commit()
        mid = m.id
    plan = await http.post("/api/baseline-hub/tracks/qwen-a100/reference", json={
        "measurement_id": mid, "dry_run": True})
    assert plan.status_code == 200, plan.text
    assert [f["key"] for f in plan.json()["floors"]] == ["bfcl_v4.accuracy"]
    bad = await http.post("/api/baseline-hub/tracks/qwen-a100/reference", json={
        "measurement_id": mid, "floors": {"bfcl_v4.total_tpm": 1}})
    assert bad.status_code == 422
    response = await http.post("/api/baseline-hub/tracks/qwen-a100/reference", json={
        "measurement_id": mid})
    assert response.status_code == 200, response.text
    detail = await http.get("/api/baseline-hub/tracks/qwen-a100")
    assert detail.status_code == 200, detail.text
    row = detail.json()["board"][0]
    assert row["rank"] == 1
    assert row["scenarios"][0]["kind"] == "bfcl"
    assert row["scenarios"][0]["accuracy"] == 0.8
    assert row["scenarios"][0]["case_concurrency"] == 2
    assert row["quality"][0]["ok"]
    async with factory() as session:
        saved = await session.get(BaselineTrack, track["id"])
        if sibling:
            assert saved.benchmark_slug != slug and saved.measurement_batch == batch
            assert saved.benchmark_origins["oldhash1"] == slug
            assert "oldhash1" in saved.benchmark_config_hashes
            assert "bfcl_accuracy_calibration" not in saved.reference
        else:
            assert saved.reference["bfcl_accuracy_calibration"]["previous_hashes"] == ["abc12345"]


async def test_bfcl_reference_preview_reselects_with_all_requirements(stack):
    from tests.test_bfcl import measurement

    http, factory, _ = stack
    track = await _open_track(http, template="bfcl-v4-tool-use-v1")
    ids = {}
    async with factory() as session:
        stored_track = await session.get(BaselineTrack, track["id"])
        stored_track.quality_floors = {"bfcl_v4.accuracy_simple": 0.9}
        for name in ("baseline", "switches", "below", "telemetry", "combined"):
            entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions", json={
                "name": name, "image": IMAGE, "engine_args": {"tp": 2}})
            assert entry.status_code == 201, entry.text
            sample = measurement(accuracy=0.95 if name in ("baseline", "telemetry") else 0.8)
            sample.module_reports[0].update(status="done", error=None)
            sample.module_reports[0]["bounds"][0]["min"] = 0.8
            sample.metrics.update({
                "bfcl_v4.accuracy_simple": 0.95,
                "bfcl_v4.reported_concurrency": 4,
                "bfcl_v4.c1.total_tpm": 1000, "bfcl_v4.c1.valid": 1,
                "bfcl_v4.c1.accuracy": 0.8 if name == "below" else 0.95,
                "bfcl_v4.c1.accuracy_simple": 0.85 if name == "combined" else 0.95,
                "bfcl_v4.c4.total_tpm": 4000, "bfcl_v4.c4.valid": 1,
                "bfcl_v4.c4.accuracy": sample.metrics["bfcl_v4.accuracy"],
                "bfcl_v4.c4.accuracy_simple": 0.95,
            })
            if name == "telemetry":
                sample.metrics.update({"bfcl_v4.c1.ttft_coverage": 0.5,
                                       "bfcl_v4.c4.ttft_coverage": 0.5})
                sample.module_reports[0]["bounds"].append({
                    "metric": "ttft_coverage", "role": "redline", "min": 0.9,
                    "actual": 0.5, "ok": False,
                })
                sample.module_reports[0]["passed"] = False
            row = _measurement(entry.json()["id"], track["id"], name, tpm=4000)
            row.metrics, row.module_reports = sample.metrics, sample.module_reports
            row.passed = row.feasible = name != "telemetry"
            session.add(row)
            await session.flush()
            ids[name] = row.id
        await session.commit()

    body = {"measurement_id": ids["baseline"], "floors": {"bfcl_v4.accuracy": 0.9}}
    preview = await http.post("/api/baseline-hub/tracks/qwen-a100/reference",
                              json={**body, "dry_run": True})
    assert preview.status_code == 200, preview.text
    expected = {ids[name] for name in ("below", "telemetry", "combined")}
    assert {r["measurement_id"] for r in preview.json()["drops"]} == expected
    confirmed = await http.post("/api/baseline-hub/tracks/qwen-a100/reference", json=body)
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["drops"] == preview.json()["drops"]
    detail = await http.get("/api/baseline-hub/tracks/qwen-a100")
    assert detail.status_code == 200, detail.text
    rows = detail.json()["board"]
    assert {r["measurement_id"] for r in rows if r["rank"] is None} == expected
    switched = next(r for r in rows if r["measurement_id"] == ids["switches"])
    assert switched["scenarios"][0]["case_concurrency"] == 1
    assert switched["value"] == switched["scenarios"][0]["tpm_card_norm"] == 4000


async def test_scan_plan_is_frozen_forwarded_and_preserved_when_resubmitting(stack):
    from types import SimpleNamespace

    from app.db.models import Run

    from autotune_hub.contest import submission_extras
    from autotune_hub.models import BaselineSubmission

    http, factory, _ = stack
    await _open_track(http, template="bfcl-v4-multi-turn-long-context-v1")
    response = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions", json={
        "name": "scan A", "image": IMAGE, "engine_args": {"tp": 2},
        "bfcl_sweep": {"min": 1, "max": 8, "points": 5},
    })
    assert response.status_code == 201, response.text
    sub = response.json()
    assert sub["bfcl_sweep"]["resolved_concurrencies"] == [1, 3, 5, 6, 8]
    async with factory() as session:
        row = await session.get(BaselineSubmission, sub["id"])
        row.campaign_id = 999
        await session.commit()
        extra = await session.run_sync(lambda db: submission_extras(
            db, SimpleNamespace(campaign_id=999), {}))
    assert extra["extra_params"] == {
        "bfcl_concurrency_grid": [1, 3, 5, 6, 8],
        "expected_benchmark_config_hash": "abc12345",
    }
    inherited = await http.post(f"/api/baseline-hub/submissions/{sub['id']}/resubmit", json={})
    assert inherited.status_code == 200, inherited.text
    assert inherited.json()["bfcl_sweep"] == sub["bfcl_sweep"]
    changed = await http.post(f"/api/baseline-hub/submissions/{sub['id']}/resubmit", json={
        "bfcl_sweep": {"min": 4, "max": 18, "points": 5}})
    assert changed.status_code == 200, changed.text
    assert changed.json()["bfcl_sweep"]["resolved_concurrencies"] == [4, 8, 11, 15, 18]
    cleared = await http.post(f"/api/baseline-hub/submissions/{sub['id']}/resubmit", json={
        "bfcl_sweep": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["bfcl_sweep"] == {}
    async with factory() as session:
        from sqlalchemy import select
        assert not (await session.execute(select(Run))).scalars().all()  # no point fan-out


async def test_bfcl_scan_budget_uses_the_frozen_protocol_without_reloading_it(monkeypatch):
    from app.plugin_api import BFCLSweepPlan
    from fastapi import HTTPException

    def unexpected(*args):
        pytest.fail("a saved benchmark must not be read from a template or LLMBench")

    monkeypatch.setattr(tracks_api, "saved_templates", unexpected)
    monkeypatch.setattr(tracks_api, "BenchmarkBinder", unexpected)
    track = BaselineTrack(template="bfcl-v4-tool-use-v1", benchmark_config_hash="abc12345")
    plan = BFCLSweepPlan(min=1, max=2, points=2)
    module = {"module_name": "bfcl_v4", "params": {"max_seconds": 86400}}
    track.benchmark_snapshot = {"modules": [module]}
    with pytest.raises(HTTPException, match="47 hours") as exc:
        await tracks_api.bfcl_sweep_snapshot(plan, track, None)
    assert exc.value.status_code == 422
    module["params"]["max_total_seconds"] = 47 * 3600
    track.benchmark_snapshot = {"modules": [module]}
    snapshot = await tracks_api.bfcl_sweep_snapshot(plan, track, None)
    assert snapshot["resolved_concurrencies"] == [1, 2]


async def test_scan_rejects_impossible_ranges_and_combined_workloads(stack):
    http, _, _ = stack
    await _open_track(http, template="sweep-bfcl-v1")
    for scan in ({"min": 1, "max": 8, "points": 5}, {"min": 1, "max": 3, "points": 5}):
        response = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions", json={
            "name": "bad scan", "image": IMAGE, "engine_args": {"tp": 2}, "bfcl_sweep": scan,
        })
        assert response.status_code == 422


async def test_blank_image_cannot_create_or_restrict_a_track(stack):
    http, _, _ = stack
    base = "/api/baseline-hub/tracks"
    blank = [{"engine": "sglang", "image": " \t "}]
    assert (await http.post(base, json=_track(images=blank))).status_code == 422
    await _open_track(http, images=[], allow_custom_image=True)
    url = base + "/qwen-a100"
    denied = await http.patch(url, json={"allow_custom_image": False, "images": blank})
    assert denied.status_code == 422
    assert (await http.get(url)).json()["allow_custom_image"] is True
    valid = await http.patch(url, json={
        "allow_custom_image": False, "images": [{"engine": "sglang", "image": f" {IMAGE} "}],
    })
    assert valid.status_code == 200 and valid.json()["images"][0]["image"] == IMAGE


async def test_weights_and_preflight_pass_empty_image_to_core_driver(stack, monkeypatch):
    from autotune_hub import weights

    http, factory, as_user = stack
    checked = []

    def check(info, driver, cluster, image, path):
        checked.append(image)
        return [{"node": info.name, "present": True, "detail": "exists"}]

    monkeypatch.setattr(weights, "probe", check)
    result = await http.post("/api/baseline-hub/weights-check", json={
        "model_path": "/data/model", "gpu_type": "A100", "image": "",
    })
    assert result.json()[0]["state"] == "present" and checked == [""]
    track = await _open_track(http, images=[], allow_custom_image=True)
    async with factory() as session:
        row = await session.get(BaselineTrack, track["id"])
        assert weights.image_of(row) == ""
        assert row.images == []
        (await session.get(Node, 1)).state = NodeState.AVAILABLE.value
        await session.commit()

    monkeypatch.setattr(tracks_api, "_benchmark_check", lambda track: {
        "key": "benchmark", "label": "Benchmark", "status": "pass", "detail": "ok",
        "hint": "", "group": ""})
    pulled = []

    def inspect(machine, image, *args, **kwargs):
        pulled.append(image)
        return []

    monkeypatch.setattr(tracks_api, "_node_checks", inspect)
    url = "/api/baseline-hub/tracks/qwen-a100/preflight"
    for body in ({}, {"command": COMMAND}):
        response = await http.post(url, json=body, headers=as_user)
        assert response.status_code == 200, response.text
    assert pulled == ["", IMAGE]


async def test_reentry_resources_and_final_image_follow_initial_entry_checks(stack):
    http, _, user = stack
    await _open_track(http, allow_custom_image=True)
    track = "/api/baseline-hub/tracks/qwen-a100"
    base = track + "/submissions"
    first = (await http.post(base, headers=user, json={"name": "first", "command": COMMAND})).json()
    url = f"/api/baseline-hub/submissions/{first['id']}/resubmit"
    change = {"engine": "vllm", "image": "dev:v1", "engine_args": {"tensor_parallel_size": 4}}
    changed = await http.post(url, headers=user, json=change)
    assert changed.status_code == 200 and changed.json()["gpu_count"] == 4
    for override in ({"gpu_count": 2}, {"engine_args": {"tp": 16}}, {"image": "bad image"}):
        assert (await http.post(url, headers=user, json={**change, **override})).status_code == 422
    cmd = COMMAND.replace(IMAGE, "a" * 256)
    for path in (base, url):
        bad = await http.post(path, headers=user, json={"name": "bad", "command": cmd})
        assert bad.status_code == 422
        short = "docker run registry/sglang:v1 vllm serve /model -tp 4"
        result = await http.post(path, headers=user, json={"name": "short", "command": short})
        assert result.is_success, result.text
        assert result.json()["engine"] == "vllm" and result.json()["gpu_count"] == 4
    conflict = f"docker run {IMAGE} vllm serve /model -tp 2"
    preview = await http.post("/api/baseline-hub/parse", headers=user,
                              json={"track": "qwen-a100", "command": conflict})
    assert preview.status_code == 422
    dup = [*_track()["images"], {"image": f" {IMAGE} ", "engine": "vllm"}]
    assert (await http.patch(track, json={"images": dup})).status_code == 422


@pytest.mark.parametrize(("present", "fallback", "expected"), [
    (True, None, "pass"), (False, None, "fail"), (None, "fail", "fail"),
    (None, "pass", "pass"), (None, "skip", "warn"),
])
async def test_preflight_one_weights_result(stack, monkeypatch, present, fallback, expected):
    from app.plugin_api import preflight as pf

    from autotune_hub import weights

    http, factory, as_user = stack
    track = await _open_track(http)
    async with factory() as session:
        (await session.get(Node, 1)).state = NodeState.AVAILABLE.value
        await session.commit()

    monkeypatch.setattr(weights, "probe", lambda *a: [
        {"node": "gpu-5", "present": present, "detail": "mount result", "cards": 8}])
    monkeypatch.setattr(tracks_api, "_benchmark_check", lambda track: tracks_api._check(
        "benchmark", "Benchmark", "pass"))
    paths = []

    class Driver:
        def preflight(self, info, *, image, model_path, widest_candidate_cards):
            paths.append(model_path)
            checks = [pf.Check("image", "Container image", pf.PASS, "pulled")]
            if model_path:
                checks.append(pf.Check("model_path", "Model path", fallback, "mount retry"))
            return checks

    monkeypatch.setattr(tracks_api, "get_driver", lambda *a, **k: Driver())
    url = "/api/baseline-hub/tracks/qwen-a100/preflight"
    for stream in (False, True):
        response = await http.post(url, params={"stream": stream}, json={}, headers=as_user)
        assert response.status_code == 200, response.text
        if stream:
            events = [json.loads(line) for line in response.text.splitlines()]
            report = events[-1]
            assert [e["key"] for e in events if e["event"] == "step"] == [
                c["key"] for c in report["steps"]]
        else:
            report = response.json()
        assert paths.pop() == (track["model_path"] if present is None else "")
        assert report["runs_on"] == ([] if expected == "fail" else ["gpu-5"])
        assert report["ok"] == (expected != "fail")
        steps = report["steps"]
        assert any(c["key"] == "image:1" for c in steps)
        check, = [c for c in steps if c["label"] in ("Weights", "Model path")]
        assert (check["key"], check["status"]) == ("weights:1", expected)
        if present is False:
            assert check["detail"] == "mount result"


async def test_multi_module_rules_bind_instances_and_validate_limits(stack):
    http, factory, _ = stack
    first = "perf_guidellm_sweep.total_tpm_card_norm"
    second = "perf_guidellm_sweep#2.request_output_tps"
    task = "opencompass.gpqa_diamond"
    rules = {
        first: {"category": "performance", "direction": "maximize"},
        second: {"category": "performance", "min": 14, "display": True},
        task: {"category": "quality", "min": 0.8},
    }
    track = await _open_track(http, metric_rules=rules)
    assert track["benchmark_captured"] and track["metric_categories"][task] == "quality"
    assert track["metric_rules"][second]["min"] == 14
    url = "/api/baseline-hub/tracks/" + track["slug"]
    async with factory() as session:
        session.add(_measurement(1, track["id"], "A", tpm=6000))
        await session.commit()
    board = (await http.get(url)).json()["board"]
    assert board[0]["rank"] is None and second in board[0]["unranked_reason"]
    for k, v in [(second, {"min": 20, "max": 1}), ("opencompass#2.gpqa", {"min": .1})]:
        bad = await http.patch(url, json={"metric_rules": {k: {"category": "quality", **v}}})
        assert bad.status_code == 422
    assert (await http.get(url)).json()["current_revision_id"] == track["current_revision_id"]
    rules[second]["min"] = 12
    updated = await http.patch(url, json={"metric_rules": rules})
    assert updated.status_code == 200, updated.text
    assert updated.json()["current_revision_id"] != track["current_revision_id"]
    assert (await http.get(url)).json()["board"][0]["rank"] == 1


@pytest.fixture
def managed_bfcl(monkeypatch):
    import yaml
    from app.plugin_api import compile_measurement
    from llm_metric_schema import MetricCatalog, registry

    class ManagedBinder(FakeBinder):
        prepare_template = staticmethod(compile_measurement)
        preview_digest = "a" * 64

        def catalog(self, module_id):
            keys = ["accuracy", "total_token_rate"]
            catalog = MetricCatalog(
                definitions=[registry()[k] for k in keys],
                instances=[
                    {
                        "instance": "bfcl_v4",
                        "module_name": "bfcl_v4",
                        "benchmark_module_id": module_id,
                        "axes": {"case_concurrency": "integer"},
                        "capabilities": [{"id": k} for k in keys],
                    }
                ],
            )
            return catalog

        def preview_measurement(self, doc, contract):
            return {"preview_digest": self.preview_digest,
                    "metric_catalog": self.catalog(None).model_dump(mode="json")}

        def create(self, *, slug, yaml_text, track_id, contract):
            assert contract.get("preview_digest") in (None, self.preview_digest)
            binding = super().create(slug=slug, yaml_text=yaml_text, track_id=track_id)
            binding.document = yaml.safe_load(yaml_text)
            assert binding.document["measurement_only"]
            assert contract["rules"]["bfcl_v4.accuracy"]["category"] == "quality"
            catalog = self.catalog(1)
            binding.digest = "seal"
            binding.metric_catalog = {
                "metric_catalog": catalog.model_dump(mode="json"),
                "benchmark_digest": "seal",
                "benchmark_id": 64,
                "metric_catalog_digest": catalog.digest(),
            }
            return binding

    monkeypatch.setattr(tracks_api, "BenchmarkBinder", ManagedBinder)
    return ManagedBinder


async def test_managed_template_replacement_checks_collection_preview(stack, managed_bfcl):
    http, _, _ = stack
    template = "bfcl-v4-tool-use-v1"
    await _open_track(http, template=template, ranking_metric="bfcl_v4.total_tpm")
    url = "/api/v1/hub/tracks/qwen-a100/changes"
    body = {"benchmark": {"mode": "create", "template": template}}
    prev = (await http.post(url + "/preview", json=body)).json()
    managed_bfcl.preview_digest = "b" * 64
    stale = await http.post(url + "/apply", json={**body, "preview_id": prev["preview_id"]})
    assert stale.status_code == 409 and len(FakeBinder.created) == 1
    plan = (await http.post(url + "/preview", json=body)).json()
    assert plan["benchmark"] == prev["benchmark"]
    applied = await http.post(url + "/apply", json={**body, "preview_id": plan["preview_id"]})
    assert applied.status_code == 200, applied.text
    saved = applied.json()["track"]
    assert saved["benchmark_slug"] == plan["benchmark"]["to_slug"]
    assert saved["measurement_only"] and saved["metric_choices"]
    assert saved["measurement_batch"] == plan["measurement_batch"] == 1
    assert len(FakeBinder.created) == 2


async def test_managed_track_resubmission_keeps_the_track_rules(stack, managed_bfcl, monkeypatch):
    http, factory, _ = stack
    track = await _open_track(http, template="bfcl-v4-tool-use-v1",
                              ranking_metric="bfcl_v4.total_tpm")
    path = "/api/baseline-hub"
    entry = await http.post(
        f"{path}/tracks/qwen-a100/submissions",
        json={"name": "test", "image": IMAGE, "engine_args": {"tp": 2}},
    )
    assert entry.status_code == 201, entry.text
    retry = await http.post(f"{path}/submissions/{entry.json()['id']}/resubmit", json={})
    assert retry.status_code == 200, retry.text
    async with factory() as session:
        for response in (entry, retry):
            sub = await session.get(BaselineSubmission, response.json()["id"])
            assert sub.benchmark_pin["track_revision"] == track["current_revision_id"]
            assert sub.benchmark_pin["measurement_only"]
            assert sub.benchmark_pin["evaluation"]["objective"]["metric"] == "bfcl_v4.total_tpm"

    # A broken legacy rule snapshot is not a license to fall back to native scoring.
    monkeypatch.setattr(BaselineTrack, "evaluation_target", lambda self: {"objective": {}})
    for url, body in (
        (f"{path}/tracks/qwen-a100/submissions",
         {"name": "new", "image": IMAGE, "engine_args": {"tp": 2}}),
        (f"{path}/submissions/{entry.json()['id']}/resubmit", {}),
    ):
        rejected = await http.post(url, json=body)
        assert rejected.status_code == 409, rejected.text
        assert "ranking metric" in rejected.json()["detail"]
    async with factory() as session:
        ids = (await session.scalars(select(BaselineSubmission.id))).all()
        assert set(ids) == {entry.json()["id"], retry.json()["id"]}


async def test_managed_bfcl_rejudges_reference_without_rebinding(stack, managed_bfcl):
    http, factory, _ = stack
    url = "/api/baseline-hub/tracks"
    response = await http.post(
        url, json=_track(template="bfcl-v4-tool-use-v1", ranking_metric="bfcl_v4.total_tpm")
    )
    assert response.status_code == 201, response.text
    track = response.json()
    assert track["measurement_only"] and track["metric_choices"]
    labels = track["metric_displays"]
    assert labels["bfcl_v4.total_tpm"]["unit"] == "token/min"
    assert labels["bfcl_v4.total_tpm"]["ref"]["id"] == "total_token_rate"
    assert labels["bfcl_v4.accuracy"]["unit"] == "ratio"
    assert (await http.get("/api/v1/hub/tracks/qwen-a100")).json()["metric_displays"] == labels
    url += "/qwen-a100"
    mids = []
    for i, values in enumerate([(1500, 2000), (1000, 4000)]):
        entry = await http.post(
            url + "/submissions",
            json={"name": f"test{i}", "image": IMAGE, "engine_args": {"tp": 2}},
        )
        assert entry.status_code == 201, entry.text
        async with factory() as session:
            sub = await session.get(BaselineSubmission, entry.json()["id"])
            assert sub.benchmark_pin["measurement_only"] and sub.benchmark_pin["evaluation"]
            m = _measurement(sub.id, track["id"], sub.name, tpm=5)
            m.benchmark_config_hash = track["benchmark_config_hash"]
            m.config_id = 42
            m.source = {"measured_result_id": i + 55, "config_status": "result"}
            m.module_reports = [
                {
                    "module": "bfcl_v4",
                    "module_name": "bfcl_v4",
                    "status": "done",
                    "params": {"concurrency_grid": [1, 4]},
                    "measurement": {
                        "version": 1,
                        "points": [
                            {
                                "id": j,
                                "phase": "measure",
                                "status": "completed",
                                "axes": {"case_concurrency": c},
                                "readings": [
                                    {"id": "accuracy", "value": acc},
                                    {"id": "total_token_rate", "value": v / 60},
                                ],
                            }
                            for j, (c, acc, v) in enumerate(
                                zip([1, 4], [0.95, 0.8], values, strict=True), 1
                            )
                        ],
                    },
                }
            ]
            session.add(m)
            await session.commit()
            mids.append(m.id)
    from app.db.models import Job

    async def job_ids():
        async with factory() as session:
            return set(await session.scalars(select(Job.id)))

    before = await job_ids()
    reference = await http.post(
        url + "/reference", json={"measurement_id": mids[0], "quality_metrics": []}
    )
    assert reference.status_code == 200, reference.text
    assert reference.json()["floors"] == []
    duplicate = await http.post(
        url + "/redlines", json={"floors": {"bfcl_v4/accuracy": 0.9, "bfcl_v4.accuracy": 0.8}}
    )
    assert duplicate.status_code == 422
    for key, floor, gain in (
        ("bfcl_v4.accuracy", 0.8, 1),
        ("bfcl_v4/accuracy", 0.9, -1 / 3),
        ("bfcl_v4.accuracy", 0.8, 1),
    ):
        changed = await http.post(url + "/redlines", json={"floors": {key: floor}})
        assert changed.status_code == 200, changed.text
        detail = (await http.get(url)).json()
        assert detail["quality_floors"] == {key: floor}
        assert detail["reference"]["measurement_id"] == mids[0]
        row = next(r for r in detail["board"] if r["measurement_id"] == mids[1])
        assert row["comparison"]["gain"] == pytest.approx(gain), row
    assert await job_ids() == before
    assert not FakeBinder.floored and len(FakeBinder.created) == 1
    invalid = await http.post(url + "/redlines", json={"floors": {"bfcl_v4/accuracy": 0.99}})
    assert invalid.status_code == 200
    rows = (await http.get(url)).json()["board"]
    assert all(r["comparison"]["gain"] is None and r["comparison"]["reason"] for r in rows)
    assert await job_ids() == before


def test_reread_same_managed_benchmark_keeps_local_rules():
    doc = {"measurement_only": True, "modules": [{"module_name": "bfcl_v4"}]}
    track = BaselineTrack(benchmark_id=1, benchmark_slug="b", benchmark_config_hash="abc",
                          benchmark_digest="sealed", benchmark_snapshot=doc,
                          metric_rules={"bfcl_v4.accuracy": {"min": 0.9, "category": "quality"}})
    exported = {**doc, "modules": [{**doc["modules"][0], "weight": 0.0, "metric_configs": []}]}
    binding = Binding(1, "b", "abc", True, "active", True, document=exported, digest="sealed")
    tracks_api._apply_binding(track, {"ok": True, "binding": binding, "rules": {}})
    assert track.benchmark_snapshot == doc
    assert track.metric_rules["bfcl_v4.accuracy"]["min"] == 0.9


async def test_publish_benchmark_previews_without_sealing_and_rejects_changed_input(stack):
    http, factory, _ = stack
    t = await _open_track(http)
    base = "/api/v1/hub/tracks/qwen-a100"
    url = base + "/changes"
    async with factory() as s:
        m = _measurement(1, t["id"], "measured", tpm=20000)
        s.add(m)
        await s.commit()
    before = (await http.get(base + "/publications")).json()
    original = list(FakeBinder.created)
    body = {"expected_sequence": t["write_sequence"], "benchmark": {"mode": "create"}}
    for other in ({"update": {"name": "edited"}}, {"params": {"params": {"key": 1}}}):
        r = await http.post(url + "/preview", json={**body, **other})
        assert r.status_code == 422
    preview = await http.post(url + "/preview", json=body)
    assert preview.status_code == 200, preview.text
    plan = preview.json()
    assert plan["impact"] == "breaking" and plan["reference_required"]
    assert plan["new_benchmark"] and plan["fresh_measurement"]
    assert plan["remeasure_ids"] == [m.id]
    assert plan["benchmark"]["to_slug"] == "bh-qwen-a100-v2"
    assert FakeBinder.created == original
    assert (await http.get(base + "/publications")).json() == before
    FakeBinder.existing.add(plan["benchmark"]["to_slug"])
    stale = await http.post(url + "/apply", json={**body, "preview_id": plan["preview_id"]})
    assert stale.status_code == 409 and FakeBinder.created == original
    assert (await http.get(base + "/publications")).json() == before
    plan = (await http.post(url + "/preview", json=body)).json()
    confirmed = {**body, "preview_id": plan["preview_id"]}
    published = await http.post(url + "/apply", json=confirmed)
    assert published.status_code == 200, published.text
    saved = published.json()["track"]
    assert saved["benchmark_slug"] == plan["benchmark"]["to_slug"] == "bh-qwen-a100-v3"
    assert saved["measurement_batch"] == plan["measurement_batch"] == 1
    assert saved["current_revision_id"] != t["current_revision_id"]
    assert (await http.post(url + "/apply", json=confirmed)).status_code == 409
    assert len(FakeBinder.created) == 2


async def test_existing_benchmark_binding_rechecks_identity_without_import(stack, monkeypatch):
    http, _, _ = stack
    await _open_track(http)
    url = "/api/v1/hub/tracks/qwen-a100/changes"
    body = {"benchmark": {"mode": "bind", "bind_benchmark_slug": "other"}}
    first = (await http.post(url + "/preview", json=body)).json()
    assert not first["new_benchmark"] and first["fresh_measurement"]
    assert first["benchmark"]["to_slug"] == "other"
    monkeypatch.setattr(
        FakeBinder, "bind_existing",
        lambda self, slug, **kw: Binding(21, slug, "h2", True, "active", False),
    )
    resp = await http.post(url + "/apply", json={**body, "preview_id": first["preview_id"]})
    assert resp.status_code == 409, resp.text
    fresh = (await http.post(url + "/preview", json=body)).json()
    resp = await http.post(url + "/apply", json={**body, "preview_id": fresh["preview_id"]})
    assert resp.status_code == 200, resp.text
    saved = resp.json()["track"]
    assert saved["benchmark_slug"] == "other" and not saved["benchmark_managed"]
    assert saved["benchmark_config_hash"] == "h2"
    assert len(FakeBinder.created) == 1


def test_track_summary_reports_sweep_speed_per_slot(monkeypatch):
    key = "perf_guidellm_sweep.request_output_tps"
    display = {key: {"ref": {"id": "output_token_rate_per_slot"}}}
    monkeypatch.setattr(BaselineTrack, "metric_displays", property(lambda self: display))
    track = BaselineTrack(slo={"min_request_output_tps": 1})
    assert "1 tok/s per concurrency slot" in track.gate_description()
    display["bfcl_v4.request_output_tps"] = {"ref": {"id": "request_output_token_rate"}}
    assert "per module definition" in track.gate_description()
    del display[key]
    assert "per request" in track.gate_description()


async def test_track_metrics_preview_requires_admin_and_does_not_create(stack, managed_bfcl):
    http, factory, user = stack
    url = "/api/v1/hub/track-metrics"
    body = {"template": "bfcl-v4-tool-use-v1", "gate": _track()["gate"]}
    assert (await http.post(url, json=body, headers=user)).status_code == 403
    response = await http.post(url, json=body)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["measurement_only"]
    assert {m["ref"]["id"] for m in data["metric_choices"]} == {"accuracy", "total_token_rate"}
    assert data["metric_displays"][data["ranking_metric"]]["ref"]["instance"] == "bfcl_v4"
    assert "modules" not in data and "params" not in response.text
    assert FakeBinder.created == []
    async with factory() as session:
        assert (await session.execute(select(BaselineTrack))).first() is None


async def test_track_metrics_preview_requires_one_source_and_valid_slug(stack):
    http, _, _ = stack
    url = "/api/v1/hub/track-metrics"
    for data in [
        {}, {"template": "tpl"},
        {"template": "tpl", "gate": _track()["gate"], "bind_benchmark_slug": "demo"},
        {"bind_benchmark_slug": "../another"}, {"bind_benchmark_slug": "any?arg=1"},
        {"bind_benchmark_slug": "ok", "params": {}},
    ]:
        assert (await http.post(url, json=data)).status_code == 422
    response = await http.post(url, json={"bind_benchmark_slug": "old"})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "measurement_only": False, "metric_choices": [],
        "metric_displays": {}, "ranking_metric": "",
    }


async def test_track_metrics_uses_only_the_bound_catalog(stack, managed_bfcl, monkeypatch):
    http, _, _ = stack
    catalog = managed_bfcl().catalog(1).model_dump(mode="json")
    binding = Binding(
        benchmark_id=1, slug="demo", config_hash="h", locked=True, status="active", managed=False,
        document={"measurement_only": True, "modules": [
            {"module_name": "bfcl_v4", "params": {"judge_key": "private"}},
        ]},
        metric_catalog={"metric_catalog": catalog},
    )

    def bind(self, slug, *, track_id=None):
        assert slug == "demo" and track_id is None
        return binding

    monkeypatch.setattr(managed_bfcl, "bind_existing", bind)
    url = "/api/v1/hub/track-metrics"
    body = {"bind_benchmark_slug": "demo"}
    response = await http.post(url, json=body)
    assert response.status_code == 200, response.text
    assert "private" not in response.text
    assert response.json()["ranking_metric"] == ""
    assert len(response.json()["metric_choices"]) == 2
    binding.document["modules"][0]["module_name"] = "other"
    assert (await http.post(url, json=body)).status_code == 422


async def test_grid_selection_uses_bound_document_in_preview_and_track_reads(stack, monkeypatch):
    from llm_metric_schema import MetricCatalog, registry

    http, _, _ = stack
    module = "perf_guidellm_sweep"
    catalog = MetricCatalog(
        definitions=[registry()["output_token_rate"]],
        instances=[{
            "instance": module, "module_name": module, "benchmark_module_id": 1,
            "axes": {"concurrency": "integer"}, "capabilities": [{"id": "output_token_rate"}],
        }],
    )
    binding = Binding(
        benchmark_id=1, slug="grid", config_hash="h", locked=True, status="active", managed=False,
        document={"measurement_only": True, "modules": [
            {"module_name": module, "params": {"search_mode": "grid", "concurrencies": "4,8"}},
        ]},
        metric_catalog={
            "metric_catalog": catalog.model_dump(mode="json"),
            "metric_catalog_digest": catalog.digest(),
            "benchmark_id": 1, "benchmark_digest": "seal",
        },
        digest="seal",
    )
    monkeypatch.setattr(FakeBinder, "bind_existing", lambda *a, **kw: copy.deepcopy(binding))
    body = {"bind_benchmark_slug": "grid"}
    preview = await http.post("/api/v1/hub/track-metrics", json=body)
    assert preview.json()["grid_report_levels"] == {module: "default"}
    track = await _open_track(http, **body, ranking_metric=f"{module}.output_tps")
    assert track["grid_report_levels"] == {module: "default"}
    # Later upstream changes must not describe the saved revision.
    binding.document["modules"][0]["params"]["report_level"] = "peak"
    for path in ("/api/baseline-hub/tracks/qwen-a100", "/api/v1/hub/tracks/qwen-a100"):
        saved = (await http.get(path)).json()
        assert saved["grid_report_levels"] == {module: "default"}
