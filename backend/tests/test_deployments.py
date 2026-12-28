"""Deployments (plan P3): the agent keeps configs up on the workspace's
allocation and benchmarks them as often as it likes. Through /api/v1 and the
worker's ticks, on the fakes the main-flow test uses."""

from __future__ import annotations

from sqlalchemy import select

from app.api.v1 import workspaces as route
from app.db.models import Job, Run, RunKind
from tests.test_workspaces import _ticks, _workspace, stack  # noqa: F401


async def _running(http, sup, configs, **grant):
    ws = await _workspace(http, configs)
    wid = ws["id"]
    if grant:
        # The helper's grant, with more: set before confirm, as a person would.
        from app.db.models import Workspace
        factory = sup.session_factory
        with factory() as s:
            row = s.get(Workspace, int(wid))
            row.grant = {**row.grant, **grant}
            s.commit()
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 1)
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    return wid, {"Authorization": f"Bearer {token}"}


async def test_deployments_are_kept_up_and_benchmarked_on_the_allocation(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs)
    base = f"/workspaces/{wid}/deployments"

    one = await http.post(base, json={"config": configs[1]},
                          headers={**agent, "Idempotency-Key": "d1"})
    assert one.status_code == 202, one.text
    assert one.json()["status"] == "launching" and one.json()["cards"] == 2
    again = await http.post(base, json={"config": configs[1]},
                            headers={**agent, "Idempotency-Key": "d1"})
    assert again.json()["id"] == one.json()["id"], "a retried POST gets the deployment it made"
    two = await http.post(base, json={"config": configs[2]}, headers=agent)
    assert two.status_code == 202, two.text
    over = await http.post(base, json={"config": configs[0]}, headers=agent)
    assert over.status_code == 409 and over.json()["error"]["code"] == "grant_exceeded"
    wrong = await http.post(base, json={"config": configs[0], "cards": 3}, headers=agent)
    assert wrong.status_code == 422 and wrong.json()["error"]["problems"][0]["path"] == "/cards"

    _ticks(sup, 4)
    d1 = (await http.get(f"{base}/{one.json()['id']}", headers=agent)).json()
    d2 = (await http.get(f"{base}/{two.json()['id']}", headers=agent)).json()
    assert d1["status"] == d2["status"] == "serving"
    assert d1["address"] and d1["idle_since"]
    assert sorted(d1["gpus"] + d2["gpus"]) == [0, 1, 2, 3], "both on the allocation's cards"

    # A job needs cards the deployments hold: it waits.
    # Reusing the deployment key on /jobs must never return the deployment.
    headers = {**agent, "Idempotency-Key": "d1"}
    waiting = (await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[0]},
                               headers=headers)).json()
    assert waiting["mode"] == "measure" and waiting["id"] != d1["id"]
    retried = await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[0]},
                              headers=headers)
    assert retried.json()["id"] == waiting["id"]
    # Two benchmarks of one deployment run one after the other.
    b1 = await http.post(f"{base}/{d1['id']}/benchmarks", json={},
                         headers={**agent, "Idempotency-Key": "b1"})
    assert b1.status_code == 202, b1.text
    assert b1.json()["mode"] == "bench" and b1.json()["deployment"] == d1["id"]
    retry = await http.post(f"{base}/{d1['id']}/benchmarks", json={"dataset": "validation"},
                            headers={**agent, "Idempotency-Key": "b1"})
    assert retry.json()["id"] == b1.json()["id"]
    changed = await http.post(f"{base}/{d1['id']}/benchmarks", json={"dataset": "other"},
                              headers={**agent, "Idempotency-Key": "b1"})
    assert changed.status_code == 409
    assert changed.json()["error"]["problems"][0]["path"] == "/dataset"
    b2 = (await http.post(f"{base}/{d1['id']}/benchmarks", headers=agent)).json()
    _ticks(sup, 1)
    with factory() as s:
        live = s.scalars(select(Run).where(Run.kind == RunKind.EXTERNAL.value,
                                           Run.status.not_in(["succeeded", "failed",
                                                              "killed"]))).all()
        assert len(live) == 1, "one benchmark at a time on one engine"
        assert live[0].gpu_indices == [] and live[0].endpoint_url == d1["address"]
    _ticks(sup, 6)
    for bench in (b1.json()["id"], b2["id"]):
        job = (await http.get(f"/jobs/{bench}", headers=agent)).json()
        assert job["status"] == "done", job
        assert [s["step"] for s in job["steps"]] == ["gate", "benchmark"]
    assert (await http.get(f"/jobs/{waiting['id']}", headers=agent)).json()["status"] == "queued"

    results = (await http.get(f"/workspaces/{wid}/results", headers=agent)).json()["items"]
    measured = {r["config"]["id"]: r for r in results}
    assert measured[configs[1]]["runs"] == 2 and measured[configs[1]]["objective"]["mean"] == 120
    assert configs[2] not in measured or measured[configs[2]]["runs"] == 0, (
        "a deployment alone is not a measurement")
    listed = (await http.get(f"/workspaces/{wid}/jobs", headers=agent)).json()["items"]
    assert {j["mode"] for j in listed} == {"measure", "bench"}, "deployments list apart"

    # Released, its cards go to the job that waited.
    gone = await http.delete(f"{base}/{d2['id']}", headers=agent)
    assert gone.status_code == 202 and gone.json()["status"] == "releasing"
    _ticks(sup, 8)
    assert (await http.get(f"{base}/{d2['id']}", headers=agent)).json()["status"] == "released"
    assert (await http.get(f"/jobs/{waiting['id']}", headers=agent)).json()["status"] == "done"
    late = await http.post(f"{base}/{d2['id']}/benchmarks", headers=agent)
    assert late.status_code == 409

    # Stop releases what is still up.
    await http.post(f"/workspaces/{wid}/stop", headers=agent)
    _ticks(sup, 4)
    assert (await http.get(f"{base}/{d1['id']}")).json()["status"] == "released"
    assert (await http.get(f"/workspaces/{wid}")).json()["status"] == "stopped"
    events = (await http.get(f"/workspaces/{wid}/events")).json()["items"]
    told = [(e["kind"], e["data"].get("deployment")) for e in events
            if e["kind"].startswith("deployment.")]
    assert ("deployment.serving", int(d1["id"])) in told
    assert ("deployment.released", int(d2["id"])) in told
    done = next(e for e in events if e["kind"] == "job.done"
                and e["data"]["job"] == int(b1.json()["id"]))
    assert done["data"]["mode"] == "bench" and done["data"]["deployment"] == int(d1["id"])


