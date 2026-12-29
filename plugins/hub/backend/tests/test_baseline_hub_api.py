"""The Baseline Hub intake and read surface: one normalized engine-args dict
(hand-entered or compiled from a pasted serve command, unknown flags riding
along), a hardware ask the config must actually use, and a leaderboard that
never ranks across hardware or benchmarks.
"""

from itertools import count

import httpx
import pytest_asyncio
from app.core import apikeys
from app.core.auth import create_token
from app.db.base import get_async_session
from app.db.models import (
    ApiKey,
    Baseline,
    Cluster,
    ConfigRecord,
    Event,
    Job,
    Node,
    NodeState,
    Pool,
    User,
)
from app.main import app
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from autotune_hub.models import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineSubmissionStatus,
)
from tests.db import create_all

_counter = count()


@pytest_asyncio.fixture
async def stack(monkeypatch):
    monkeypatch.setattr(
        "autotune_hub.benchmark_binding.BenchmarkBinder.get",
        lambda self, slug: {"id": 64, "slug": slug, "config_hash": "abc12345"},
    )
    name = f"bh_{next(_counter)}"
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
        await session.commit()
        token = create_token(await session.get(User, 1))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        yield http, factory

    app.dependency_overrides.clear()
    await engine.dispose()


def _body(**overrides) -> dict:
    return {
        "name": "cookbook v1",
        "served_model_name": "glm-5",
        "model_path": "/models/glm-5",
        "engine": "sglang",
        "image": "sglang:v0.4",
        "engine_args": {"tp": 2, "mem_fraction_static": 0.9},
        "gpu_type": "A100",
        "gpu_count": 2,
        **overrides,
    }


async def test_create_validates_the_hardware_ask_against_the_config(stack):
    http, _ = stack
    created = (await http.post("/api/baseline-hub/submissions", json=_body())).json()
    assert created["status"] == "queued"
    assert created["cards"] == 2

    # The ask must be what the config actually occupies.
    mismatch = await http.post(
        "/api/baseline-hub/submissions", json=_body(gpu_count=8)
    )
    assert mismatch.status_code == 422
    assert "occupies 2 card(s)" in mismatch.json()["detail"]


async def test_a_multi_node_ask_is_world_sized_and_sglang_only(stack):
    http, _ = stack
    # 2 nodes × 4 cards = an 8-card world.
    gang = await http.post("/api/baseline-hub/submissions", json=_body(
        engine_args={"tp": 4, "pp": 2}, gpu_count=4, machine_count=2,
    ))
    assert gang.status_code == 200, gang.text
    assert gang.json()["machine_count"] == 2
    assert gang.json()["gpu_count"] == 4
    assert gang.json()["cards"] == 8

    # Per-machine × nodes must equal the world, or the launch would hold the
    # ask to a different deployment than the config describes.
    off = await http.post("/api/baseline-hub/submissions", json=_body(
        engine_args={"tp": 4, "pp": 2}, gpu_count=4, machine_count=3,
    ))
    assert off.status_code == 422 and "× 3 = 12" in off.json()["detail"]

    # vLLM's multi-node topology does not exist on the platform yet.
    vllm = await http.post("/api/baseline-hub/submissions", json=_body(
        engine="vllm", engine_args={"tp": 4, "pp": 2}, gpu_count=4, machine_count=2,
    ))
    assert vllm.status_code == 422 and "multi-node" in vllm.json()["detail"]


async def test_engine_and_gpu_type_are_controlled_vocabularies(stack):
    http, _ = stack
    assert (
        await http.post("/api/baseline-hub/submissions", json=_body(engine="tgi"))
    ).status_code == 422

    # A cluster product label coerces to the canonical name; garbage is a 422.
    coerced = (
        await http.post(
            "/api/baseline-hub/submissions",
            json=_body(gpu_type="NVIDIA-A100-SXM4-80GB"),
        )
    ).json()
    assert coerced["gpu_type"] == "A100"
    assert (
        await http.post("/api/baseline-hub/submissions", json=_body(gpu_type="T4000"))
    ).status_code == 422


