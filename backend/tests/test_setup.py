"""Setup (plan P4): from a model and a production replica to a workspace ready
to confirm, with the main-flow calls only and no hand-written benchmark or
target: the replicas the log store has seen, a sample of one frozen with its
load reading, the start config imported from the live replica, the measurement
checks, the benchmarks locked and the target made from them, the preflight,
and then Brief, where the agent's blocking question holds confirm back."""

from __future__ import annotations

import types

import pytest

from app.api.v1 import benchmarks as bench_route
from app.core import platform_settings
from app.db.models import DatasetRecord, EngineVocabulary, Node, NodeState, Workspace
from app.evaluation.benchmark_spec import BenchmarkSpec
from app.workspaces import datasets as dataset_book
from app.workspaces import discovery, live
from app.workspaces import measurement as measure
from tests.test_workspaces import METRIC, _ticks, _workspace, stack  # noqa: F401

MODEL = "Qwen/Qwen3.6-35B-A3B"
SERVED = "qwen3.6"
ADDRESS = "10.0.0.114:8050"


class FakeProfiles:
    """LLMBench's dataset service: one profile per create, builds that are
    ready on the second look, freezes that keep the build's numbers."""

    profiles: dict[int, dict] = {}
    builds: dict[int, dict] = {}
    frozen_names: list[str] = []
    deleted: list[str] = []

    def __init__(self, *a, **k):
        pass

    def values(self, body):
        if body["field"] == "forwarded_to" and body["models"] == [SERVED]:
            return {"values": [{"value": ADDRESS, "count": 41200},
                               {"value": "10.0.0.9:8050", "count": 900}]}
        return {"values": []}

    def create(self, body):
        pid = len(self.profiles) + 1
        self.profiles[pid] = {"id": pid, **body}
        return self.profiles[pid]

    def trigger_build(self, pid):
        row = len(self.builds) + 1
        self.builds[row] = {"id": row, "status": "running", "profile": pid, "looks": 0}
        return row

    def latest_build_row(self, pid):
        return 0

    def build(self, row):
        b = self.builds[row]
        b["looks"] += 1
        if b["looks"] >= 2:
            b.update(status="ready", records=1500, sha256="feed" * 16, build_id=f"build-{row}",
                     stats_json={"load": {"category": "moderate", "c_typ": 6, "knee_group": 4},
                                 "summary": {"input_tokens": {"p50": 3100}},
                                 "timed": {"windows": 1}})
        return b

    def freeze(self, pid, row, name):
        self.frozen_names.append(name)
        return {"name": name, "records": 1500, "sha256": "feed" * 16,
                "source_profile": name, "source_build_id": f"build-{row}"}

    def release_frozen(self, name, **kwargs):
        assert kwargs["profile"] == name and kwargs["sha256"] == "feed" * 16
        assert kwargs["build"].startswith("build-")
        self.deleted.append(name)

    def delete_frozen(self, name):
        self.deleted.append(name)

    def delete(self, pid):
        self.profiles.pop(pid, None)

    def frozen(self):
        return [{"name": n, "records": 1500} for n in self.frozen_names]


@pytest.fixture(autouse=True)
def _llmbench(monkeypatch):
    FakeProfiles.profiles, FakeProfiles.builds = {}, {}
    FakeProfiles.frozen_names, FakeProfiles.deleted = [], []
    monkeypatch.setattr(dataset_book, "_client", lambda: FakeProfiles())
    monkeypatch.setattr("app.datasets.profiles.DatasetProfileClient", FakeProfiles)
    monkeypatch.setattr(platform_settings, "resolve_sync",
                        lambda s: types.SimpleNamespace(
                            victorialogs_url="http://vl",
                            agent_hosting=platform_settings.merge_agent_hosting({})))
    locked: list[dict] = []

    def _lock(body, client=None, *, workspace_measurement=False):
        assert workspace_measurement
        spec = BenchmarkSpec.model_validate(body["spec"])
        locked.append(body["spec"])
        return {"id": spec.slug, "benchmark_hash": spec.slug[-8:]}

    monkeypatch.setattr(bench_route, "lock", _lock)
    monkeypatch.setattr(live, "server_info", lambda address, timeout=10.0: {
        "version": "0.5.23", "model_path": "/model", "host": "0.0.0.0", "port": 8050,
        "tp_size": 2, "mem_fraction_static": 0.85, "enable_mixed_chunk": True,
        "chunked_prefill_size": 8192, "max_running_requests": None, "last_gen_throughput": 9.1,
        # Resolved at startup, not taken from the command: left out.
        "cuda_graph_config": {"decode": {"max_bs": 256}}, "speculative_moe_runner_backend": "auto",
        "load_balance_method": "round_robin", "hicache_ratio": 2.0, "mm_process_config": {},
        # A choice the command made: kept.
        "tool_call_parser": "qwen3_coder",
    })
    return locked


