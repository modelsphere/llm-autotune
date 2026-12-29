"""One price list for the platform: what a model's tokens sell for.

The point of moving prices off the track is that a track is a model on a CARD
type, and a token's price has nothing to do with the card. So these tests are
mostly about resolution: which row a track reads, what happens when the names
disagree with the price list, and what a board does when nobody has priced a
model at all.
"""

from itertools import count

import httpx
import pytest
import pytest_asyncio
from app.core.auth import create_token
from app.db.base import get_async_session
from app.db.models import User
from app.main import app
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from autotune_pricing import prices as pricing
from autotune_pricing.catalog import entries
from autotune_pricing.models import ModelPrice
from tests.db import create_all

_counter = count()


@pytest_asyncio.fixture
async def stack():
    name = f"mp_{next(_counter)}"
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
        await session.commit()
        admin_token = create_token(await session.get(User, 1))
        user_token = create_token(await session.get(User, 2))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {admin_token}"
        yield http, factory, {"Authorization": f"Bearer {user_token}"}

    app.dependency_overrides.clear()
    await engine.dispose()


GLM = {
    "model_key": "glm-4.6",
    "display_name": "GLM-4.6",
    "provider": "z.ai",
    "aliases": ["z-ai/glm-4.6", "zai-org/GLM-4.6"],
    "usd": {"input": 0.6, "cached_input": 0.11, "output": 2.2},
}


# ------------------------------------------------------------------ matching


def _price(**overrides) -> ModelPrice:
    return ModelPrice(**{**GLM, "id": 1, **overrides})


@pytest.mark.parametrize(
    "name",
    [
        "GLM-4.6",  # the vendor's spelling
        "glm-4.6",  # ours
        "zai-org/GLM-4.6",  # a HuggingFace repo
        "/mnt/disk0/models/GLM-4.6",  # the weights path a track fixes
        "GLM_4.6",  # somebody's underscore
        "GLM-4.6-FP8",  # a quantized copy sells at the model's price
        "/mnt/disk0/models/GLM-4.6-fp8",
    ],
)
def test_a_model_is_found_however_the_track_spells_it(name):
    assert pricing.resolve([_price()], names=[name]) is not None


@pytest.mark.parametrize("name", ["GLM-4.5", "glm-4.6-air", "Qwen3.8-27B", "", "glm"])
def test_a_different_model_is_not_priced_as_this_one(name):
    """Loose matching stops at the model: `GLM-4.5` and `GLM-4.6` sell for
    different money, and an -Air is a different model, not a suffix."""
    assert pricing.resolve([_price()], names=[name]) is None


def test_a_pinned_key_never_falls_back_to_a_name_match():
    """An admin who pinned a row meant that row. Pricing from a name match
    instead would hide the typo behind a plausible number."""
    prices = [_price()]
    assert pricing.resolve(prices, key="glm-4.6", names=["anything"]) is not None
    assert pricing.resolve(prices, key="glm-4.7", names=["GLM-4.6"]) is None


def test_the_earlier_name_wins_when_two_of_them_are_priced():
    prices = [_price(), _price(id=2, model_key="qwen3.8-27b", aliases=[])]
    found = pricing.resolve(prices, names=["Qwen3.8-27B", "GLM-4.6"])
    assert found.model_key == "qwen3.8-27b"


# ------------------------------------------------------------------- revenue


def test_revenue_is_a_day_of_the_tokens_at_list_price():
    scenario = {"input_tpm_card_norm": 1_000_000.0, "output_tpm_card_norm": 100_000.0}
    prices = {"usd": {"input": 0.6, "cached_input": 0.11, "output": 2.2},
              "cache_hit_percent": 0}
    # (1M × 0.6 + 100k × 2.2) / 1M per minute × 1440 minutes.
    assert pricing.revenue_per_day(scenario, prices, "usd") == pytest.approx(1180.8)
    # A cache hit splits the INPUT tokens and nothing else — it never claims
    # the run would have been faster.
    cached = pricing.revenue_per_day(scenario, {**prices, "cache_hit_percent": 50}, "usd")
    assert cached == pytest.approx((0.5 * 0.6 + 0.5 * 0.11 + 0.22) * 1440)
    # A currency nobody typed a price in is None, not zero.
    assert pricing.revenue_per_day(scenario, prices, "cny") is None
    assert pricing.revenue_per_day(None, prices, "usd") is None


