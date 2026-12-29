"""Jobs and allocations in the machine queue (app/control/orchestrator/jobs.py,
allocations.py): a job measures one config with no campaign underneath; an
allocation holds cards until its deadline; both wait in one queue with
everything else, in arrival order."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.control.orchestrator import allocations as alloc_book
from app.control.orchestrator import jobs as job_book
from app.control.orchestrator.supervisor import Supervisor
from app.control.recipe.legacy import from_fields
from app.db.base import Base
from app.db.models import (
    Allocation,
    AllocationStatus,
    ApiKey,
    ConfigRecord,
    Event,
    Job,
    JobStatus,
    Node,
    NodeState,
    QueueTicket,
    Result,
    Run,
    RunStatus,
    User,
    Workspace,
)
from app.evaluation.base import EvalOutcome, EvalStatus
from app.ledger import configs as ledger_configs
from tests.fakes import CompletingDriver, EndlessEvaluator, NullDriver, StubEvaluator
from tests.resources import resource_pool

RECIPE = from_fields(
    engine="sglang", image="lmsysorg/sglang:v1", served_model_name="qwen",
    engine_args={"tp": 4, "mem-fraction-static": 0.85},
    extra_volumes={"/data/cache": "/cache:ro"},
)


class Measured(StubEvaluator):
    """A benchmark that ran to the end, stamped by LLMBench."""

    def poll(self, external_ref) -> EvalOutcome:
        return EvalOutcome(
            status=EvalStatus.PASSED, metrics={"score_total": 0.9, "tps": 120.0},
            raw={"status": "done", "benchmark_config_hash": "4bb0fdbe"},
        )


class MissedRedlines(StubEvaluator):
    """A benchmark that ran to the end and found the config short of its redlines."""

    def poll(self, external_ref) -> EvalOutcome:
        return EvalOutcome(
            status=EvalStatus.FAILED, metrics={"tps": 80.0}, error="redline ttft breached",
            raw={"status": "done", "benchmark_config_hash": "4bb0fdbe"},
        )


def _stack(*, gpu_count: int = 8, driver=None, bench=None):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as s:
        s.add(User(id=1, username="u", password_hash="x"))
        s.add(Node(pool=resource_pool(), id=1, name="node-1", host="10.0.0.1", gpu_count=gpu_count,
                       state=NodeState.AVAILABLE.value))
        s.commit()
    sup = Supervisor(
        session_factory=factory,
        health_evaluator=StubEvaluator(),
        bench_evaluator=bench or Measured(),
    )
    sup.driver = driver or CompletingDriver()
    sup.driver.mounts_files = True  # the config mounts a file
    return sup, factory


def _job(factory, **kw) -> int:
    with factory() as s:
        config = ledger_configs.record(s, RECIPE, {"/opt/patch.py": "x = 1"},
                                       model="qwen", origin_kind="recipe")
        job = job_book.create_job(
            s, config=config, benchmark_slug=kw.pop("benchmark_slug", "track-bench"),
            node_ids=kw.pop("node_ids", [1]), model_path="/models/qwen",
            actor="alice", origin_kind="api", **kw,
        )
        s.commit()
        return job.id


def _ticks(sup, n: int) -> None:
    for _ in range(n):
        sup.tick()


def _get(factory, model, ident):
    with factory() as s:
        return s.get(model, ident)


def test_a_job_launches_its_config_and_measures_it_with_no_campaign():
    sup, factory = _stack()
    job_id = _job(factory)
    _ticks(sup, 6)
    with factory() as s:
        job = s.get(Job, job_id)
        run = s.scalars(select(Run).where(Run.job_id == job_id)).one()
        assert job.status == JobStatus.DONE.value, (job.status, run.status, run.error)
        assert run.campaign_id is None and run.candidate_id is None
        assert run.benchmark_slug == "track-bench" and run.files == {"/opt/patch.py": "x = 1"}
        assert len(run.gpu_indices) == 4, "the recipe's tp, on cards of its own"
        result = s.scalars(select(Result).where(Result.run_id == run.id,
                                                Result.source == "llmbench")).one()
        assert result.config_id == job.config_id and result.method == "llmbench"
        assert job.benchmark_hash == "4bb0fdbe" == result.benchmark_hash
        assert {k: v["status"] for k, v in job.steps.items()} == dict.fromkeys(
            ("launch", "gate", "benchmark", "release"), "done")
        assert job.attempts == 1 and job.deadline is not None
        assert s.scalars(select(Event).where(Event.job_id == job_id,
                                             Event.kind == "job_done")).first()
        spec = sup._spec_for(s, run)
        assert (spec.engine, spec.image, spec.served_model_name, spec.model_path) == (
            "sglang", "lmsysorg/sglang:v1", "qwen", "/models/qwen")
        assert spec.volumes == {"/data/cache": "/cache:ro"}, "host volumes from the recipe"
        context = sup._bench_context(run)
        assert context["benchmark_slug"] == "track-bench"
        assert context["contributor"] == "autotune:alice"
        assert context["hardware"]["cards_per_machine"] == 4
        assert "source_url" not in context, "no public address, no way back"
        sup.settings.public_ui_url = "https://autotune.example/"
        # The way back from LLMBench: the run, opened on the runs page.
        assert sup._bench_context(run)["source_url"] == (
            f"https://autotune.example/runs?run={run.id}")


def test_a_benchmark_that_ran_to_the_end_is_a_measurement_even_short_of_redlines():
    sup, factory = _stack(bench=MissedRedlines())
    job_id = _job(factory)
    _ticks(sup, 6)
    job = _get(factory, Job, job_id)
    assert job.status == JobStatus.DONE.value and job.failure_class == ""


def test_an_infrastructure_failure_queues_the_job_again_and_a_config_one_ends_it():
    sup, factory = _stack(driver=NullDriver())
    job_id = _job(factory)
    _ticks(sup, 2)
    # The engine's container vanished under it: no fault of the config.
    sup.driver._gone.add(f"autotune-run-{_get_run(factory, job_id).id}")
    _ticks(sup, 2)
    with factory() as s:
        runs = s.scalars(select(Run).where(Run.job_id == job_id).order_by(Run.id)).all()
        job = s.get(Job, job_id)
        assert runs[0].failure_class == "gone"
        assert len(runs) == 2 and job.attempts == 2, "placed again"
        assert job.status == JobStatus.LAUNCHING.value
    # This time the engine dies of its config.
    second = _get_run(factory, job_id)
    sup.driver.crashed.add(second.container_name)
    sup.driver.workload_logs[second.container_name] = "torch.OutOfMemoryError: CUDA out of memory"
    _ticks(sup, 3)
    job = _get(factory, Job, job_id)
    assert job.status == JobStatus.FAILED.value
    assert job_book.failure_kind(job.failure_class) == "config", job.failure_class


def _get_run(factory, job_id) -> Run:
    with factory() as s:
        return s.scalars(select(Run).where(Run.job_id == job_id).order_by(Run.id.desc())).first()


def test_cancel_and_the_deadline_stop_the_run_where_it_is():
    bench = EndlessEvaluator()
    sup, factory = _stack(bench=bench)
    # Sharing, so the two tp=4 configs run side by side on the 8 cards.
    cancelled, timed = _job(factory, share_machine=True), _job(factory, share_machine=True)
    _ticks(sup, 4)
    with factory() as s:
        assert s.get(Job, cancelled).status == JobStatus.BENCHMARKING.value
        job_book.cancel_job(s, s.get(Job, cancelled), actor="alice")
        s.get(Job, timed).deadline = datetime.now(UTC) - timedelta(seconds=1)
        s.commit()
    _ticks(sup, 2)
    with factory() as s:
        a, b = s.get(Job, cancelled), s.get(Job, timed)
        assert a.status == JobStatus.CANCELLED.value
        assert (b.status, b.failure_class) == (JobStatus.FAILED.value, "deadline")
        assert len(bench.cancelled) == 2, "both benchmarks were stopped on LLMBench"


def test_a_queued_job_cancels_at_once():
    sup, factory = _stack(gpu_count=2)  # a tp=4 config waits on 2 cards
    job_id = _job(factory)
    _ticks(sup, 1)
    with factory() as s:
        job = s.get(Job, job_id)
        assert job.status == JobStatus.QUEUED.value
        job_book.cancel_job(s, job)
        assert job.status == JobStatus.CANCELLED.value
        assert s.scalars(select(Run).where(Run.job_id == job_id)).first() is None


def test_an_allocation_and_a_job_are_served_in_arrival_order_on_one_machine():
    sup, factory = _stack(driver=NullDriver())
    with factory() as s:
        row = alloc_book.request_allocation(s, node_ids=[1], cards=8, minutes=60)
        s.commit()
        alloc_id = row.id
    job_id = _job(factory)
    _ticks(sup, 1)
    with factory() as s:
        row, job = s.get(Allocation, alloc_id), s.get(Job, job_id)
        assert row.status == AllocationStatus.HELD.value
        assert row.held_cards == {"node-1": list(range(8))}
        assert job.status == JobStatus.QUEUED.value, "the allocation came first"
        ticket = s.scalars(select(QueueTicket).where(QueueTicket.waiter == f"job:{job_id}")).one()
        assert ticket.position == 1 and "allocation" in ticket.reason
        alloc_book.release_allocation(s, row)
        s.commit()
    _ticks(sup, 1)
    assert _get(factory, Job, job_id).status == JobStatus.LAUNCHING.value


def test_a_job_that_arrived_first_keeps_its_machine_from_a_later_allocation():
    sup, factory = _stack(driver=NullDriver())
    job_id = _job(factory)
    with factory() as s:
        alloc_id = alloc_book.request_allocation(
            s, node_ids=[1], cards=8, minutes=60).id
        s.commit()
    _ticks(sup, 1)
    assert _get(factory, Job, job_id).status == JobStatus.LAUNCHING.value
    assert _get(factory, Allocation, alloc_id).status == AllocationStatus.WAITING.value


def test_sharing_on_both_sides_puts_a_job_next_to_an_allocation():
    sup, factory = _stack(driver=NullDriver())
    with factory() as s:
        alloc_id = alloc_book.request_allocation(
            s, node_ids=[1], cards=4, minutes=60, share_machine=True).id
        s.commit()
    job_id = _job(factory, share_machine=True)
    _ticks(sup, 1)
    with factory() as s:
        assert s.get(Allocation, alloc_id).held_cards == {"node-1": [0, 1, 2, 3]}
        run = s.scalars(select(Run).where(Run.job_id == job_id)).one()
        assert run.gpu_indices == [4, 5, 6, 7], "the cards the allocation does not hold"


def test_an_allocation_comes_back_at_its_deadline():
    sup, factory = _stack(driver=NullDriver())
    with factory() as s:
        alloc_id = alloc_book.request_allocation(
            s, node_ids=[1], cards=2, minutes=60).id
        s.commit()
    _ticks(sup, 1)
    with factory() as s:
        s.get(Allocation, alloc_id).deadline = datetime.now(UTC) - timedelta(seconds=1)
        s.commit()
    _ticks(sup, 1)
    with factory() as s:
        row = s.get(Allocation, alloc_id)
        assert (row.status, row.release_reason) == (AllocationStatus.RELEASED.value, "deadline")


def test_a_finished_job_hands_its_machine_back():
    sup, factory = _stack()
    _job(factory)
    _ticks(sup, 7)
    with factory() as s:
        assert s.get(Node, 1).state == NodeState.AVAILABLE.value
        assert all(r.status == RunStatus.SUCCEEDED.value for r in s.scalars(select(Run)))


# -- the routes ---------------------------------------------------------------------

import itertools  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.api.v1 import jobs as route  # noqa: E402
from app.core.auth import create_token  # noqa: E402
from app.db.base import get_async_session  # noqa: E402
from app.main import app  # noqa: E402

_counter = itertools.count()


class FakeLLMBench:
    def __init__(self, *a, **k):
        pass

    def get_benchmark(self, slug):
        return {"track-bench": {"is_locked": True}, "draft": {"is_locked": False}}.get(slug)


@pytest_asyncio.fixture
async def http(monkeypatch):
    monkeypatch.setattr(route, "LLMBenchClient", FakeLLMBench)
    url = f"sqlite+aiosqlite:///file:jobs_{next(_counter)}?mode=memory&cache=shared&uri=true"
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
        session.add(Node(pool=resource_pool(), id=1, name="node-1", host="h", gpu_count=8,
                            state=NodeState.AVAILABLE.value))
        await session.commit()
        token = create_token(await session.get(User, 1))
        config = await session.run_sync(
            lambda s: ledger_configs.record(s, RECIPE, model="qwen", origin_kind="recipe"))
        await session.commit()
        config_id = config.id
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        client.headers["Authorization"] = f"Bearer {token}"
        yield client, factory, config_id
    app.dependency_overrides.clear()
    await engine.dispose()


async def test_a_job_is_made_read_and_cancelled_over_the_api(http):
    client, factory, config_id = http
    body = {"config": str(config_id), "benchmark": "track-bench", "nodes": ["node-1"],
            "model_path": "/models/qwen", "annotations": {"ticket": "T-1"}}
    invalid = await client.post("/api/v1/jobs", json=body, headers={"Idempotency-Key": "x" * 129})
    assert invalid.status_code == 422 and invalid.json()["error"]["code"] == "invalid"
    made = await client.post("/api/v1/jobs", json=body, headers={"Idempotency-Key": "k1"})
    assert made.status_code == 202, made.text
    job = made.json()
    assert job["status"] == "queued" and job["config"]["id"] == str(config_id)
    assert job["nodes"] == ["node-1"] and job["benchmark"] == "track-bench"
    assert job["actor"] == "admin" and job["annotations"] == {"ticket": "T-1"}
    again = await client.post("/api/v1/jobs", json=body, headers={"Idempotency-Key": "k1"})
    assert again.json()["id"] == job["id"], "a retried POST gets the job it made"
    read = await client.get(f"/api/v1/jobs/{job['id']}")
    assert read.json()["steps"] == [] and read.json()["measurements"] == []
    listed = await client.get("/api/v1/jobs", params={"origin": "api"})
    assert [j["id"] for j in listed.json()["items"]] == [job["id"]]
    cancelled = await client.post(f"/api/v1/jobs/{job['id']}/cancel")
    assert cancelled.json()["status"] == "cancelled"
    events = await client.get(f"/api/v1/jobs/{job['id']}/events")
    assert [e["kind"] for e in events.json()["items"]] == [
        "job_created", "job_cancel_requested", "job_cancelled"]


async def test_keyed_retry_checks_standalone_inputs_locally(http, monkeypatch):
    client, factory, cid = http
    headers = {"Idempotency-Key": "first"}
    body = {"config": cid, "benchmark": "track-bench", "nodes": ["node-1"]}
    first = await client.post("/api/v1/jobs", json=body, headers=headers)
    assert first.status_code == 202, first.text
    monkeypatch.setattr(route, "_locked", lambda *_: pytest.fail("retried a remote lookup"))
    ref = {"from": cid, "changes": {}}
    retry = await client.post("/api/v1/jobs", json=dict(body, config=ref), headers=headers)
    assert retry.status_code == 202 and retry.json()["id"] == first.json()["id"]
    for field, value in [
        ("config", {"from": cid, "changes": {"mem-fraction-static": 0.95}}),
        ("benchmark", "different"),
        ("model_path", "/other/weights"),
        ("max_minutes", 7),
        ("share_machine", True),
    ]:
        conflict = await client.post("/api/v1/jobs", json={**body, field: value}, headers=headers)
        assert conflict.status_code == 409, conflict.text
        assert conflict.json()["error"]["problems"][0]["path"] == f"/{field}"
    async with factory() as db:
        assert len((await db.scalars(select(Job))).all()) == 1
        assert len((await db.scalars(select(ConfigRecord))).all()) == 1


async def test_retry_that_started_while_the_first_job_was_pinning(http, monkeypatch):
    import asyncio
    import threading

    client, _, config_id = http
    body = {"config": str(config_id), "benchmark": "track-bench", "nodes": ["node-1"],
            "model_path": "/models/qwen"}
    headers = {"Idempotency-Key": "same-request"}
    # Hold the first request outside the DB write while the retry commits.
    loop = asyncio.get_running_loop()
    pinning = asyncio.Event()
    resume = threading.Event()
    original = route._locked

    def slow_pin(slug, grid=None):
        if not pinning.is_set():
            loop.call_soon_threadsafe(pinning.set)
            assert resume.wait(10)
        return original(slug, grid)

    monkeypatch.setattr(route, "_locked", slow_pin)
    first = asyncio.create_task(client.post("/api/v1/jobs", json=body, headers=headers))
    try:
        await asyncio.wait_for(pinning.wait(), 10)
        retry = await client.post("/api/v1/jobs", json=body, headers=headers)
    finally:
        resume.set()
        initial = await first
    assert initial.status_code == retry.status_code == 202
    assert initial.json()["id"] == retry.json()["id"]
    assert len((await client.get("/api/v1/jobs")).json()["items"]) == 1


async def test_a_job_log_is_its_latest_run_unless_one_is_named(http, monkeypatch):
    client, factory, config_id = http
    made = (await client.post("/api/v1/jobs", json={
        "config": str(config_id), "benchmark": "track-bench", "nodes": ["node-1"]})).json()
    early = await client.get(f"/api/v1/jobs/{made['id']}/log")
    assert early.status_code == 409 and early.json()["error"]["code"] == "state_conflict"

    async def fake_log(_session, run):
        return f"log of run {run.id}"

    monkeypatch.setattr(route, "read_run_log", fake_log)
    async with factory() as session:
        for _ in range(2):
            session.add(Run(job_id=int(made["id"]), node_id=1, status="failed"))
        await session.commit()
        first, last = [r.id for r in (await session.execute(
            select(Run).where(Run.job_id == int(made["id"])).order_by(Run.id))).scalars()]
    latest = await client.get(f"/api/v1/jobs/{made['id']}/log")
    assert latest.status_code == 200 and latest.text == f"log of run {last}"
    named = await client.get(f"/api/v1/jobs/{made['id']}/log", params={"run": str(first)})
    assert named.text == f"log of run {first}"
    other = await client.get(f"/api/v1/jobs/{made['id']}/log", params={"run": "999"})
    assert other.status_code == 404


@pytest.mark.parametrize("change, status, path", [
    ({"benchmark": "draft"}, 409, "/benchmark"),
    ({"benchmark": "none-such"}, 404, "/benchmark"),
    ({"nodes": ["nowhere"]}, 404, "/nodes"),
    ({"config": "999"}, 404, None),
    ({"max_minutes": 0}, 422, "/max_minutes"),
    ({"max_minutes": True}, 422, "/max_minutes"),
])
async def test_a_job_is_refused_with_what_is_wrong(http, change, status, path):
    client, _, config_id = http
    body = {"config": config_id, "benchmark": "track-bench", "nodes": ["node-1"], **change}
    refused = await client.post("/api/v1/jobs", json=body)
    assert refused.status_code == status, refused.text
    error = refused.json()["error"]
    if path:
        assert error["problems"][0]["path"] == path


@pytest.mark.parametrize("shape, field", [
    ({"cards_per_node": 1, "max_gpus": 1}, "max_gpus"),
    ({"max_gpus": 3}, "max_gpus"),
    ({"cards_per_node": 2}, "cards_per_node"),
    ({"cards_per_node": 8}, "cards_per_node"),
    ({"cards_per_run": 1}, "cards_per_run"),
    ({"cards_per_node": 4, "cards_per_run": 1}, "cards_per_run"),
    ({"min_cards": 1}, "min_cards"),
    ({"cards": 1}, "cards"),
    ({"cards": True}, "cards"),
    ({"nodes_count": 3}, "nodes_count"),
])
async def test_one_off_job_cannot_silently_override_its_config_or_budget(http, shape, field):
    client, factory, config_id = http
    body = {"config": config_id, "benchmark": "track-bench", "pool": "lab", **shape}
    response = await client.post("/api/v1/jobs", json=body)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["problems"][0]["path"] == f"/{field}"
    async with factory() as session:
        assert await session.scalar(select(Job)) is None


@pytest.mark.parametrize("limit", [None, 2])
async def test_refuse_pins_that_can_never_fit_but_queue_behind_other_users(http, limit):
    client, factory, config_id = http
    async with factory() as session:
        big = await session.get(Node, 1)
        big.state, big.gpu_free = NodeState.RESERVED.value, 0
        small = Node(id=2, name="small", host="two", pool=big.pool, gpu_count=8 if limit else 2,
                     node_gpu_max=limit or 0, state=NodeState.AVAILABLE.value)
        session.add(small)
        await session.commit()
    body = {"config": config_id, "benchmark": "track-bench", "pool_id": 1, "max_gpus": 6}
    headers = {"Idempotency-Key": "same-attempt"}
    rejected = await client.post("/api/v1/jobs", json={**body, "node_ids": [2]}, headers=headers)
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["error"]["problems"][0]["path"] == "/nodes"
    made = await client.post("/api/v1/jobs", json={**body, "node_ids": [2, 1]}, headers=headers)
    assert made.status_code == 202, made.text
    job = made.json()
    assert job["status"] == "queued" and job["cards"] == 4 and job["nodes_count"] == 1
    assert job["pinned_node_ids"] == [2, 1]
    assert (await client.get("/api/v1/jobs/" + job["id"])).json()["cards"] == 4
    assert [j["cards"] for j in (await client.get("/api/v1/jobs")).json()["items"]] == [4]


async def test_gang_job_uses_the_total_config_width_divided_between_nodes(http):
    client, factory, config_id = http
    async with factory() as session:
        first = await session.get(Node, 1)
        first.gpu_count = 2
        session.add(Node(id=2, name="second", host="two", pool=first.pool, gpu_count=2))
        await session.commit()
    body = {"config": config_id, "benchmark": "track-bench", "pool": "lab"}
    one = await client.post("/api/v1/jobs", json=body)
    assert one.status_code == 422
    assert one.json()["error"]["problems"][0]["path"] == "/pool"
    two = {**body, "nodes_count": 2, "cards_per_node": 2, "max_gpus": 5}
    missing = await client.post("/api/v1/jobs", json={**two, "gang_name": "other"})
    assert missing.status_code == 422
    assert missing.json()["error"]["problems"][0]["path"] == "/gang_name"
    made = await client.post("/api/v1/jobs", json=two)
    assert made.status_code == 202, made.text
    assert made.json()["cards"] == 4 and made.json()["nodes_count"] == 2


async def test_incompatible_legacy_recipe_can_be_read_but_not_enqueued(http):
    client, factory, config_id = http
    body = {"config": config_id, "benchmark": "track-bench", "pool": "lab"}
    made = await client.post("/api/v1/jobs", json=body)
    assert made.status_code == 202
    job_id = made.json()["id"]
    await client.post(f"/api/v1/jobs/{job_id}/cancel")
    async with factory() as db:
        record = await db.get(ConfigRecord, config_id)
        record.recipe = {"values": "unsupported legacy layout"}
        await db.commit()
    historical = await client.get(f"/api/v1/jobs/{job_id}")
    assert historical.status_code == 200 and historical.json()["cards"] is None
    for ref in (config_id, {"id": config_id}, {"config_hash": record.config_hash},
                {"from": config_id}):
        refused = await client.post("/api/v1/jobs", json={**body, "config": ref})
        assert refused.status_code == 422 and "unsupported legacy layout" not in refused.text
        path = "/config/from" if ref == {"from": config_id} else "/config"
        assert refused.json()["error"]["problems"][0]["path"] == path


def test_a_job_reads_its_measurements_by_module():
    sup, factory = _stack(bench=Modules())
    job_id = _job(factory)
    _ticks(sup, 6)
    with factory() as s:
        body = route.out(s, s.get(Job, job_id))
    assert body["status"] == "done" and body["failure"] is None
    by_module = {m["module"]: m for m in body["measurements"]}
    assert set(by_module) == {"perf_guidellm_sweep"}
    m = by_module["perf_guidellm_sweep"]
    assert m["benchmark_hash"] == "4bb0fdbe" and m["method"] == "llmbench"
    assert all(k.startswith("perf_guidellm_sweep.") for k in m["raw"])
    assert not m["partial"]


def test_job_keeps_namespaced_readings_with_their_module_instance():
    from app.evaluation.point_values import reading_values

    # LLMBench BFCL reports first generated token and first answer separately.
    bfcl, _ = reading_values("bfcl_v4", {}, [
        {"id": "ttft", "stat": "p99", "value": 100},
        {"id": "bfcl.answer_ttft", "stat": "p99", "value": 400},
        {"id": "bfcl.http_attempt_success_rate", "value": 0.5},
        {"id": "total_token_rate", "value": 60},
    ])
    second = {"bfcl_v4#2.ttft_p99_ms": 700, "bfcl_v4#2.total_tpm": 120}
    guide, _ = reading_values("perf_guidellm_sweep", {}, [
        {"id": "guidellm.tpot", "stat": "p99", "value": 15},
    ])
    guide["perf_guidellm_sweep.c8.output_tps_mean"] = 900
    data = {**bfcl, **second, **guide}
    job = Job(id=5, method="llmbench")
    result = Result(id=6, metrics=dict(data))
    items = route.measurements(job, result, None)
    assert [item["module"] for item in items] == ["bfcl_v4", "bfcl_v4#2", "perf_guidellm_sweep"]
    assert [item["raw"] for item in items] == [bfcl, second, guide]
    assert items[0]["metrics"]["total_tpm"] == 3600
    assert items[0]["metrics"]["ttft_ms@p99"] == 400  # legacy alias remains first answer
    assert items[1]["metrics"]["ttft_ms@p99"] == 700
    assert result.metrics == data

    partial = {"metrics": data, "modules": [{"key": "bfcl_v4", "status": "done"}]}
    item, = route.measurements(job, None, None, partial=partial)
    assert item["partial"] and item["raw"] == bfcl


class Modules(StubEvaluator):
    def poll(self, external_ref) -> EvalOutcome:
        return EvalOutcome(
            status=EvalStatus.PASSED,
            metrics={"score_total": 1.0, "perf_guidellm_sweep.c8.output_tps": 900.0,
                     "perf_guidellm_sweep.c8.ttft_p99_ms": 300.0},
            raw={"status": "done", "benchmark_config_hash": "4bb0fdbe"},
        )


def test_a_flag_driver_gets_the_context_length_the_chart_would_render():
    # A catalog recipe: the context length is the chart's value, not a flag.
    base = from_fields(engine="sglang", image="img:1", served_model_name="qwen",
                       engine_args={"tp": 2})
    values = {**base.values, "model": {**base.values["model"], "contextLength": "32768"}}
    recipe = base.model_copy(update={"values": values})
    assert "context_length" not in recipe.flags()
    sup, factory = _stack(driver=NullDriver())
    with factory() as s:
        config = ledger_configs.record(s, recipe, model="qwen")
        job_book.create_job(s, config=config, benchmark_slug="b", node_ids=[1])
        s.commit()
    _ticks(sup, 1)
    with factory() as s:
        run = s.scalars(select(Run)).one()
        args = sup._spec_for(s, run).engine_args
        assert args["context_length"] == "32768" and args["tp"] == 2


async def test_the_runs_list_shows_job_runs_with_who_asked(http):
    client, factory, config_id = http

    def seed(s):
        job = job_book.create_job(
            s, config=s.get(ConfigRecord, config_id), benchmark_slug="b",
            node_ids=[1], actor="alice", origin_kind="api",
        )
        s.add(Run(id=77, status=RunStatus.SUCCEEDED.value))
        s.add(Run(id=78, job_id=job.id, status=RunStatus.SUCCEEDED.value))
        return job.id

    async with factory() as session:
        job_id = await session.run_sync(seed)
        await session.commit()
    rows = (await client.get("/api/runs")).json()
    assert [r["id"] for r in rows] == [78, 77]
    assert rows[0]["owner_name"] == "alice" and rows[0]["job_id"] == job_id
    only = (await client.get("/api/runs", params={"job_id": job_id})).json()
    assert [r["id"] for r in only] == [78]


@pytest.mark.parametrize("scope", ["standalone", "workspace", "managed", "legacy", "plugin"])
async def test_run_stop_and_job_cancel_apply_the_same_authority(http, scope):
    client, factory, config_id = http
    async with factory() as session:
        alice = User(id=2, username="alice", password_hash="x", role="user")
        bob = User(id=3, username="bob", password_hash="x", role="user")
        session.add_all([alice, bob])
        await session.commit()
        owner = {"Authorization": f"Bearer {create_token(alice)}"}
        other = {"Authorization": f"Bearer {create_token(bob)}"}
    body = {"config": str(config_id), "benchmark": "track-bench", "nodes": ["node-1"],
            "annotations": {"owner_id": 3}}
    made = await client.post("/api/v1/jobs", json=body, headers=owner)
    assert made.status_code == 202, made.text
    jid = int(made.json()["id"])
    async with factory() as session:
        job = await session.get(Job, jid)
        if scope in {"workspace", "managed"}:
            hosted = scope == "managed"
            session.add(Workspace(id=10, owner_id=2, isolated=hosted, hands_off=hosted,
                                  agent={"hosting": "hosted"}))
            job.workspace_id = 10
            job.created_by = "agent:workspace-10"
        elif scope in {"legacy", "plugin"}:
            job.submitted_by_id = None
            job.origin_kind = "api" if scope == "legacy" else "hub_entry"
        else:
            # Audit labels and arbitrary annotations grant no authority.
            job.created_by = "bob"
        session.add(Run(id=9, job_id=jid, status=RunStatus.BENCHING.value))
        await session.commit()

    async def check_views(headers, allowed):
        listing = await client.get("/api/runs", headers=headers)
        detail = await client.get("/api/runs/9", headers=headers)
        assert listing.json()[0]["can_stop"] is allowed
        assert detail.json()["can_stop"] is allowed

    path = f"/api/v1/jobs/{jid}/cancel"
    stop = "/api/runs/9/stop"
    # Check the writes independently of the UI.
    assert (await client.post(stop, headers=other)).status_code == 403
    assert (await client.post(path, headers=other)).status_code == 403
    await check_views(other, False)
    can_own = scope in {"standalone", "workspace"}
    await check_views(owner, can_own)
    await check_views({}, scope != "managed")
    if not can_own:
        assert (await client.post(stop, headers=owner)).status_code == 403
        assert (await client.post(path, headers=owner)).status_code == 403
    if scope == "managed":
        assert (await client.post(stop)).status_code == 403
        assert (await client.post(path)).status_code == 403
    async with factory() as session:
        assert not (await session.get(Job, jid)).cancel_requested_at
        assert not await session.scalar(select(Event).where(Event.kind == "stop_requested"))
    if scope != "managed":
        headers = owner if can_own else {}
        assert (await client.post(stop, headers=headers)).status_code == 200
        await check_views(headers, False)
        # A retry of a pending request must not queue another stop.
        assert (await client.post(stop, headers=headers)).status_code == 200
        async with factory() as session:
            events = await session.scalars(select(Event).where(Event.kind == "stop_requested"))
            assert len(events.all()) == 1
        assert (await client.post(path, headers=headers)).status_code == 202


async def test_key_names_are_audit_labels_not_submitter_ids(http):
    from app.core import apikeys

    client, factory, config_id = http
    headers = []
    async with factory() as session:
        for uid in (2, 3):
            user = User(id=uid, username=f"u{uid}", password_hash="x", role="user")
            plaintext, prefix, digest = apikeys.mint()
            session.add(user)
            session.add(ApiKey(name="runner", prefix=prefix, key_hash=digest, owner_id=uid))
            headers.append({"X-API-Key": plaintext, "Idempotency-Key": "shared"})
        await session.commit()
    body = {"config": str(config_id), "benchmark": "track-bench", "nodes": ["node-1"]}

    async def submit(index):
        made = await client.post("/api/v1/jobs", json=body, headers=headers[index])
        assert made.status_code == 202, made.text
        return made.json()["id"]

    first = await submit(0)
    second = await submit(1)
    assert first != second
    assert await submit(0) == first
    cancel = f"/api/v1/jobs/{first}/cancel"
    assert (await client.post(cancel, headers=headers[1])).status_code == 403
    assert (await client.post(cancel, headers=headers[0])).status_code == 202

    async with factory() as session:
        old = await session.get(Job, int(first))
        old.submitted_by_id = None
        await session.commit()
    # A retry from before migration cannot silently create another paid job.
    reply = await client.post("/api/v1/jobs", json=body, headers=headers[0])
    assert reply.status_code == 409
    assert await submit(1) == second


# One-off measurements have no workspace to supply the adjudication rules.
_ONLY = {
    "id": "managed", "benchmark_id": 89, "benchmark_hash": "1234",
    "benchmark_digest": "a" * 64, "measurement_only": True,
}


async def _target_for_job(http, monkeypatch, *, track=False, **changes):
    from app.workspaces import targets

    client, factory, config_id = http
    monkeypatch.setattr(route, "_locked", lambda *args: (dict(_ONLY), {}))
    doc = {
        "benchmark": dict(_ONLY), "objective": {"metric": "replay.uptime", "direction": "maximize"},
        "quality": [{"task": "bfcl", "floor": 0.75}], "redlines": [],
        "metric_rules": {"replay.uptime": {"min": 0.95}},
        "model_path": "/private/default", "model": {"hf_id": "qwen"},
        "card_type": "H100", **changes,
    }
    async with factory() as session:
        target = await session.run_sync(lambda s: targets.create(s, doc, actor="admin"))
        if track:
            target.track, target.track_id = "published", 12
            binding = {
                "target_id": target.id, "target_revision": 1, "track_id": 12,
                "revision_id": "rev-a",
                "placement": {"gpu_type": "H100", "pool_id": 1, "node_ids": [1]},
            }
            monkeypatch.setattr(targets, "track_binding", lambda s, slug: binding)
        await session.commit()
    return {
        "config": str(config_id), "benchmark": "managed", "pool_id": 1,
        "target": {"id": str(target.id), "revision": 1},
        "model_path": "/private/default",
    }


async def test_measurement_job_pins_the_requested_revision_and_never_rebinds(http, monkeypatch):
    from app.db.models import Target
    from app.workspaces import targets

    client, factory, _ = http
    body = await _target_for_job(http, monkeypatch)
    tid = int(body["target"]["id"])
    async with factory() as session:
        target = await session.get(Target, tid)
        newer = {"benchmark": _ONLY, "objective": {"metric": "other"}}
        await session.run_sync(lambda s: targets.revise(s, target, newer, actor="admin"))
        await session.commit()
    headers = {"Idempotency-Key": "repeat-check"}
    posted = await client.post("/api/v1/jobs", json=body, headers=headers)
    assert posted.status_code == 202, posted.text
    job = posted.json()
    pin = job["benchmark_pin"]
    assert pin["target_id"] == tid and pin["target_revision"] == job["target_revision"] == 1
    assert pin["benchmark_digest"] == _ONLY["benchmark_digest"]
    assert pin["evaluation"] == {
        "objective": {"metric": "replay.uptime", "direction": "maximize"},
        "metric_rules": {"replay.uptime": {"min": 0.95}}, "redlines": [],
        "quality": [{"task": "bfcl", "floor": 0.75}],
    }
    assert "/private/default" not in posted.text and "model" not in pin
    monkeypatch.setattr(route, "_locked", lambda *args: pytest.fail("replayed a pinned request"))
    retry = await client.post("/api/v1/jobs", json=body, headers=headers)
    assert retry.json()["id"] == job["id"] and retry.json()["benchmark_pin"] == pin
    body["target"]["revision"] = 2
    conflict = await client.post("/api/v1/jobs", json=body, headers=headers)
    assert conflict.status_code == 409
    async with factory() as session:
        assert len((await session.scalars(select(Job))).all()) == 1


@pytest.mark.parametrize(("target", "status", "path"), [
    (None, 422, "/target"),
    ("1", 422, "/target"),
    ({"id": True, "revision": 1}, 422, "/target/id"),
    ({"id": 1}, 422, "/target/revision"),
    ({"id": 1, "revision": 0}, 422, "/target/revision"),
    ({"id": 1, "revision": 1.5}, 422, "/target/revision"),
    ({"id": 1, "revision": 99}, 404, "/target/revision"),
    ({"id": 999, "revision": 1}, 404, "/target/id"),
    ({"id": 1, "revision": 1, "track_revision": "stale"}, 409, "/target/track_revision"),
])
async def test_one_off_job_requires_a_real_explicit_target(http, monkeypatch, target, status, path):
    client, factory, _ = http
    body = await _target_for_job(http, monkeypatch)
    body.pop("target")
    body["evaluation"] = {"objective": {"metric": "injected"}}
    if target is not None:
        body["target"] = target
    rejected = await client.post("/api/v1/jobs", json=body)
    assert rejected.status_code == status, rejected.text
    assert rejected.json()["error"]["problems"][0]["path"] == path
    async with factory() as session:
        assert await session.scalar(select(Job)) is None


@pytest.mark.parametrize("change", [
    {"id": "other"}, {"benchmark_hash": "5678"}, {"benchmark_id": 90},
    {"benchmark_digest": "b" * 64}, {"measurement_only": False}, {"benchmark_digest": None},
])
async def test_target_and_locked_benchmark_must_agree_before_queueing(http, monkeypatch, change):
    client, factory, _ = http
    body = await _target_for_job(http, monkeypatch, benchmark={**_ONLY, **change})
    rejected = await client.post("/api/v1/jobs", json=body)
    assert rejected.status_code == 409
    assert rejected.json()["error"]["problems"][0]["path"] == "/benchmark"
    async with factory() as session:
        assert await session.scalar(select(Job)) is None


@pytest.mark.parametrize("doc", [
    {"objective": {}}, {"objective": {"metric": " "}}, {"final_benchmark": _ONLY},
])
async def test_incomplete_or_split_rules_need_a_workspace(http, monkeypatch, doc):
    client, _, _ = http
    body = await _target_for_job(http, monkeypatch, **doc)
    rejected = await client.post("/api/v1/jobs", json=body)
    assert rejected.status_code == 422
    assert rejected.json()["error"]["problems"][0]["path"] == "/target"


async def test_job_inherits_current_track_placement_and_revision(http, monkeypatch):
    client, factory, _ = http
    body = await _target_for_job(http, monkeypatch, track=True)
    async with factory() as session:
        session.add(Node(pool_id=1, id=2, name="other", host="x", gpu_count=8,
                         state=NodeState.AVAILABLE.value))
        await session.commit()
    body["target"]["track_revision"] = "rev-a"
    made = await client.post("/api/v1/jobs", json=body)
    assert made.status_code == 202, made.text
    job = made.json()
    assert job["pinned_node_ids"] == [1]
    assert job["benchmark_pin"]["track_revision"] == "rev-a"
    assert job["benchmark_pin"]["track_id"] == 12
    outside = await client.post("/api/v1/jobs", json={**body, "node_ids": [2]})
    assert outside.status_code == 422
    body["target"]["track_revision"] = "rev-b"
    assert (await client.post("/api/v1/jobs", json=body)).status_code == 409


async def test_native_one_off_job_refuses_an_unused_target(http):
    client, _, cid = http
    body = {"config": str(cid), "benchmark": "track-bench", "pool": "lab",
            "target": {"id": "1", "revision": 1}}
    response = await client.post("/api/v1/jobs", json=body)
    assert response.status_code == 422
    assert response.json()["error"]["problems"][0]["path"] == "/target"


def test_unbound_queued_measurement_never_takes_a_card_or_blocks_next_job():
    sup, factory = _stack()
    orphan = _job(factory, benchmark_slug="managed", benchmark_pin=_ONLY)
    current = _job(factory)
    _ticks(sup, 6)
    with factory() as s:
        refused = s.get(Job, orphan)
        assert refused.status == "failed" and refused.attempts == 0
        assert refused.failure_class == "evaluation_rules_missing"
        assert s.scalar(select(Run).where(Run.job_id == orphan)) is None
        assert s.get(Job, current).status == "done"


@pytest.mark.parametrize(("doc", "path"), [
    ({"model_path": "/elsewhere"}, "/model_path"),
    ({"card_type": "A100"}, "/pool"),
])
async def test_job_cannot_borrow_target_for_another_environment(http, monkeypatch, doc, path):
    client, _, _ = http
    body = await _target_for_job(http, monkeypatch, **doc)
    rejected = await client.post("/api/v1/jobs", json=body)
    assert rejected.status_code == 422
    assert rejected.json()["error"]["problems"][0]["path"] == path
    assert "/elsewhere" not in rejected.text


@pytest.mark.parametrize("missing", [None, "retired", "revision", "revision_without_track"])
async def test_track_must_still_publish_the_selected_target(http, monkeypatch, missing):
    from app.workspaces import targets
    from app.workspaces.core import WorkspaceRefused

    client, _, _ = http
    body = await _target_for_job(http, monkeypatch, track=True)

    def changed(*args):
        if missing is None:
            return None
        if missing == "retired":
            raise WorkspaceRefused("no publication")
        return {
            "target_id": int(body["target"]["id"]),
            "track_id": 12, "target_revision": 2 if missing == "revision" else 1,
        }

    monkeypatch.setattr(targets, "track_binding", changed)
    response = await client.post("/api/v1/jobs", json=body)
    assert response.status_code == 409
    assert response.json()["error"]["problems"][0]["path"] == "/target/revision"


async def test_target_bound_job_does_not_lose_its_rules_when_track_changes(http, monkeypatch):
    from app.workspaces import targets

    client, _, _ = http
    body = await _target_for_job(http, monkeypatch, track=True)
    headers = {"Idempotency-Key": "before-edit"}
    made = await client.post("/api/v1/jobs", json=body, headers=headers)
    assert made.status_code == 202
    monkeypatch.setattr(targets, "track_binding", lambda *args: None)
    retry = await client.post("/api/v1/jobs", json=body, headers=headers)
    assert retry.json()["id"] == made.json()["id"]
    assert retry.json()["benchmark_pin"]["track_revision"] == "rev-a"
    assert (await client.post("/api/v1/jobs", json=body)).status_code == 409


@pytest.mark.parametrize("managed", [True, False])
async def test_scan_freezes_the_grid_and_rejects_changed_retries(http, monkeypatch, managed):
    from app.evaluation.benchmark_pin import expected_params

    client, factory, cid = http
    if managed:
        original = route._locked
        body = await _target_for_job(http, monkeypatch)
        monkeypatch.setattr(route, "_locked", original)
    else:
        body = {"config": cid, "benchmark": "managed", "pool_id": 1}

    held = {
        "is_locked": True, "id": _ONLY["benchmark_id"], "measurement_only": managed,
        "config_hash": _ONLY["benchmark_hash"], "sealed_digest": _ONLY["benchmark_digest"],
        "modules": [{"module_name": "bfcl_v4", "params_json": {
            "max_seconds": 86000, "max_total_seconds": 3600, "irrelevant": "private-data",
        }}],
    }
    monkeypatch.setattr(FakeLLMBench, "get_benchmark", lambda self, slug: held)
    body["bfcl_sweep"] = {"min": 1, "max": 8, "points": 5}
    key = {"Idempotency-Key": "same-grid"}
    result = await client.post("/api/v1/jobs", json=body, headers=key)
    assert result.status_code == 202, result.text
    pin = result.json()["benchmark_pin"]
    assert expected_params(pin)["bfcl_concurrency_grid"] == [1, 3, 5, 6, 8]
    assert "private-data" not in result.text
    assert ("evaluation" in pin) == managed
    held.clear()
    retry = await client.post("/api/v1/jobs", json=body, headers=key)
    assert retry.json()["id"] == result.json()["id"]
    for changed in [{"min": 1, "max": 9}, None]:
        body["bfcl_sweep"] = changed
        conflict = await client.post("/api/v1/jobs", json=body, headers=key)
        assert conflict.status_code == 409
        assert conflict.json()["error"]["problems"][0]["path"] == "/bfcl_sweep"
    async with factory() as session:
        assert len((await session.scalars(select(Job))).all()) == 1


@pytest.mark.parametrize(("extra", "path"), [
    ({"bfcl_sweep": {"min": 1, "max": 8}}, "/bfcl_sweep"),
    ({"bfcl_sweep": {"min": True, "max": 8}}, "/bfcl_sweep/min"),
    ({"bfcl_sweep": {"min": 1, "max": 2}}, "/bfcl_sweep"),
    ({"bfcl_sweep": {"min": 1, "max": 129}}, "/bfcl_sweep/max"),
    ({"bfcl_concurrency_grid": [1, 2]}, "/bfcl_concurrency_grid"),
    ({"concurrency_grid": [1, 2]}, "/concurrency_grid"),
    ({"extra_params": {"bfcl_concurrency_grid": [1, 2]}}, "/extra_params"),
])
async def test_unsupported_or_invalid_scans_never_queue(http, extra, path):
    client, factory, cid = http
    body = {"config": cid, "benchmark": "track-bench", "pool_id": 1, **extra}
    result = await client.post("/api/v1/jobs", json=body)
    assert result.status_code == 422
    assert result.json()["error"]["problems"][0]["path"] == path
    async with factory() as session:
        assert await session.scalar(select(Job)) is None


@pytest.mark.parametrize("mixed", [False, True])
async def test_scan_checks_budget_and_modules_before_placement(http, monkeypatch, mixed):
    client, factory, cid = http
    modules = [{"module_name": "bfcl_v4", "params_json": {"max_seconds": 86400}}]
    if mixed:
        modules[0]["params_json"] = {}
        modules.append({"module_name": "quality"})
    monkeypatch.setattr(FakeLLMBench, "get_benchmark", lambda self, slug: {
        "is_locked": True, "modules": modules,
    })
    result = await client.post("/api/v1/jobs", json={
        "config": cid, "benchmark": "track-bench", "pool_id": 1,
        "bfcl_sweep": {"min": 1, "max": 8, "points": 2},
    })
    assert result.status_code == 422
    assert result.json()["error"]["problems"][0]["path"] == "/bfcl_sweep"
    async with factory() as session:
        assert await session.scalar(select(Job)) is None
