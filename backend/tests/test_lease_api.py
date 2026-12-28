"""The lease API over real HTTP.

This is the one surface another team integrates against, so it is tested
through the whole stack — request parsing included. The bug that prompted these
tests lived nowhere else: `gpu_count: int = 8` on the request model meant a
re-lease with a minimal body silently resized a machine, and no test below the
HTTP layer could have seen it, because by the time the handler ran the default
and a real value were indistinguishable.
"""

from itertools import count

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core import apikeys
from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import (
    ApiKey,
    ConfigRecord,
    Job,
    LeaseState,
    Node,
    NodeState,
    Run,
    RunStatus,
    User,
)
from app.main import app
from tests.resources import resource_pool

_counter = count()


@pytest_asyncio.fixture
async def client():
    """Exercise both browser and service credentials against the v1 node routes."""
    name = f"lease_api_{next(_counter)}"
    db = f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true"

    engine = create_async_engine(db)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_session] = _session

    secret, prefix, key_hash = apikeys.mint()
    async with factory() as session:
        session.add(User(id=1, username="admin", password_hash="x", role="admin"))
        session.add(resource_pool())
        session.add(ApiKey(name="fleet", prefix=prefix, key_hash=key_hash, owner_id=1))
        await session.commit()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["X-API-Key"] = secret
        http.db = factory  # the tests read rows back directly
        yield http

    app.dependency_overrides.clear()
    await engine.dispose()


async def _lease(client, **body):
    existing = await client.get("/api/v1/nodes/node-24")
    if existing.status_code == 404:
        created = await client.post("/api/v1/nodes", json={
            "pool_id": 1, "name": "node-24", "gpu_count": 8, "lease": False, **body,
        })
        if created.status_code != 201:
            return created
    return await client.post("/api/v1/nodes/node-24/lease", json={
        k: v for k, v in body.items() if k in ("gpu_count", "due_at")
    })


# -- registering and re-leasing -----------------------------------------------


async def test_a_new_machine_is_registered_and_leased(client):
    response = await _lease(client, host="10.0.0.1", gpu_count=4)

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "node-24"
    assert body["lease_state"] == LeaseState.ACTIVE.value
    assert body["lease_holder"] == "key:fleet", "attributed to the key, not to a person"
    assert body["gpu_count"] == 4
    assert body["state"] == NodeState.AVAILABLE.value


async def test_a_new_machine_without_a_host_is_refused(client):
    response = await _lease(client, gpu_count=4)
    assert response.status_code == 422
    assert "host" in response.json()["error"]["message"]


async def test_re_leasing_with_a_minimal_body_keeps_the_machine_as_it_was(client):
    """The idempotency promise, and the bug it hid: `{"name": …}` used to reset
    an explicitly-registered 4-card box to the schema's default of 8."""
    await _lease(client, host="10.0.0.1", gpu_count=4, ssh_port=2222)

    again = await _lease(client)

    assert again.status_code == 200
    body = again.json()
    assert body["gpu_count"] == 4, "an omitted field means 'leave it', not 'reset it'"
    assert body["host"] == "10.0.0.1"
    async with client.db() as session:
        machine = await session.get(Node, 1)
        assert machine.ssh_port == 2222
        assert machine.gpu_type == "H100"


async def test_re_leasing_still_applies_the_fields_that_were_sent(client):
    await _lease(client, host="10.0.0.1", gpu_count=4)

    body = (await _lease(client, gpu_count=8)).json()

    assert body["gpu_count"] == 8


async def test_leasing_is_idempotent_enough_to_retry(client):
    first = await _lease(client, host="10.0.0.1", gpu_count=4)
    second = await _lease(client, host="10.0.0.1", gpu_count=4)
    assert first.status_code == second.status_code == 200
    assert first.json()["name"] == second.json()["name"]


# -- authentication -----------------------------------------------------------


async def test_a_request_with_no_credential_is_rejected(client):
    response = await client.post(
        "/api/v1/nodes/node-24/lease", json={},
        headers={"X-API-Key": ""},
    )
    assert response.status_code == 401


async def test_a_garbage_key_is_rejected(client):
    response = await client.post(
        "/api/v1/nodes/node-24/lease", json={},
        headers={"X-API-Key": "atk_deadbeef_nope"},
    )
    assert response.status_code == 401


async def test_a_revoked_key_stops_working(client):
    await _lease(client, host="10.0.0.1")
    async with client.db() as session:
        from datetime import UTC, datetime

        key = await session.get(ApiKey, 1)
        key.revoked_at = datetime.now(UTC)
        await session.commit()

    assert (await _lease(client)).status_code == 401


