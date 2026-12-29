"""The plugin API, held to its word through the example plugin.

These run only where the example plugin is installed — CI's plugin job does
`uv pip install -e tests/plugins/example` and sets AUTOTUNE_PLUGINS=example —
so a change to the platform that would break a plugin fails there, in the
pull request that makes it.
"""

from itertools import count
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app import plugins
from app.control.orchestrator.supervisor import Supervisor
from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import Job, User
from app.ledger import configs
from tests.fakes import NullDriver, StubEvaluator
from tests.test_jobs import RECIPE

example_plugin = pytest.importorskip("example_plugin")
from example_plugin.models import Base as PluginBase  # noqa: E402
from example_plugin.models import Setting, TickNote  # noqa: E402

_counter = count()


def test_it_is_found_through_its_entry_point():
    (loaded,) = plugins.load(["example"])
    assert loaded is example_plugin.plugin
    assert loaded.api_version == plugins.PLUGIN_API_VERSION


def _database(tmp_path: Path) -> tuple[str, object]:
    url = f"sqlite:///{tmp_path / 'autotune.sqlite'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    return url, engine


def test_its_migrations_build_its_schema_beside_the_platforms(tmp_path):
    url, engine = _database(tmp_path)

    plugins.upgrade(example_plugin.plugin, url)
    plugins.upgrade(example_plugin.plugin, url)  # every deploy runs it again

    tables = set(inspect(engine).get_table_names())
    assert set(PluginBase.metadata.tables) <= tables
    assert "jobs" in tables
    with engine.connect() as connection:
        version = connection.execute(text("SELECT version_num FROM alembic_version_example"))
        assert version.scalar() == "example_002"
        # `alembic check` for the plugin: its migrations and its models agree,
        # and the platform's tables are none of its business.
        context = MigrationContext.configure(
            connection, opts={"include_object": plugins.only_tables_of(PluginBase.metadata)}
        )
        assert compare_metadata(context, PluginBase.metadata) == []


def test_its_bootstrap_only_adds_what_is_missing(tmp_path):
    url, engine = _database(tmp_path)
    plugins.upgrade(example_plugin.plugin, url)

    example_plugin.plugin.on_bootstrap(engine)
    with sessionmaker(engine)() as session:
        session.get(Setting, "greeting").value = "changed by someone"
        session.commit()
    example_plugin.plugin.on_bootstrap(engine)

    with sessionmaker(engine)() as session:
        assert session.get(Setting, "greeting").value == "changed by someone"


def test_its_tick_step_runs_in_the_workers_tick(tmp_path, monkeypatch):
    url, engine = _database(tmp_path)
    plugins.upgrade(example_plugin.plugin, url)
    factory = sessionmaker(engine, expire_on_commit=False)
    supervisor = Supervisor(
        session_factory=factory,
        health_evaluator=StubEvaluator(),
        bench_evaluator=StubEvaluator(),
    )
    supervisor.driver = NullDriver()
    monkeypatch.setattr(plugins, "enabled", lambda: (example_plugin.plugin,))

    supervisor.tick()
    supervisor.tick()

    with factory() as session:
        notes = session.scalars(select(TickNote)).all()
    assert [n.active_jobs for n in notes] == [0, 0]


@pytest_asyncio.fixture
async def client():
    """The platform's app, with the example plugin's routes mounted at import
    (AUTOTUNE_PLUGINS=example), on one in-memory database holding both the
    platform's tables and the plugin's."""
    if "example" not in plugins.configured_names():
        pytest.skip("AUTOTUNE_PLUGINS does not enable the example plugin")
    from app.main import app

    name = f"plugin_api_{next(_counter)}"
    engine = create_async_engine(f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(PluginBase.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_session] = _session
    async with factory() as session:
        user = User(id=1, username="admin", password_hash="x", role="admin")
        from app.db.models import Cluster, Node, Pool

        session.add(user)
        session.add(Cluster(id=1, name="example", driver="ssh_docker"))
        session.add(Pool(id=1, name="example", gpu_type="A100", cluster_id=1))
        session.add(Node(id=1, pool_id=1, name="node-1", host="node-1", gpu_count=8))
        config = await session.run_sync(lambda s: configs.record(s, RECIPE))
        config_id = config.id
        session.add(Setting(key="greeting", value="hello"))
        await session.commit()
        token = create_token(user)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        http.db = factory
        http.config_id = config_id
        yield http
    app.dependency_overrides.clear()
    await engine.dispose()


async def test_its_routes_are_mounted_under_api_and_behind_login(client):
    assert (await client.get("/api/example/settings/greeting")).json() == {
        "key": "greeting",
        "value": "hello",
    }
    assert (await client.get("/api/example/ticks")).json() == {
        "ticks": 0,
        "active_jobs": None,
    }
    anonymous = await client.get(
        "/api/example/ticks", headers={"Authorization": ""}
    )
    assert anonymous.status_code == 401


async def test_the_platforms_routes_are_untouched(client):
    assert (await client.get("/api/health")).json() == {"status": "ok"}


async def test_it_submits_and_cancels_a_job_visible_through_the_product_api(client):
    body = {"config_id": client.config_id, "benchmark": "smoke", "node_ids": [1]}
    made = await client.post("/api/example/measurements", json=body)
    assert made.status_code == 200, made.text
    job = made.json()
    assert job["status"] == "queued"
    assert job["origin"] == {"kind": "example", "ref": "1"}
    path = f"/api/v1/jobs/{job['id']}"
    assert (await client.get(path)).json()["config"]["id"] == str(client.config_id)
    stopped = await client.post(f"/api/example/measurements/{job['id']}/stop")
    assert stopped.json()["status"] == "cancelled"
    assert (await client.get(path)).json()["status"] == "cancelled"


async def test_a_refused_measurement_leaves_no_job(client):
    body = {"config_id": client.config_id, "benchmark": "smoke", "node_ids": []}
    response = await client.post("/api/example/measurements", json=body)
    assert response.status_code == 422 and "node_ids" in response.text
    async with client.db() as session:
        assert await session.scalar(select(Job.id)) is None


async def test_only_the_submitter_can_cancel_the_plugins_measurement(client):
    body = {"config_id": client.config_id, "benchmark": "smoke", "node_ids": [1]}
    job = (await client.post("/api/example/measurements", json=body)).json()
    async with client.db() as session:
        user = User(id=2, username="other", password_hash="x", role="user")
        session.add(user)
        await session.commit()
        other = create_token(user)
    response = await client.post(
        f"/api/example/measurements/{job['id']}/stop", headers={"Authorization": f"Bearer {other}"}
    )
    assert response.status_code == 404
    assert (await client.get(f"/api/v1/jobs/{job['id']}")).json()["status"] == "queued"