async def test_exec_taints_a_deployment_and_the_grant_caps_their_number(stack, monkeypatch):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs, max_deployments=1)
    base = f"/workspaces/{wid}/deployments"
    d = (await http.post(base, json={"config": configs[1]}, headers=agent)).json()
    capped = await http.post(base, json={"config": configs[2]}, headers=agent)
    assert capped.status_code == 409 and "max_deployments" in capped.text
    early = await http.post(f"{base}/{d['id']}/exec", json={"command": ["nvidia-smi"]},
                            headers=agent)
    assert early.status_code == 409, "not serving yet"
    _ticks(sup, 4)

    ran = []

    class Exec:
        name = "fake"

        def exec_in(self, handle, command, timeout):
            ran.append((handle.container_name, command, timeout))
            return 0, "GPU 0: H100\n"

    monkeypatch.setattr(route, "get_driver", lambda *a, **k: Exec())
    r = await http.post(f"{base}/{d['id']}/exec",
                        json={"command": ["sh", "-c", "nvidia-smi -L"], "timeout_seconds": 30},
                        headers=agent)
    assert r.status_code == 200, r.text
    assert r.json() == {"exit_code": 0, "stdout": "GPU 0: H100\n", "stderr": ""}
    assert ran[0][1] == "sh -c 'nvidia-smi -L'" and ran[0][2] == 30
    assert (await http.get(f"{base}/{d['id']}", headers=agent)).json()["tainted"] is True
    refused = await http.post(f"{base}/{d['id']}/benchmarks", headers=agent)
    assert refused.status_code == 409 and "tainted" in refused.text
    final = await http.post(f"{base}/{d['id']}/benchmarks", json={"final": True}, headers=agent)
    assert final.status_code == 422 and final.json()["error"]["code"] == "not_supported"
    log = await http.get(f"{base}/{d['id']}/log", headers=agent)
    assert log.status_code == 200
    with factory() as s:
        assert s.scalars(select(Job).where(Job.mode == "deploy")).one().status == "serving"


async def test_a_refused_deployment_leaves_no_job_behind(stack):  # noqa: F811
    """The caller commits after a refusal: the job it was refused is gone."""
    import pytest

    from app.db.models import Workspace
    from app.workspaces import core

    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs, max_deployments=0)
    with factory() as s:
        before = s.scalars(select(Job.id)).all()
        ws = s.get(Workspace, int(wid))
        with pytest.raises(core.WorkspaceRefused):
            core.add_deployment(s, ws, s.get(core.ConfigRecord, int(configs[1])), actor="t")
        s.commit()
        assert s.scalars(select(Job.id)).all() == before


async def test_a_multi_node_config_is_refused_by_name(stack):  # noqa: F811
    """A workspace places each launch on one machine: a two-node config
    would wait for cards no machine has."""
    from app.db.models import ConfigRecord

    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs)
    with factory() as s:
        row = s.get(ConfigRecord, int(configs[1]))
        recipe = dict(row.recipe)
        recipe["values"] = {**recipe.get("values", {}), "lws": {"enabled": True, "size": 2}}
        row.recipe = recipe
        s.commit()
    for path in ("deployments", "jobs"):
        r = await http.post(f"/workspaces/{wid}/{path}", json={"config": configs[1]},
                            headers=agent)
        assert r.status_code == 422 and r.json()["error"]["code"] == "not_supported", r.text


async def test_a_jobs_run_reads_like_any_run(stack):  # noqa: F811
    """GET /runs/{id} on a job's run (a Hub entry, a workspace's measurement):
    no campaign behind it, its config record's recipe instead."""
    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs)
    job = (await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[1]},
                           headers=agent)).json()
    _ticks(sup, 4)
    with factory() as s:
        run = s.scalars(select(Run).where(Run.job_id == int(job["id"]))).first()
    r = await http.get(f"http://t/api/runs/{run.id}")
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["job_id"] == int(job["id"]) and detail["campaign_id"] is None
    assert detail["image"] == "img:1" and detail["results"]