def _vocabulary(factory):
    with factory() as s:
        s.add(EngineVocabulary(engine="sglang", image="lmsys/sglang:v0.5.23",
                               engine_version="0.5.23", entries=[
            {"kind": "flag", "name": "--tp-size", "default": 1},
            {"kind": "flag", "name": "--mem-fraction-static", "default": None},
            {"kind": "flag", "name": "--enable-mixed-chunk", "default": False},
            {"kind": "flag", "name": "--chunked-prefill-size", "default": 8192},
            {"kind": "flag", "name": "--max-running-requests", "default": None},
            {"kind": "flag", "name": "--host", "default": "127.0.0.1"},
            {"kind": "flag", "name": "--port", "default": 30000},
            {"kind": "flag", "name": "--cuda-graph-config", "default": None},
            {"kind": "flag", "name": "--speculative-moe-runner-backend", "default": None},
            {"kind": "flag", "name": "--load-balance-method", "default": None},
            {"kind": "flag", "name": "--hicache-ratio", "default": None},
            {"kind": "flag", "name": "--mm-process-config", "default": None},
            {"kind": "flag", "name": "--tool-call-parser", "default": None},
        ]))
        s.commit()


def test_an_endpoint_id_names_its_replica():
    ref = discovery.EndpointRef(SERVED, ADDRESS)
    assert discovery.endpoint_ref(ref.id) == ref
    with pytest.raises(ValueError):
        discovery.endpoint_ref("ep_!!")
    with pytest.raises(ValueError):
        discovery.endpoint_ref("ds_1")


