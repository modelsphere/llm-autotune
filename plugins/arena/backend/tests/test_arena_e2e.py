"""End-to-end integration tests for the Arena plugin over Core + Hub."""

from __future__ import annotations

import asyncio
import itertools

import httpx
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from app import plugins
from app.control.orchestrator.supervisor import Supervisor
from app.control.recipe.legacy import from_fields
from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import Cluster, Job, Node, NodeState, Pool, User, UserRole, Workspace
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
    ArenaAgentCheck,
    ArenaBase,
    ArenaRun,
    ArenaRunStatus,
)
from autotune_arena.plugin import plugin as arena_plugin

_counter = itertools.count()
METRIC = "perf_guidellm_sweep.total_tpm_card_norm"


def _sweep_level(ttft):
    return {
        "perf_guidellm_sweep.reported_concurrency": 1,
        "perf_guidellm_sweep.c1.ttft_p50_ms": ttft,
        "perf_guidellm_sweep.c1.request_output_tps": 40.0,
    }


class _ScoringEvaluator(StubEvaluator):
    def __init__(self):
        super().__init__()
        self.refs: dict[str, float] = {}
        self.expected = {}
        self.next_val: float = 150.0
        self.ttft = 200.0
        self.gpqa = 0.65

    def start(self, endpoint_url, served_model_name, context) -> str:
        ref = f"eval-{len(self.refs)}"
        self.refs[ref] = self.next_val
        self.expected[ref] = context["extra_params"]
        return ref

    def poll(self, ref) -> EvalOutcome:
        return EvalOutcome(
            status=EvalStatus.PASSED,
            metrics={
                METRIC: self.refs[ref],
                # The smoke check has a different objective from the tournament.
                "perf_guidellm_sweep.output_tps": 20.0,
                "perf_guidellm_sweep.ttft_p50_ms": self.ttft,
                **_sweep_level(self.ttft),
                "perf_guidellm_sweep.request_output_tps": 40.0,
                "opencompass.gpqa": self.gpqa,
            },
            raw={
                "status": "done",
                "benchmark_id": self.expected[ref].get("expected_benchmark_id"),
                "benchmark_config_hash": self.expected[ref]["expected_benchmark_config_hash"],
            },
        )


def _build_app():
    from app.api import auth as auth_api
    from app.api import clusters as clusters_api
    from app.api import settings as settings_api
    from app.api import v1
    from app.api.v1 import configs as v1_configs
    from app.api.v1 import jobs as v1_jobs
    from app.api.v1 import llm_proxy as v1_llm_proxy
    from app.api.v1 import nodes as v1_nodes
    from app.api.v1 import pools as v1_pools
    from app.api.v1 import workspaces as v1_workspaces
    from autotune_hub import plugin as hub_plugin

    test_app = FastAPI()
    v1.install(test_app)
    test_app.include_router(auth_api.router, prefix="/api")
    test_app.include_router(settings_api.router, prefix="/api")
    test_app.include_router(clusters_api.router, prefix="/api/v1")
    test_app.include_router(v1_configs.router, prefix="/api/v1")
    test_app.include_router(v1_jobs.router, prefix="/api/v1")
    test_app.include_router(v1_workspaces.router, prefix="/api/v1")
    test_app.include_router(v1_llm_proxy.router, prefix="/api/v1")
    test_app.include_router(v1_pools.router, prefix="/api/v1")
    test_app.include_router(v1_nodes.router, prefix="/api/v1")
    plugins.mount(test_app, [hub_plugin, arena_plugin], "/api")
    return test_app, [hub_plugin, arena_plugin]


@pytest_asyncio.fixture
async def stack(monkeypatch, tmp_path):
    from app.workspaces import hosting

    host = FakeHost()
    monkeypatch.setattr(hosting, "kube_for", lambda *args: host)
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
        # Strict Cluster -> Pool -> Node hierarchy
        cl = Cluster(id=1, name="ssh-lab", driver="ssh_docker")
        s.add(cl)
        s.add(Cluster(id=2, name="arena-host", driver="k8s", namespace="ordinary"))
        s.flush()
        cpu_pool = Pool(id=1, name="mock-cpu-pool", cluster_id=cl.id, gpu_type="CPU")
        # The Hub receives a recipe for independent verification on this pool.
        pool = Pool(id=2, name="arena-h100", cluster_id=2, gpu_type="H100")
        s.add_all([cpu_pool, pool])
        s.flush()
        s.add(
            Node(
                id=1,
                name="mock-cpu",
                pool_id=cpu_pool.id,
                host="127.0.0.1",
                gpu_count=0,
                state=NodeState.AVAILABLE.value,
            )
        )
        s.add(
            Node(
                id=2,
                name="h100-1",
                pool_id=pool.id,
                host="10.0.0.1",
                gpu_count=8,
                state=NodeState.AVAILABLE.value,
            )
        )
        s.add(
            Node(
                id=3,
                name="h100-2",
                pool_id=pool.id,
                host="10.0.0.2",
                gpu_count=8,
                state=NodeState.AVAILABLE.value,
            )
        )
        s.flush()

        cfg_base = ledger_configs.record(
            s,
            from_fields(
                engine="sglang",
                image="sglang:v1",
                served_model_name="qwen",
                engine_args={"tp": 2, "mem-fraction-static": 0.85},
            ),
            model="Qwen/Qwen2.5-7B",
        )
        cfg_tuned = ledger_configs.record(
            s,
            from_fields(
                engine="sglang",
                image="sglang:v1",
                served_model_name="qwen",
                engine_args={"tp": 2, "mem-fraction-static": 0.92},
            ),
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
            pool_id=pool.id,
            images=[{"engine": "sglang", "image": "sglang:v1"}],
            slo={"ttft_ms": 500, "ttft_percentile": "p50", "min_request_output_tps": 20},
            benchmark_slug="bh-qwen-h100",
            benchmark_id=41,
            benchmark_managed=True,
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
            metrics={METRIC: 100.0, "gpqa.accuracy": 0.96},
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
            pool_id=pool.id,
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
            "app": test_app,
            "client": client,
            "factory": factory,
            "sup": sup,
            "kube": host,
            "eval": ev,
            "admin": {"Authorization": f"Bearer {admin_tok}"},
            "alice": {"Authorization": f"Bearer {alice_tok}"},
            "cfg_base": cfg_base_id,
            "cfg_tuned": cfg_tuned_id,
        }
    await async_eng.dispose()
    sync_eng.dispose()


def hosted(kind, version):
    return {
        "kind": kind,
        "version": version,
        "hosting": "hosted",
        "contract": "1",
        "image": "registry.test/agent@sha256:" + "a" * 64,
    }


ARENA_HOST = {
    "namespace": "arena-agents",
    "api_url": "https://agents.example.test/api/v1",
    "gateway_ip": "192.0.2.10",
    "cni_verified": True,
}