async def test_env_and_volume_values_coerce_to_strings(stack):
    # `{"NVIDIA_DISABLE_REQUIRE": 1}` is a perfectly good env var; pydantic v2
    # refuses int→str on its own, and the 422 rendered as an EMPTY red toast.
    http, _ = stack
    created = (
        await http.post(
            "/api/baseline-hub/submissions",
            json=_body(
                extra_env={"NVIDIA_DISABLE_REQUIRE": 1, "FLAG": True,
                           "PYTORCH_ALLOC_CONF": "expandable_segments:True"},
                extra_volumes={"/root/deploy/.cache": "/root/.cache"},
            ),
        )
    ).json()
    assert created["extra_env"]["NVIDIA_DISABLE_REQUIRE"] == "1"
    assert created["extra_env"]["FLAG"] == "True"
    assert created["extra_env"]["PYTORCH_ALLOC_CONF"] == "expandable_segments:True"
    assert created["extra_volumes"]["/root/deploy/.cache"] == "/root/.cache"


async def test_a_pasted_command_compiles_to_normalized_args(stack):
    http, _ = stack
    command = (
        "python -m sglang.launch_server --model-path /models/glm-5 --port 8000 "
        "--tp 2 --mem-fraction-static=0.9 --brand-new-flag 1.2345 --enable-thing"
    )
    parsed = (await http.post("/api/baseline-hub/parse", json={"command": command})).json()
    # Placement stripped, --flag=value split, unknown flags kept as plain keys.
    assert parsed["engine"] == "sglang"
    assert "model_path" not in parsed["engine_args"]
    assert "port" not in parsed["engine_args"]
    assert parsed["engine_args"]["mem_fraction_static"] == "0.9"
    assert parsed["engine_args"]["brand_new_flag"] == "1.2345"
    assert parsed["engine_args"]["enable_thing"] is True
    assert parsed["cards"] == 2

    created = (
        await http.post(
            "/api/baseline-hub/submissions",
            json=_body(engine_args={}, command=command),
        )
    ).json()
    assert created["engine_args"]["brand_new_flag"] == "1.2345"


async def test_abort_semantics(stack):
    http, _ = stack
    sub = (await http.post("/api/baseline-hub/submissions", json=_body())).json()
    aborted = (
        await http.post(f"/api/baseline-hub/submissions/{sub['id']}/abort")
    ).json()
    assert aborted["status"] == "aborted", "queued -> aborted right away, nothing runs"
    again = await http.post(f"/api/baseline-hub/submissions/{sub['id']}/abort")
    assert again.status_code == 409


async def test_resubmit_is_a_new_version_with_lineage(stack):
    http, _ = stack
    sub = (await http.post("/api/baseline-hub/submissions", json=_body())).json()
    v2 = (
        await http.post(
            f"/api/baseline-hub/submissions/{sub['id']}/resubmit",
            json={"engine_args": {"tp": 2, "schedule_policy": "lpm"}},
        )
    ).json()
    assert v2["version"] == 2
    assert v2["supersedes_id"] == sub["id"]
    assert v2["engine_args"]["schedule_policy"] == "lpm"
    assert v2["served_model_name"] == sub["served_model_name"]

    # Overridden args are re-validated against the (inherited) hardware ask.
    bad = await http.post(
        f"/api/baseline-hub/submissions/{sub['id']}/resubmit",
        json={"engine_args": {"tp": 8}},
    )
    assert bad.status_code == 422


def _measurement(**overrides) -> BaselineMeasurement:
    defaults = dict(
        submission_id=1, name="s", version=1, served_model_name="glm-5",
        engine="sglang", image="img", engine_args={"tp": 2}, gpu_type="A100",
        gpu_count=2, benchmark_slug="bench-v1", target_metric="m.tps",
        metrics={"m.tps": 100.0}, objective_value=100.0, score=1.0,
        feasible=True, passed=True,
    )
    return BaselineMeasurement(**{**defaults, **overrides})