async def test_setup_builds_a_ready_workspace_from_a_replica(stack, _llmbench):  # noqa: F811
    http, sup, factory, configs = stack
    _vocabulary(factory)
    # The model is known by its target's served name, so its replicas are found.
    await http.post("/targets", json={"model": {"hf_id": MODEL, "served_name": SERVED},
                                      "card_type": "H100", "benchmark": "bench",
                                      "objective": "total_tpm_per_gpu"})
    models = (await http.get("/models")).json()["items"]
    assert {"hf_id": MODEL, "served_names": [SERVED]}.items() <= next(
        m for m in models if m["hf_id"] == MODEL).items()
    eps = (await http.get("/endpoints", params={"model": MODEL})).json()["items"]
    assert [e["address"] for e in eps] == [ADDRESS, "10.0.0.9:8050"]
    assert eps[0]["load"] == {"category": "unclear"} and eps[0]["requests_24h"] == 41200
    endpoint = eps[0]["id"]
    nodes = (await http.get("/nodes", params={"gpu_type": "H100"})).json()["items"]
    assert [(n["name"], n["gpu_type"], n["gpu_count"]) for n in nodes] == [("node-1", "H100", 8)]

    await http.post("/agents", json={"kind": "ta", "version": "1", "contract": "1",
                                     "hosting": "external",
                                     "capabilities": ["brief", "ask", "steer"]})
    r = await http.post("/workspaces", json={
        "name": "qwen3.6 · H100 · production replay",
        "target": {"model": {"hf_id": MODEL, "served_name": SERVED},
                   "model_path": "/models/qwen",
                   "workload": {"online": {"endpoint": endpoint, "window_hours": 24,
                                           "requests": 1500}},
                   "measurement": {"replay": "timed", "objective": "total_tpm_per_gpu",
                                   "quality": [{"task": "gpqa_diamond", "floor": 0.6}]}},
        "grant": {"nodes": ["node-1"], "cards_per_node": 8, "hours": 4},
        "agent": {"kind": "ta"}})
    assert r.status_code == 201, r.text
    ws = r.json()
    wid = ws["id"]
    assert ws["status"] == "draft" and ws["target"] is None
    assert ws["search"]["start"] == {"live": {"endpoint": endpoint}}

    async def engine_waits_for_target():
        for route in ("engine/context", "engine/vocabulary", "insights/directions"):
            response = await http.get(f"/workspaces/{wid}/{route}")
            assert response.status_code == 409, response.text
            assert response.json()["error"]["code"] == "state_conflict"

    await engine_waits_for_target()
    _ticks(sup, 1)  # S1 done, S2 sampling
    await engine_waits_for_target()
    setup = (await http.get(f"/workspaces/{wid}/setup")).json()
    steps = {s["step"]: s for s in setup["steps"]}
    assert steps["start_config"]["status"] == "done"
    assert steps["workload"]["status"] == "running"
    config = (await http.get(f"/configs/{steps['start_config']['config']}")).json()
    args = str(config["document"])
    assert "--enable-mixed-chunk" in args and "--tp-size=2" in args
    assert "--mem-fraction-static=0.85" in args and "chunked-prefill" not in args, \
        "defaults are not written into the config"
    assert any("port" in d for d in steps["start_config"]["dropped"])
    assert "--tool-call-parser=qwen3_coder" in args
    assert not any(k in args for k in ("cuda-graph", "moe-runner", "load-balance", "hicache",
                                       "mm-process")), args
    assert any("resolves them at startup" in d and "cuda_graph_config" in d
               for d in steps["start_config"]["dropped"])

    _ticks(sup, 2)  # frozen; S3-S5
    setup = (await http.get(f"/workspaces/{wid}/setup")).json()
    steps = {s["step"]: s for s in setup["steps"]}
    assert [s["status"] for s in setup["steps"]] == ["done"] * 5, setup
    assert steps["workload"]["load"] == {"category": "moderate", "c_typ": 6, "knee": 4}
    assert [c["code"] for c in setup["checks"]] == ["tpm_on_timed_low_load"]
    dataset = (await http.get(f"/datasets/{steps['workload']['dataset']}")).json()
    assert dataset["status"] == "frozen" and dataset["timing"] and dataset["requests"] == 1500
    assert dataset["frozen_name"] in FakeProfiles.frozen_names
    with factory() as db:
        created = db.get(DatasetRecord, int(dataset["id"]))
        assert created.submitted_by_id == db.get(Workspace, int(wid)).owner_id
    profile = FakeProfiles.profiles[1]
    assert profile["forwarded_to"] == [ADDRESS] and profile["models"] == [SERVED]
    assert profile["layout"] == "timed"

    search, final = _llmbench
    assert search["schedule"] == "timed" and "quality" not in search
    assert final["quality"] == {"tasks": ["gpqa_diamond"]}
    target = (await http.get(f"/targets/{steps['lock']['target']}")).json()
    assert target["benchmark"]["id"] == steps["lock"]["benchmark"]
    assert target["final_benchmark"]["id"] == steps["lock"]["final_benchmark"]
    assert target["quality"] == [{"task": "gpqa_diamond", "floor": 0.6}]
    assert target["validation_dataset"] == dataset["id"]
    ws = (await http.get(f"/workspaces/{wid}")).json()
    assert ws["status"] == "ready" and ws["target"]["id"] == target["id"]
    assert ws["search"]["start"] == steps["start_config"]["config"]
    assert (await http.get("/endpoints", params={"model": MODEL})).json()["items"][0][
        "load"]["category"] == "moderate", "a sampled replica shows its reading"

    # Brief: the agent writes a plan, and its blocking question holds confirm.
    brief = (await http.post(f"/workspaces/{wid}/brief")).json()
    assert brief["status"] == "drafting" and brief["checks"]
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    ask = await http.post(f"/workspaces/{wid}/messages", headers=agent, json={
        "kind": "ask", "text": "May I try an fp8 KV cache? It can cost accuracy.",
        "blocking": True})
    assert ask.status_code in (200, 201), ask.text
    put = await http.put(f"/workspaces/{wid}/brief", headers=agent, json={
        "plan": "## First round\nmixed chunk, then the KV cache", "levers": {"precision": True}})
    assert put.json()["status"] == "waiting_for_user"
    assert put.json()["questions"][0]["blocking"] is True
    held = await http.post(f"/workspaces/{wid}/confirm", json={})
    assert held.status_code == 409 and held.json()["error"]["code"] == "question_open"
    await http.post(f"/workspaces/{wid}/messages", json={
        "kind": "answer", "text": "yes, with the quality floor", "in_reply_to": ask.json()["id"]})
    ok = await http.post(f"/workspaces/{wid}/confirm",
                         json={"plan": "## First round\nmixed chunk first"})
    assert ok.status_code == 200, ok.text
    ws = (await http.get(f"/workspaces/{wid}")).json()
    assert ws["status"] == "waiting" and ws["search"]["levers"] == {"precision": {"allowed": True}}
    brief = (await http.get(f"/workspaces/{wid}/brief")).json()
    assert brief["status"] == "confirmed" and brief["plan"].endswith("mixed chunk first")


async def test_a_failed_step_says_why_and_runs_again(stack):  # noqa: F811
    http, sup, factory, configs = stack
    await http.post("/agents", json={"kind": "minimal", "version": "0.1", "contract": "1",
                                     "hosting": "external"})
    endpoint = discovery.EndpointRef(SERVED, ADDRESS).id
    r = await http.post("/workspaces", json={
        "target": {"model": {"hf_id": MODEL}, "workload": {"online": {"endpoint": endpoint}}},
        "grant": {"nodes": ["node-1"], "cards_per_node": 8, "hours": 1},
        "agent": {"kind": "minimal"}})
    wid = r.json()["id"]
    _ticks(sup, 1)
    steps = {s["step"]: s for s in (await http.get(f"/workspaces/{wid}/setup")).json()["steps"]}
    assert steps["start_config"]["status"] == "failed"
    assert "SGLang 0.5.23" in steps["start_config"]["message"], "no recorded image runs it"
    assert steps["workload"]["status"] == "pending", "the steps after a failed one wait"
    jobs = await http.get(f"/workspaces/{wid}/jobs")
    assert jobs.status_code == 200 and jobs.json()["items"] == [], "no target or jobs yet"
    _vocabulary(factory)
    again = await http.post(f"/workspaces/{wid}/setup", json={})
    assert again.status_code == 202
    _ticks(sup, 3)
    statuses = [s["status"] for s in (await http.get(f"/workspaces/{wid}/setup")).json()["steps"]]
    assert statuses == ["done"] * 5
    no = await http.post(f"/workspaces/{wid}/confirm", json={})
    assert no.status_code == 200, "a kind without brief is confirmed at once"