async def test_a_browser_token_works_on_the_same_endpoints(client):
    """A person should be able to try any of this from /api/docs while logged
    in — otherwise the interactive reference is not usable as a reference."""
    async with client.db() as session:
        token = create_token(await session.get(User, 1))

    await _lease(client, host="10.0.0.1")
    response = await client.post(
        "/api/v1/nodes/node-24/lease", json={},
        headers={"X-API-Key": "", "Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200
    assert response.json()["lease_holder"] == "admin"


# -- ending a lease -----------------------------------------------------------


async def test_ending_a_lease_starts_a_drain_rather_than_finishing_immediately(client):
    await _lease(client, host="10.0.0.1")

    response = await client.post("/api/v1/nodes/node-24/lease/end", json={"mode": "polite"})

    assert response.status_code == 200
    assert response.json()["lease_state"] == LeaseState.DRAINING.value


async def test_an_unknown_mode_is_refused(client):
    await _lease(client, host="10.0.0.1")
    response = await client.post("/api/v1/nodes/node-24/lease/end", json={"mode": "brutal"})
    assert response.status_code == 422


async def test_ending_a_lease_that_does_not_exist_is_a_conflict(client):
    await _lease(client, host="10.0.0.1")
    await client.post("/api/v1/nodes/node-24/lease/end", json={"mode": "polite"})
    async with client.db() as session:
        machine = await session.get(Node, 1)
        machine.lease_state = LeaseState.RELEASED.value
        await session.commit()

    response = await client.post("/api/v1/nodes/node-24/lease/end", json={"mode": "polite"})
    assert response.status_code == 409


async def test_leasing_a_draining_machine_is_refused(client):
    """Otherwise the new lease inherits a teardown already in progress, and the
    machine is taken apart underneath whoever just asked for it."""
    await _lease(client, host="10.0.0.1")
    await client.post("/api/v1/nodes/node-24/lease/end", json={"mode": "polite"})

    response = await _lease(client)

    assert response.status_code == 409
    assert "handed back" in response.json()["error"]["message"]


async def test_a_deadline_is_recorded_as_an_instant(client):
    await _lease(client, host="10.0.0.1")
    response = await client.post(
        "/api/v1/nodes/node-24/lease/end", json={"mode": "polite", "deadline_seconds": 1800}
    )
    assert response.json()["lease_deadline_at"] is not None


async def test_escalating_from_polite_to_eager_is_allowed(client):
    """How a caller changes their mind: polite first, eager when it turns out
    they needed the machine sooner."""
    await _lease(client, host="10.0.0.1")
    await client.post("/api/v1/nodes/node-24/lease/end", json={"mode": "polite"})

    response = await client.post("/api/v1/nodes/node-24/lease/end", json={"mode": "eager"})

    assert response.status_code == 200
    assert response.json()["lease_end_mode"] == "eager"


# -- status -------------------------------------------------------------------


async def test_status_reports_the_word_an_external_caller_acts_on(client):
    await _lease(client, host="10.0.0.1")
    body = (await client.get("/api/v1/nodes/node-24")).json()
    assert body["readiness"] in ("busy", "idle", "returnable")
    assert "headline" in body["lifecycle"]


async def test_a_live_job_run_can_be_listed_and_drained(client):
    await _lease(client, host="10.0.0.1")
    async with client.db() as session:
        job = Job(config=ConfigRecord(config_hash="test-config"), benchmark_slug="test-bench")
        session.add(job)
        await session.flush()
        session.add(Run(id=1, job_id=job.id, node_id=1, status=RunStatus.WAITING_READY.value))
        await session.commit()

    path = "/api/v1/nodes/node-24"
    status = await client.get(path)
    assert status.status_code == 200
    assert status.json()["readiness"] == "busy"
    (live,) = status.json()["live_runs"]
    assert live["run_id"] == 1 and live["campaign_id"] is None
    fleet = await client.get("/api/v1/nodes?include_lifecycle=true")
    assert fleet.status_code == 200
    assert fleet.json()["items"][0]["live_runs"] == [live]
    drain = await client.post(f"{path}/lease/end", json={"mode": "eager"})
    assert drain.status_code == 200
    assert drain.json()["live_runs"] == [live]


async def test_status_for_an_unknown_machine_is_a_404(client):
    assert (await client.get("/api/v1/nodes/nope")).status_code == 404


async def test_the_machine_listing_carries_the_lease(client):
    """The resource list carries lease status for browser sessions too."""
    await _lease(client, host="10.0.0.1")
    async with client.db() as session:
        token = create_token(await session.get(User, 1))

    body = (
        await client.get(
            "/api/v1/nodes", headers={"X-API-Key": "", "Authorization": f"Bearer {token}"}
        )
    ).json()

    assert body["items"][0]["lease_state"] == LeaseState.ACTIVE.value
    assert body["items"][0]["lease_holder"] == "key:fleet"
    # The field is exposed in the schema (the regression this guards). It is now
    # null by default: a lease has no expiry unless one is asked for.
    assert "lease_due_at" in body["items"][0]
    assert body["items"][0]["lease_due_at"] is None


async def test_the_fleet_listing_covers_every_machine(client):
    await _lease(client, host="10.0.0.1")
    await client.post("/api/v1/nodes", json={
        "name": "node-25", "pool_id": 1, "host": "10.0.0.2", "gpu_count": 4,
    })

    body = (await client.get("/api/v1/nodes?include_lifecycle=true")).json()

    assert {m["name"] for m in body["items"]} == {"node-24", "node-25"}


@pytest.mark.parametrize("path", ["/api/v1/nodes", "/api/v1/nodes/node-24"])
async def test_status_endpoints_need_a_credential(client, path):
    assert (await client.get(path, headers={"X-API-Key": ""})).status_code == 401
