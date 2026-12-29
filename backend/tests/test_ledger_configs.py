"""The shared config record: one row per configuration, results linked to it."""

from __future__ import annotations

import itertools

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app import plugins
from app.control.recipe.campaign import config_hash
from app.control.recipe.model import Recipe
from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import Campaign, Candidate, ConfigRecord, Node, Result, Run, User
from app.ledger import configs as ledger
from app.ledger.backfill import link_results
from app.main import app
from tests.resources import resource_pool

_counter = itertools.count()

RECIPE = Recipe.model_validate({
    "engine": "sglang",
    "chart": {"name": "sglang", "version": "0.3.x"},
    "values": {
        "image": {"repository": "lmsysorg/sglang", "tag": "v0.5.22"},
        "model": {"name": "qwen3", "gpus": "2"},
        "extraArgs": ["--tp-size", "2", "--mem-fraction-static", "0.88"],
    },
})


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


# -- the record ---------------------------------------------------------------


def test_one_row_per_configuration_with_facets_filled_not_changed(db):
    first = ledger.record(db, RECIPE, model="", gpu_type="H100", origin_kind="recipe",
                          actor="alice")
    again = ledger.record(db, RECIPE, model="Qwen/Qwen3-8B", gpu_type="H800",
                          origin_kind="run", origin_ref="campaign 1, run 2")
    db.commit()
    assert first.id == again.id and db.query(ConfigRecord).count() == 1
    assert again.model == "Qwen/Qwen3-8B", "an empty facet is filled by a later writer"
    assert again.gpu_type == "H100" and again.origin_kind == "recipe", "a set one never changes"
    assert again.config_hash == config_hash(RECIPE) and again.gpus == 2
    assert again.image == "lmsysorg/sglang:v0.5.22" and again.created_by == "alice"


def test_files_and_flags_are_identity_the_flag_spelling_is_not(db):
    base = ledger.record(db, RECIPE)
    with_file = ledger.record(db, RECIPE, {"/etc/sglang/tool.py": "print(1)"})
    respelled = RECIPE.model_copy(deep=True)
    respelled.values["extraArgs"] = ["--mem-fraction-static=0.88", "--tp", "2"]
    assert with_file.id != base.id, "a mounted file is part of what runs"
    assert ledger.record(db, respelled).id == base.id, "the same flags, spelled differently"


def test_the_document_is_what_the_product_api_returns(db):
    row = ledger.record(db, RECIPE, {"/a.py": "x"}, model="Qwen/Qwen3-8B")
    db.commit()
    doc = ledger.out(row)["document"]
    assert doc["schema"] == "config/v1" and doc["chart"] == {"name": "sglang", "version": "0.3.x"}
    assert doc["image"] == {"tag": "lmsysorg/sglang:v0.5.22", "digest": ""}
    assert doc["files"][0]["path"] == "/a.py" and doc["files"][0]["size"] == 1
    assert "content" not in doc["files"][0], "contents are not returned in the list"


# -- runs and their results ---------------------------------------------------------


def _campaign_run(db, run_id=11, mem=0.88, image=""):
    if db.get(Campaign, 1) is None:
        if db.get(User, 1) is None:
            db.add(User(id=1, username="u", password_hash="x", role="admin"))
        db.add(Node(pool=resource_pool(), id=1, name="gpu-a", host="10.0.0.1",  gpu_count=8))
        db.add(Campaign(
            id=1, owner_id=1, name="c", engine="sglang", image="lmsysorg/sglang:v0.5.22",
            model_path="/models/qwen3", served_model_name="qwen3",
            search_space={"grid": {}}, objective={}, recipe=RECIPE.model_dump(),
        ))
    db.add(Candidate(id=run_id, campaign_id=1, config_hash=f"c{run_id}",
                     config={"mem_fraction_static": mem}))
    db.add(Run(id=run_id, campaign_id=1, candidate_id=run_id, node_id=1, image=image))
    db.flush()
    return db.get(Run, run_id)


def test_a_run_s_config_is_the_campaign_recipe_with_its_config_applied(db):
    same = _campaign_run(db, 11, 0.88)
    other = _campaign_run(db, 12, 0.9)
    a, b = ledger.of_run(db, same), ledger.of_run(db, other)
    assert a.config_hash == config_hash(RECIPE), "0.88 is the recipe's own value"
    assert b.id != a.id and a.gpu_type == "H100" and a.model == "qwen3"
    assert a.origin_kind == "run" and a.origin_ref == "campaign 1, run 11"


