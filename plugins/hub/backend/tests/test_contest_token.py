"""The contest API token: entered per entry, optionally saved as a shortcut.

The token is a credential the platform holds on a user's behalf, so three
properties matter more than the happy path: it is never handed back, saving one
is opt-in, and an entry is forwarded under the token it was SUBMITTED with —
clearing the saved one later must not rewrite an entry already in flight.
"""

from itertools import count

import httpx
import pytest_asyncio
from app.core.auth import create_token
from app.core.secrets import decrypt_secret
from app.db.base import get_async_session
from app.db.models import User
from app.main import app
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from autotune_hub.models import ContestCredential
from tests.db import create_all

_counter = count()


@pytest_asyncio.fixture
async def stack():
    name = f"ct_{next(_counter)}"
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
        session.add(User(id=2, username="dev", password_hash="x", role="user"))
        await session.commit()
        token = create_token(await session.get(User, 2))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        yield http, factory

    app.dependency_overrides.clear()
    await engine.dispose()


async def _saved(factory) -> str:
    async with factory() as session:
        return decrypt_secret((await session.get(ContestCredential, 2)).token_enc)


async def test_a_user_starts_with_no_saved_token(stack):
    http, _ = stack
    me = await http.get("/api/auth/me/contest-token")
    assert me.status_code == 200
    assert me.json()["has_contest_token"] is False


async def test_saving_a_token_reports_that_it_exists_and_never_returns_it(stack):
    http, factory = stack
    saved = await http.put("/api/auth/me/contest-token", json={"token": "ct_secret"})
    assert saved.status_code == 200
    body = saved.json()
    assert body["has_contest_token"] is True
    assert "ct_secret" not in str(body)
    # Stored encrypted, not in the clear.
    async with factory() as session:
        assert (await session.get(ContestCredential, 2)).token_enc != "ct_secret"
    assert await _saved(factory) == "ct_secret"


async def test_a_saved_token_can_be_replaced_and_forgotten(stack):
    http, factory = stack
    await http.put("/api/auth/me/contest-token", json={"token": "old"})
    await http.put("/api/auth/me/contest-token", json={"token": "new"})
    assert await _saved(factory) == "new"

    cleared = await http.delete("/api/auth/me/contest-token")
    assert cleared.status_code == 200
    assert cleared.json()["has_contest_token"] is False
    assert await _saved(factory) == ""


async def test_a_token_is_a_credential_not_a_profile_field(stack):
    """An anonymous caller cannot read or set one."""
    http, _ = stack
    anon = {"Authorization": ""}
    assert (await http.get("/api/auth/me", headers=anon)).status_code == 401
    assert (
        await http.put("/api/auth/me/contest-token", json={"token": "x"}, headers=anon)
    ).status_code == 401


async def test_an_empty_token_is_refused_rather_than_saved_as_nothing(stack):
    """Clearing is the DELETE. A blank PUT is a mistake, not a way to unset."""
    http, _ = stack
    assert (
        await http.put("/api/auth/me/contest-token", json={"token": ""})
    ).status_code == 422


# -- the name entries are published under ----------------------------------


async def _contributor(factory) -> str:
    async with factory() as session:
        return (await session.get(User, 2)).contributor


async def test_a_user_starts_published_under_nothing_saved(stack):
    http, _ = stack
    assert (await http.get("/api/auth/me")).json()["contributor"] == ""


async def test_a_contributor_is_saved_and_returned_in_full(stack):
    """Unlike the token beside it, this is a display name, not a credential —
    the user has to be able to read back what their entries say."""
    http, factory = stack
    saved = await http.put("/api/auth/me/contributor",
                           json={"contributor": "Example Inference Team"})
    assert saved.status_code == 200
    assert saved.json()["contributor"] == "Example Inference Team"
    assert await _contributor(factory) == "Example Inference Team"


async def test_a_contributor_can_be_replaced_and_cleared(stack):
    http, factory = stack
    await http.put("/api/auth/me/contributor", json={"contributor": "old name"})
    await http.put("/api/auth/me/contributor", json={"contributor": "new name"})
    assert await _contributor(factory) == "new name"

    cleared = await http.delete("/api/auth/me/contributor")
    assert cleared.status_code == 200
    assert cleared.json()["contributor"] == ""


async def test_a_blank_contributor_is_refused_rather_than_saved_as_nothing(stack):
    http, _ = stack
    assert (
        await http.put("/api/auth/me/contributor", json={"contributor": "   "})
    ).status_code == 422


async def test_a_blank_token_is_refused_too(stack):
    """Same hole, same fix: clearing is the DELETE, not a whitespace PUT."""
    http, _ = stack
    assert (
        await http.put("/api/auth/me/contest-token", json={"token": "   "})
    ).status_code == 422
