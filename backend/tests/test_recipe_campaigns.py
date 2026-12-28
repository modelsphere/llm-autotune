"""Campaigns that start from a recipe.

A recipe campaign's runs launch the recipe with their config applied, cards
are counted from it, and a campaign is created from a catalog variant, an
LLMService or a command line as easily as from a recipe."""

from itertools import count
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
import yaml
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.control.recipe import Recipe
from app.control.recipe.campaign import config_cards, recipe_for, widest_cards
from app.control.recipe.importer import NotARecipe, parse
from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import User
from app.main import app

VARIANTS = Path(__file__).parent / "data" / "catalog_variants"
QWEN = VARIANTS / "qwen3.6-35b-a3b__sglang-tp2-h100.yaml"
KIMI_PP = VARIANTS / "kimi-k3__sglang-tp8-pp4-6000d.yaml"


# -- reading a recipe from what describes a deployment --------------------------


def test_a_variant_is_read_as_its_recipe():
    imported = parse(QWEN.read_text())
    assert imported.source == "variant"
    assert imported.recipe.flags()["tp"] == 2
    assert imported.recipe.served_name == "qwen"


def test_an_llmservice_is_read_as_its_catalog_layer():
    variant_recipe = Recipe.from_variant(yaml.safe_load(QWEN.read_text()))
    obj = {
        "apiVersion": "serving.modelsphere.dev/v1alpha1",
        "kind": "LLMService",
        "metadata": {"name": "qwen", "namespace": "models"},
        "spec": {
            "chart": {"name": "sglang", "repo": "oci://r", "version": ">=0.8.0"},
            "layers": [
                {"name": "defaults", "values": {"cart": {"enabled": True}}},
                {"name": "catalog", "values": variant_recipe.values},
                {"name": "site", "values": {"model": {"localPath": "/data/q"}}},
                {"name": "form", "values": {"replicaCount": 3}},
            ],
            "model": {"engine": "sglang"},
        },
        "status": {"chart": {"version": "0.9.26"}},
    }
    imported = parse(yaml.safe_dump(obj))
    assert imported.source == "llmservice"
    assert imported.recipe.hash() == variant_recipe.hash()
    assert any("0.9.26" in note for note in imported.notes)


def test_an_llmservice_without_a_catalog_layer_leaves_the_site_out():
    obj = {
        "kind": "LLMService",
        "spec": {
            "chart": {"name": "vllm", "repo": "oci://r", "version": "0.8.22"},
            "layers": [
                {
                    "name": "all",
                    "values": {
                        "image": {"repository": "vllm/vllm-openai", "tag": "v0.11"},
                        "extraArgs": ["--tensor-parallel-size=2"],
                        "nodeSelector": {"a": "b"},
                        "replicaCount": 2,
                    },
                }
            ],
        },
    }
    imported = parse(obj)
    assert "nodeSelector" not in imported.recipe.values
    assert "replicaCount" not in imported.recipe.values
    assert imported.recipe.flags() == {"tp": 2}


def test_a_command_line_is_read_too():
    imported = parse(
        "docker run --gpus all -v /data/m:/model lmsysorg/sglang:v0.5.20 "
        "python3 -m sglang.launch_server --model-path /model --tp-size 4 --served-model-name q"
    )
    assert imported.source == "command"
    assert imported.recipe.image == "lmsysorg/sglang:v0.5.20"
    assert imported.recipe.flags()["tp"] == 4


def test_nothing_recognizable_is_refused():
    with pytest.raises(NotARecipe):
        parse({"hello": "world"})


# -- a recipe campaign ------------------------------------------------------------


def _campaign(recipe: Recipe | None, space=None, **fields):
    base = dict(
        engine="sglang",
        image="img:t",
        served_model_name="m",
        extra_env={},
        extra_volumes={},
        search_space=space or {},
    )
    base.update(fields)
    return SimpleNamespace(recipe=recipe.model_dump() if recipe else {}, **base)


def test_a_run_is_the_recipe_with_its_config_applied():
    recipe = Recipe.from_variant(yaml.safe_load(QWEN.read_text()))
    run = recipe_for(_campaign(recipe), {"mem_fraction_static": 0.8, "env.SGLANG_X": "1"})
    assert run.flags()["mem_fraction_static"] == 0.8
    assert run.flags()["tp"] == 2  # the recipe's, untouched
    assert run.env()["SGLANG_X"] == "1"


def test_cards_come_from_the_recipe_not_the_config():
    recipe = Recipe.from_variant(yaml.safe_load(KIMI_PP.read_text()))
    campaign = _campaign(recipe, {"grid": {"mem_fraction_static": [0.8, 0.85]}})
    # The config never says tp or pp; the recipe's group is 4 pods of 8.
    assert config_cards(campaign, {"mem_fraction_static": 0.8}) == 32
    assert widest_cards(campaign) == 32
    # Without a recipe, the flags decide, as always.
    assert config_cards(_campaign(None), {"tp": 4}) == 4