def test_backfill_links_each_benchmark_result_once(db):
    run = _campaign_run(db, 11)
    db.add_all([
        Result(run_id=run.id, source="llmbench", metrics={"x": 1.0},
               raw={"benchmark_config_hash": "a91c03e2"}),
        Result(run_id=run.id, source="health", metrics={}),
    ])
    db.commit()
    assert link_results(db, batch=1) == 1
    bench, health = db.execute(select(Result).order_by(Result.id)).scalars().all()
    assert bench.config_id is not None and bench.benchmark_hash == "a91c03e2"
    assert bench.method == "llmbench" and health.method == "" and health.config_id is None
    assert link_results(db) == 0, "nothing is read twice"


# -- the routes ---------------------------------------------------------------------


@pytest_asyncio.fixture
async def stack():
    name = f"lc_{next(_counter)}"
    url = f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_session] = _session
    async with factory() as session:
        session.add(User(id=1, username="admin", password_hash="x", role="admin"))
        await session.commit()
        token = create_token(await session.get(User, 1))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        yield http, factory
    app.dependency_overrides.clear()
    await engine.dispose()


RECIPE_TEXT = """
engine: sglang
chart: {name: sglang, version: 0.3.x}
values:
  image: {repository: lmsysorg/sglang, tag: v0.5.22}
  model: {name: qwen3, gpus: "2"}
  extraArgs: [--tp-size, "2", --mem-fraction-static, "0.88"]
"""


async def test_import_a_recipe_then_the_same_one_again(stack):
    http, _ = stack
    first = await http.post("/api/v1/configs/import", json={"recipe": {"text": RECIPE_TEXT}})
    assert first.status_code == 200, first.text
    again = await http.post("/api/v1/configs/import", json={"recipe": {"text": RECIPE_TEXT}})
    one, two = first.json(), again.json()
    assert one["existed"] is False and two["existed"] is True
    assert one["config"]["id"] == two["config"]["id"]
    assert one["config"]["config_hash"] == config_hash(RECIPE)
    assert one["config"]["origin"] == {"kind": "recipe", "ref": ""}
    assert one["config"]["actor"] == "admin"


async def test_a_command_line_imports_with_what_it_could_not_carry(stack):
    http, _ = stack
    res = await http.post("/api/v1/configs/import", json={"command": {
        "text": "python -m sglang.launch_server --model-path /models/q --tp 2",
        "image": "lmsysorg/sglang:v0.5.22",
    }})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["config"]["document"]["image"]["tag"] == "lmsysorg/sglang:v0.5.22"
    assert any("/models/q" in d["what"] for d in body["dropped"])


async def test_errors_have_the_product_api_shape(stack):
    http, _ = stack
    unknown = await http.post("/api/v1/configs/import", json={"ftp": {}})
    two = await http.post("/api/v1/configs/import", json={"recipe": {}, "command": {}})
    missing = await http.get("/api/v1/configs/999")
    live = await http.post("/api/v1/configs/import", json={"live": {"endpoint": "ep"}})
    anonymous = await httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ).get("/api/v1/configs")
    assert unknown.status_code == 422
    assert "unknown source 'ftp'" in unknown.json()["error"]["message"]
    assert two.json()["error"]["code"] == "invalid"
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"
    assert live.status_code == 404 and live.json()["error"]["code"] == "not_found"  # not an ep_ id
    assert anonymous.status_code == 401
    assert anonymous.json()["error"]["code"] == "unauthenticated"


async def test_old_routes_keep_their_own_error_shape(stack):
    http, _ = stack
    res = await http.get("/api/campaigns/99999")
    assert res.status_code == 404 and "detail" in res.json()