async def test_the_leaderboard_never_ranks_across_hardware_or_benchmarks(stack):
    http, factory = stack
    async with factory() as s:
        s.add(_measurement(id=1, submission_id=1, objective_value=100.0))
        s.add(_measurement(id=2, submission_id=2, objective_value=120.0))
        # Different silicon: its own partition, its own rank 1.
        s.add(_measurement(id=3, submission_id=3, gpu_type="H100", objective_value=50.0))
        # Different benchmark: numbers share no scale with the others.
        s.add(_measurement(id=4, submission_id=4, benchmark_slug="other-v1",
                           objective_value=999.0))
        await s.commit()

    rows = (await http.get("/api/baseline-hub/leaderboard")).json()
    by_id = {r["measurement_id"]: r for r in rows}
    assert by_id[2]["rank"] == 1 and by_id[1]["rank"] == 2, "throughput: higher is better"
    assert by_id[3]["rank"] == 1, "H100 ranks in its own partition"
    assert by_id[4]["rank"] == 1, "another benchmark ranks in its own partition"


async def test_infeasible_rows_are_shown_but_never_ranked(stack):
    http, factory = stack
    async with factory() as s:
        s.add(_measurement(id=1, submission_id=1, objective_value=100.0))
        s.add(_measurement(id=2, submission_id=2, objective_value=500.0, feasible=False))
        await s.commit()
    rows = (await http.get("/api/baseline-hub/leaderboard")).json()
    by_id = {r["measurement_id"]: r for r in rows}
    assert by_id[1]["rank"] == 1, "the fast-but-redlined row must not win"
    assert by_id[2]["rank"] is None


async def test_set_reference_syncs_one_way_into_the_legacy_table(stack):
    http, factory = stack
    sub = (await http.post("/api/baseline-hub/submissions", json=_body())).json()

    # Not measured yet -> 409; the reference means "this config was measured".
    early = await http.post(f"/api/baseline-hub/submissions/{sub['id']}/set-reference")
    assert early.status_code == 409

    async with factory() as s:
        row = await s.get(BaselineSubmission, sub["id"])
        row.status = BaselineSubmissionStatus.MEASURED.value
        await s.commit()

    out = (
        await http.post(f"/api/baseline-hub/submissions/{sub['id']}/set-reference")
    ).json()
    assert out["source"] == f"baseline_hub:{sub['id']}"
    async with factory() as s:
        ref = await s.get(Baseline, out["baseline_id"])
        assert ref.served_model_name == "glm-5"
        assert ref.card_type == "A100"
        assert ref.engine_args == {"tp": 2, "mem_fraction_static": 0.9}

    # Setting again (an evolved baseline) updates the same identity, no 409.
    out2 = (
        await http.post(f"/api/baseline-hub/submissions/{sub['id']}/set-reference")
    ).json()
    assert out2["baseline_id"] == out["baseline_id"]


async def test_a_measurement_links_to_its_llmbench_submission(stack):
    # The raw numbers' provenance is one click away: the web UI is the API
    # base without its /api suffix.
    http, factory = stack
    sub = (await http.post("/api/baseline-hub/submissions", json=_body())).json()
    async with factory() as s:
        s.add(_measurement(id=1, submission_id=sub["id"],
                           llmbench_submission_id="960"))
        await s.commit()
    detail = (await http.get(f"/api/baseline-hub/submissions/{sub['id']}")).json()
    url = detail["measurements"][0]["llmbench_url"]
    assert url.endswith("/submissions/960")
    assert "/api/" not in url


async def test_a_service_key_can_submit(stack):
    http, factory = stack
    secret, prefix, key_hash = apikeys.mint()
    async with factory() as s:
        s.add(ApiKey(name="agent", prefix=prefix, key_hash=key_hash, owner_id=1))
        await s.commit()

    created = await http.post(
        "/api/baseline-hub/submissions",
        json=_body(),
        headers={"Authorization": "", "X-API-Key": secret},
    )
    assert created.status_code == 200
    assert created.json()["created_by_name"] == "key:agent"


