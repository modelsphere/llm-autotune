"""What a Hub track's tokens are worth: its price, read from the shared
price list by the model's name or a pin, and the revenue board across tracks.
"""

import copy
from itertools import count

import httpx
import pytest
import pytest_asyncio
from app.core.auth import create_token
from app.db.base import get_async_session
from app.db.models import Cluster, Node, Pool, User
from app.main import app
from autotune_hub.api import submissions as hub_api
from autotune_hub.api import tracks as tracks_api
from autotune_hub.benchmark_binding import Binding, BindingRefused
from autotune_hub.models import BaselineMeasurement
from autotune_hub.templates import apply_params
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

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
        # The price fixture replays native, pre-manifest Hub measurements.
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

    def reapply_gate(self, *, slug, gate, track_id):
        FakeBinder.regated.append((slug, track_id, gate.to_dict()))
        return FakeBinder.regate_hash, [f"redline ttft_{gate.ttft_percentile}_ms"]

    floored: list[tuple[str, int, dict]] = []
    floor_hash = "f100f100"

    def set_floors(self, *, slug, floors, track_id):
        FakeBinder.floored.append((slug, track_id, dict(floors)))
        return FakeBinder.floor_hash, [f"redline {k} >= {v:g}" for k, v in floors.items()]

    paramed: list[tuple[str, int, dict]] = []
    param_hash = "9a9a9a9a"

    def set_params(self, *, slug, params, track_id):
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


async def test_prices_are_editable_by_admins_and_never_rank_anything(stack):
    http, _, as_user = stack
    await _open_track(http)
    prices = {"usd": {"input": 0.4, "cached_input": 0.04, "output": 1.6},
              "cache_hit_percent": 25, "display": "cny"}

    denied = await http.put("/api/pricing/tracks/qwen-a100",
                            json={"pricing": prices}, headers=as_user)
    assert denied.status_code == 403

    saved = (await http.put("/api/pricing/tracks/qwen-a100",
                            json={"pricing": prices})).json()
    # Only USD was priced, so that is what a display can mean.
    assert saved["pricing"]["display"] == "usd"
    assert saved["pricing"]["usd"] == {"input": 0.4, "cached_input": 0.04, "output": 1.6}
    assert saved["pricing"]["cny"] is None and saved["pricing"]["cache_hit_percent"] == 25
    # Money is display only: the ranking metric is untouched by it.
    track = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()
    assert track["ranking_metric"] == "perf_guidellm_sweep.total_tpm_card_norm"

    both = (await http.put("/api/pricing/tracks/qwen-a100", json={"pricing": {
        **prices, "cny": {"input": 3.0, "cached_input": 0.3, "output": 12.0},
        "display": "both"}})).json()
    assert both["pricing"]["display"] == "both"


async def _measured_track(http, factory, *, slug, model, gpu_type, tpm, name="A"):
    """A track with one winner on it — the unit the revenue board is made of."""
    async with factory() as session:
        have = (await session.execute(
            select(Node).join(Pool, Pool.id == Node.pool_id).where(Pool.gpu_type == gpu_type)
        )).scalars().first()
        if have is None:
            cl = (await session.execute(select(Cluster).limit(1))).scalars().first()
            if cl is None:
                cl = Cluster(name="ssh-default", driver="ssh_docker")
                session.add(cl)
                await session.flush()
            pool = Pool(name=f"pool-{gpu_type.lower()}", cluster_id=cl.id, gpu_type=gpu_type)
            session.add(pool)
            await session.flush()
            session.add(Node(name=f"nv-{gpu_type.lower()}", pool_id=pool.id, host="10.0.0.9",
                             ssh_user="root", gpu_count=8))
            await session.commit()
    track = await _open_track(http, slug=slug, name=slug, model_name=model,
                              served_model_name=model, gpu_type=gpu_type)
    sub = (await http.post(f"/api/baseline-hub/tracks/{slug}/submissions",
                           json={"name": name, "image": IMAGE,
                                 "engine_args": {"tp": 2}})).json()
    async with factory() as session:
        m = _measurement(sub["id"], track["id"], name, tpm=tpm)
        m.benchmark_slug = f"bh-{slug}"
        m.gpu_type = gpu_type
        session.add(m)
        await session.commit()
    return track