async def test_list_and_read_with_measurement_summaries(stack):
    http, factory = stack
    async with factory() as s:
        def _seed(session):
            run = _campaign_run(session, 11)
            config = ledger.of_run(session, run)
            for value in (100.0, 110.0):
                session.add(Result(run_id=run.id, source="llmbench", metrics={"tps": value},
                                   config_id=config.id, benchmark_hash="a91c03e2",
                                   method="llmbench"))
            session.add(Result(run_id=run.id, source="probe", metrics={"tps": 1.0},
                               config_id=config.id, benchmark_hash="0000beef",
                               method="simulated"))
            ledger.record(session, RECIPE.model_copy(update={"engine": "vllm"}),
                          model="other", gpu_type="H800")
        await s.run_sync(_seed)
        await s.commit()
    listed = (await http.get("/api/v1/configs", params={"gpu_type": "h100"})).json()
    assert [c["document"]["card_type"] for c in listed["items"]] == ["H100"]
    one = listed["items"][0]
    [summary] = one["measurements"]
    assert summary["benchmark_hash"] == "a91c03e2" and summary["runs"] == 2
    assert summary["metrics"]["tps"]["mean"] == 105.0, "other methods are left out by default"
    by_bench = (await http.get("/api/v1/configs", params={"benchmark_hash": "a91c03e2"})).json()
    assert [c["id"] for c in by_bench["items"]] == [one["id"]]
    simulated = (await http.get(f"/api/v1/configs/{one['id']}", params={"method": "simulated"}))
    assert simulated.json()["measurements"][0]["benchmark_hash"] == "0000beef"
    page = (await http.get("/api/v1/configs", params={"limit": 1})).json()
    assert len(page["items"]) == 1 and page["next_cursor"]
    rest = (await http.get("/api/v1/configs", params={"cursor": page["next_cursor"]})).json()
    assert len(rest["items"]) == 1 and rest["next_cursor"] is None


async def test_a_plugin_adds_an_import_source(stack, monkeypatch):
    http, _ = stack

    def hub_entry(session, settings):
        if settings.get("id") != 7:
            raise ValueError("no entry 7")
        return ledger.Found(recipe=RECIPE, model="Qwen/Qwen3-8B", origin_ref="entry 7")

    fake = plugins.Plugin(name="fake", api_version=plugins.PLUGIN_API_VERSION,
                          config_sources={"hub_entry": hub_entry})
    monkeypatch.setattr(plugins, "enabled", lambda: [fake])
    ok = await http.post("/api/v1/configs/import", json={"hub_entry": {"id": 7}})
    refused = await http.post("/api/v1/configs/import", json={"hub_entry": {"id": 8}})
    assert ok.status_code == 200, ok.text
    assert ok.json()["config"]["origin"] == {"kind": "hub_entry", "ref": "entry 7"}
    assert refused.status_code == 422 and refused.json()["error"]["message"] == "no entry 7"


@pytest.mark.parametrize("first", ["", "sha256:" + "a" * 64])
def test_an_image_pin_survives_same_tag_reimports_and_document_round_trips(db, first):
    from app.api.v1.configs import check
    from app.ledger import refs

    pins = ["", "sha256:" + "a" * 64, "sha256:" + "b" * 64]
    records = {}
    for pin in (first, *pins):
        recipe = RECIPE.model_copy(update={"image_digest": pin})
        row = ledger.record(db, recipe)
        assert row.recipe["image_digest"] == pin
        assert row.config_hash == config_hash(recipe)
        assert records.setdefault(pin, row.id) == row.id
        doc = ledger.document(row)
        ref = {"document": doc}
        assert check(db, ref)["config_hash"] == row.config_hash
        assert refs.resolve(db, ref).id == row.id
    assert len(set(records.values())) == 3
    for pin, ident in records.items():
        assert db.get(ConfigRecord, ident).recipe["image_digest"] == pin


def test_upgrading_preserves_an_existing_pinned_config_id_and_its_measurements(db):
    pinned = RECIPE.model_copy(update={"image_digest": "sha256:" + "d" * 64})
    original = ledger.record(db, pinned)
    original.config_hash = RECIPE.hash()  # recorded before pins were distinguished
    db.commit()
    assert ledger.record(db, pinned).id == original.id
    plain = ledger.record(db, RECIPE)
    assert plain.id != original.id and not plain.recipe["image_digest"]
    assert ledger.record(db, RECIPE).id == plain.id
    assert original.config_hash == RECIPE.hash()
    assert original.recipe["image_digest"] == pinned.image_digest


async def test_conflicting_digest_spellings_are_rejected_during_preview(stack):
    http, _ = stack
    image = {"tag": "repo:v1@sha256:" + "1" * 64, "digest": "sha256:" + "2" * 64}
    response = await http.post(
        "/api/v1/configs/check", json={"config": {"document": {"image": image}}}
    )
    assert response.status_code == 200, response.text
    preview = response.json()
    assert not preview["ok"]
    assert preview["problems"][0]["path"] == "/config/document/image/digest"