def test_per_gpu_rates_divide_by_the_recipes_cards():
    """Regression: a recipe campaign's config holds only what differs from the
    recipe, so it has no tp and read as one card. A tp-2 launch then reported
    twice its per-GPU rate, while production (an empty config) fell back to
    the cards LLMBench was told, and every trial looked several times better."""
    import json

    from app.measures import reader_for

    recipe = Recipe.from_variant(yaml.safe_load(QWEN.read_text()))  # tp 2
    campaign = _campaign(recipe)
    replay = Path(__file__).parent / "data/measures/replay.json"
    metrics = json.loads(replay.read_text())["metrics"]
    want = metrics["replay.output_tpm"] / 2
    for config in ({}, {"mem_fraction_static": 0.88}):
        (scenario,) = reader_for(metrics, {}, config, campaign).scenarios
        assert scenario.operating["output_tpm_per_gpu"] == want, config


# -- created through the API -------------------------------------------------------

_counter = count()


@pytest_asyncio.fixture
async def client():
    name = f"recipe_campaigns_{next(_counter)}"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_session] = _session
    async with factory() as session:
        user = User(id=1, username="admin", password_hash="x", role="admin")
        session.add(user)
        await session.commit()
        token = create_token(user)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        http.db = factory
        yield http
    app.dependency_overrides.clear()
    await engine.dispose()


def _body(**extra):
    return {"name": "c", "model_path": "/data/qwen", "search_space": {}, **extra}


def test_the_first_run_pins_what_the_operator_installed():
    from app.control.orchestrator.supervisor import Supervisor

    recipe = parse(QWEN.read_text()).recipe
    campaign = SimpleNamespace(id=1, recipe=recipe.model_dump(), chart_version="")
    env = {"chart_version": "0.9.26"}
    driver = SimpleNamespace(environment=lambda handle: env)
    fake = SimpleNamespace(_driver_for=lambda machine: driver)

    def run():
        return SimpleNamespace(id=1, host_node=None, gpu_indices=[0], campaign=campaign)

    Supervisor._snapshot_environment(fake, run(), SimpleNamespace(machine=None))
    assert campaign.chart_version == "0.9.26"
    # Pinned once: a later run that met a newer chart does not move it.
    env["chart_version"] = "0.9.27"
    Supervisor._snapshot_environment(fake, run(), SimpleNamespace(machine=None))
    assert campaign.chart_version == "0.9.26"


def _catalog_transport():
    index = {
        "raw": "https://raw.example/",
        "commit": "c0ffee",
        "models": [{
            "name": "qwen3.6-35b-a3b",
            "displayName": "Qwen3.6 35B-A3B",
            "variants": [{"id": "sglang-tp2-h100", "version": "1.1.0",
                          "path": "models/qwen3.6-35b-a3b/sglang-tp2-h100.yaml",
                          "commit": "abc123"}],
        }],
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("index-v2.json"):
            return httpx.Response(200, json=index)
        if request.url.path == "/abc123/models/qwen3.6-35b-a3b/sglang-tp2-h100.yaml":
            return httpx.Response(200, text=QWEN.read_text())
        return httpx.Response(404)

    return httpx.MockTransport(handle)


@pytest.mark.asyncio
async def test_a_service_key_reads_a_catalog_variant(client, monkeypatch):
    from app.control.catalog_export import catalog_index
    from app.core import apikeys
    from app.db.models import ApiKey

    transport = _catalog_transport()
    variant = catalog_index.variant
    monkeypatch.setattr(
        catalog_index, "variant", lambda url, n, v: variant(url, n, v, transport)
    )
    token, prefix, key_hash = apikeys.mint()
    async with client.db() as session:
        session.add(ApiKey(name="svc", prefix=prefix, key_hash=key_hash, owner_id=1))
        await session.commit()

    got = await client.get(
        "/api/catalog/models/qwen3.6-35b-a3b/variants/sglang-tp2-h100",
        headers={"Authorization": "", "X-API-Key": token},
    )
    assert got.status_code == 200, got.text
    assert got.json()["ref"] == "qwen3.6-35b-a3b/sglang-tp2-h100@1.1.0"


def test_with_image_replaces_only_the_image():
    from app.control.recipe.campaign import with_image

    base = Recipe(values={"image": {"repository": "harbor:443/x/sglang", "tag": "a",
                                    "pullPolicy": "IfNotPresent"}, "extraArgs": ["--tp-size=2"]},
                  image_digest="sha256:old")
    swapped = with_image(base, "harbor:443/x/sglang:b@sha256:new")
    assert swapped.values["image"] == {"repository": "harbor:443/x/sglang", "tag": "b",
                                       "pullPolicy": "IfNotPresent"}
    assert swapped.image_digest == "sha256:new"
    assert swapped.values["extraArgs"] == base.values["extraArgs"]
    assert base.values["image"]["tag"] == "a", "the campaign's recipe is not changed"
    assert with_image(base, "") is base and with_image(base, base.image) is base
    assert with_image(base, "harbor:443/x/sglang:b").image_digest == ""


def test_config_hash_is_the_recipe_hash_until_files_are_mounted():
    from app.control.recipe.campaign import config_hash

    recipe = Recipe(values={"extraArgs": ["--tp-size=2"]})
    assert config_hash(recipe) == config_hash(recipe, {}) == recipe.hash()
    one = config_hash(recipe, {"/opt/a.json": "1"})
    assert one != recipe.hash()
    assert one == config_hash(recipe, {"/opt/a.json": "1"})
    assert one != config_hash(recipe, {"/opt/a.json": "2"})
    assert one != config_hash(recipe, {"/opt/b.json": "1"})