async def test_the_revenue_board_prices_every_winner_from_one_list(stack):
    """The comparison the board exists for is across tracks — model against
    model, card against card. That only holds because the price comes from the
    MODEL and the throughput is already normalized to 8 cards, so the same
    model on two cards is billed at one rate and the difference is hardware."""
    http, factory, as_user = stack
    await http.post("/api/model-prices", json={
        "model_key": "glm-4.6", "display_name": "GLM-4.6", "provider": "z.ai",
        "usd": {"input": 0.6, "cached_input": 0.11, "output": 2.2}})
    await http.post("/api/model-prices", json={
        "model_key": "qwen3.8-27b", "display_name": "Qwen3.8-27B", "provider": "alibaba",
        "usd": {"input": 0.425, "cached_input": 0.085, "output": 2.55}})

    await _measured_track(http, factory, slug="glm-h100", model="zai-org/GLM-4.6",
                          gpu_type="H100", tpm=30000.0)
    await _measured_track(http, factory, slug="glm-a100", model="zai-org/GLM-4.6",
                          gpu_type="A100", tpm=21000.0)
    await _measured_track(http, factory, slug="qwen-h100", model="Qwen/Qwen3.8-27B-FP8",
                          gpu_type="H100", tpm=24000.0)

    # Everyone signed in reads it, not only admins.
    board = (await http.get("/api/pricing/revenue-board", headers=as_user)).json()
    rows = board["rows"]
    assert [r["track_slug"] for r in rows] == ["glm-h100", "glm-a100", "qwen-h100"]
    assert board["models"] == ["Qwen/Qwen3.8-27B-FP8", "zai-org/GLM-4.6"]
    assert board["gpu_types"] == ["A100", "H100"]
    assert board["currencies"] == ["usd"]

    top = rows[0]
    # input = total − output (tokens over wall clock), output as measured.
    per_minute = (30000 * 0.97 * 0.6 + 30000 * 0.03 * 2.2) / 1_000_000
    assert top["revenue"]["usd"] == pytest.approx(per_minute * 1440)
    assert top["primary_key"] == "perf_guidellm_sweep"
    assert [s["label"] for s in top["scenarios"]] == ["50k + 1.5k", "40k + 300"]
    assert top["scenarios"][1]["revenue"]["usd"] is not None
    assert board["scenario_labels"] == ["50k + 1.5k", "40k + 300"]

    # The quantized track resolved the plain model's price: a token's price
    # does not change because the weights were quantized locally.
    qwen = next(r for r in rows if r["track_slug"] == "qwen-h100")
    assert qwen["pricing_source"] == {"kind": "model", "model_key": "qwen3.8-27b",
                                      "display_name": "Qwen3.8-27B", "provider": "alibaba",
                                      "pinned": False}
    # Same model, two cards, one price list — so the boards differ by hardware.
    a100, h100 = rows[1], rows[0]
    assert a100["pricing"]["usd"] == h100["pricing"]["usd"]
    assert a100["revenue"]["usd"] < h100["revenue"]["usd"]
    assert board["skipped"] == []


async def test_the_revenue_board_says_what_it_left_out(stack):
    """A row missing from a money table is a question. Both halves it can be
    missing — a winner, a price — come back named."""
    http, factory, _ = stack
    await _open_track(http, slug="empty", name="empty")  # no entries at all
    await _measured_track(http, factory, slug="unpriced", model="zai-org/GLM-9.9",
                          gpu_type="H100", tpm=10000.0)

    board = (await http.get("/api/pricing/revenue-board")).json()
    assert board["rows"] == []
    assert sorted((s["track_slug"], s["reason"]) for s in board["skipped"]) == [
        ("empty", "no_winner"), ("unpriced", "no_prices")]


async def test_a_track_can_be_pinned_to_the_price_row_its_name_misses(stack):
    """Names drift — a track named for the checkpoint, a price list named for
    the product. Pinning is the way out, and a pin that resolves to nothing
    says so rather than quietly showing no money."""
    http, factory, _ = stack
    await http.post("/api/model-prices", json={
        "model_key": "glm-4.6", "display_name": "GLM-4.6", "provider": "z.ai",
        "usd": {"input": 0.6, "cached_input": 0.11, "output": 2.2}})
    await _measured_track(http, factory, slug="internal", model="internal/in-house-checkpoint-7",
                          gpu_type="H100", tpm=10000.0)

    track = (await http.get("/api/pricing/tracks/internal")).json()
    assert track["pricing_source"]["kind"] == "none"

    pinned = await http.put("/api/pricing/tracks/internal",
                            json={"price_model_key": "glm-4.6"})
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["pricing_source"] == {
        "kind": "model", "model_key": "glm-4.6", "display_name": "GLM-4.6",
        "provider": "z.ai", "pinned": True}
    assert pinned.json()["pricing"]["usd"]["output"] == 2.2
    board = (await http.get("/api/pricing/revenue-board")).json()
    assert [r["track_slug"] for r in board["rows"]] == ["internal"]

    # A pin nobody can resolve is not the same as no price: the pin is what
    # needs fixing, and the track says so.
    missing = await http.put("/api/pricing/tracks/internal",
                             json={"price_model_key": "glm-9.9"})
    assert missing.status_code == 404

    prices = (await http.get("/api/model-prices")).json()
    assert prices[0]["used_by"] == ["internal"]
    await http.delete(f"/api/model-prices/{prices[0]['id']}")
    unpinned = (await http.get("/api/pricing/tracks/internal")).json()
    assert unpinned["price_model_key"] == "" and unpinned["pricing_source"]["kind"] == "none"


async def test_a_track_priced_before_the_shared_list_keeps_its_own_numbers(stack):
    """Nothing loses its revenue column on the day of the deploy: a legacy
    per-track price list still prices that track, and says that it is the one
    being read."""
    http, factory, _ = stack
    await _measured_track(http, factory, slug="old", model="zai-org/GLM-4.6",
                          gpu_type="A100", tpm=10000.0)
    await http.put("/api/pricing/tracks/old", json={"pricing": {
        "usd": {"input": 1.0, "cached_input": 0.1, "output": 4.0}, "cache_hit_percent": 0}})

    track = (await http.get("/api/pricing/tracks/old")).json()
    assert track["pricing_source"]["kind"] == "track"
    assert track["pricing"]["usd"]["output"] == 4.0

    # The shared list wins as soon as the model is priced there: one number
    # for the model is the whole point, and a stale copy underneath it is the
    # thing that drifted.
    await http.post("/api/model-prices", json={
        "model_key": "glm-4.6", "display_name": "GLM-4.6", "provider": "z.ai",
        "usd": {"input": 0.6, "cached_input": 0.11, "output": 2.2}})
    now = (await http.get("/api/pricing/tracks/old")).json()
    assert now["pricing_source"]["kind"] == "model"
    assert now["pricing"]["usd"]["output"] == 2.2