class FakeHost:
    def __init__(self):
        from pathlib import Path

        import yaml

        fixture = Path(__file__).resolve().parents[4] / "deploy/arena/network-policy.yaml"
        self.policies = list(yaml.safe_load_all(fixture.read_text()))
        self.objects = {}

    def list(self, resource):
        assert resource == "networkpolicies"
        return self.policies

    def apply(self, items):
        for i in items:
            self.objects[i["kind"].lower(), i["metadata"]["name"]] = i

    def delete(self, resource, name):
        self.objects.pop((resource, name), None)

    def get(self, resource, name):
        return self.objects.get((resource, name))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dual,final_ttft,final_gpqa",
    [(False, 200, 0.65), (True, 200, 0.65), (False, 820, 0.65), (False, 200, 0.55)],
    ids=["single", "dual", "final-misses-pinned-slo", "requalified-after-quality-change"],
)
async def test_smoke_check_enrollment_hosted_scoring_and_handoff(
    stack, monkeypatch, dual, final_ttft, final_gpqa,
):
    from app.workspaces import hosting

    kube = FakeHost()

    def isolated_kube(session, conf):
        assert conf["namespace"] == ARENA_HOST["namespace"]
        return kube

    monkeypatch.setattr(hosting, "kube_for", isolated_kube)

    def pod_token(wid, depth):
        secret = kube.objects["secret", f"agent-ws{wid}"]["stringData"]
        assert secret["token"] == secret["llm_api_key"]
        pod = kube.objects["statefulset", f"agent-ws{wid}"]["spec"]["template"]["spec"]
        env = {v["name"]: v.get("value") for v in pod["containers"][0]["env"]}
        assert env["DEPTH"] == str(depth)
        assert len(pod["containers"]) == (2 if dual else 1)
        if dual:
            sidecar = pod["containers"][1]
            assert sidecar["image"].endswith("b" * 64)
            assert sidecar["volumeMounts"][0]["subPath"] == "shared"
            assert not sidecar["env"]
        assert env["AUTOTUNE_API"] == ARENA_HOST["api_url"]
        assert env["LLM_BASE_URL"] == ARENA_HOST["api_url"] + "/llm-proxy"
        assert pod["hostAliases"][0]["ip"] == ARENA_HOST["gateway_ip"]
        assert pod["dnsPolicy"] == "None"
        assert not pod["automountServiceAccountToken"]
        return {"Authorization": "Bearer " + secret["token"]}

    c, admin, alice, sup = stack["client"], stack["admin"], stack["alice"], stack["sup"]

    from app.evaluation.llmbench import LLMBenchClient
    from app.workspaces.core import target_document

    def check_template(client, slug):
        assert slug == "autotune-quickstart-v1"
        return {
            "id": 11, "created_by_user_id": 7, "is_locked": True,
            "config_hash": "checked_hash", "group_tags": ["llm-autotune"],
        }

    monkeypatch.setattr(LLMBenchClient, "get_benchmark", check_template)
    monkeypatch.setattr(LLMBenchClient, "whoami", lambda self: {"id": 7})
    launched = []
    launch = sup.driver.launch

    def capture(spec):
        launched.append(spec)
        return launch(spec)

    monkeypatch.setattr(sup.driver, "launch", capture)
    r = await c.put(
        "/api/settings/categories/arena", headers=admin, json={"default_max_concurrent_runs": 7}
    )
    assert r.is_success

    setup = await c.put(
        "/api/v1/agents/hosting",
        json={"cluster": 2, "namespace": "test",
              "api_url": "http://test/api/v1", "arena": ARENA_HOST},
        headers=admin,
    )
    assert setup.is_success, setup.text
    for spec in (
        {"kind": "ext", "version": "1", "contract": "1", "hosting": "external"},
        {**hosted("tag", "1"), "image": "reg.test/agent:latest"},
    ):
        registered = await c.post("/api/v1/agents", headers=alice, json=spec)
        assert registered.status_code == 201, registered.text
        refused = await c.post(f"/api/v1/arena/agents/{spec['kind']}/1/check", headers=alice)
        assert refused.status_code == 422
    spec = {**hosted("alice-opt", "1.0"), "params": {"depth": {"default": 2, "max": 4}}}
    if dual:
        spec["schema_version"] = "2"
        spec["pod"] = {"containers": [
            {"name": "runtime", "image": spec.pop("image"),
             "env": {"AUTOTUNE_API": "{api}", "AUTOTUNE_WORKSPACE": "{workspace}",
                     "AUTOTUNE_TOKEN": "{token}", "LLM_BASE_URL": "{llm.base_url}",
                     "DEPTH": "{params.depth}"},
             "mounts": {"/work": "shared"}},
            {"name": "helper", "image": "registry.test/helper@sha256:" + "b" * 64,
             "mounts": {"/work": "shared"}},
        ]}
        r = await c.post("/api/v1/agents/import", headers=alice, json=spec)
    else:
        spec["env"] = {"DEPTH": "{params.depth}"}
        r = await c.post("/api/v1/agents", headers=alice, json=spec)
    assert r.status_code == 201, r.text

    registered = r.json()["registered"] if dual else r.json()
    images = {c["name"]: c["image"] for c in registered["pod"]["containers"]}

    # Admin creates and opens a Tournament, adopting qwen-h100
    r = await c.post(
        "/api/v1/arena/tournaments",
        headers=admin,
        json={
            "slug": "spring-2026",
            "name": "Spring 2026 Arena",
            "budget": {"max_gpus": 2, "wall_clock_hours": 1.0, "llm_tokens": 100000},
            "rules": {"hands_off": True, "hub_handoff": "approve"},
            **({"pool": "arena-h100", "nodes": ["h100-2"]} if dual else {}),
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["schedule"]["max_concurrent_runs"] == 7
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

    denied = await c.post(
        "/api/v1/arena/tournaments/spring-2026/enrollments",
        headers=admin,
        json={"agent_kind": "alice-opt", "agent_version": "1.0", "skip_smoke_check": True},
    )
    assert denied.status_code == 409
    check_path = "/api/v1/arena/agents/alice-opt/1.0/check"
    assert (await c.post(check_path, headers=alice)).status_code == 422
    check_path += "?tournament=spring-2026"
    r = await c.post(check_path, headers=alice)
    assert r.status_code == 202, r.text
    assert r.json()["tournament_slug"] == "spring-2026"
    assert (await c.post(check_path, headers=alice)).status_code == 429
    good = kube.policies
    for bad in ([], good[:1], [*good, {"spec": {}}]):
        kube.policies = bad
        sup.tick()
        with stack["factory"]() as s:
            chk = s.scalar(select(ArenaAgentCheck))
            assert chk.status == "queued" and not chk.workspace_id
        assert not kube.objects
    kube.policies = good
    for _ in range(3):
        sup.tick()
    with stack["factory"]() as s:
        chk = s.scalar(select(ArenaAgentCheck))
        assert chk.workspace_id, chk.error
        sm_ws = chk.workspace_id
        workspace = s.get(Workspace, sm_ws)
        assert workspace.agent["images"] == images
        assert workspace.agent["digest_map"] == registered["digest_map"]
        assert target_document(s, workspace)["benchmark"] == {
            "id": "autotune-quickstart-v1", "benchmark_hash": "checked_hash", "benchmark_id": 11,
        }
        assert workspace.grant["cards_per_node"] == 0
        assert workspace.grant["pool_id"] == 2
        if dual:
            assert workspace.grant["node_ids"] == [3]
        sm_config = workspace.search["start"]
        assert str(sm_config) != stack["cfg_base"]
    history_path = "/api/v1/arena/agents/alice-opt/1.0/checks"
    states_path = "/api/v1/arena/agents/checks"
    with stack["factory"]() as s:
        s.get(Workspace, sm_ws).status = "waiting"
        s.commit()
    history = (await c.get(history_path, headers=alice)).json()
    assert history["items"][0]["phase"] == "waitingForNode"
    states = (await c.get(states_path, headers=alice)).json()
    assert states["items"]["alice-opt@1.0"]["phase"] == "waitingForNode"
    with stack["factory"]() as s:
        s.get(Workspace, sm_ws).status = "running"
        s.commit()
    history = (await c.get(history_path, headers=alice)).json()
    assert history["items"][0]["phase"] == "waitingForAgent"
    sm_hdr = pod_token(sm_ws, 2)
    hb_r = await c.post(
        f"/api/v1/workspaces/{sm_ws}/agent/heartbeat",
        headers=sm_hdr,
        json={"doing": "testing"},
    )
    assert hb_r.status_code == 200
    assert "phase" not in (await c.get(history_path, headers=alice)).json()["items"][0]
    job_r = await c.post(
        f"/api/v1/workspaces/{sm_ws}/jobs",
        headers=sm_hdr,
        json={"config": sm_config},
    )
    assert job_r.status_code == 202
    for _ in range(5):
        sup.tick()
    res_items = (await c.get(f"/api/v1/workspaces/{sm_ws}/results", headers=sm_hdr)).json()["items"]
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
    assert (await c.get(f"/api/v1/workspaces/{sm_ws}", headers=sm_hdr)).status_code == 401
    for _ in range(3):
        sup.tick()

    checks = (await c.get("/api/v1/arena/agents/alice-opt/1.0/checks", headers=alice)).json()
    assert checks["verified"] is True
    assert checks["items"][0]["status"] == "passed"
    assert checks["items"][0]["tournament_slug"] == "spring-2026"
    assert launched
    for spec in launched:
        assert spec.machine.name == ("h100-2" if dual else "h100-1")
        assert spec.machine.cpu_only and spec.machine.gpu_count == 0
        assert not spec.gpu_indices and not spec.volumes
    from app.control.launch.clusters import K8sClusterSettings
    from app.control.launch.k8s import render_workload
    from app.control.launch.ssh_docker import render_docker_command

    docker = render_docker_command(launched[0])
    assert "--gpus" not in docker and "-v" not in docker
    deployment, service = render_workload(
        launched[0], K8sClusterSettings(k8s_workload_kind="deployment", k8s_in_cluster=True)
    )
    pod = deployment["spec"]["template"]["spec"]
    container = pod["containers"][0]
    assert service["spec"]["type"] == "ClusterIP"
    assert not pod["automountServiceAccountToken"]
    assert not container["volumeMounts"] and not pod["volumes"]
    assert "nvidia.com/gpu" not in container.get("resources", {}).get("limits", {})
    assert "FATAL: no model weights" not in str(container["args"])

    # Scheduling and pod credentials are controlled by the platform.
    enroll_url = "/api/v1/arena/tournaments/spring-2026/enrollments"
    ident = {"agent_kind": "alice-opt", "agent_version": "1.0"}
    for bad in ({"depth": 5}, {"depth": False}, {"undeclared": "x"}, None, []):
        invalid = await c.post(enroll_url, headers=alice, json={**ident, "params": bad})
        assert invalid.status_code == 422
    for bad in ({"byo_llm_endpoint_id": 1}, {"supersede_previous": "false"}):
        invalid = await c.post(enroll_url, headers=admin, json={**ident, **bad})
        assert invalid.status_code == 422
    statuses = await c.get("/api/v1/arena/agents/checks", headers=alice)
    assert statuses.json()["items"]["alice-opt@1.0"] == {"status": "passed", "verified": True}
    enr_r = await c.post(
        enroll_url,
        headers=alice,
        json={**ident, "params": {"depth": 3}},
    )
    assert enr_r.status_code == 201, enr_r.text
    assert enr_r.json()["scheduled_runs"] == 1
    export_url = f"{enroll_url}/{enr_r.json()['id']}/export"
    manifest = (await c.get(export_url, headers=alice)).json()
    assert manifest["values"] == {"depth": 3}
    assert manifest["params"]["depth"]["default"] == 2
    replay = await c.post("/api/v1/agents/import", headers=alice, json=manifest)
    assert replay.json()["agent"]["params"] == {"depth": 3}, replay.text
    kube.policies = []
    sup.tick()
    with stack["factory"]() as s:
        waiting = s.scalar(select(ArenaRun))
        assert not waiting.workspace_id and "isolated Arena hosting" in waiting.error
    kube.policies = good
    for _ in range(3):
        sup.tick()
    with stack["factory"]() as s:
        run = s.scalar(select(ArenaRun))
        assert run.workspace_id, run.error
        run_id, ws_id = run.id, run.workspace_id
    ws_hdr = pod_token(ws_id, 3)
    w = f"/api/v1/workspaces/{ws_id}"
    for url in [w + "/agent/token", w + "/deployments/1/exec", w + "/pause",
                w + "/messages", "/api/v1/configs/import", "/api/v1/workspaces"]:
        assert (await c.post(url, headers=ws_hdr, json={})).status_code == 403
    assert (await c.get(f"/api/v1/workspaces/{sm_ws}", headers=ws_hdr)).status_code == 403
    assert (await c.get(f"/api/v1/jobs/{job_r.json()['id']}", headers=ws_hdr)).status_code == 404
    assert (await c.get(f"/api/v1/configs/{sm_config}", headers=ws_hdr)).status_code == 404
    for suffix in ("/configs/check", "/jobs", "/deployments"):
        for patch in ({"files": {"/tmp/extra": "x"}}, {"changes": {"mem-fraction-static": 2}},
                      {"changes": {"env.EXTRA": "x"}}, {"image": "other:1"}):
            denied = await c.post(w + suffix, headers=ws_hdr,
                                  json={"config": {"from": stack["cfg_base"], **patch}})
            if suffix == "/configs/check" and denied.status_code == 200:
                assert denied.json()["ok"] is False
            else:
                assert denied.status_code in (403, 422), (suffix, denied.text)
    assert not (await c.get(w + "/jobs", headers=ws_hdr)).json()["items"]

    for hdr in [alice, admin]:
        other_form = await c.post(f"/api/v1/workspaces/+{ws_id}/pause", headers=hdr, json={})
        assert other_form.status_code == 403
        for action in ["agent/token", "agent/restart", "jobs", "messages", "pause"]:
            denied = await c.post(f"/api/v1/workspaces/{ws_id}/{action}", headers=hdr, json={})
            assert denied.status_code == 403, (action, denied.text)
    # Verify workspace is isolated and hands-off
    ws_info = (await c.get(f"/api/v1/workspaces/{ws_id}", headers=admin)).json()
    assert ws_info["isolated"] is True
    assert ws_info["hands_off"] is True
    assert ws_info["agent"]["images"] == images
    assert ws_info["agent"]["digest_map"] == registered["digest_map"]

    # Search finds 150. The independent final check measures 120 against a reference of 100.
    stack["eval"].next_val = 150.0
    job2 = await c.post(
        f"/api/v1/workspaces/{ws_id}/jobs",
        headers=ws_hdr,
        json={"config": {"from": stack["cfg_base"], "changes": {"mem-fraction-static": 0.92}}},
    )
    assert job2.status_code == 202, job2.text
    for _ in range(6):
        sup.tick()
    res_list = (await c.get(f"/api/v1/workspaces/{ws_id}/results", headers=ws_hdr)).json()["items"]
    tuned_res = next(x for x in res_list if x["config"]["id"] == stack["cfg_tuned"])
    assert tuned_res["feasible"]
    stack["eval"].next_val = 120.0
    stack["eval"].ttft = final_ttft
    stack["eval"].gpqa = final_gpqa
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
    tour = "/api/v1/arena/tournaments/spring-2026"
    enrollment = f"{enroll_url}/{enr_r.json()['id']}"
    if dual:
        # Core is stopping, then stopped with a verified measurement. The Arena
        # run still says running until the *following* supervisor tick.
        for expected in ("stopping", "stopped"):
            if expected == "stopped":
                sup.tick()
            with stack["factory"]() as s:
                assert s.get(Workspace, ws_id).status == expected
                assert s.get(ArenaRun, run_id).status == "running"
            cancel = await c.post(f"{tour}/runs/{run_id}/cancel", headers=alice)
            assert cancel.status_code == 409 and cancel.json()["error"]["code"] == "run_finishing"
            archive = await c.post(tour + "/archive", headers=admin)
            assert archive.status_code == 409
            assert archive.json()["error"]["code"] == "archive_pending"
        assert (await c.post(enrollment + "/withdraw", headers=alice)).is_success
    for _ in range(4):
        sup.tick()

    # Check harvested ArenaRun + Leaderboard + Matrix + Convergence + Handoff approval
    run_data = (
        await c.get(f"/api/v1/arena/tournaments/spring-2026/runs/{run_id}", headers=alice)
    ).json()
    assert run_data["status"] == "completed"
    if final_ttft > 500:
        # Keep independent evidence for a future rejudge, never promote an SLO miss.
        assert run_data["raw_objective"] == 120.0
        assert run_data["feasible"] is False
        assert run_data["judgement"]["status"] == "unqualified"
        assert run_data["judgement"]["checked"]["ttft_ms@p50"] == final_ttft
        assert run_data["hub_handoff_status"] == "skipped"
        tour = "/api/v1/arena/tournaments/spring-2026"
        denied = await c.post(f"{tour}/runs/{run_id}/approve-handoff", headers=admin)
        assert denied.status_code == 409
        board = (await c.get(f"{tour}/leaderboard", headers=alice)).json()
        assert board["rows"][0]["rank"] is None
        assert board["rows"][0]["tracks"]["qwen-h100"]["failures"]["ttft_ms@p50"]
        return
    if final_gpqa < 0.60:
        assert not run_data["feasible"] and run_data["hub_handoff_status"] == "skipped"
        with stack["factory"]() as s:
            tr = s.scalar(select(BaselineTrack).where(BaselineTrack.slug == "qwen-h100"))
            tr.quality_floors = {"gpqa": 0.50}
            s.commit()
        sup.tick()
        with stack["factory"]() as s:
            record = s.get(ArenaRun, run_id)
            assert record.feasible and record.hub_handoff_status == "pending_approval"
            assert record.pinned_revision_id != record.scoring_revision_id
            assert record.final_result_id == run_data["final_result_id"]
        attempts = f"/api/v1/arena/tournaments/spring-2026/runs/{run_id}"
        with stack["factory"].begin() as s:
            s.get(ArenaRun, run_id).final_result_id += 1
        stale = await c.post(attempts + "/approve-handoff", headers=admin)
        assert stale.status_code == 409
        with stack["factory"].begin() as s:
            s.get(ArenaRun, run_id).final_result_id = run_data["final_result_id"]
        handed = await c.post(attempts + "/approve-handoff", headers=admin)
        assert handed.is_success, handed.text
        with stack["factory"]() as s:
            source = s.get(BaselineSubmission, int(handed.json()["outcome"]["entry"])).source
            assert source["workspace"]["result"] == str(tuned_res["id"])
            assert source["workspace"]["track_revision"] == run_data["pinned_revision_id"]
            assert source["arena"]["scoring_revision"] == record.scoring_revision_id
        return
    assert run_data["feasible"] is True
    assert run_data["raw_objective"] == 120.0
    assert pytest.approx(run_data["normalized_score"], abs=1e-4) == 1.2
    assert run_data["hub_handoff_status"] == "pending_approval"
    assert run_data["final_job_id"] and run_data["final_result_id"]
    assert run_data["metrics"]["opencompass.gpqa"] == 0.65
    assert run_data["metrics"][METRIC] == 120.0
    attempts = f"/api/v1/arena/tournaments/spring-2026/runs/{run_id}"
    assert (await c.post(attempts + "/cancel", headers=alice)).status_code == 409
    # At .99 the reference (.96) itself misses. Keep the previous valid scoring pin.
    for floor, expected in ((0.99, True), (0.9, False), (0.6, True)):
        with stack["factory"]() as s:
            tr = s.scalar(select(BaselineTrack).where(BaselineTrack.slug == "qwen-h100"))
            tr.quality_floors = {"gpqa": floor}
            s.commit()
        sup.tick()
        with stack["factory"]() as s:
            record = s.get(ArenaRun, run_id)
            assert record.feasible is expected
            assert record.pinned_revision_id == run_data["pinned_revision_id"]
            assert record.metrics == run_data["metrics"]
            assert (record.scoring_revision_id != record.pinned_revision_id) == (floor == 0.9)
            assert record.final_result_id == run_data["final_result_id"]

    if dual:
        # A stale denominator must not be approved even when the stored verdict passed.
        with stack["factory"].begin() as s:
            s.get(ArenaRun, run_id).reference_value = 1.0
        refused = await c.post(attempts + "/approve-handoff", headers=admin)
        assert refused.status_code == 409 and "reference" in refused.text
        with stack["factory"].begin() as s:
            assert s.get(ArenaRun, run_id).hub_handoff_status == "pending_approval"
            s.get(ArenaRun, run_id).reference_value = run_data["reference_value"]

        # An incompatible destination must not consume the approval or enqueue
        # a recipe indefinitely. The same receipt works once routing is fixed.
        with stack["factory"].begin() as s:
            s.get(Pool, 2).cluster_id = 1
        rejected = await c.post(attempts + "/approve-handoff", headers=admin)
        assert rejected.status_code == 422 and "no compatible" in rejected.text
        with stack["factory"].begin() as s:
            assert s.get(ArenaRun, run_id).hub_handoff_status == "pending_approval"
            assert len(list(s.scalars(select(BaselineSubmission)))) == 1
            s.get(Pool, 2).cluster_id = 2

        # Failure after the Hub insert must leave no receipt and allow a retry.
        from autotune_arena import api

        original = api.handoff_to_track

        async def fail_after_insert(*args):
            await original(*args)
            raise ValueError("receipt unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(api, "handoff_to_track", fail_after_insert)
            failed = await c.post(attempts + "/approve-handoff", headers=admin)
            assert failed.status_code == 422
        with stack["factory"]() as s:
            assert s.get(ArenaRun, run_id).hub_handoff_status == "pending_approval"
            assert len(list(s.scalars(select(BaselineSubmission)))) == 1  # reference only

    approved = await asyncio.gather(*(
        c.post(attempts + "/approve-handoff", headers=admin) for _ in range(2)
    ))
    assert sorted(r.status_code for r in approved) == [200, 409]
    handoff_r = next(r for r in approved if r.is_success)
    assert handoff_r.json()["hub_handoff_status"] == "submitted"
    assert handoff_r.json()["outcome"]["entry"] is not None
    assert (await c.post(attempts + "/approve-handoff", headers=admin)).status_code == 409
    with stack["factory"]() as s:
        rows = list(s.scalars(select(BaselineSubmission).where(
            BaselineSubmission.is_baseline.is_(False))))
        assert len(rows) == 1 and rows[0].id == s.get(ArenaRun, run_id).hub_entry_id
        assert rows[0].source["arena"]["final_result_id"] == run_data["final_result_id"]

    # Withdrawal retains a proven score, but cannot start a retry or reopen a receipt.
    if dual:
        assert (await c.post(attempts + "/retry", headers=admin)).status_code == 409
        assert (await c.post(attempts + "/approve-handoff", headers=admin)).status_code == 409

    board = (await c.get("/api/v1/arena/tournaments/spring-2026/leaderboard", headers=alice)).json()
    assert board["rows"][0]["agent"] == "alice-opt@1.0"
    assert board["rows"][0]["status"] == ("withdrawn" if dual else "active")
    assert board["rows"][0]["rank"] == 1
    assert pytest.approx(board["rows"][0]["score"], abs=1e-4) == 1.2

    matrix = (await c.get("/api/v1/arena/tournaments/spring-2026/matrix", headers=alice)).json()
    cell = matrix["rows"][0]["cells"]["qwen-h100"]
    assert cell["normalized_score"] == pytest.approx(1.2, abs=1e-4)

    conv = (await c.get("/api/v1/arena/tournaments/spring-2026/convergence", headers=alice)).json()
    assert len(conv["series"]["alice-opt@1.0"]) == 1

    archived = await c.post(tour + "/archive", headers=admin)
    assert archived.is_success and archived.json()["status"] == "archived"
    for path, headers in [
        (enrollment + "/withdraw", alice), (enrollment + "/archive", alice),
        (enrollment + "/reinstate", alice), (enrollment + "/backfill", alice),
        (attempts + "/retry", admin), (attempts + "/cancel", admin),
        (attempts + "/approve-handoff", admin),
    ]:
        refusal = await c.post(path, headers=headers)
        assert refusal.status_code == 409
        assert refusal.json()["error"]["code"] == "tournament_archived"
    assert (await c.get(export_url, headers=alice)).is_success
    with stack["factory"].begin() as s:
        tr = s.scalar(select(BaselineTrack).where(BaselineTrack.slug == "qwen-h100"))
        tr.quality_floors = {"gpqa": 0.90}
    sup.tick()
    for path, expected in (("leaderboard", board), ("convergence", conv), ("matrix", matrix)):
        assert (await c.get(tour + "/" + path, headers=alice)).json() == expected


async def test_archive_cancels_only_unstarted_work_and_freezes_configuration(stack):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    base = "/api/v1/arena/tournaments"
    tour = base + "/final"
    slot = tour + "/tracks/qwen-h100"
    assert (await c.post(base, json={"slug": "final", "name": "Final"},
                        headers=admin)).is_success
    assert (await c.post(tour + "/tracks", headers=admin,
                        json={"track_slug": "qwen-h100"})).is_success
    assert (await c.post(tour + "/tracks", headers=admin, json={
        "track_slug": "qwen-fresh", "allow_uninitialized": True,
    })).is_success
    assert (await c.post("/api/v1/agents", headers=alice, json=hosted("demo", "1"))).is_success
    with stack["factory"].begin() as s:
        s.add(ArenaAgentCheck(agent_kind="demo", agent_version="1", status="passed"))
    entrant = {"agent_kind": "demo", "agent_version": "1"}
    # A check can be reused across tournaments. It must not bypass the opening date.
    refused = await c.post(tour + "/enrollments", headers=alice, json=entrant)
    assert refused.status_code == 409 and "draft" in refused.json()["error"]["message"]
    assert (await c.get(tour + "/runs", headers=admin)).json()["items"] == []
    assert (await c.post(tour + "/open", headers=admin)).is_success
    enr = await c.post(tour + "/enrollments", headers=alice, json=entrant)
    assert enr.json()["scheduled_runs"] == 1
    entry = f"{tour}/enrollments/{enr.json()['id']}"
    for action, state, backfill in (("pause", "paused", 200), ("close", "closed", 409)):
        assert (await c.post(tour + "/" + action, headers=admin)).is_success
        refused = await c.post(tour + "/enrollments", headers=alice, json=entrant)
        assert refused.status_code == 409 and state in refused.json()["error"]["message"]
        assert (await c.post(entry + "/backfill", headers=alice)).status_code == backfill
        stack["sup"].tick()
        pending, = (await c.get(tour + "/runs", headers=alice)).json()["items"]
        assert pending["status"] == "scheduled" and not pending["workspace_id"]
        assert state in pending["error"]
    assert (await c.post(tour + "/open", headers=admin)).is_success
    plan = (await c.post(tour + "/scoring/preview", headers=admin, json={})).json()
    response = await c.post(tour + "/archive", headers=admin)
    assert response.is_success and response.json()["status"] == "archived"
    assert {slot["track_slug"]: slot["status"] for slot in response.json()["tracks"]} == {
        "qwen-h100": "active", "qwen-fresh": "retired",
    }
    for method, path, data in [
        ("POST", "/open", {}), ("POST", "/pause", {}), ("POST", "/close", {}),
        ("POST", "/enrollments", entrant), ("PATCH", "", {"budget": {"llm_tokens": 1}}),
        ("POST", "/scoring/apply", {"preview_id": plan["preview_id"]}),
        ("POST", "/tracks", {"create_track": {}}),
        ("POST", "/tracks", {"track_slug": "qwen-h100"}),
        ("PATCH", "/tracks/qwen-h100", {"status": "paused"}),
        ("POST", "/tracks/qwen-h100/sync?dry_run=false", {}),
        ("POST", "/tracks/qwen-h100/edit-track?dry_run=false", {}),
    ]:
        refusal = await c.request(method, tour + path, headers=admin, json=data)
        assert refusal.status_code == 409, (path, refusal.text)
        assert refusal.json()["error"]["code"] == "tournament_archived"
    assert (await c.post(slot + "/sync", headers=admin)).is_success
    stack["sup"].tick()
    runs = (await c.get(tour + "/runs", headers=alice)).json()["items"]
    assert len(runs) == 1 and runs[0]["status"] == "cancelled"
    assert not runs[0]["workspace_id"] and runs[0]["finished_at"]
    assert (await c.get(tour, headers=admin)).json() == response.json()


async def test_archive_serializes_with_last_enrollment(stack):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    base = "/api/v1/arena/tournaments"
    tour = base + "/last"
    assert (await c.post(base, json={"slug": "last", "name": "Last"}, headers=admin)).is_success
    assert (await c.post(tour + "/open", headers=admin)).is_success
    assert (await c.post("/api/v1/agents", headers=alice, json=hosted("demo", "1"))).is_success
    with stack["factory"].begin() as s:
        s.add(ArenaAgentCheck(agent_kind="demo", agent_version="1", status="passed"))
    archived, enrollment = await asyncio.gather(
        c.post(tour + "/archive", headers=admin),
        c.post(tour + "/enrollments", headers=alice,
               json={"agent_kind": "demo", "agent_version": "1"}),
    )
    assert archived.is_success
    assert enrollment.status_code in (201, 409)
    # Either the last entrant was already included or the frozen event refused it.
    count = int(enrollment.status_code == 201)
    assert archived.json()["enrollment_count"] == count
    assert (await c.get(tour, headers=admin)).json()["enrollment_count"] == count


@pytest.mark.asyncio
async def test_fresh_track_auto_init_and_pin_sync_evolution(stack):
    c, admin, alice, sup = stack["client"], stack["admin"], stack["alice"], stack["sup"]

    # Seed verified versions to focus this test on evolution.
    for ver in ("1.0", "2.0"):
        await c.post(
            "/api/v1/agents",
            headers=alice,
            json=hosted("evo-agent", ver),
        )
        with stack["factory"]() as s:
            s.add(ArenaAgentCheck(agent_kind="evo-agent", agent_version=ver, status="passed"))
            s.commit()
    await c.post(
        "/api/v1/arena/tournaments",
        headers=admin,
        json={"slug": "evo-open", "name": "Evo Open", "pool": "arena-h100"},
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
        json={"agent_kind": "evo-agent", "agent_version": "1.0"},
    )
    assert r1.status_code == 201
    r2 = await c.post(
        "/api/v1/arena/tournaments/evo-open/enrollments",
        headers=admin,
        json={
            "agent_kind": "evo-agent",
            "agent_version": "2.0",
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
                ArenaRun.track_slot_id
                == next(x["id"] for x in t_detail["tracks"] if x["track_slug"] == "qwen-h100"),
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

    applied = (await c.post(f"{sync_url}?dry_run=false", headers=admin,
                            params={"dry_run":"false", "preview_id":dry["preview_id"]})).json()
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
    assert edit_dry["affected_runs"] >= 1

    # Breaking sync needs fresh evidence before the old board can be archived.
    with stack["factory"]() as s:
        tr = s.scalars(select(BaselineTrack).where(BaselineTrack.slug == "qwen-h100")).first()
        tr.slo = {"ttft_ms": 200, "ttft_percentile": "p50", "min_request_output_tps": 30}
        s.commit()

    blocked = (await c.post(sync_url, headers=admin)).json()
    assert blocked["reference_required"]
    assert (await c.post(sync_url, headers=admin, params={
        "dry_run": False, "preview_id": blocked["preview_id"],
    })).status_code == 409
    with stack["factory"]() as s:
        _fresh_reference(s, s.get(BaselineTrack, blocked["track_id"]))
        s.commit()
    brk = await _switch(c, admin, sync_url)
    assert brk["impact"] == "breaking"
    assert brk["invalidated_runs"] == 0
    assert v2_run["id"] in brk["retain_ids"]
    assert brk["scheduled_reruns"] == 1  # only active v2.0

    # Preflight check on track slot
    pf = (
        await c.post("/api/v1/arena/tournaments/evo-open/tracks/qwen-h100/preflight", headers=admin)
    ).json()
    assert pf["homogeneous"] is True
    assert len(pf["nodes"]) == 2

    # Child narrowing on TrackSlot: pinning to a node inside the parent pool succeeds,
    # while pinning a node from a different pool is rejected (422).
    narrow_bad = await c.patch(
        "/api/v1/arena/tournaments/evo-open/tracks/qwen-h100",
        headers=admin,
        json={"nodes": ["mock-cpu"]},
    )
    assert narrow_bad.status_code == 422

    narrow_ok = await c.patch(
        "/api/v1/arena/tournaments/evo-open/tracks/qwen-h100",
        headers=admin,
        json={"nodes": ["h100-1"]},
    )
    assert narrow_ok.status_code == 200, narrow_ok.text
    assert narrow_ok.json()["pinned_node_names"] == ["h100-1"]

    # Withdraw and reinstate enrollment (reversible)
    wd = await c.post(
        f"/api/v1/arena/tournaments/evo-open/enrollments/{enr2_id}/withdraw",
        headers=admin,
    )
    assert wd.status_code == 200, wd.text
    assert wd.json()["status"] == "withdrawn"

    board_wd = (await c.get("/api/v1/arena/tournaments/evo-open/leaderboard", headers=admin)).json()
    row_wd = next(r for r in board_wd["rows"] if r["enrollment_id"] == enr2_id)
    assert row_wd["status"] == "withdrawn"
    assert row_wd["rank"] is None

    ri = await c.post(
        f"/api/v1/arena/tournaments/evo-open/enrollments/{enr2_id}/reinstate",
        headers=admin,
    )
    assert ri.status_code == 200, ri.text
    assert ri.json()["status"] == "active"
    assert ri.json()["scheduled_runs"] >= 1

    url = "/api/v1/arena/tournaments/evo-open"
    enrollment = f"{url}/enrollments/{enr2_id}"
    assert (await c.post(enrollment + "/withdraw", headers=admin)).is_success
    assert (await c.post(enrollment + "/backfill", headers=admin)).status_code == 409
    assert (await c.post(url + "/close", headers=admin)).is_success
    assert (await c.post(enrollment + "/reinstate", headers=admin)).status_code == 409


@pytest.mark.asyncio
async def test_tournament_llm_labels_follow_hosting_and_fixed_overrides(stack):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    url = "/api/v1/arena/tournaments"
    hosting = "/api/settings/categories/agent_hosting"
    created = await c.post(url, headers=admin, json={"slug": "labels", "name": "LLM"})
    assert created.json()["hosting_endpoint"] is None
    names = []
    for name in ("shared", "selected"):
        row = await c.post(
            "/api/llm-endpoints", headers=admin,
            json={"name": name, "model": name + "-model", "base_url": "https://example.invalid"},
        )
        assert row.is_success, row.text
        names.append({k: row.json()[k] for k in ("id", "name", "model")})
    shared, selected = names
    assert (await c.put(hosting, headers=admin, json={"llm_endpoint": shared["id"]})).is_success
    inventory = (await c.get("/api/llm-endpoints", headers=admin)).json()
    assert [ep["id"] for ep in inventory if "agent_hosting" in ep["used_by"]] == [shared["id"]]
    url += "/labels"
    data = (await c.get(url, headers=alice)).json()
    assert data["hosting_endpoint"] == shared
    assert data["fixed_endpoint"] is None and data["budget"]["llm_endpoint_id"] is None
    for ep_id, status in ((9999, 422), (selected["id"], 200)):
        result = await c.patch(
            url, headers=admin, json={"budget": {"llm_endpoint_id": ep_id}}
        )
        assert result.status_code == status
    assert (await c.put(hosting, headers=admin, json={"clear_llm_endpoint": True})).is_success
    data = (await c.get(url, headers=alice)).json()
    assert data["hosting_endpoint"] is None and data["fixed_endpoint"] == selected


@pytest.mark.asyncio
async def test_registry_quota_for_product_users(stack):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    url = "/api/v1/agents"
    limits = "/api/settings/categories/agent_hosting"
    settings = {"max_agent_kinds_per_user": 1, "max_versions_per_kind": 2}
    assert (await c.put(limits, headers=admin, json=settings)).is_success
    for name in ("admin-one", "admin-two"):
        assert (await c.post(url, headers=admin, json=hosted(name, "1"))).is_success
    assert (await c.post(url, headers=alice, json=hosted("opt", "1"))).is_success
    mine = (await c.get(url, headers=alice, params={"mine": True})).json()
    assert [item["kind"] for item in mine["items"]] == ["opt"]
    assert mine["registration"] == {**settings, "enabled": True, "versions_by_kind": {"opt": 1}}
    assert (await c.post(url, headers=alice, json=hosted("extra", "1"))).status_code == 429
    assert (await c.post(url, headers=alice, json=hosted("opt", "2"))).is_success
    assert (await c.post(url, headers=alice, json=hosted("opt", "3"))).status_code == 429
    exported = (await c.get(url + "/opt/2/export", headers=alice)).json()
    assert (await c.post(url + "/import", headers=alice, json=exported)).is_success
    exported["version"] = "3"
    assert (await c.post(url + "/import", headers=alice, json=exported)).status_code == 429
    visible = await c.get(url + "?mine=true&status=archived", headers=alice)
    assert visible.json()["items"] == []
    assert visible.json()["registration"]["versions_by_kind"] == {"opt": 2}
    disabled = await c.put(limits, headers=admin, json={"allow_self_service_registration": False})
    assert disabled.is_success
    assert not (await c.get(url + "?mine=true", headers=alice)).json()["registration"]["enabled"]
    assert (await c.post(url + "/import", headers=alice, json=exported)).status_code == 403
    assert (await c.post(url, headers=admin, json=hosted("opt", "3"))).is_success


@pytest.mark.asyncio
async def test_limited_signup_and_ownership(stack, monkeypatch):
    from app.core import apikeys
    from app.core.config import get_settings
    from app.db.models import ApiKey

    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    monkeypatch.setattr(get_settings(), "contestant_signup", True)
    monkeypatch.setattr(get_settings(), "allow_signup", True)
    signup = await c.post(
        "/api/auth/register", json={"username": "limited", "password": "test-pass"}
    )
    assert signup.status_code == 200, signup.text
    jwt = {"Authorization": "Bearer " + signup.json()["access_token"]}
    user = (await c.get("/api/auth/me", headers=jwt)).json()
    assert user["role"] == "contestant"
    key, prefix, digest = apikeys.mint()
    with stack["factory"]() as s:
        s.add(ApiKey(name="legacy", prefix=prefix, key_hash=digest, owner_id=user["id"]))
        s.commit()
    for hdr in (jwt, {"X-API-Key": key}):
        for url in ("workspaces", "jobs", "arena/tournaments"):
            assert (await c.post("/api/v1/" + url, headers=hdr, json={})).status_code == 403
        assert (await c.get("/api/v1/pools", headers=hdr)).status_code == 403
        assert (await c.get("/api/v1/arena/tournaments", headers=hdr)).status_code == 200
    limits = await c.put(
        "/api/settings/categories/agent_hosting",
        headers=admin,
        json={"max_agent_kinds_per_user": 1, "max_versions_per_kind": 1},
    )
    assert limits.status_code == 200, limits.text
    spec = hosted("limited-agent", "1")
    url = "/api/v1/agents"
    for change in ({"image": "image:latest"}, {"hosting": "external"}):
        assert (await c.post(url, headers=jwt, json={**spec, **change})).status_code == 422
    for _ in range(2):
        created = await c.post(url, headers=jwt, json=spec)
        assert created.status_code == 201, created.text
    for change in ({"version": "2"}, {"kind": "other"}):
        assert (await c.post(url, headers=jwt, json={**spec, **change})).status_code == 429
    assert (await c.post(url, headers=alice, json=hosted("alice-opt", "1"))).status_code == 201
    assert len((await c.get(url, headers=jwt)).json()["items"]) == 1
    mine = (await c.get(url + "?mine=true", headers=jwt)).json()
    assert mine["registration"]["versions_by_kind"] == {"limited-agent": 1}
    check_path = "/api/v1/arena/agents/limited-agent/1/check"
    assert (await c.post(check_path, headers=alice)).status_code == 403
    assert (await c.get(check_path + "s", headers=alice)).status_code == 403
    tournaments = "/api/v1/arena/tournaments"
    created = await c.post(tournaments, headers=admin, json={"slug": "cpu-test", "name": "Check"})
    assert created.is_success
    check_path += "?tournament=cpu-test"
    assert (await c.post(check_path, headers=jwt)).status_code == 409
    assert (await c.post(tournaments + "/cpu-test/open", headers=admin)).is_success
    assert (await c.post(check_path, headers=jwt)).status_code == 422
    assert (await c.patch(
        tournaments + "/cpu-test", headers=admin, json={"pool": "arena-h100"}
    )).is_success
    assert (await c.post(check_path, headers=jwt)).status_code == 202


@pytest.mark.asyncio
async def test_manual_pin_blocks_overwritten_benchmark_and_preserves_running_workspace(
    stack, monkeypatch
):
    c, admin, alice, sup = stack["client"], stack["admin"], stack["alice"], stack["sup"]
    base = "/api/v1/arena/tournaments"
    setup = await c.put(
        "/api/v1/agents/hosting",
        json={"cluster": 2, "api_url": "http://test/api/v1", "arena": ARENA_HOST},
        headers=admin,
    )
    assert setup.is_success
    tour = base + "/manual"
    slot = tour + "/tracks/qwen-h100"
    assert (await c.post("/api/v1/agents", headers=alice, json=hosted("demo", "1"))).is_success
    await c.post(
        base,
        headers=admin,
        json={
            "slug": "manual",
            "name": "Manual",
            "pool": "arena-h100",
            "pin_sync_policy": "manual",
            "budget": {"max_gpus": 2},
        },
    )
    added = await c.post(tour + "/tracks", headers=admin, json={"track_slug": "qwen-h100"})
    assert added.status_code == 201, added.text
    assert added.json()["target_revision"] == 1
    incompatible = await c.patch(tour, headers=admin, json={"nodes": ["h100-2"]})
    assert incompatible.is_success
    refused = await c.patch(slot, headers=admin, json={"nodes": ["h100-1"]})
    assert refused.status_code == 422
    await c.post(tour + "/open", headers=admin)
    with stack["factory"]() as s:
        s.add(ArenaAgentCheck(agent_kind="demo", agent_version="1", status="passed"))
        tr = s.scalar(select(BaselineTrack).where(BaselineTrack.slug == "qwen-h100"))
        tr.benchmark_config_hash = "hash_new"
        s.commit()
    enr = await c.post(
        tour + "/enrollments", headers=alice, json={"agent_kind": "demo", "agent_version": "1"}
    )
    assert enr.status_code == 201, enr.text
    sup.tick()
    with stack["factory"]() as s:
        run = s.scalar(select(ArenaRun))
        assert run.status == "scheduled" and not run.workspace_id and "Sync required" in run.error
    detail = (await c.get(tour, headers=admin)).json()
    assert detail["tracks"][0]["sync_required"]
    refused = await c.post(slot + "/sync?dry_run=false", headers=admin)
    assert refused.status_code == 409, refused.text
    with stack["factory"]() as s:
        tr = s.scalar(select(BaselineTrack).where(BaselineTrack.slug == "qwen-h100"))
        tr.benchmark_config_hash = "hash_v1"
        tr.quality_floors = {"gpqa": 0.95}
        s.commit()
    sup.tick()
    with stack["factory"]() as s:
        run = s.scalar(select(ArenaRun))
        assert run.workspace_id, run.error
        wid = run.workspace_id
        running_id = run.id
        ws = s.get(Workspace, wid)
        assert ws.target_revision == added.json()["target_revision"]
        assert ws.track_revision_id == added.json()["pinned_revision_id"]
        assert run.evidence["target_revision"] == ws.target_revision
        assert ws.target_id == added.json()["target_id"]
        tr = s.scalar(select(BaselineTrack).where(BaselineTrack.slug == "qwen-h100"))
        tr.slo = {**tr.slo, "ttft_ms": 30}
        s.flush()
        _fresh_reference(s, tr)
        s.commit()
    retry = await c.post(tour + f"/runs/{running_id}/retry", headers=admin)
    assert retry.status_code == 409, retry.text
    preview = (await c.post(slot + "/sync", headers=admin)).json()
    budget_change = await c.patch(tour, json={"budget": {"llm_tokens": 5000}}, headers=admin)
    assert budget_change.is_success, budget_change.text
    stale = await c.post(slot + "/sync", headers=admin, params={
        "dry_run": False, "preview_id": preview["preview_id"],
    })
    assert stale.status_code == 409
    changed = await _switch(c, admin, slot + "/sync")
    assert changed["scheduled_reruns"] == 1
    with stack["factory"]() as s:
        assert s.get(Workspace, wid).status not in ("stopping", "stopped")
        assert [r.status for r in s.scalars(select(ArenaRun).order_by(ArenaRun.id))] == [
            "running", "scheduled",
        ]
        assert s.get(Workspace, wid).track_revision_id == added.json()["pinned_revision_id"]
        current_id = s.scalar(select(ArenaRun.id).where(ArenaRun.status == "scheduled"))

    # The archived run is still working. It cannot block retries for a different revision.
    assert (await c.post(tour + f"/runs/{current_id}/cancel", headers=admin)).is_success
    retry = await c.post(tour + f"/runs/{current_id}/retry", headers=admin)
    assert retry.status_code == 201, retry.text
    assert retry.json()["pinned_revision_id"] == changed["to_revision"]

    with stack["factory"]() as s:
        # The result arrives after the switch. It belongs to the archived board,
        # even if the old and new benchmark happen to share the same short hash.
        from autotune_arena import controller
        from autotune_arena.models import ArenaTournament

        old = s.get(ArenaRun, running_id)
        tournament = s.get(ArenaTournament, old.tournament_id)
        tournament.status = "paused"
        s.get(Workspace, wid).status = "stopped"
        monkeypatch.setattr(controller, "workspace_summary", lambda *args: {})
        monkeypatch.setattr(controller, "workspace_final_measurement", lambda *args: {
            "benchmark_hash": old.pinned_benchmark_hash, "value": 150,
            "metrics": {METRIC: 150.0, "gpqa.accuracy": .98, **_sweep_level(200)}, "cards": 2,
            "config_id": stack["cfg_tuned"], "job_id": 801, "result_id": 812,
        })
        controller._reconcile_runs(s)
        assert old.status == "completed" and old.feasible and old.final_result_id == 812
        assert old.reference_value == 100 and old.normalized_score == 1.5
        assert old.scoring_revision_id == added.json()["pinned_revision_id"]
        assert old.hub_handoff_status == "skipped"
        from autotune_arena.api import _standings

        assert all(r["completed_tracks"] == 0 for r in _standings(s, tournament)["rows"])
        assert not (s.get(Workspace, wid).grant.get("llm") or {}).get("tokens")
        current_id = s.scalar(select(ArenaRun.id).where(ArenaRun.status == "scheduled"))
        s.commit()

    # A late, archived success must not appear in the new series or be retried as a new run.
    conv = await c.get(tour + "/convergence", headers=alice)
    assert conv.json()["series"] == {}
    assert (await c.post(tour + f"/runs/{current_id}/cancel", headers=admin)).is_success
    stale_retry = await c.post(tour + f"/runs/{running_id}/retry", headers=admin)
    assert stale_retry.status_code == 409
    # A withdrawn agent must not launch the replacement run on the next tick.
    assert (await c.post(tour + f"/runs/{current_id}/retry", headers=admin)).status_code == 201
    withdrawal = await c.post(tour + f"/enrollments/{enr.json()['id']}/withdraw", headers=alice)
    assert withdrawal.is_success, withdrawal.text
    with stack["factory"]() as s:
        s.scalar(select(ArenaTournament)).status = "open"
        controller._reconcile_runs(s)
        remaining = list(s.scalars(select(ArenaRun).where(ArenaRun.id != running_id)))
        assert all(r.status == "cancelled" and r.workspace_id is None for r in remaining)
        assert s.get(ArenaRun, running_id).status == "completed"


def _fresh_reference(s, track, value=110.0):
    old = s.scalar(select(BaselineMeasurement).where(BaselineMeasurement.track_id == track.id))
    m = BaselineMeasurement(
        submission_id=old.submission_id,
        track_id=track.id,
        name="confirmed",
        served_model_name="qwen",
        engine="sglang",
        image="sglang:v1",
        gpu_type="H100",
        gpu_count=2,
        config_id=old.config_id,
        config_hash=old.config_hash,
        benchmark_slug=track.benchmark_slug,
        benchmark_config_hash=track.benchmark_config_hash,
        target_metric=METRIC,
        metrics={METRIC: value, "gpqa.accuracy": 0.96},
        objective_value=value,
        passed=True,
        feasible=True,
        is_baseline=True,
        source={
            "measurement_batch": track.measurement_batch,
            "track_revision": track.current_revision_id,
        },
    )
    s.add(m)
    s.flush()
    track.reference = {"measurement_id": m.id, "submission_id": m.submission_id}
    s.flush()


async def _switch(c, admin, url, **options):
    dry = await c.post(url, headers=admin, params=options)
    assert dry.status_code == 200, dry.text
    plan = dry.json()
    applied = await c.post(url, headers=admin, params={
        **options, "dry_run": False, "preview_id": plan["preview_id"],
    })
    assert applied.status_code == 200, applied.text
    actual = applied.json()
    for key in ("from_revision", "to_revision", "impact", "rejudge_ids", "retain_ids",
                "restore_ids", "reassign_ids", "missing_evidence_ids", "remeasure_config_ids",
                "retune_enrollment_ids", "scheduled_reruns"):
        assert actual[key] == plan[key], key
    assert actual["rejudged_runs"] == len(plan["rejudge_ids"])
    assert actual["invalidated_runs"] == 0  # Breaking changes keep the previous board.
    return actual


def test_combined_plugins_load_and_arena_migration_roundtrip(tmp_path):
    loaded = plugins.load(["hub", "pricing", "autoreport", "arena"])
    names = [p.name for p in loaded]
    assert names.index("hub") < names.index("arena")
    assert set(names) == {"hub", "pricing", "autoreport", "arena"}

    # Verify both the evidence and the target pins survive a fresh upgrade.
    db_file = tmp_path / "arena_mig.db"
    url = f"sqlite:///{db_file}"
    cfg = Config()
    cfg.set_main_option("script_location", arena_plugin.migrations)
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    eng = create_engine(url)
    insp = inspect(eng)
    assert "arena_tournaments" in insp.get_table_names()
    assert "arena_runs" in insp.get_table_names()
    assert {"final_job_id", "final_result_id"} <= {
        c["name"] for c in insp.get_columns("arena_runs")
    }
    assert {"target_id", "target_revision"} <= {
        c["name"] for c in insp.get_columns("arena_track_slots")
    }
    t_cols = {col["name"] for col in insp.get_columns("arena_tournaments")}
    assert {"pool_id", "pinned_node_ids"} <= t_cols
    command.downgrade(cfg, "base")
    assert "arena_tournaments" not in inspect(eng).get_table_names()
    command.upgrade(cfg, "head")
    assert "tournament_slug" in {
        column["name"] for column in inspect(eng).get_columns("arena_agent_checks")
    }
    eng.dispose()


def test_arena_compares_frozen_protocol_against_the_scoring_revision(stack):
    from autotune_hub.public import rank, rank_rules

    from autotune_arena import scoring, sync
    from autotune_arena.models import ArenaEnrollment, ArenaTournament, ArenaTrackSlot

    def reports(value, **params):
        return [{
            "module": "bfcl_v4", "module_name": "bfcl_v4",
            "params": {"task_set": "tools", "cases_per_category": 50,
                       "case_selection": "head", **params},
            "measurement": {"version": 1, "points": [{
                "id": "c2", "axes": {"case_concurrency": 2}, "phase": "measure",
                "status": "completed", "readings": [
                    {"id": "accuracy", "value": .9},
                    {"id": "total_token_rate", "value": value},
                ],
            }]},
        }]

    with stack["factory"]() as s:
        track = s.scalar(select(BaselineTrack).filter_by(slug="qwen-h100"))
        initial = s.get(BaselineMeasurement, track.reference["measurement_id"])
        track.slo, track.quality_floors = {}, {}
        track.benchmark_snapshot = {
            "measurement_only": True, "modules": [{"module_name": "bfcl_v4", "params": {}}],
        }
        track.ranking_metric = "bfcl_v4/total_token_rate"
        s.flush()

        def measurement(value, **params):
            m = BaselineMeasurement(
                source={"measurement_batch": track.measurement_batch},
                submission_id=initial.submission_id, track_id=track.id, served_model_name="qwen",
                benchmark_slug=track.benchmark_slug, config_id=initial.config_id,
                benchmark_config_hash=track.benchmark_config_hash,
                target_metric=track.ranking_metric,
                module_reports=reports(value, **params), passed=True, feasible=True,
            )
            s.add(m)
            s.flush()
            s.refresh(m)
            return m

        fixed = measurement(100, concurrency=2)
        grid = measurement(100, concurrency_grid=[2, 4])
        candidate = measurement(150, concurrency=2)
        track.reference = {"measurement_id": fixed.id}
        snap, rev, ref = sync.live_track_snapshot(s, track)
        t = ArenaTournament(slug="protocol", name="Protocol", status="open")
        s.add(t)
        s.flush()
        slot = ArenaTrackSlot(
            tournament_id=t.id, track_id=track.id, track_slug=track.slug, pinned_snapshot=snap,
            pinned_revision_id=rev, pinned_start_config_id=initial.config_id,
            pinned_reference_measurement_id=fixed.id, pinned_reference_value=ref["objective_value"],
        )
        e = ArenaEnrollment(tournament_id=t.id, agent_kind="demo", agent_version="1")
        s.add_all([slot, e])
        s.flush()
        run = sync.schedule_backfill_for_slot(s, t, slot)[0]
        run.status, run.raw_objective = "completed", 150
        run.evidence = {"reports": candidate.module_reports}
        run.hub_handoff_status = "pending_approval"

        # A late result still uses its slot's reference, not the Hub's live reference.
        track.reference = {"measurement_id": grid.id}
        run.reference_value = 1  # Stale scheduling value must not override the scoring pin.
        s.flush()
        run.feasible = sync.judge(run, slot, compare=sync.slot_comparison(s, slot))
        assert run.feasible and run.judgement["comparison"]["gain"] == .5
        assert run.reference_value == slot.pinned_reference_value == 100
        cell = scoring.rank_tournament(t, [slot], [e], [run])["rows"][0]["tracks"][track.slug]
        assert cell["ratio"] == 1.5
        s.flush()
        hub = next(r for r in rank([grid, candidate], **rank_rules(track))
                   if r["measurement_id"] == candidate.id)["comparison"]
        assert hub["ratio"] is None and "concurrency grid" in hub["reason"]
        assert sync.preview_sync(s, t, slot, track)["missing_evidence_ids"] == [run.id]
        sync.apply_sync(s, t, slot, track)
        assert not run.feasible and run.hub_handoff_status == "skipped"
        assert run.judgement["status"] == "incomparable"
        assert run.judgement["comparison"] == {k: hub[k] for k in ("gain", "ratio", "reason")}
        assert run.judgement_history[-1]["judgement"]["comparison"]["gain"] == .5
        assert run.raw_objective == 150 and run.pinned_revision_id == rev
        assert scoring.rank_tournament(t, [slot], [e], [run])["rows"][0]["rank"] is None


@pytest.mark.parametrize("version", [1, 2])
async def test_rejudge_reselects_both_bfcl_points_preserving_execution(stack, version):
    from autotune_arena import scoring, sync
    from autotune_arena.models import ArenaEnrollment, ArenaTournament, ArenaTrackSlot

    def points(slow, fast):
        return {
            "bfcl_v4.c1.total_tpm": slow, "bfcl_v4.c1.valid": 1, "bfcl_v4.c1.accuracy": .95,
            "bfcl_v4.c4.total_tpm": fast, "bfcl_v4.c4.valid": 1, "bfcl_v4.c4.accuracy": .80,
        }

    with stack["factory"]() as s:
        track = s.scalar(select(BaselineTrack).filter_by(slug="qwen-h100"))
        metric = "bfcl_v4.total_tpm"
        initial = s.get(BaselineMeasurement, track.reference["measurement_id"])
        track.slo = {}  # This BFCL-only track has no latency or rate gate.
        s.flush()
        base = BaselineMeasurement(
            source={"measurement_batch": track.measurement_batch},
            submission_id=initial.submission_id, track_id=track.id, served_model_name="qwen",
            benchmark_slug=track.benchmark_slug,
            metrics=points(800, 2000), target_metric=metric, objective_value=2000,
            config_id=initial.config_id, benchmark_config_hash=track.benchmark_config_hash,
            passed=True, feasible=True,
        )
        s.add(base)
        s.flush()
        track.reference = {"measurement_id": base.id, "submission_id": base.submission_id}
        track.ranking_metric = metric
        track.quality_floors = {"bfcl_v4.accuracy": .8}
        s.flush()
        snap, rev, ref = sync.live_track_snapshot(s, track)
        assert ref["objective_value"] == 2000
        t = ArenaTournament(slug="mixed", name="Mixed", status="open", scoring_version=version)
        s.add(t)
        s.flush()
        slot = ArenaTrackSlot(
            tournament_id=t.id, track_slug=track.slug, pinned_snapshot=snap,
            pinned_revision_id=rev, pinned_start_config_id=777, pinned_reference_value=2000,
        )
        e = ArenaEnrollment(tournament_id=t.id, agent_kind="demo", agent_version="1")
        s.add_all([slot, e])
        s.flush()
        run = sync.schedule_backfill_for_slot(s, t, slot)[0]
        run.status = "completed"
        run.metrics, run.raw_objective = points(1000, 4000), 4000
        run.evidence = {"cards": 8, "start_config_id": 777}
        run.feasible = True
        s.flush()
        for floor, expected, reference in ((.9, 1000, 800), (.8, 4000, 2000)):
            track.quality_floors = {"bfcl_v4.accuracy": floor}
            s.flush()
            outcome = sync.apply_sync(s, t, slot, track)
            assert outcome["rejudged_runs"] == 1 and outcome["scheduled_reruns"] == 0
            assert run.pinned_revision_id == rev
            assert run.scoring_revision_id == slot.pinned_revision_id
            assert run.raw_objective == 4000 and run.metrics == points(1000, 4000)
            assert run.judged_objective == expected and run.reference_value == reference
            assert run.judgement["reference_measurement_id"] == base.id
            assert slot.pinned_start_config_id == run.evidence["start_config_id"] == 777
            assert sync.schedule_backfill_for_slot(s, t, slot) == []
            assert sync.schedule_backfill_for_enrollment(s, t, e) == []
            board = scoring.rank_tournament(t, [slot], [e], [run])
            assert board["rows"][0]["tracks"][track.slug]["ratio"] == expected / reference
        track.quality_floors = {"bfcl_v4.accuracy": .99}
        assert sync.preview_sync(s, t, slot, track)["reference_required"]


def test_arena_003_keeps_old_scores_and_marks_incomplete_evidence(tmp_path):
    import sqlalchemy as sa

    from autotune_arena.models import ArenaEnrollment, ArenaTournament, ArenaTrackSlot
    from autotune_arena.scoring import rank_tournament

    url = f"sqlite:///{tmp_path / 'history.db'}"
    cfg = Config()
    cfg.set_main_option("script_location", arena_plugin.migrations)
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "arena_003_pinned_evidence")
    engine = create_engine(url)
    meta = sa.MetaData()
    meta.reflect(bind=engine)
    with engine.begin() as conn:
        conn.execute(meta.tables["arena_tournaments"].insert().values(
            id=1, slug="old", name="Old", pin_sync_policy="auto_all",
        ))
        conn.execute(meta.tables["arena_track_slots"].insert().values(
            id=1, tournament_id=1, track_slug="t", pinned_revision_id="old",
            pinned_snapshot={"ranking_metric": METRIC}, pinned_start_config_id=8,
            pinned_reference_value=100,
        ))
        conn.execute(meta.tables["arena_enrollments"].insert().values(
            id=1, tournament_id=1, agent_kind="example", agent_version="1",
        ))
        conn.execute(meta.tables["arena_runs"].insert().values(
            id=1, tournament_id=1, enrollment_id=1, track_slot_id=1, pinned_revision_id="old",
            pinned_benchmark_hash="abc", status="completed", raw_objective=150,
            metrics={METRIC: 150}, reference_value=100, normalized_score=1.5, feasible=True,
        ))
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")
    with sessionmaker(engine)() as s:
        t = s.get(ArenaTournament, 1)
        slot = s.get(ArenaTrackSlot, 1)
        run = s.scalars(select(ArenaRun)).one()
        assert t.pin_sync_policy == "auto_all"  # preserved for rollback only
        assert run.pinned_revision_id == run.scoring_revision_id == "old"
        assert run.metrics == {METRIC: 150} and run.evidence["original_execution_unknown"]
        assert run.evidence["last_recorded_snapshot"] == slot.pinned_snapshot
        assert run.raw_objective == run.judged_objective == 150
        assert slot.pinned_start_config_id == 8
        board = rank_tournament(t, [slot], [s.get(ArenaEnrollment, 1)], [run])
        assert board["rows"][0]["tracks"]["t"]["ratio"] == run.normalized_score == 1.5


@pytest.mark.asyncio
async def test_slot_preflight_and_run_use_the_same_gpu_limit_and_candidates(stack, monkeypatch):
    from autotune_arena.controller import _resolve_run_grant
    from autotune_arena.models import ArenaTournament, ArenaTrackSlot

    c, admin = stack["client"], stack["admin"]
    tours = "/api/v1/arena/tournaments"
    url = tours + "/shape"
    # This probe selects two named SSH hosts and checks their model paths.
    with stack["factory"].begin() as s:
        s.get(Pool, 2).cluster_id = 1
    budget = {"max_gpus": 8, "cards_per_node": 2, "nodes_count": 2,
              "wall_clock_hours": 2, "gpu_hours": 1}
    created = await c.post(tours, headers=admin, json={
        "name": "Two nodes", "slug": "shape", "budget": budget,
    })
    assert created.status_code == 201, created.text
    added = await c.post(url + "/tracks", headers=admin, json={"track_slug": "qwen-h100"})
    assert added.status_code == 201, added.text
    track_url = url + "/tracks/qwen-h100"
    for patch in (
        {"nodes": ["h100-2"]},
        {"budget_override": {"llm_mode": "byo"}},
        {"budget_override": {"llm_endpoint_id": 3}},
        {"budget_override": []},
        {"budget_override": {"max_gpus": 9}},
        {"budget_override": {"gpu_hours": 0.01}},
        {"budget_override": {"cards_per_node": 5}},
    ):
        assert (await c.patch(track_url, headers=admin, json=patch)).status_code == 422
    # The HTTP preflight and the worker must use the same test driver.
    driver = stack["sup"].driver
    monkeypatch.setattr("app.control.pools.get_driver", lambda *a, **kw: driver)
    hosts = {"h100-1": True, "h100-2": None}

    def probe(info, *, model_path, image):
        assert model_path == "/models/qwen" and image == "sglang:v1"
        return [{"node": info.name, "present": hosts[info.name]}]

    monkeypatch.setattr(driver, "model_presence", probe)
    refused = await c.post(track_url + "/preflight", headers=admin)
    assert refused.status_code == 200 and not refused.json()["choices"]
    hosts["h100-2"] = True
    res = await c.post(track_url + "/preflight", headers=admin)
    assert res.status_code == 200, res.text
    assert res.json()["total_cards"] == 4
    assert res.json()["choices"][0]["node_ids"] == [2, 3]
    with stack["factory"]() as s:
        t = s.scalar(select(ArenaTournament).where(ArenaTournament.slug == "shape"))
        slot = s.scalar(select(ArenaTrackSlot).where(ArenaTrackSlot.tournament_id == t.id))
        tr = s.scalar(select(BaselineTrack).where(BaselineTrack.slug == "qwen-h100"))
        grant = _resolve_run_grant(s, t, slot, tr)
        assert grant["hours"] == 0.25 and grant["nodes_count"] == grant["cards_per_node"] == 2
        tr.pool_id, tr.pinned_node_ids = None, []
        s.add(Pool(name="another", gpu_type="H100", cluster_id=1))
        s.flush()
        assert _resolve_run_grant(s, t, slot, tr)["candidate_pool_ids"] == [2, 3]


async def test_shared_track_identity_two_tournaments_publish_and_rollback(stack):
    from app.db.models import TargetRevision
    from autotune_hub.public import find_track

    from autotune_arena import sync
    from autotune_arena.models import ArenaTrackSlot

    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    base = "/api/v1/arena/tournaments"
    hub = "/api/v1/hub/tracks/qwen-h100"
    spring, autumn = base + "/spring", base + "/autumn"
    slot_path = "/tracks/qwen-h100"

    async def tournament(name):
        created = await c.post(base, headers=admin, json={
            "slug": name, "name": name.title(), "pool": "arena-h100",
            "pin_sync_policy": "manual", "budget": {"max_gpus": 2},
        })
        assert created.status_code == 201, created.text
        added = await c.post(base + "/" + name + "/tracks", headers=admin,
                             json={"track_slug": "qwen-h100"})
        assert added.status_code == 201, added.text
        return added.json()

    v2 = await tournament("spring")
    assert v2["measurement_batch"] == 0  # The initial contract omits the zero field.
    with stack["factory"]() as s:
        tr = find_track(s, "qwen-h100")
        _fresh_reference(s, tr, 112.0)
        s.commit()
    v3 = await tournament("autumn")
    assert v2["track_id"] == v3["track_id"]
    assert v2["pinned_revision_id"] != v3["pinned_revision_id"]
    assert v2["target_id"] == v3["target_id"]
    assert v2["target_revision"] == v3["target_revision"]
    assert v3["pinned_reference_value"] == 112.0
    with stack["factory"]() as s:
        assert len(list(s.scalars(select(TargetRevision)))) == 2  # two Tracks only
    before = (await c.get(hub + "/publications", headers=admin)).json()
    change = {"update":{"model_path": "/models/alternate"}}
    url = spring + slot_path + "/edit-track"
    dry = await c.post(url, json=change, headers=admin)
    assert dry.status_code == 200, dry.text
    plan = dry.json()
    assert plan["impact"] == "breaking" and "model_path" in plan["changed_fields"]
    assert plan["from_revision"] == v2["pinned_revision_id"]
    assert plan["hub"]["from_revision"] == v3["pinned_revision_id"]
    assert len(plan["hub"]["tournaments"]) == 2 and plan["reference_required"]
    for item in plan["hub"]["tournaments"]:
        revision = item["from_revision"]
        assert plan["revision_numbers"][revision] == min(
            row["sequence"] for row in before["items"] if row["revision_id"] == revision
        )
    assert (await c.get(hub + "/publications", headers=admin)).json() == before

    metadata = {"update":{"name": "New title", "slug":"new-qwen", "board_columns": []}}
    check = await c.post(hub + "/changes/preview", json=metadata, headers=admin)
    assert check.status_code == 200, check.text
    assert check.json()["impact"] == "metadata"
    renamed = await c.post(hub + "/changes/apply", headers=admin, json={
        **metadata, "preview_id": check.json()["preview_id"]})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["to_revision"] == v3["pinned_revision_id"]
    assert (await c.get(hub + "/publications", headers=admin)).json()["items"] == before["items"]
    assert (await c.post(url + "?dry_run=false", headers=admin, json={
        **change, "preview_id": plan["preview_id"]})).status_code == 409
    assert (await c.post(spring + "/tracks", headers=admin,
                         json={"track_slug":"new-qwen"})).status_code == 409

    # Publish a sealed sibling, keeping both existing boards available while awaiting evidence.
    with stack["factory"]() as s:
        tr = find_track(s, "new-qwen")
        assert find_track(s, "qwen-h100").id == tr.id
        tr.benchmark_slug = "bh-qwen-h100-v4"
        tr.benchmark_config_hash = "hash_v4"
        tr.benchmark_id = 44
        tr.slo = {**tr.slo, "ttft_ms": 200}
        s.commit()
    url = spring + slot_path + "/sync"
    plan = (await c.post(url, headers=admin)).json()
    assert plan["reference_required"] and plan["impact"] == "breaking"
    with stack["factory"]() as s:
        tr = find_track(s, "new-qwen")
        _fresh_reference(s, tr, 124.0)
        v4 = tr.current_revision_id
        s.commit()
    assert (await c.post(url, headers=admin, params={
        "dry_run":False, "preview_id":plan["preview_id"]})).status_code == 409
    switched = await _switch(c, admin, spring + "/tracks/new-qwen/sync")
    assert switched["to_revision"] == v4
    assert switched["from_revision"] == v2["pinned_revision_id"]
    # Both tournaments reference one Track, but only spring followed the breaking change.
    for tour, batch in ((spring, 1), (autumn, 0)):
        (slot,) = (await c.get(tour, headers=admin)).json()["tracks"]
        assert slot["measurement_batch"] == batch
    with stack["factory"]() as s:
        autumn_slot = s.get(ArenaTrackSlot, v3["id"])
        assert autumn_slot.pinned_revision_id == v3["pinned_revision_id"]
        track = sync.slot_track(s, autumn_slot)
        assert sync.dispatchable(s, autumn_slot, track)
        saved = autumn_slot.target_revision
        autumn_slot.target_revision = saved + 1
        with s.no_autoflush:
            assert not sync.dispatchable(s, autumn_slot, track)
        autumn_slot.target_revision = saved
        reference = s.get(BaselineMeasurement, autumn_slot.pinned_reference_measurement_id)
        reference.benchmark_slug = "another-benchmark-with-the-same-hash"
        with s.no_autoflush:
            assert not sync.dispatchable(s, autumn_slot, track)
        s.rollback()
    # Dispatch autumn *after* the spring upgrade, against its original version.
    host = await c.put("/api/v1/agents/hosting", headers=admin, json={
        "cluster": 2, "api_url": "http://test/api/v1", "arena": ARENA_HOST,
    })
    assert host.is_success
    assert (await c.post("/api/v1/agents", headers=alice, json=hosted("late", "1"))).is_success
    with stack["factory"]() as s:
        s.add(ArenaAgentCheck(agent_kind="late", agent_version="1", status="passed"))
        s.commit()
    assert (await c.post(autumn + "/open", headers=admin)).is_success
    assert (await c.post(autumn + "/enrollments", headers=alice,
                         json={"agent_kind": "late", "agent_version": "1"})).is_success
    stack["sup"].tick()
    with stack["factory"]() as s:
        r = s.scalar(select(ArenaRun).where(ArenaRun.track_slot_id == v3["id"]))
        assert r.workspace_id, r.error
        ws = s.get(Workspace, r.workspace_id)
        assert ws.track_revision_id == v3["pinned_revision_id"]
        assert ws.target_revision == v3["target_revision"]
        assert r.pinned_benchmark_hash == "hash_v1"
    restored = await _switch(c, admin, url, revision_id=v2["pinned_revision_id"])
    assert restored["from_revision"] == v4 and restored["to_revision"] == v2["pinned_revision_id"]
    assert restored["reference"]["objective_value"] == 100
    assert (await c.get(autumn, headers=admin)).json()["tracks"][0]["track_slug"] == "new-qwen"

    # Refresh the stale path-only edit. Publishing it must not switch either pin.
    edit = spring + slot_path + "/edit-track"
    with stack["factory"]() as s:
        batch = find_track(s, "new-qwen").measurement_batch
    preview = (await c.post(edit, headers=admin, json=change)).json()
    confirm = await c.post(edit + "?dry_run=false", headers=admin, json={
        **change, "preview_id": preview["preview_id"],
    })
    assert confirm.status_code == 200, confirm.text
    published = confirm.json()
    assert published["published"] and not published["applied"]
    assert published["impact"] == "breaking" and published["reference_required"]
    assert "model_path" in published["hub"]["changed_fields"]
    for key in ("to_revision", "changed_fields", "measurement_batch", "remeasure_config_ids"):
        assert published["hub"][key] == preview["hub"][key], key
    with stack["factory"]() as s:
        tr = find_track(s, "new-qwen")
        assert tr.model_path == "/models/alternate"
        assert tr.current_revision_id == preview["to_revision"]
        assert tr.measurement_batch == batch + 1 == preview["hub"]["measurement_batch"]
        for pin in (v2, v3):
            assert s.get(ArenaTrackSlot, pin["id"]).pinned_revision_id == pin["pinned_revision_id"]
        assert s.get(Workspace, r.workspace_id).track_revision_id == v3["pinned_revision_id"]


async def test_legacy_scoring_requires_preview_and_keeps_the_previous_board(stack):
    from autotune_arena.models import ArenaTournament
    c, admin = stack["client"], stack["admin"]
    base = "/api/v1/arena/tournaments"
    with stack["factory"]() as s:
        s.add(ArenaTournament(slug="past", name="Past", scoring_version=1,
                              scoring={"normalizer":"pct_gain", "failure_policy":"exclude"}))
        s.commit()
    url = base + "/past"
    assert (await c.post(base, headers=admin, json={
        "slug":"invalid", "name":"Oops", "scoring":{"failure_policy":"exclude"}
    })).status_code == 422
    assert (await c.patch(url, headers=admin, json={"scoring":{}})).status_code == 409
    preview = await c.post(url + "/scoring/preview", headers=admin, json={})
    assert preview.is_success, preview.text
    plan = preview.json()
    assert plan["before"]["scoring_version"] == 1 and plan["after"]["scoring_version"] == 2
    assert plan["after"]["scoring"]["aggregator"] == "weighted_mean"
    assert plan["after"]["scoring"]["failure_policy"] == "zero"
    assert (await c.get(url+"/leaderboard", headers=admin)).json() == plan["before"]
    assert (await c.post(url + "/scoring/apply", headers=admin, json={})).status_code == 409
    payload = {"preview_id":plan["preview_id"]}
    result = await c.post(url + "/scoring/apply", headers=admin, json=payload)
    assert result.status_code == 200, result.text
    assert (await c.get(url+"/leaderboard", headers=admin)).json() == plan["after"]
    assert (await c.post(url + "/scoring/apply", headers=admin, json=payload)).status_code == 409
    history = (await c.get(url + "/scoring/history", headers=admin)).json()
    assert history["items"][0]["standings"] == plan["before"]
    assert (await c.get(url+"/leaderboard?aggregator=points", headers=admin)).status_code == 422
    query = await c.get(url + "/leaderboard?failure_policy=clamp_1x", headers=admin)
    assert query.json()["scoring"] == {**plan["after"]["scoring"], "failure_policy": "clamp_1x"}
    assert (await c.get(url + "/leaderboard", headers=admin)).json() == plan["after"]


def test_arena_pool_migration_preserves_restrictions_and_legacy_scoring(tmp_path):
    import json

    url = f"sqlite:///{tmp_path / 'arena-old.sqlite'}"
    cfg = Config()
    cfg.set_main_option("script_location", arena_plugin.migrations)
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "arena_001")
    eng = create_engine(url)
    with eng.begin() as db:
        db.exec_driver_sql("CREATE TABLE nodes (id INTEGER, name TEXT, pool_id INTEGER)")
        db.exec_driver_sql("INSERT INTO nodes VALUES (31, 'worker-b', 4), (24, 'worker-a', 4)")
        db.exec_driver_sql(
            "INSERT INTO arena_tournaments "
            "(id, name, slug, machine_pool_id, pinned_machine_names) VALUES (1,'Old','old',4,?)",
            (json.dumps(["worker-b", "worker-a"]),),
        )
        db.exec_driver_sql(
            "INSERT INTO arena_track_slots (id, tournament_id, track_slug, pinned_machine_names) "
            "VALUES (1,1,'old-track',?)", (json.dumps(["worker-a"]),),
        )
    command.upgrade(cfg, "head")
    with eng.connect() as db:
        pool, pins, version = db.exec_driver_sql(
            "SELECT pool_id, pinned_node_ids, scoring_version FROM arena_tournaments"
        ).one()
        assert (pool, json.loads(pins), version) == (4, [31, 24], 1)
        assert json.loads(db.exec_driver_sql(
            "SELECT pinned_node_ids FROM arena_track_slots"
        ).scalar_one()) == [24]
    command.downgrade(cfg, "arena_001")
    with eng.begin() as db:
        assert json.loads(db.exec_driver_sql(
            "SELECT pinned_machine_names FROM arena_tournaments"
        ).scalar_one()) == ["worker-b", "worker-a"]
        db.exec_driver_sql("DELETE FROM nodes WHERE id = 31")
    with pytest.raises(ValueError, match="unresolved node pins"):
        command.upgrade(cfg, "head")
    eng.dispose()


def test_track_labels_use_pinned_capabilities_and_allow_historical_snapshots():
    from llm_metric_schema import MetricCatalog, registry

    from autotune_arena.api_helpers import _pinned_metric_displays

    key = "perf_guidellm_sweep"
    catalog = MetricCatalog(
        definitions=[registry()[k] for k in ("output_token_rate_per_slot", "ttft")],
        instances=[{
            "instance": key,
            "module_name": key,
            "benchmark_module_id": 1,
            "axes": {"concurrency": "integer"},
            "capabilities": [
                {"id": "output_token_rate_per_slot"},
                {"id": "ttft", "statistics": ["p50"]},
            ],
        }],
    ).model_dump(mode="json")
    catalog["definitions"][0]["name"] = "Historical slot measurement"
    snap = {
        "ranking_metric": key + ".request_output_tps",
        "evaluation": {
            "benchmark": {"modules": [{"module_name": key}]},
            "metrics": {key + ".ttft_p50_ms": {"max": 6000}, key + ".unknown": {"min": 1}},
            "metric_catalog": {"metric_catalog": catalog},
        },
    }
    labels = _pinned_metric_displays(snap)
    assert set(labels) == {key + ".request_output_tps", key + ".ttft_p50_ms"}
    assert labels[key + ".request_output_tps"]["name"] == "Historical slot measurement"
    assert labels[key + ".request_output_tps"]["ref"]["id"] == "output_token_rate_per_slot"
    assert labels[key + ".ttft_p50_ms"]["ref"]["stat"] == "p50"
    catalog["version"] = 999
    assert _pinned_metric_displays(snap) == {}
    assert _pinned_metric_displays({}) == {}


@pytest.mark.asyncio
async def test_only_executable_settings_can_be_written_and_old_values_remain_visible(stack):
    from autotune_arena.controller import _schedule_allows_launch
    from autotune_arena.models import ArenaTournament

    c, admin = stack["client"], stack["admin"]
    url = "/api/v1/arena/tournaments"
    data = {"name": "Manual tournament", "slug": "manual"}
    assert (await c.post(url, headers=admin, json=data)).is_success
    tour = url + "/manual"
    for patch in (
        {"budget": []}, {"rules": False}, {"schedule": "immediate"},
        {"budget": {"llm_mode": "unknown"}}, {"budget": {"llm_tokens": 0}},
        {"rules": {"allowed_levers": [1]}}, {"rules": {"allow_custom_images": True}},
        {"rules": {"hub_handoff": "auto"}}, {"rules": {"dataset_mode": "train"}},
        {"rules": {"hands_off": False}}, {"schedule": {"window_cron": "* * * * *"}},
        {"schedule": {"window_duration_hours": 1}}, {"schedule": {"mode": "night"}},
        {"schedule": {"window_open": "false"}}, {"schedule": {"wave_open": 0}},
        {"schedule": {"max_concurrent_runs": 0}}, {"schedule": {"max_concurrent_runs": 1.5}},
        {"schedule": {"max_concurrent_per_agent": True}}, {"pin_sync_policy": "auto_all"},
    ):
        bad = await c.post(url, headers=admin, json={**data, "slug": "other", **patch})
        assert bad.status_code == 422, (patch, bad.text)
        bad = await c.patch(tour, headers=admin, json=patch)
        assert bad.status_code == 422, (patch, bad.text)

    assert (await c.post(tour + "/open", headers=admin)).is_success
    for mode in ("window", "wave"):
        for enabled in (False, True):
            schedule = {"mode": mode, mode + "_open": enabled}
            result = await c.patch(tour, headers=admin, json={"schedule": schedule})
            assert result.is_success
            with stack["factory"]() as session:
                assert _schedule_allows_launch(session.scalar(select(ArenaTournament))) is enabled

    with stack["factory"]() as session:
        old = session.scalar(select(ArenaTournament))
        old.schedule = {"mode": "window", "window_cron": "0 22 * * *", "window_open": False}
        old.rules = {"hub_handoff": "auto", "allow_custom_images": True}
        old.pin_sync_policy = "auto_all"
        session.commit()
    config = (await c.get(tour, headers=admin)).json()
    updated = await c.patch(tour, headers=admin, json={
        "rules": config["rules"], "schedule": {**config["schedule"], "window_open": True},
        "pin_sync_policy": config["pin_sync_policy"],
    })
    assert updated.is_success, updated.text
    assert updated.json()["schedule"]["window_cron"] == "0 22 * * *"
    assert updated.json()["rules"]["hub_handoff"] == "auto"
    assert updated.json()["pin_sync_policy"] == "auto_all"


@pytest.mark.asyncio
async def test_cancel_cpu_check_owns_only_its_attempt_and_preserves_prior_acceptance(
    stack, monkeypatch,
):
    from app.workspaces import hosting

    from autotune_arena import api_helpers, controller
    from autotune_arena.models import AgentCheckStatus

    c, admin, alice, sup = stack["client"], stack["admin"], stack["alice"], stack["sup"]
    kube = FakeHost()
    monkeypatch.setattr(hosting, "kube_for", lambda *args: kube)
    monkeypatch.setattr(controller, "_smoke_benchmark", lambda: {
        "id": 11, "is_locked": True, "config_hash": "checked_hash",
    })
    setup = await c.put("/api/v1/agents/hosting", headers=admin, json={
        "cluster": 2, "api_url": "http://test/api/v1", "arena": ARENA_HOST,
    })
    assert setup.is_success
    for version in ("1", "2"):
        assert (await c.post("/api/v1/agents", headers=alice,
                             json=hosted("candidate", version))).is_success
    tours = "/api/v1/arena/tournaments"
    assert (await c.post(tours, headers=admin, json={
        "slug": "cpu-test", "name": "CPU", "pool": "arena-h100",
    })).is_success
    assert (await c.post(tours + "/cpu-test/open", headers=admin)).is_success
    with stack["factory"].begin() as s:
        user = User(id=3, username="other", password_hash="x", role=UserRole.CONTESTANT.value)
        s.add(user)
        s.flush()
        other = {"Authorization": f"Bearer {create_token(user)}"}

    root = "/api/v1/arena/agents/candidate/1"
    start = root + "/check?tournament=cpu-test"
    queued = (await c.post(start, headers=alice)).json()
    cancel = f"{root}/checks/{queued['id']}/cancel"
    assert (await c.post(cancel, headers=other)).status_code == 403
    wrong_version = cancel.replace("/1/checks", "/2/checks")
    assert (await c.post(wrong_version, headers=admin)).status_code == 404
    with stack["factory"]() as worker:
        stale = worker.get(ArenaAgentCheck, queued["id"])
        results = await asyncio.gather(*(c.post(cancel, headers=alice) for _ in range(2)))
        assert sorted(r.status_code for r in results) == [200, 409]
        assert not api_helpers.transition_check(worker, stale, AgentCheckStatus.RUNNING)
    sup.tick()
    history = (await c.get(root + "/checks", headers=alice)).json()
    assert not history["verified"] and history["items"][0]["status"] == "cancelled"
    assert history["items"][0]["finished_at"] and not history["items"][0]["workspace_id"]
    assert not kube.objects

    with stack["factory"].begin() as s:
        passed = ArenaAgentCheck(agent_kind="candidate", agent_version="1", status="passed")
        s.add(passed)
    assert (await c.post(f"{root}/checks/{passed.id}/cancel", headers=admin)).status_code == 409
    running = (await c.post(start, headers=alice)).json()
    cancel = f"{root}/checks/{running['id']}/cancel"
    for _ in range(3):
        sup.tick()
    with stack["factory"].begin() as s:
        check = s.get(ArenaAgentCheck, running["id"])
        assert check.status == "running", check.error
        wid = check.workspace_id
        ws = s.get(Workspace, wid)
        original = ws.annotations
        ws.annotations = {**original, "arena_run_id": 10}
    # Refuse even a linked workspace when its metadata identifies a competition run.
    assert (await c.post(cancel, headers=admin)).status_code == 409
    with stack["factory"].begin() as s:
        assert s.get(ArenaAgentCheck, running["id"]).status == "running"
        ws = s.get(Workspace, wid)
        assert ws.status == "running" and not ws.stop_requested_at
        ws.annotations = original
    secret = kube.objects["secret", f"agent-ws{wid}"]["stringData"]
    token = {"Authorization": "Bearer " + secret["token"]}
    assert (await c.post(cancel, headers=token)).status_code == 403
    deploy = await c.post(
        f"/api/v1/workspaces/{wid}/deployments", headers=token, json={"config": ws.search["start"]}
    )
    assert deploy.is_success, deploy.text
    for _ in range(4):
        sup.tick()
    with stack["factory"]() as s:
        assert s.get(Job, int(deploy.json()["id"])).status == "serving"
    with stack["factory"]() as worker:
        stale = worker.get(ArenaAgentCheck, running["id"])
        result = await c.post(cancel, headers=admin)
        assert result.status_code == 200, result.text
        assert result.json()["status"] == "cancelled"
        assert not api_helpers.transition_check(worker, stale, AgentCheckStatus.PASSED)
    assert (await c.get(f"/api/v1/workspaces/{wid}", headers=token)).status_code == 401
    with stack["factory"]() as s:
        assert s.get(Workspace, wid).status == "stopping"
    sup.tick()
    with stack["factory"]() as s:
        # The token is revoked. No agent can use the ordinary five-minute grace.
        assert s.get(Job, int(deploy.json()["id"])).cancel_requested_at is not None
    history = (await c.get(root + "/checks", headers=alice)).json()
    assert history["verified"]
    assert [r["status"] for r in history["items"]] == ["cancelled", "passed", "cancelled"]
    next_check = await c.post(start, headers=alice)
    assert next_check.status_code == 202
    with stack["factory"].begin() as s:
        controller._reconcile_checks(s)
        waiting = s.get(ArenaAgentCheck, next_check.json()["id"])
        assert s.get(Workspace, waiting.workspace_id).status == "waiting"
    assert (await c.post(f"{root}/checks/{waiting.id}/cancel", headers=alice)).is_success
    with stack["factory"]() as s:
        assert s.get(Workspace, waiting.workspace_id).status == "stopped"


@pytest.mark.asyncio
async def test_usd_budget_requires_rates_for_tournaments_slots_and_byo_bindings(stack):
    from autotune_arena import api_helpers as h
    from autotune_arena.models import ArenaEnrollment, ArenaTournament

    c, admin = stack["client"], stack["admin"]
    tours = "/api/v1/arena/tournaments"
    url = tours + "/rates"
    cap = {"llm_cost_usd": 3.0}
    doc = {"slug": "rates", "name": "LLM pricing"}
    for fields in ({}, {"input_price_per_1m": 1.0},
                   {"input_price_per_1m": 1.0, "output_price_per_1m": 1.0, "currency": "EUR"},
                   {"input_price_per_1m": 0.0, "output_price_per_1m": 0.0}):
        name = "ep" + str(len(fields))
        created = await c.post("/api/llm-endpoints", headers=admin, json={
            "name": name, "model": name, "base_url": "https://example.invalid", **fields,
        })
        assert created.is_success, created.text
        eid = created.json()["id"]
        budget = {**cap, "llm_endpoint_id": eid}
        if fields.get("output_price_per_1m") == 0:
            free = eid
            break
        bad = eid
        result = await c.post(tours, headers=admin, json={**doc, "budget": budget})
        assert result.status_code == 422 and "USD" in result.text
    no_endpoint = await c.post(tours, headers=admin, json={**doc, "budget": cap})
    assert no_endpoint.status_code == 422
    token_only = {"llm_tokens": 1000, "llm_endpoint_id": bad}
    result = await c.post(tours, headers=admin, json={**doc, "budget": token_only})
    assert result.status_code == 201, result.text
    track = {"track_slug": "qwen-h100", "budget_override": cap}
    result = await c.post(url + "/tracks", headers=admin, json=track)
    assert result.status_code == 422 and "USD" in result.text
    result = await c.patch(url, headers=admin, json={"budget": {"llm_endpoint_id": free}})
    assert result.status_code == 200
    result = await c.post(url + "/tracks", headers=admin, json=track)
    assert result.status_code == 201, result.text
    result = await c.patch(url, headers=admin, json={"budget": {"llm_endpoint_id": bad}})
    assert result.status_code == 422 and "USD" in result.text
    result = await c.patch(url, headers=admin, json={"budget": {**cap, "llm_mode": "byo"}})
    assert result.status_code == 200
    with stack["factory"]() as s:
        tournament = s.scalar(select(ArenaTournament).filter_by(slug="rates"))
        h.validate_llm_budget(s, tournament, enrollment=ArenaEnrollment(byo_llm_endpoint_id=free))
        with pytest.raises(h.ApiError, match="USD"):
            entry = ArenaEnrollment(byo_llm_endpoint_id=bad)
            h.validate_llm_budget(s, tournament, enrollment=entry)


async def _enroll_metered_agent(stack, *, usd_limit=5):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    base = "/api/v1/arena/tournaments"
    ep = await c.post("/api/llm-endpoints", headers=admin, json={
        "name": "metered", "model": "test-model", "base_url": "https://example.invalid",
        "input_price_per_1m": 3.5, "output_price_per_1m": 2,
    })
    assert ep.is_success
    eid = ep.json()["id"]
    configured = await c.put("/api/v1/agents/hosting", headers=admin, json={
        "cluster": 2, "api_url": "http://test/api/v1", "arena": ARENA_HOST, "llm_endpoint": eid,
    })
    assert configured.is_success
    entry = await c.post("/api/v1/agents", headers=alice, json=hosted("demo", "1"))
    assert entry.is_success, entry.text
    created = await c.post(base, headers=admin, json={
        "slug": "bill", "name": "Billing", "pool": "arena-h100",
        "budget": {"max_gpus": 2, "llm_cost_usd": usd_limit},
    })
    assert created.is_success, created.text
    tour = base + "/bill"
    slot = await c.post(tour + "/tracks", headers=admin, json={"track_slug": "qwen-h100"})
    assert slot.is_success, slot.text
    assert (await c.post(tour + "/open", headers=admin)).is_success
    with stack["factory"].begin() as s:
        s.add(ArenaAgentCheck(agent_kind="demo", agent_version="1", status="passed"))
    response = await c.post(tour + "/enrollments", headers=alice, json={
        "agent_kind": "demo", "agent_version": "1",
    })
    assert response.is_success, response.text
    return eid


async def test_replacement_requires_an_explicit_flag_and_current_target(stack):
    c, alice = stack["client"], stack["alice"]
    url = "/api/v1/arena/tournaments/bill/enrollments"
    await _enroll_metered_agent(stack)
    assert (await c.post("/api/v1/agents", headers=alice, json=hosted("demo", "2"))).is_success
    with stack["factory"].begin() as s:
        s.add(ArenaAgentCheck(agent_kind="demo", agent_version="2", status="passed"))
    first = (await c.get(url, headers=alice)).json()["items"][0]
    target = first["id"]
    body = {"agent_kind": "demo", "agent_version": "2", "supersedes_id": target}
    assert (await c.post(url, headers=alice, json=body)).status_code == 422
    body["supersede_previous"] = True
    invalid = await c.post(url, headers=alice, json={**body, "supersedes_id": True})
    assert invalid.status_code == 422
    assert (await c.post(f"{url}/{target}/withdraw", headers=alice)).is_success
    assert (await c.post(url, headers=alice, json=body)).status_code == 409
    assert len((await c.get(url, headers=alice)).json()["items"]) == 1


async def test_new_versions_keep_running_and_queued_entries_by_default(stack):
    c, alice = stack["client"], stack["alice"]
    url = "/api/v1/arena/tournaments/bill/enrollments"
    await _enroll_metered_agent(stack)
    stack["sup"].tick()
    with stack["factory"]() as s:
        first = s.scalar(select(ArenaRun))
        assert first.status == "running" and first.workspace_id
        initial_state = s.get(Workspace, first.workspace_id).status

    async def enroll(version, **options):
        return await c.post(url, headers=alice, json={
            "agent_kind": "demo", "agent_version": version, **options,
        })

    for version in ("2", "3", "4"):
        agent = await c.post("/api/v1/agents", headers=alice, json=hosted("demo", version))
        assert agent.is_success, agent.text
        with stack["factory"].begin() as s:
            s.add(ArenaAgentCheck(agent_kind="demo", agent_version=version, status="passed"))

    second, third = await enroll("2"), await enroll("3")
    assert second.status_code == third.status_code == 201
    assert second.json()["supersedes_id"] is None and third.json()["supersedes_id"] is None
    assert (await enroll("3")).status_code == 409
    assert (await enroll("4")).status_code == 429
    stale = await enroll("4", supersede_previous=True, supersedes_id=second.json()["id"])
    assert stale.status_code == 409
    rows = (await c.get(url, headers=alice)).json()["items"]
    assert [e["status"] for e in rows] == ["active", "active", "active"]
    with stack["factory"]() as s:
        assert s.get(Workspace, first.workspace_id).status == initial_state
        runs = s.scalars(select(ArenaRun).order_by(ArenaRun.id))
        assert [r.status for r in runs] == ["running", "scheduled", "scheduled"]

    replaced = await enroll("4", supersede_previous=True, supersedes_id=third.json()["id"])
    assert replaced.status_code == 201, replaced.text
    assert replaced.json()["supersedes_id"] == third.json()["id"]
    rows = (await c.get(url, headers=alice)).json()["items"]
    assert [e["status"] for e in rows] == ["active", "active", "superseded", "active"]
    with stack["factory"]() as s:
        runs = s.scalars(select(ArenaRun).order_by(ArenaRun.id))
        assert [r.status for r in runs] == ["running", "scheduled", "cancelled", "scheduled"]


@pytest.mark.asyncio
async def test_missing_rate_at_dispatch_waits_without_scoring_a_failure(stack):
    from app.db.models import LlmEndpoint

    sup = stack["sup"]
    eid = await _enroll_metered_agent(stack)
    with stack["factory"].begin() as s:
        s.get(LlmEndpoint, eid).input_price_per_1m = None
    sup.tick()
    with stack["factory"].begin() as s:
        run = s.scalar(select(ArenaRun))
        assert run.status == "scheduled" and run.workspace_id is None
        assert "Waiting for LLM configuration" in run.error
        s.get(LlmEndpoint, eid).input_price_per_1m = 3.5
    sup.tick()
    with stack["factory"]() as s:
        run = s.scalar(select(ArenaRun))
        assert run.status == "running" and run.workspace_id
        ws = s.get(Workspace, run.workspace_id)
        assert ws.agent["llm"]["endpoint"] == eid
        assert ws.agent["llm"]["rates_usd"]["input_price_per_1m"] == 3.5
        assert ws.grant["llm"]["cost_usd"] == 5


@pytest.mark.asyncio
async def test_single_stream_can_cross_the_limit_and_is_charged_once(stack, monkeypatch):
    from app.api.v1 import llm_proxy

    c, admin, sup = stack["client"], stack["admin"], stack["sup"]
    await _enroll_metered_agent(stack, usd_limit=0.003)
    for _ in range(3):
        sup.tick()
    with stack["factory"]() as s:
        wid = s.scalar(select(ArenaRun.workspace_id))
    secret = stack["kube"].objects["secret", f"agent-ws{wid}"]["stringData"]
    auth = {"Authorization": "Bearer " + secret["token"]}
    calls = []

    def stream(req):
        calls.append(req.url.path)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
            b'data: {"usage":{"prompt_tokens":1000,"completion_tokens":200,'
            b'"prompt_tokens_details":{"cached_tokens":300}}}\n\ndata: [DONE]\n\n'
        ))

    monkeypatch.setattr(llm_proxy, "_transport", lambda: httpx.MockTransport(stream))
    path = "/api/v1/llm-proxy/chat/completions"
    body = {"model": "test-model", "messages": [], "stream": True}
    assert (await c.post(path, headers=auth, json=body)).status_code == 200
    assert (await c.post(path, headers=auth, json=body)).status_code == 401
    assert len(calls) == 1
    for _ in range(3):
        sup.tick()
    with stack["factory"]() as s:
        ws = s.get(Workspace, wid)
        run = s.scalar(select(ArenaRun))
        assert (ws.status, ws.stop_reason) == ("stopped", "budget")
        assert ws.llm_cost_usd == run.usage["llm_cost_usd"] == 0.0039
        assert run.usage["llm_input_tokens"] == 700
        assert run.usage["llm_cached_input_tokens"] == 300
    board = (await c.get("/api/v1/arena/tournaments/bill/leaderboard", headers=admin)).json()
    row = board["rows"][0]
    assert row["coverage"] == 1 and row["rank"] is None
    assert row["usage"]["llm_tokens"] == 1200
    assert row["usage"]["llm_cost_usd"] == 0.0039


@pytest.mark.asyncio
@pytest.mark.parametrize("reply,expected_usd", [
    ("json", 0.0039), ("stream", 0.0039), ("missing", None), ("expired", None),
    ("rejected", 0.0), ("unreachable", 0.0),
])
async def test_final_inference_settlement_before_ranking(stack, monkeypatch, reply, expected_usd):
    from datetime import UTC, datetime, timedelta

    from app.api.v1 import llm_proxy
    from app.db.models import Allocation

    c, admin, sup = stack["client"], stack["admin"], stack["sup"]
    eid = await _enroll_metered_agent(stack)
    for _ in range(3):
        sup.tick()
    with stack["factory"]() as s:
        wid = s.scalar(select(ArenaRun.workspace_id))
    secret = stack["kube"].objects["secret", f"agent-ws{wid}"]["stringData"]
    auth = {"Authorization": "Bearer " + secret["token"]}
    path = f"/api/v1/workspaces/{wid}"
    job = await c.post(path + "/jobs", headers=auth, json={
        "config": {"from": stack["cfg_base"], "changes": {"mem-fraction-static": 0.92}},
    })
    assert job.status_code == 202, job.text
    for _ in range(6):
        sup.tick()
    results = (await c.get(path + "/results", headers=auth)).json()["items"]
    tuned = next(r for r in results if r["config"]["id"] == stack["cfg_tuned"])
    final = await c.post(f"{path}/results/{tuned['id']}/declare", headers=auth,
                         json={"as": "final"})
    assert final.is_success, final.text
    for _ in range(6):
        sup.tick()
    # Even a change of currency must not change this dispatch's bill.
    updated = await c.put(f"/api/llm-endpoints/{eid}", headers=admin, json={
        "name": "metered", "model": "test-model", "base_url": "https://example.invalid",
        "input_price_per_1m": 65, "output_price_per_1m": 50, "currency": "EUR",
    })
    assert updated.is_success, updated.text

    async def handler(req):
        assert (await c.post(path + "/stop", headers=auth)).status_code == 202
        for _ in range(3):
            sup.tick()
        with stack["factory"].begin() as s:
            ws = s.get(Workspace, wid)
            assert ws.status == "stopped" and ws.stop_reason == "agent"
            assert s.get(Allocation, ws.allocation_id).status == "released"
            assert s.scalar(select(ArenaRun)).status == "running"
            if reply == "expired":
                ws.llm_proxy_until = datetime.now(UTC) - timedelta(seconds=1)
        if reply == "expired":
            sup.tick()
            with stack["factory"]() as s:
                run = s.scalar(select(ArenaRun))
                assert run.status == "completed" and run.usage["llm_cost_usd"] is None
        if reply == "rejected":
            return httpx.Response(503)
        if reply == "unreachable":
            raise httpx.ConnectError("offline")
        if reply == "stream":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=(
                b'data: {"usage":{"prompt_tokens":1000,"completion_tokens":200}}\n\n'
                b'data: [DONE]\n\n'
            ))
        usage = {"prompt_tokens": 1000, "completion_tokens": 200}
        return httpx.Response(200, json={} if reply == "missing" else {"usage": usage})

    monkeypatch.setattr(llm_proxy, "_transport", lambda: httpx.MockTransport(handler))
    res = await c.post("/api/v1/llm-proxy/chat/completions", headers=auth, json={
        "model": "test-model", "messages": [], "stream": reply == "stream",
    })
    assert res.status_code == (502 if reply in {"missing", "rejected", "unreachable"} else 200)
    sup.tick()
    with stack["factory"]() as s:
        run = s.scalar(select(ArenaRun))
        assert run.status == "completed" and run.feasible
        assert run.usage["llm_cost_usd"] == expected_usd
        assert run.usage["llm_input_tokens"] == (1000 if expected_usd else 0)
    detail = (await c.get(path, headers=admin)).json()
    assert detail["grant"]["used"]["llm_cost_usd"] == expected_usd
    assert "_managed_llm_usage" not in detail.get("annotations", {})
    board = (await c.get("/api/v1/arena/tournaments/bill/leaderboard", headers=admin)).json()
    assert board["rows"][0]["rank"] == 1
    assert board["rows"][0]["usage"]["llm_cost_usd"] == expected_usd