async def test_preflight_names_the_machine_that_is_not_ours(stack):  # noqa: F811
    http, sup, factory, configs = stack
    with factory() as s:
        s.add(Node(id=2, name="prod-1", host="10.0.0.2", gpu_count=8, pool_id=1,
                      state=NodeState.AWAY.value))
        s.commit()
    await http.post("/agents", json={"kind": "minimal", "version": "0.1", "contract": "1",
                                     "hosting": "external"})
    r = await http.post("/workspaces", json={
        "target": {"model": {"hf_id": MODEL},
                   "workload": {"synthetic": {"requests": 320, "input_tokens": 4096,
                                              "output_tokens": 256}},
                   "measurement": {"replay": {"fixed": {"concurrency": 16}}, "quality": []}},
        "search": {"start": {"config": configs[0]}},
        "grant": {"nodes": ["prod-1"], "cards_per_node": 8, "hours": 1},
        "agent": {"kind": "minimal"}})
    wid = r.json()["id"]
    _ticks(sup, 2)
    steps = {s["step"]: s for s in (await http.get(f"/workspaces/{wid}/setup")).json()["steps"]}
    assert [steps[n]["status"] for n in ("start_config", "workload", "measurement", "lock")] == \
        ["done"] * 4
    assert steps["preflight"]["status"] == "failed"
    assert "0 ready node(s)" in steps["preflight"]["problems"][0]["message"]
    with factory() as s:
        assert s.get(Workspace, int(wid)).status == "draft"


def _dataset(**kw) -> DatasetRecord:
    return DatasetRecord(origin={"online": {}}, frozen_name="d", status="frozen", **kw)


@pytest.mark.parametrize(("dataset", "measurement", "codes"), [
    (_dataset(timing=True, load={"category": "idle", "c_typ": 2}),
     {"replay": "timed", "objective": "total_tpm_per_gpu"}, ["tpm_on_timed_low_load"]),
    (_dataset(timing=True, load={"category": "busy", "c_typ": 20}),
     {"replay": "timed", "objective": "total_tpm_per_gpu"}, []),
    (_dataset(timing=False, load={"category": "moderate", "c_typ": 6}),
     {"replay": {"fixed": {"concurrency": 32}}}, ["concurrency_off_traffic"]),
    (_dataset(timing=False, load={"category": "moderate", "c_typ": 6}),
     {"replay": {"fixed": {"concurrency": 8}}}, []),
    (_dataset(timing=False, load={"category": "unclear"}), {"replay": "timed"},
     ["timed_needs_timing", "load_unclear"]),
    (_dataset(timing=True, load={"category": "busy", "c_typ": 9}),
     {"replay": "timed", "objective": "e2e_latency_ms@p90", "equivalent_tpm": True},
     ["equivalent_tpm_surrogate"]),
])
def test_each_measurement_check_fires_on_its_case(dataset, measurement, codes):
    assert [c["code"] for c in measure.checks(dataset, measurement)] == codes


def test_a_fixed_replay_defaults_to_the_traffics_concurrency():
    d = _dataset(timing=False, load={"category": "moderate", "c_typ": 6.4})
    search, final = measure.specs(d, {"quality": []})
    assert search["schedule"] == "closed" and search["concurrency"] == 6 and final is None
    with pytest.raises(measure.MeasurementRefused):
        measure.specs(d, {"replay": "timed"})


async def test_the_checks_answer_before_anything_is_saved(stack):  # noqa: F811
    http, sup, factory, configs = stack
    with factory() as s:
        s.add(DatasetRecord(id=7, origin={"online": {}}, status="frozen", timing=True,
                            frozen_name="x", load={"category": "moderate", "c_typ": 6}))
        s.commit()
    r = await http.post("/benchmarks/check", json={
        "dataset": "7", "measurement": {"replay": "timed", "objective": "total_tpm_per_gpu"}})
    assert r.status_code == 200
    assert [c["code"] for c in r.json()["checks"]] == ["tpm_on_timed_low_load"]
    assert r.json()["measurement"]["quality"] == [{"task": "gpqa_diamond", "floor": None}]


