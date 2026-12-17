"""End-to-end integration tests for the Arena plugin over Core + Hub."""

from __future__ import annotations

import itertools

import httpx
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from app import plugins
from app.control.machine_pools import create_pool
from app.control.orchestrator.supervisor import Supervisor
from app.control.recipe.legacy import from_fields
from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import Allocation, Machine, MachineState, User, UserRole
from app.evaluation.base import EvalOutcome, EvalStatus
from app.ledger import configs as ledger_configs
from autotune_hub.public import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineSubmissionStatus,
    BaselineTrack,
    BaselineTrackStatus,
)
from autotune_hub.public import (
    create_tables as create_hub_tables,
)
from autotune_plugin_testing.fakes import CompletingDriver, StubEvaluator
from fastapi import FastAPI
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from autotune_arena.models import (
    ArenaBase,
    ArenaRun,
    ArenaRunStatus,
)
from autotune_arena.plugin import plugin as arena_plugin

_counter = itertools.count()
METRIC = "perf_guidellm_sweep.total_tpm_card_norm"


class _ScoringEvaluator(StubEvaluator):
    def __init__(self):
        super().__init__()
        self.refs: dict[str, float] = {}
        self.next_val: float = 150.0

    def start(self, endpoint_url, served_model_name, context) -> str:
        ref = f"eval-{len(self.refs)}"
        self.refs[ref] = self.next_val
        return ref

    def poll(self, ref) -> EvalOutcome:
        return EvalOutcome(
            status=EvalStatus.PASSED,
            metrics={
                METRIC: self.refs[ref],
                "perf_guidellm_sweep.ttft_p50_ms": 200.0,
                "perf_guidellm_sweep.request_output_tps": 40.0,
                "opencompass.gpqa": 0.65,
            },
            raw={"status": "done", "benchmark_config_hash": "hash_v1"},
        )


def _build_app():
    from app.api import settings as settings_api
    from app.api import v1
    from app.api.v1 import configs as v1_configs
    from app.api.v1 import jobs as v1_jobs
    from app.api.v1 import llm_proxy as v1_llm_proxy
    from app.api.v1 import machine_pools as v1_machine_pools
    from app.api.v1 import workspaces as v1_workspaces
    from autotune_hub import plugin as hub_plugin

    test_app = FastAPI()
    v1.install(test_app)
    test_app.include_router(settings_api.router, prefix="/api")
    test_app.include_router(v1_configs.router, prefix="/api/v1")
    test_app.include_router(v1_jobs.router, prefix="/api/v1")
    test_app.include_router(v1_workspaces.router, prefix="/api/v1")
    test_app.include_router(v1_llm_proxy.router, prefix="/api/v1")
    test_app.include_router(v1_machine_pools.router, prefix="/api/v1")
    plugins.mount(test_app, [hub_plugin, arena_plugin], "/api")
    return test_app, [hub_plugin, arena_plugin]