# --------------------------------------------------------------------- table


async def test_only_admins_change_the_price_list(stack):
    http, _, as_user = stack
    denied = await http.post("/api/model-prices", json=GLM, headers=as_user)
    assert denied.status_code == 403

    created = await http.post("/api/model-prices", json=GLM)
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["model_key"] == "glm-4.6" and row["usd"]["output"] == 2.2
    # Only USD was priced, so that is what a display can mean.
    assert row["display"] == "usd" and row["cny"] is None
    # Typed by a person, so never "as the platform seeded it".
    assert row["seeded"] is False

    # Anyone signed in may READ it: a price is what makes a revenue column
    # mean anything, and the board is not an admin page.
    listed = await http.get("/api/model-prices", headers=as_user)
    assert [r["model_key"] for r in listed.json()] == ["glm-4.6"]

    twice = await http.post("/api/model-prices", json=GLM)
    assert twice.status_code == 409 and "already priced" in twice.json()["detail"]


async def test_a_price_is_edited_in_place_for_every_track_at_once(stack):
    http, _, _ = stack
    row = (await http.post("/api/model-prices", json=GLM)).json()
    moved = await http.patch(f"/api/model-prices/{row['id']}", json={
        "usd": {"input": 0.5, "cached_input": 0.1, "output": 2.0},
        "cny": {"input": 4.0, "cached_input": 0.8, "output": 16.0},
        "display": "both",
    })
    assert moved.status_code == 200, moved.text
    assert moved.json()["usd"]["input"] == 0.5
    assert moved.json()["cny"]["output"] == 16.0 and moved.json()["display"] == "both"
    # The aliases were not in the patch, so they are untouched.
    assert moved.json()["aliases"] == GLM["aliases"]

    gone = await http.delete(f"/api/model-prices/{row['id']}")
    assert gone.status_code == 200 and gone.json()["model_key"] == "glm-4.6"
    assert (await http.get("/api/model-prices")).json() == []


async def test_the_shipped_catalog_prices_the_models_people_actually_serve():
    """The seed is a starting point, but a starting point with the wrong keys
    prices nothing: every row must resolve from the name a track would use."""
    rows = entries()
    keys = [r["model_key"] for r in rows]
    assert len(keys) == len(set(keys))
    for row in rows:
        assert row.get("usd"), f"{row['model_key']} has no price"
        assert row["usd"]["output"] > 0
        assert row.get("source", "").startswith("http")

    prices = [ModelPrice(id=i, **{
        "model_key": r["model_key"], "aliases": r.get("aliases") or [],
        "usd": r["usd"], "display_name": r.get("display_name", ""),
    }) for i, r in enumerate(rows)]
    # Spellings a track would actually carry — the vendor's, and a quantized
    # local copy of the weights.
    for name, expected in [
        ("GLM-4.6", "glm-4.6"),
        ("zai-org/GLM-4.6", "glm-4.6"),
        ("Kimi-K3", "kimi-k3"),
        ("/mnt/disk0/models/Qwen3.8-27B-FP8", "qwen3.8-27b"),
        ("MiniMax-M2", "minimax-m2"),
        ("openai/gpt-oss-120b", "gpt-oss-120b"),
        ("meta-llama/Llama-3.3-70B-Instruct", "llama-3.3-70b-instruct"),
        ("deepseek-ai/DeepSeek-V3.2", "deepseek-v3.2"),
    ]:
        found = pricing.resolve(prices, names=[name])
        assert found is not None and found.model_key == expected, name