async def test_dataset_retries_are_scoped_to_the_submitting_account(stack):  # noqa: F811
    from app.core.auth import create_token
    from app.db.models import User

    http, _, factory, _ = stack
    with factory.begin() as s:
        other = User(id=2, username="alice", role="user", password_hash="x")
        s.add(other)
        token = create_token(other)
        s.add(DatasetRecord(actor="admin", idempotency_key="legacy"))
    body = {"synthetic": {"requests": 10}}
    key = {"Idempotency-Key": "same"}
    first = await http.post("/datasets", json=body, headers=key)
    assert first.status_code == 202
    assert (await http.post("/datasets", json=body, headers=key)).json()["id"] == first.json()["id"]
    own = await http.post("/datasets", json=body,
                          headers={**key, "Authorization": "Bearer " + token})
    assert own.status_code == 202 and own.json()["id"] != first.json()["id"]
    legacy = await http.post("/datasets", json=body, headers={"Idempotency-Key": "legacy"})
    assert legacy.status_code == 409 and legacy.json()["error"]["code"] == "state_conflict"
    invalid = await http.post("/datasets", json=body, headers={"Idempotency-Key": "a" * 129})
    assert invalid.status_code == 422


async def test_manual_cleanup_requires_the_account_or_admin(stack):  # noqa: F811
    from app.core.auth import create_token
    from app.db.models import User

    http, sup, factory, _ = stack
    with factory.begin() as s:
        alice = User(id=2, username="alice", role="user", password_hash="x")
        bob = User(id=3, username="bob", role="user", password_hash="x")
        s.add_all([alice, bob])
        owner = {"Authorization": "Bearer " + create_token(alice)}
        other = {"Authorization": "Bearer " + create_token(bob)}
        # An old display name cannot prove ownership of an unassigned dataset.
        legacy = DatasetRecord(actor="bob", origin={"synthetic": {}}, status="frozen")
        s.add(legacy)

    endpoint = discovery.EndpointRef(SERVED, ADDRESS).id
    created = await http.post("/datasets", json={"online": {"endpoint": endpoint}}, headers=owner)
    assert created.status_code == 202
    path = f"/datasets/{created.json()['id']}"
    _ticks(sup, 2)
    metadata = await http.get(path, headers=other)
    assert metadata.json()["status"] == "frozen"
    denied = await http.delete(path, headers=other)
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "forbidden"
    assert not FakeProfiles.deleted
    assert (await http.get(path, headers=owner)).json()["status"] == "frozen"
    assert (await http.delete(path, headers=owner)).status_code == 202
    assert FakeProfiles.deleted == [metadata.json()["frozen_name"]]
    assert (await http.delete(f"/datasets/{legacy.id}", headers=other)).status_code == 403
    assert (await http.delete(f"/datasets/{legacy.id}")).json()["status"] == "content_deleted"


async def test_a_dataset_keeps_its_row_when_its_content_goes(stack):  # noqa: F811
    http, sup, factory, configs = stack
    endpoint = discovery.EndpointRef(SERVED, ADDRESS).id
    r = await http.post("/datasets", json={"online": {"endpoint": endpoint, "layout": "closed"},
                                           "retention_days": 30})
    assert r.status_code == 202 and r.json()["status"] == "building"
    did = r.json()["id"]
    _ticks(sup, 2)
    d = (await http.get(f"/datasets/{did}")).json()
    assert d["status"] == "frozen" and d["layout"] == "closed" and not d["timing"]
    gone = await http.delete(f"/datasets/{did}")
    assert gone.json()["status"] == "content_deleted"
    assert FakeProfiles.deleted == [d["frozen_name"]]
    assert (await http.get(f"/datasets/{did}/content")).status_code == 409
    bad = await http.post("/datasets", json={"online": {"endpoint": "nope"}})
    assert bad.status_code == 404


async def test_a_target_change_is_a_new_revision(stack):  # noqa: F811
    http, sup, factory, configs = stack
    t = (await http.post("/targets", json={"model": {"hf_id": MODEL}, "card_type": "H100",
                                           "benchmark": "bench",
                                           "objective": "total_tpm_per_gpu"})).json()
    r = await http.patch(f"/targets/{t['id']}", json={
        "redlines": [{"metric": "ttft_ms@p99", "op": "<=", "value": 2000}]})
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == 2 and r.json()["redlines"][0]["metric"] == "ttft_ms@p99"
    first = (await http.get(f"/targets/{t['id']}", params={"revision": 1})).json()
    assert first["redlines"] == []
    bad = await http.patch(f"/targets/{t['id']}", json={"model": {"hf_id": "other"}})
    assert bad.status_code == 422


def test_a_config_with_no_served_name_is_served_under_the_weights_name():
    """A live import drops the replica's served name (how it is reached, not
    how it serves); its jobs launch under the name the weights' path gives."""
    from app.control.orchestrator.jobs import plan_for
    from app.db.models import ConfigRecord, Job

    recipe = {"chart": {"name": "sglang", "version": "1.0.0"},
              "values": {"image": {"repository": "lmsysorg/sglang", "tag": "v0.5.19"},
                         "model": {"gpus": 1}, "extraArgs": []}}
    job = Job(config=ConfigRecord(recipe=recipe, files={}), model_path="/mnt/models/Model-A1/",
              node_names=[])
    plan = plan_for(job)
    assert plan.served_model_name == "Model-A1"
    assert plan.recipe["values"]["model"] == {"gpus": 1, "name": "Model-A1"}
    assert "name" not in recipe["values"]["model"], "the config itself is not changed"
    named = {**recipe, "values": {**recipe["values"], "model": {"gpus": 1, "name": "x"}}}
    assert plan_for(Job(config=ConfigRecord(recipe=named, files={}), model_path="/m/y",
                        node_names=[])).served_model_name == "x"