@pytest_asyncio.fixture
async def stack(monkeypatch, tmp_path):
    from app.evaluation.llmbench import LLMBenchClient

    def _offline(self):
        raise RuntimeError("offline")

    monkeypatch.setattr(LLMBenchClient, "list_benchmarks", _offline)
    test_app, mounted = _build_app()
    monkeypatch.setattr(plugins, "enabled", lambda: tuple(mounted))

    path = tmp_path / f"arena_e2e_{next(_counter)}.db"
    sync_eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(sync_eng)
    create_hub_tables(sync_eng)
    ArenaBase.metadata.create_all(sync_eng)
    factory = sessionmaker(sync_eng, expire_on_commit=False)

    async_eng = create_async_engine(f"sqlite+aiosqlite:///{path}")
    afactory = async_sessionmaker(async_eng, expire_on_commit=False)

    async def _session():
        async with afactory() as session:
            yield session

    test_app.dependency_overrides[get_async_session] = _session

    with factory() as s:
        admin = User(id=1, username="admin", password_hash="x", role=UserRole.ADMIN.value)
        alice = User(id=2, username="alice", password_hash="x", role=UserRole.USER.value)
        s.add_all([admin, alice])
        # CPU mock-engine machine for Option B smoke checks + H100 pool for Tournament runs
        s.add(Machine(id=1, name="mock-cpu", host="127.0.0.1", gpu_count=0, gpu_type="CPU",
                      state=MachineState.AVAILABLE.value))
        s.add(Machine(id=2, name="h100-1", host="10.0.0.1", gpu_count=8, gpu_type="H100",
                      state=MachineState.AVAILABLE.value))
        s.add(Machine(id=3, name="h100-2", host="10.0.0.2", gpu_count=8, gpu_type="H100",
                      state=MachineState.AVAILABLE.value))
        s.flush()
        pool = create_pool(s, name="arena-h100", machine_names=["h100-1", "h100-2"])

        cfg_base = ledger_configs.record(
            s,
            from_fields(engine="sglang", image="sglang:v1", served_model_name="qwen",
                        engine_args={"tp": 2, "mem-fraction-static": 0.85}),
            model="Qwen/Qwen2.5-7B",
        )
        cfg_tuned = ledger_configs.record(
            s,
            from_fields(engine="sglang", image="sglang:v1", served_model_name="qwen",
                        engine_args={"tp": 2, "mem-fraction-static": 0.92}),
            model="Qwen/Qwen2.5-7B",
        )

        # Track 1: already has a confirmed reference baseline (100.0)
        t1 = BaselineTrack(
            slug="qwen-h100",
            name="Qwen 7B on H100",
            status=BaselineTrackStatus.OPEN.value,
            model_name="Qwen/Qwen2.5-7B",
            served_model_name="qwen",
            model_path="/models/qwen",
            precision="fp8",
            gpu_type="H100",
            machine_pool_id=pool.id,
            images=[{"engine": "sglang", "image": "sglang:v1"}],
            slo={"ttft_ms": 500, "ttft_percentile": "p50", "min_request_output_tps": 20},
            benchmark_slug="bh-qwen-h100",
            benchmark_config_hash="hash_v1",
            benchmark_config_hashes=[],
            ranking_metric=METRIC,
            quality_floors={"gpqa": 0.60},
        )
        s.add(t1)
        s.flush()
        sub1 = BaselineSubmission(
            name="qwen-base",
            served_model_name="qwen",
            model_path="/models/qwen",
            engine="sglang",
            image="sglang:v1",
            gpu_type="H100",
            gpu_count=2,
            track_id=t1.id,
            config_id=cfg_base.id,
            config_hash=cfg_base.config_hash,
            is_baseline=True,
            status=BaselineSubmissionStatus.MEASURED.value,
        )
        s.add(sub1)
        s.flush()
        m1 = BaselineMeasurement(
            submission_id=sub1.id,
            track_id=t1.id,
            name="qwen-base",
            served_model_name="qwen",
            engine="sglang",
            image="sglang:v1",
            gpu_type="H100",
            gpu_count=2,
            config_id=cfg_base.id,
            config_hash=cfg_base.config_hash,
            benchmark_slug="bh-qwen-h100",
            benchmark_config_hash="hash_v1",
            target_metric=METRIC,
            metrics={METRIC: 100.0, "gpqa.accuracy": 0.62},
            objective_value=100.0,
            feasible=True,
            passed=True,
            is_baseline=True,
        )
        s.add(m1)
        s.flush()
        t1.reference = {"measurement_id": m1.id, "submission_id": sub1.id, "name": "qwen-base"}

        # Track 2: fresh track with NO confirmed reference yet
        t2 = BaselineTrack(
            slug="qwen-fresh",
            name="Qwen Fresh Track",
            status=BaselineTrackStatus.OPEN.value,
            model_name="Qwen/Qwen2.5-7B",
            served_model_name="qwen",
            model_path="/models/qwen",
            precision="fp8",
            gpu_type="H100",
            machine_pool_id=pool.id,
            images=[{"engine": "sglang", "image": "sglang:v1"}],
            slo={"ttft_ms": 500, "ttft_percentile": "p50", "min_request_output_tps": 20},
            benchmark_slug="bh-qwen-fresh",
            benchmark_config_hash="hash_fresh",
            benchmark_config_hashes=[],
            ranking_metric=METRIC,
        )
        s.add(t2)
        s.commit()

        admin_tok = create_token(admin)
        alice_tok = create_token(alice)
        cfg_base_id = str(cfg_base.id)
        cfg_tuned_id = str(cfg_tuned.id)

    ev = _ScoringEvaluator()
    sup = Supervisor(factory, health_evaluator=StubEvaluator(), bench_evaluator=ev)
    sup.driver = CompletingDriver()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        yield {
            "client": client,
            "factory": factory,
            "sup": sup,
            "eval": ev,
            "admin": {"Authorization": f"Bearer {admin_tok}"},
            "alice": {"Authorization": f"Bearer {alice_tok}"},
            "cfg_base": cfg_base_id,
            "cfg_tuned": cfg_tuned_id,
        }
    await async_eng.dispose()
    sync_eng.dispose()