@pytest.mark.parametrize("version,recorded,dispatch,expected,source", [
    (1, 75, 75, 75, "dispatch"),
    (1, 75, None, 75, "unknown"),
    (1, 75, 90, 75, "unknown"),
    (1, 100, 100, 100, "dispatch"),  # Same value is not proof of the same measurement.
    (1, None, 75, 100, "slot"),
    (2, 75, 75, 100, "slot"),
])
def test_harvest_respects_legacy_denominator_until_rejudge(
    stack, monkeypatch, version, recorded, dispatch, expected, source,
):
    from types import SimpleNamespace

    from autotune_arena import controller, scoring, sync
    from autotune_arena.models import ArenaEnrollment, ArenaTournament, ArenaTrackSlot

    with stack["factory"]() as s:
        track = s.scalar(select(BaselineTrack).filter_by(slug="qwen-h100"))
        if dispatch is not None:
            _fresh_reference(s, track, dispatch)
            original_id = track.reference["measurement_id"]
            _fresh_reference(s, track, 100)
        else:
            original_id = None
        snap, rev, ref = sync.live_track_snapshot(s, track)
        assert original_id != ref["measurement_id"]
        t = ArenaTournament(slug="old", name="Old", status="open", scoring_version=version)
        s.add(t)
        s.flush()
        slot = ArenaTrackSlot(
            tournament_id=t.id, track_id=track.id, track_slug=track.slug, pinned_snapshot=snap,
            pinned_revision_id=rev, pinned_start_config_id=ref["config_id"],
            pinned_reference_measurement_id=ref["measurement_id"], pinned_reference_value=100,
        )
        e = ArenaEnrollment(tournament_id=t.id, agent_kind="demo", agent_version="1")
        s.add_all([slot, e])
        s.flush()
        run = sync.schedule_backfill_for_slot(s, t, slot)[0]
        run.reference_value = recorded
        if original_id:
            run.evidence = {"reference_value": dispatch, "reference_measurement_id": original_id}
        run.status = "running"
        metrics = {METRIC: 150, "gpqa.accuracy": .96, **_sweep_level(200)}
        ws = SimpleNamespace(id=1, gpu_hours=0, llm_cost_usd=0, llm_input_tokens=0,
                             llm_cached_input_tokens=0, llm_output_tokens=0)
        monkeypatch.setattr(controller, "workspace_summary", lambda *a: {})
        monkeypatch.setattr(controller, "workspace_final_measurement", lambda *a: {
            "config_id": ref["config_id"], "value": 150, "metrics": metrics, "job_id": 3,
            "result_id": 4, "benchmark_hash": track.benchmark_config_hash, "cards": 2,
        })
        controller._harvest_finished_run(s, t, slot, run, ws)
        assert run.feasible
        assert run.reference_value == expected
        assert run.normalized_score == run.judgement["comparison"]["ratio"] == 150 / expected
        board = scoring.rank_tournament(t, [slot], [e], [run])
        assert board["rows"][0]["tracks"][track.slug]["ratio"] == 150 / expected
        assert run.judgement["reference_measurement_id"] == {
            "dispatch": original_id, "unknown": None, "slot": ref["measurement_id"],
        }[source]

        sync._rejudge(run, slot, t, sync.slot_comparison(s, slot))
        assert run.reference_value == 100 and run.normalized_score == 1.5
        assert run.judgement["reference_measurement_id"] == ref["measurement_id"]
        assert run.evidence.get("reference_measurement_id") == original_id


def test_unpublished_slot_does_not_invent_a_batch(stack):
    from autotune_arena.api_helpers import slot_out
    from autotune_arena.models import ArenaTrackSlot

    with stack["factory"]() as session:
        track = session.scalar(select(BaselineTrack).filter_by(slug="qwen-h100"))
        slot = ArenaTrackSlot(
            track_id=track.id, track_slug=track.slug, pinned_revision_id="unpublished",
        )
        assert track.measurement_batch == 0
        assert slot_out(session, slot)["measurement_batch"] is None
        slot.pinned_snapshot = {"measurement_batch": 2}
        assert slot_out(session, slot)["measurement_batch"] == 2