async def test_a_workspace_job_serves_under_the_targets_served_name(stack):  # noqa: F811
    from sqlalchemy import select

    from app.control.orchestrator.jobs import plan_for
    from app.db.models import ConfigRecord, Job, TargetRevision
    from tests.test_workspaces import _workspace

    http, _, factory, configs = stack
    ws = await _workspace(http, configs)
    with factory() as s:
        w = s.get(Workspace, int(ws["id"]))
        rev = s.scalars(select(TargetRevision).where(
            TargetRevision.target_id == w.target_id)).one()
        rev.document = {**rev.document, "model": {"hf_id": "Qwen/Qwen3.6",
                                                  "served_name": "qwen-prod"}}
        config = s.get(ConfigRecord, int(configs[0]))
        recipe = dict(config.recipe or {})
        recipe["values"] = {**(recipe.get("values") or {}), "model": {"gpus": 1}}
        job = Job(config=ConfigRecord(recipe=recipe, files={}), model_path="/models/qwen",
                  node_names=[], workspace_id=w.id)
        s.commit()
        with s.no_autoflush:
            s.add(job)
            assert plan_for(job).served_model_name == "qwen-prod"
        s.expunge(job)


def test_setup_refuses_an_objective_the_benchmark_never_reports():
    """The timed default, e2e latency at p90, is one the replay reports; a
    percentile it does not is refused at setup, before a run has nothing to
    score."""
    from app.workspaces.setup import _objective_problem

    d = _dataset(id=1, timing=True, load={"category": "idle", "c_typ": 2})
    search, _ = measure.specs(d, {"replay": "timed", "quality": []})
    default = {"objective": measure.objective_of({}, "timed")}
    assert default["objective"]["metric"] == "e2e_latency_ms@p90"
    assert _objective_problem(default, search) is None
    assert "never reports e2e_latency_ms@mean" in _objective_problem(
        {"objective": {"metric": "e2e_latency_ms@mean"}}, search)


def test_a_timed_replay_that_eats_the_grant_is_called_out():
    d = _dataset(timing=True, requests=1412, load={"category": "idle", "c_typ": 1.5},
                 summary={"replay_minutes": 85.0})
    m = {"replay": "timed", "quality": []}
    assert measure.checks(d, m) == [], "without a grant nothing to weigh it against"
    (long,) = measure.checks(d, m, hours=3)
    assert long["code"] == "timed_replay_long" and "about 2 config(s)" in long["message"]
    assert long["suggest"][0] == "requests:350", "a replay of about 22 minutes"
    assert measure.checks(d, m, hours=12) == []


def _frozen(factory, name: str, endpoint: str, **kw) -> str:
    from app.workspaces.core import now

    with factory() as s:
        row = DatasetRecord(name=name, status="frozen", layout="timed", timing=True,
                            frozen_name=name, requests=300, frozen_at=now(),
                            origin={"online": {"endpoint": endpoint, "window_hours": 24}},
                            load={"category": "moderate", "c_typ": 6}, **kw)
        s.add(row)
        s.commit()
        return str(row.id)