@pytest.mark.asyncio
async def test_smoke_check_enrollment_external_claim_scoring_and_handoff(stack):
    c, admin, alice, sup = stack["client"], stack["admin"], stack["alice"], stack["sup"]

    # Configure Option B smoke-check machine in Arena settings
    r = await c.put(
        "/api/settings/categories/arena",
        headers=admin,
        json={
            "smoke_check_machine": "mock-cpu",
            "smoke_check_benchmark_slug": "autotune-quickstart-v1",
        },
    )
    assert r.status_code == 200

    # Alice registers an external TuningAgent
    r = await c.post(
        "/api/v1/agents",
        headers=alice,
        json={"kind": "alice-opt", "version": "1.0", "contract": "1", "hosting": "external"},
    )
    assert r.status_code == 201, r.text

    # Admin creates and opens a Tournament, adopting qwen-h100
    r = await c.post(
        "/api/v1/arena/tournaments",
        headers=admin,
        json={
            "slug": "spring-2026",
            "name": "Spring 2026 Arena",
            "budget": {"max_gpus": 2, "wall_clock_hours": 1.0, "llm_tokens": 100000},
            "rules": {"hands_off": True, "hub_handoff": "approve"},
            "machine_pool": "arena-h100",
        },
    )
    assert r.status_code == 201, r.text
    open_r = await c.post("/api/v1/arena/tournaments/spring-2026/open", headers=admin)
    assert open_r.status_code == 200
    r = await c.post(
        "/api/v1/arena/tournaments/spring-2026/tracks",
        headers=admin,
        json={"track_slug": "qwen-h100", "weight": 1.0},
    )
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "active"

    # Enrolling BEFORE passing smoke check is refused (409 verification_required)
    r = await c.post(
        "/api/v1/arena/tournaments/spring-2026/enrollments",
        headers=alice,
        json={"agent_kind": "alice-opt", "agent_version": "1.0"},
    )
    assert r.status_code == 409

    # Trigger Option B 0-GPU smoke check & claim it as external runner
    r = await c.post("/api/v1/arena/agents/alice-opt/1.0/check", headers=alice)
    assert r.status_code == 202
    claim = (await c.post("/api/v1/arena/agents/alice-opt/claim", headers=alice, json={})).json()
    assert claim["claimed"] is True
    assert claim["work"]["kind"] == "smoke_check"
    sm_ws = claim["work"]["workspace_id"]
    sm_hdr = {"Authorization": f"Bearer {claim['work']['workspace_token']}"}

    sup.tick()  # allocation held on mock-cpu -> running
    hb_r = await c.post(
        f"/api/v1/workspaces/{sm_ws}/agent/heartbeat",
        headers=sm_hdr,
        json={"doing": "testing"},
    )
    assert hb_r.status_code == 200
    job_r = await c.post(
        f"/api/v1/workspaces/{sm_ws}/jobs",
        headers=sm_hdr,
        json={"config": stack["cfg_base"]},
    )
    assert job_r.status_code == 202
    for _ in range(5):
        sup.tick()
    res_items = (
        await c.get(f"/api/v1/workspaces/{sm_ws}/results", headers=sm_hdr)
    ).json()["items"]
    assert res_items
    decl_r = await c.post(
        f"/api/v1/workspaces/{sm_ws}/results/{res_items[0]['id']}/declare",
        headers=sm_hdr,
        json={"as": "final"},
    )
    assert decl_r.status_code == 200
    for _ in range(5):
        sup.tick()
    stop_r = await c.post(f"/api/v1/workspaces/{sm_ws}/stop", headers=sm_hdr)
    assert stop_r.status_code == 202
    for _ in range(3):
        sup.tick()

    checks = (await c.get("/api/v1/arena/agents/alice-opt/1.0/checks", headers=alice)).json()
    assert checks["verified"] is True
    assert checks["items"][0]["status"] == "passed"

    # Now Alice enrolls! Scheduled run does NOT hold GPUs before claim.
    enr_r = await c.post(
        "/api/v1/arena/tournaments/spring-2026/enrollments",
        headers=alice,
        json={"agent_kind": "alice-opt", "agent_version": "1.0"},
    )
    assert enr_r.status_code == 201, enr_r.text
    assert enr_r.json()["scheduled_runs"] == 1
    sup.tick()
    with stack["factory"]() as s:
        held_allocs = s.scalars(select(Allocation).where(Allocation.status == "held")).all()
        assert len(held_allocs) == 0  # Zero idle GPUs held while external runner is offline!

    # External runner claims the Arena run -> isolated hands-off Workspace created & confirmed
    claim2 = (await c.post("/api/v1/arena/agents/alice-opt/claim", headers=alice, json={})).json()
    assert claim2["claimed"] is True
    assert claim2["work"]["kind"] == "arena_run"
    run_id = claim2["work"]["run_id"]
    ws_id = claim2["work"]["workspace_id"]
    ws_hdr = {"Authorization": f"Bearer {claim2['work']['workspace_token']}"}
    sup.tick()  # WAITING -> RUNNING on arena-h100 pool

    # Verify workspace is isolated and hands-off
    ws_info = (await c.get(f"/api/v1/workspaces/{ws_id}", headers=admin)).json()
    assert ws_info["isolated"] is True
    assert ws_info["hands_off"] is True

    # Agent measures tuned config (150.0 vs 100.0 ref -> 1.5x), declares final, stops
    stack["eval"].next_val = 150.0
    job2 = await c.post(
        f"/api/v1/workspaces/{ws_id}/jobs",
        headers=ws_hdr,
        json={"config": stack["cfg_tuned"]},
    )
    assert job2.status_code == 202
    for _ in range(6):
        sup.tick()
    res_list = (
        await c.get(f"/api/v1/workspaces/{ws_id}/results", headers=ws_hdr)
    ).json()["items"]
    tuned_res = next(x for x in res_list if x["config"]["id"] == stack["cfg_tuned"])
    decl2 = await c.post(
        f"/api/v1/workspaces/{ws_id}/results/{tuned_res['id']}/declare",
        headers=ws_hdr,
        json={"as": "final"},
    )
    assert decl2.status_code == 200
    for _ in range(6):
        sup.tick()
    stop2 = await c.post(f"/api/v1/workspaces/{ws_id}/stop", headers=ws_hdr)
    assert stop2.status_code == 202
    for _ in range(4):
        sup.tick()

    # Check harvested ArenaRun + Leaderboard + Matrix + Convergence + Handoff approval
    run_data = (
        await c.get(f"/api/v1/arena/tournaments/spring-2026/runs/{run_id}", headers=alice)
    ).json()
    assert run_data["status"] == "completed"
    assert run_data["feasible"] is True
    assert run_data["raw_objective"] == 150.0
    assert pytest.approx(run_data["normalized_score"], abs=1e-4) == 1.5
    assert run_data["hub_handoff_status"] == "pending_approval"

    handoff_r = await c.post(
        f"/api/v1/arena/tournaments/spring-2026/runs/{run_id}/approve-handoff",
        headers=admin,
    )
    assert handoff_r.status_code == 200, handoff_r.text
    assert handoff_r.json()["hub_handoff_status"] == "submitted"
    assert handoff_r.json()["outcome"]["entry"] is not None

    board = (
        await c.get("/api/v1/arena/tournaments/spring-2026/leaderboard", headers=alice)
    ).json()
    assert board["rows"][0]["agent"] == "alice-opt@1.0"
    assert board["rows"][0]["rank"] == 1
    assert pytest.approx(board["rows"][0]["score"], abs=1e-4) == 1.5

    matrix = (await c.get("/api/v1/arena/tournaments/spring-2026/matrix", headers=alice)).json()
    cell = matrix["rows"][0]["cells"]["qwen-h100"]
    assert cell["normalized_score"] == pytest.approx(1.5, abs=1e-4)

    conv = (
        await c.get("/api/v1/arena/tournaments/spring-2026/convergence", headers=alice)
    ).json()
    assert len(conv["series"]["alice-opt@1.0"]) == 1