async def test_the_benchmark_must_be_able_to_report_the_target(stack, monkeypatch):
    http, _ = stack
    # The catalog is reachable and says what bench-v1 runs.
    monkeypatch.setattr(
        "autotune_hub.api.submissions._benchmark_catalog",
        lambda: {"bench-v1": ["perf_mock"]},
    )
    ok = await http.post(
        "/api/baseline-hub/submissions",
        json=_body(benchmark_slug="bench-v1", target_metric="perf_mock.output_tps"),
    )
    assert ok.status_code == 200

    wrong_metric = await http.post(
        "/api/baseline-hub/submissions",
        json=_body(benchmark_slug="bench-v1", target_metric="replay_tencent.score"),
    )
    assert wrong_metric.status_code == 422
    assert "never" in wrong_metric.json()["detail"]

    no_such_bench = await http.post(
        "/api/baseline-hub/submissions",
        json=_body(benchmark_slug="bench-v9", target_metric="perf_mock.output_tps"),
    )
    assert no_such_bench.status_code == 422


async def test_free_form_measurement_only_requires_a_track_before_queueing(stack, monkeypatch):
    http, factory = stack
    path = "/api/baseline-hub/submissions"
    original = (await http.post(path, json=_body())).json()
    monkeypatch.setattr(
        "autotune_hub.benchmark_binding.BenchmarkBinder.get",
        lambda self, slug: {
            "id": 66, "slug": slug, "config_hash": "new12345", "measurement_only": True,
        },
    )
    monkeypatch.setattr("autotune_hub.api.submissions._benchmark_catalog", lambda: None)

    async def snapshot():
        async with factory() as session:
            entry = await session.get(BaselineSubmission, original["id"])
            tables = [BaselineSubmission, ConfigRecord, Job, Event]
            ids = [(await session.scalars(select(table.id))).all() for table in tables]
            return ids, entry.benchmark_pin, entry.status, entry.version, entry.config_id

    before = await snapshot()
    explicit = {"benchmark_slug": "managed", "target_metric": "perf_mock.output_tps"}
    for url, body in (
        (path, _body()),  # The installation default changed since the original entry.
        (path, _body(**explicit)),
        (f"{path}/{original['id']}/resubmit", {}),
        (f"{path}/{original['id']}/resubmit", {**explicit, "engine_args": {"tp": 2, "x": 3}}),
    ):
        response = await http.post(url, json=body)
        assert response.status_code == 422, response.text
        detail = response.json()["detail"].lower()
        assert "measurement-only" in detail and "track" in detail
        assert await snapshot() == before


async def test_a_queued_submission_says_why_it_is_waiting(stack):
    """A submission that cannot be placed is not an error, but "queued" with
    nothing to read is indistinguishable from a bug — and a machine leased but
    never handed over waits forever. The read surface carries the reason."""
    http, factory = stack
    created = (await http.post("/api/baseline-hub/submissions", json=_body())).json()
    assert created["queued_reason"] == "no registered node offers 2xA100"

    # A machine of the right type that cannot take it: the reason names the
    # machine and why, on both the list and the detail read.
    async with factory() as session:
        cl = Cluster(id=1, name="k8s-main", driver="k8s")
        session.add(cl)
        await session.flush()
        pool = Pool(id=1, name="a100-pool", cluster_id=cl.id, gpu_type="A100")
        session.add(pool)
        await session.flush()
        session.add(Node(id=1, name="gpu-84", pool_id=pool.id, host="k8s",
                         gpu_count=8, state=NodeState.AVAILABLE.value, needs_attention=True))
        await session.commit()

    detail = (await http.get(f"/api/baseline-hub/submissions/{created['id']}")).json()
    assert "gpu-84" in detail["queued_reason"]
    assert "quarantined" in detail["queued_reason"]

    listed = (await http.get("/api/baseline-hub/submissions")).json()
    assert [s for s in listed if s["id"] == created["id"]][0]["queued_reason"] == (
        detail["queued_reason"]
    )


async def test_a_running_submission_has_no_queued_reason(stack):
    http, factory = stack
    created = (await http.post("/api/baseline-hub/submissions", json=_body())).json()
    async with factory() as session:
        sub = await session.get(BaselineSubmission, created["id"])
        sub.status = BaselineSubmissionStatus.RUNNING.value
        await session.commit()

    detail = (await http.get(f"/api/baseline-hub/submissions/{created['id']}")).json()
    assert detail["queued_reason"] == "", "nothing to explain once it is placed"