@pytest.mark.parametrize("quality_score", [0.7, 0.4, None])
async def test_held_out_search_datasets_keep_the_validation_dataset_out(
        stack, _llmbench, monkeypatch, quality_score):  # noqa: F811
    from app.workspaces import setup as setup_book

    # The stand-in stack measures a sweep metric, which a replay never
    # reports; that refusal has its own test.
    monkeypatch.setattr(setup_book, "_objective_problem", lambda chosen, spec: None)
    http, sup, factory, configs = stack
    endpoint = discovery.EndpointRef(SERVED, ADDRESS).id
    validation = _frozen(factory, "validation-ds", endpoint)
    screen = _frozen(factory, "screen-ds", endpoint)
    await http.post("/agents", json={"kind": "minimal", "version": "0.1", "contract": "1",
                                     "hosting": "external"})
    body = {
        "name": "held out",
        "target": {"model": {"hf_id": MODEL, "served_name": SERVED}, "model_path": "/models/q",
                   "workload": {"dataset": validation},
                   "measurement": {"replay": "timed",
                                   "quality": [{"task": "gpqa_diamond", "floor": 0.6}],
                                   "objective": METRIC}},
        "search": {"start": {"config": configs[0]},
                   "datasets": {"held_out": {"search_on": [screen]}}},
        "grant": {"nodes": ["node-1"], "cards_per_node": 4, "hours": 2},
        "agent": {"kind": "minimal"}}
    made = (await http.post("/targets", json={
        "model": {"hf_id": MODEL}, "card_type": "H100", "benchmark": "bench",
        "objective": "total_tpm_per_gpu"})).json()
    without_setup = await http.post("/workspaces", json={**body, "target": {"id": made["id"]}})
    assert without_setup.status_code == 422, "held-out search datasets are locked by Setup"
    r = await http.post("/workspaces", json=body)
    assert r.status_code == 201, r.text
    wid = r.json()["id"]
    _ticks(sup, 2)
    setup = (await http.get(f"/workspaces/{wid}/setup")).json()
    assert [s["status"] for s in setup["steps"]] == ["done"] * 5, setup
    lock = {s["step"]: s for s in setup["steps"]}["lock"]
    assert list(lock["search_benchmarks"]) == [screen]
    assert len(_llmbench) == 3, "search, final, and the searched dataset's own benchmark"
    assert "search_overlaps_validation" in [c["code"] for c in setup["checks"]]

    await http.post(f"/workspaces/{wid}/confirm", json={})
    _ticks(sup, 1)
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    held = await http.post(f"/workspaces/{wid}/jobs", headers=agent,
                           json={"config": configs[0], "dataset": "validation"})
    assert held.status_code == 409 and held.json()["error"]["code"] == "held_out"
    jobs = [(await http.post(f"/workspaces/{wid}/jobs", headers=agent,
                             json={"config": c})).json() for c in configs[:2]]
    assert all(j["dataset"] == screen for j in jobs), jobs
    assert jobs[0]["benchmark"] == lock["search_benchmarks"][screen]["id"]
    _ticks(sup, 12)
    rows = (await http.get(f"/workspaces/{wid}/results", headers=agent)).json()["items"]
    assert {r["dataset"] for r in rows} == {screen}
    assert all(r["feasible"] for r in rows), rows
    assert all(not r["decisions"][0]["missing"] for r in rows)
    none = (await http.get(f"/workspaces/{wid}/results", params={"dataset": "validation"},
                           headers=agent)).json()["items"]
    assert none == [], "nothing was searched on the held-out dataset"
    best = next(r for r in rows if r["config"]["id"] == configs[1])
    # Only the final check runs OpenCompass alongside the throughput module.
    poll = sup.bench.poll

    def with_quality(ref):
        outcome = poll(ref)
        if quality_score is not None:
            outcome.metrics["opencompass.gpqa_diamond"] = quality_score
        return outcome

    monkeypatch.setattr(sup.bench, "poll", with_quality)
    await http.post(f"/workspaces/{wid}/results/{best['id']}/declare", headers=agent,
                    json={"as": "final"})
    with factory() as s:
        from sqlalchemy import select

        from app.db.models import Job
        finals = s.scalars(select(Job).where(Job.workspace_id == int(wid),
                                             Job.final.is_(True))).all()
        assert sorted(j.config_id for j in finals) == sorted(int(c) for c in configs[:2]), \
            "the declared config and the start, both on the validation dataset"
        assert {j.benchmark_slug for j in finals} == {lock["final_benchmark"]}
    _ticks(sup, 10)
    checked = (await http.get(f"/workspaces/{wid}/results/{best['id']}", headers=agent)).json()
    check = checked["final_check"]
    if quality_score is None or quality_score < 0.6:
        assert check["status"] == "failed" and not checked["declared"]
        problem = check["problems"][0]
        assert problem["path"] == "accuracy[gpqa_diamond]"
        reason = "not reported" if quality_score is None else "below its floor"
        assert reason in problem["message"]
        assert checked["annotations"]["final_check"]["result_id"]
        retry = (await http.post(f"/workspaces/{wid}/results/{best['id']}/declare",
                                 headers=agent, json={"as": "final"})).json()
        assert retry["final_check"]["status"] == "running"
        assert retry["final_check"]["start_job"] != check["start_job"]
        assert "final_check" not in retry["annotations"]
        return
    assert check["status"] == "passed" and check["start_job"], check
    assert isinstance(check["gain"], float)
    summary = (await http.get(f"/workspaces/{wid}/summary")).json()
    assert summary["final"]["gain"] == check["gain"] and "search_gain" in summary["final"]
    report = (await http.get(f"/workspaces/{wid}/report")).text
    assert f"dataset {screen}" in report and "held out" in report, report

    from app.api import catalog_export as catalog_route

    async def new_model(url, name, hf, transport=None):
        return None, ""

    monkeypatch.setattr(catalog_route, "lookup", new_model)
    r = await http.post("/handoffs", json={
        "config": best["config"]["id"], "evidence": {"workspace": {"id": wid,
                                                                   "result": best["id"]}},
        "to": {"catalog": {"model": "qwen3-6", "hf": "Qwen/Qwen3.6"}}})
    h = r.json()
    assert h["status"] == "preview", h["problems"]
    assert [v["role"] for v in h["preview"]["variants"]] == ["baseline", "optimized"], \
        "both from the final check: the only benchmark the config and the start both ran"