@pytest.mark.asyncio
async def test_fresh_track_auto_init_and_pin_sync_evolution(stack):
    c, admin, alice, sup = stack["client"], stack["admin"], stack["alice"], stack["sup"]

    # Register two agents (one active, one later archived) and bypass smoke check as admin
    for ver in ("1.0", "2.0"):
        await c.post(
            "/api/v1/agents",
            headers=alice,
            json={"kind": "evo-agent", "version": ver, "contract": "1", "hosting": "external"},
        )
    await c.post(
        "/api/v1/arena/tournaments",
        headers=admin,
        json={"slug": "evo-open", "name": "Evo Open", "machine_pool": "arena-h100"},
    )
    await c.post("/api/v1/arena/tournaments/evo-open/open", headers=admin)
    await c.post(
        "/api/v1/arena/tournaments/evo-open/tracks",
        headers=admin,
        json={"track_slug": "qwen-h100"},
    )

    # Enroll v1.0, then enroll v2.0 (superseding v1.0!)
    r1 = await c.post(
        "/api/v1/arena/tournaments/evo-open/enrollments",
        headers=admin,
        json={"agent_kind": "evo-agent", "agent_version": "1.0", "skip_smoke_check": True},
    )
    assert r1.status_code == 201
    r2 = await c.post(
        "/api/v1/arena/tournaments/evo-open/enrollments",
        headers=admin,
        json={
            "agent_kind": "evo-agent",
            "agent_version": "2.0",
            "skip_smoke_check": True,
            "supersede_previous": True,
        },
    )
    assert r2.status_code == 201
    enr2_id = r2.json()["id"]

    # 1. Adopt fresh track qwen-fresh (no confirmed reference) with baseline_config -> initializing
    r = await c.post(
        "/api/v1/arena/tournaments/evo-open/tracks",
        headers=admin,
        json={"track_slug": "qwen-fresh", "baseline_config": stack["cfg_base"]},
    )
    assert r.status_code == 201, r.text
    slot_fresh = r.json()
    assert slot_fresh["status"] == "initializing"
    assert slot_fresh["init_submission_id"] is not None

    # Simulate baseline init finishing measurement -> auto-confirms reference & backfills ACTIVE
    with stack["factory"]() as s:
        sub = s.get(BaselineSubmission, slot_fresh["init_submission_id"])
        sub.status = BaselineSubmissionStatus.MEASURED.value
        s.add(
            BaselineMeasurement(
                submission_id=sub.id,
                track_id=sub.track_id,
                name=sub.name,
                served_model_name="qwen",
                engine="sglang",
                image="sglang:v1",
                gpu_type="H100",
                gpu_count=2,
                config_id=int(stack["cfg_base"]),
                benchmark_slug="bh-qwen-fresh",
                benchmark_config_hash="hash_fresh",
                target_metric=METRIC,
                metrics={METRIC: 120.0, "opencompass.gpqa": 0.65},
                objective_value=120.0,
                feasible=True,
                passed=True,
                is_baseline=True,
            )
        )
        s.commit()

    sup.tick()
    t_detail = (await c.get("/api/v1/arena/tournaments/evo-open", headers=admin)).json()
    fresh_after = next(x for x in t_detail["tracks"] if x["track_slug"] == "qwen-fresh")
    assert fresh_after["status"] == "active"
    assert fresh_after["pinned_reference_value"] == 120.0

    # Active-only backfill: v2.0 got a scheduled run on qwen-fresh, superseded v1.0 did NOT!
    runs = (
        await c.get("/api/v1/arena/tournaments/evo-open/runs?track=qwen-fresh", headers=admin)
    ).json()["items"]
    assert [r["enrollment_id"] for r in runs] == [enr2_id]

    # 2. Pin & Sync evolution on qwen-h100: seed completed run for v2.0 (150.0, gpqa=0.61)
    with stack["factory"]() as s:
        run_row = s.scalars(
            select(ArenaRun).where(
                ArenaRun.enrollment_id == enr2_id,
                ArenaRun.track_slot_id == next(
                    x["id"] for x in t_detail["tracks"] if x["track_slug"] == "qwen-h100"
                ),
            )
        ).first()
        run_row.status = ArenaRunStatus.COMPLETED.value
        run_row.raw_objective = 150.0
        run_row.normalized_score = 1.5
        run_row.feasible = True
        run_row.metrics = {"opencompass.gpqa": 0.61}
        s.commit()

    # Dry-run rejudge: raising quality floor 0.60 -> 0.65 re-judges without GPU rerun!
    with stack["factory"]() as s:
        tr = s.scalars(select(BaselineTrack).where(BaselineTrack.slug == "qwen-h100")).first()
        tr.quality_floors = {"gpqa": 0.65}
        s.commit()

    sync_url = "/api/v1/arena/tournaments/evo-open/tracks/qwen-h100/sync"
    dry = (await c.post(f"{sync_url}?dry_run=true", headers=admin)).json()
    assert dry["impact"] == "rejudge"
    assert dry["scheduled_reruns"] == 0

    applied = (await c.post(f"{sync_url}?dry_run=false", headers=admin)).json()
    assert applied["rejudged_runs"] == 1
    runs_after = (
        await c.get("/api/v1/arena/tournaments/evo-open/runs?track=qwen-h100", headers=admin)
    ).json()["items"]
    v2_run = next(r for r in runs_after if r["enrollment_id"] == enr2_id)
    assert v2_run["feasible"] is False
    assert v2_run["normalized_score"] == 1.0  # clamped!

    # Tournament-native edit-track dry-run preview (breaking SLO gate change)
    edit_dry = (
        await c.post(
            "/api/v1/arena/tournaments/evo-open/tracks/qwen-h100/edit-track?dry_run=true",
            headers=admin,
            json={"gate": {"ttft_ms": 200, "ttft_percentile": "p50", "min_request_output_tps": 30}},
        )
    ).json()
    assert edit_dry["impact"] == "breaking"

    # Breaking sync invalidates old runs & schedules rerun for active v2.0 only
    with stack["factory"]() as s:
        tr = s.scalars(select(BaselineTrack).where(BaselineTrack.slug == "qwen-h100")).first()
        tr.slo = {"ttft_ms": 200, "ttft_percentile": "p50", "min_request_output_tps": 30}
        s.commit()

    brk = (await c.post(f"{sync_url}?dry_run=false", headers=admin)).json()
    assert brk["impact"] == "breaking"
    assert brk["invalidated_runs"] >= 1
    assert brk["scheduled_reruns"] == 1  # only active v2.0

    # Preflight check on track slot
    pf = (
        await c.post("/api/v1/arena/tournaments/evo-open/tracks/qwen-h100/preflight", headers=admin)
    ).json()
    assert pf["homogeneous"] is True
    assert len(pf["machines"]) == 2


def test_combined_plugins_load_and_arena_migration_roundtrip(tmp_path):
    loaded = plugins.load(["hub", "pricing", "autoreport", "arena"])
    names = [p.name for p in loaded]
    assert names.index("hub") < names.index("arena")
    assert set(names) == {"hub", "pricing", "autoreport", "arena"}

    # Alembic arena_001 upgrade -> downgrade -> upgrade
    db_file = tmp_path / "arena_mig.db"
    url = f"sqlite:///{db_file}"
    cfg = Config()
    cfg.set_main_option("script_location", arena_plugin.migrations)
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    eng = create_engine(url)
    assert "arena_tournaments" in inspect(eng).get_table_names()
    assert "arena_runs" in inspect(eng).get_table_names()
    command.downgrade(cfg, "base")
    assert "arena_tournaments" not in inspect(eng).get_table_names()
    command.upgrade(cfg, "head")
    assert "arena_agent_checks" in inspect(eng).get_table_names()
    eng.dispose()
