"""A shared ledger does not imply permission to transfer another person's evidence."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.api.v1 import handoffs
from app.core.auth import create_token
from app.db.models import Handoff, Job, User, Workspace
from tests.test_finish import _final
from tests.test_workspaces import stack  # noqa: F401


@pytest.fixture
def people(stack):  # noqa: F811
    with stack[2].begin() as session:
        users = [User(id=i, username=name, role="user", password_hash="x")
                 for i, name in enumerate(("alice", "bob"), start=2)]
        session.add_all(users)
        return [{"Authorization": "Bearer " + create_token(u)} for u in users]


async def test_the_receipt_and_publish_permission_follow_the_evidence(stack, people, monkeypatch):  # noqa: F811
    http, sup, factory, configs = stack
    owner, other = people
    wid, best = await _final(http, sup, factory, configs)
    evidence = {"workspace": {"id": wid, "result": best["id"]}}
    body = {"config": configs[1], "evidence": evidence, "to": {"catalog": {}}}
    with factory.begin() as s:
        s.get(Workspace, int(wid)).owner_id = 2
        hand = Handoff(status="preview", config_id=int(configs[1]), evidence=evidence,
                       to=body["to"], outcome={"preview": {"name": "private"}},
                       actor="bob", idempotency_key="sent")
        s.add(hand)
        s.flush()
        path = f"/handoffs/{hand.id}"

    for suffix in ("", f"?config={configs[1]}"):
        assert not (await http.get("/handoffs" + suffix, headers=other)).json()["items"]
        assert len((await http.get("/handoffs" + suffix, headers=owner)).json()["items"]) == 1
    assert (await http.get(f"/handoffs?workspace={wid}", headers=other)).status_code == 404
    assert (await http.get(path, headers=other)).status_code == 404
    assert (await http.get(path, headers=owner)).json()["preview"]["name"] == "private"
    assert (await http.get(path)).status_code == 200
    replay = await http.post("/handoffs", json=body, headers={**other, "Idempotency-Key": "sent"})
    assert replay.status_code == 404

    published = []

    async def publish(db, principal, outcome):
        published.append(principal.user.id)
        return {"ok": True}

    monkeypatch.setattr(handoffs, "_publish_catalog", publish)
    assert (await http.post(path + "/publish", headers=other)).status_code == 404
    assert (await http.post(path + "/publish", headers=owner)).status_code == 202
    assert (await http.post(path + "/publish", headers=owner)).status_code == 409
    assert published == [2]


async def test_only_owned_standalone_jobs_are_direct_evidence(stack, people, monkeypatch):  # noqa: F811
    http, _, factory, configs = stack
    owner, other = people
    with factory.begin() as s:
        job = Job(config_id=int(configs[0]), benchmark_slug="b", status="done",
                  submitted_by_id=2, created_by="bob", origin_kind="api")
        s.add(job)
        s.flush()
        jid = str(job.id)

    async def receive(*args):
        return {"entry": "1"}

    monkeypatch.setitem(handoffs.BUILTIN, "test", receive)
    body = {"config": configs[0], "evidence": {"job": jid}, "to": {"test": {}}}
    assert (await http.get(f"/jobs/{jid}", headers=other)).status_code == 200
    assert (await http.post("/handoffs", json=body, headers=other)).status_code == 404
    sent = await http.post("/handoffs", json=body, headers=owner)
    assert sent.status_code == 202 and sent.json()["status"] == "done"
    assert not (await http.get("/handoffs", headers=other)).json()["items"]
    assert len((await http.get("/handoffs", headers=owner)).json()["items"]) == 1
    with factory.begin() as s:
        s.get(Job, int(jid)).submitted_by_id = None
    assert (await http.post("/handoffs", json=body, headers=owner)).status_code == 404
    assert (await http.post("/handoffs", json=body)).status_code == 202


async def test_workspace_handoffs_use_final_results_and_respect_managed_approval(
    stack, people, monkeypatch,  # noqa: F811
):
    http, sup, factory, configs = stack
    owner, other = people
    wid, best = await _final(http, sup, factory, configs)
    with factory.begin() as s:
        ws = s.get(Workspace, int(wid))
        ws.owner_id = 2
        job = s.scalar(select(Job).where(
            Job.workspace_id == ws.id, Job.config_id == int(configs[1])))
        jid = str(job.id)

    async def receive(*args):
        return {"entry": "1"}

    monkeypatch.setitem(handoffs.BUILTIN, "test", receive)
    body = {"config": configs[1], "evidence": {"job": jid}, "to": {"test": {}}}
    assert (await http.post("/handoffs", json=body, headers=other)).status_code == 404
    assert (await http.post("/handoffs", json=body, headers=owner)).status_code == 409
    body["evidence"] = {"workspace": {"id": wid, "result": best["id"]}}
    assert (await http.post("/handoffs", json=body, headers=owner)).status_code == 202
    with factory.begin() as s:
        ws = s.get(Workspace, int(wid))
        ws.hands_off = ws.isolated = True
        ws.agent = {"hosting": "hosted"}
    assert (await http.post("/handoffs", json=body, headers=owner)).status_code == 403
    assert (await http.post("/handoffs", json=body)).status_code == 403