async def test_two_refusals_leave_setup_and_an_unrelated_allocation_live(stack, monkeypatch):  # noqa: F811
    from datetime import timedelta

    from app.datasets.profiles import DatasetProfileError
    from app.db.models import Allocation
    from app.workspaces import core

    http, sup, factory, configs = stack
    ws = await _workspace(http, configs)
    path = f"/workspaces/{ws['id']}"
    await http.post(f"{path}/confirm")
    moment = core.now()
    monkeypatch.setattr(dataset_book, "now", lambda: moment)
    attempts = []

    def release(self, name, **kwargs):
        attempts.append(name)
        if name == "busy":
            raise DatasetProfileError("still referenced", status=409)
        if name == "foreign":
            raise DatasetProfileError("forbidden", status=403)
        if name == "offline":
            raise TimeoutError("try later")
        if name == "broken":
            raise ValueError("bad data")

    monkeypatch.setattr(FakeProfiles, "release_frozen", release)
    with factory() as db:
        for name in ("busy", "foreign", "offline", "broken", "gone"):
            db.add(DatasetRecord(
                name=name, origin={"online": {}}, frozen_name=name, status="frozen",
                profile_name=name, frozen_build_id="b1", sha256="d" * 64,
                retention_days=1, frozen_at=moment - timedelta(days=2),
            ))
        db.commit()
    _ticks(sup, 1)
    assert (await http.get(path)).json()["status"] == "running"
    await http.post(f"{path}/stop")
    monkeypatch.setattr(core, "STOP_GRACE", timedelta(0))
    moment += timedelta(seconds=31)
    _ticks(sup, 3)
    done = (await http.get(path)).json()
    assert done["status"] == "stopped"
    with factory() as db:
        rows = {row.name: row for row in db.query(DatasetRecord)}
        assert rows["busy"].cleanup_attempts == 2
        assert rows["busy"].cleanup_status == "in_use" and rows["busy"].cleanup_retry_at
        assert rows["busy"].cleanup_error.endswith("still referenced")
        assert rows["foreign"].cleanup_status == "permission_denied"
        assert rows["offline"].cleanup_attempts == 2 and rows["broken"].cleanup_attempts == 2
        assert rows["gone"].status == "content_deleted"
        assert db.get(Allocation, int(done["allocation"]["id"])).status == "released"
        assert db.get(Node, 1).state == NodeState.AVAILABLE
    assert attempts.count("foreign") == attempts.count("gone") == 1
    assert attempts.count("busy") == 2


async def test_frozen_identity_and_local_execution_pins(stack, monkeypatch):  # noqa: F811
    from app.db.models import Job

    _, _, factory, configs = stack
    with factory() as db:
        row = DatasetRecord(origin={"online": {}}, profile_name="sample",
                            profile_id=1, build_row_id=1, status="building")
        db.add(row)
        db.commit()
        FakeProfiles.builds[1] = {"looks": 1}
        original = FakeProfiles.freeze
        monkeypatch.setattr(FakeProfiles, "freeze", lambda *a: {
            **original(*a), "source_build_id": "someone-else",
        })
        dataset_book.advance(db)
        assert row.status == "failed" and not row.frozen_name
        row.status = "building"
        monkeypatch.setattr(FakeProfiles, "freeze", original)
        dataset_book.advance(db)
        assert row.status == "frozen"
        job = Job(config_id=int(configs[0]), benchmark_slug="p",
                  benchmark_pin={"dataset_sha256": row.sha256})
        db.add(job)
        db.flush()
        for state in ("queued", "benchmarking", "queued"):
            job.status = state
            with pytest.raises(dataset_book.DatasetRefused, match="job"):
                dataset_book.delete_content(db, row, actor="test")
        job.status = "done"
        ws = Workspace(owner_id=1, status="draft",
                       setup={"steps": {"workload": {"dataset": str(row.id)}}})
        db.add(ws)
        db.flush()
        with pytest.raises(dataset_book.DatasetRefused, match="workspace"):
            dataset_book.delete_content(db, row, actor="test")
        raw = {"datasets": {"held_out": {"search_on": [str(row.id)]}}}
        for ws.setup, ws.search in (
            ({"input": {"search": raw}}, {}),
            ({}, {"pending": raw}),
            ({}, {"search_datasets": [str(row.id)]}),
            ({}, {"benchmarks": {"other": {"dataset_sha256": row.sha256}}}),
        ):
            db.flush()
            with pytest.raises(dataset_book.DatasetRefused, match="workspace"):
                dataset_book.delete_content(db, row, actor="test")
        ws.status = "stopped"
        dataset_book.delete_content(db, row, actor="test")
        assert row.status == "content_deleted" and job.benchmark_pin["dataset_sha256"] == row.sha256
