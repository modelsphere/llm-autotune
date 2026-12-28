"""The workspace's message thread, its events, pause and resume, and its
summary (plan P3), through /api/v1 and the worker's ticks."""

from __future__ import annotations

from sqlalchemy import select

from app.db.models import Allocation, Workspace
from tests.test_workspaces import _ticks, _workspace, stack  # noqa: F401


async def _running(http, sup, configs, capabilities=()):
    if capabilities:
        r = await http.post("/agents", json={"kind": "chatty", "version": "1", "contract": "1",
                                             "hosting": "external",
                                             "capabilities": list(capabilities)})
        assert r.status_code == 201, r.text
    ws = await _workspace(http, configs)
    wid = ws["id"]
    if capabilities:
        with sup.session_factory() as s:
            row = s.get(Workspace, int(wid))
            row.agent = {**row.agent, "kind": "chatty", "capabilities": list(capabilities)}
            s.commit()
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 1)
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    return wid, {"Authorization": f"Bearer {token}"}


async def test_the_thread_carries_steers_asks_and_answers_by_the_contract(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs, capabilities=("steer", "ask"))
    msgs = f"/workspaces/{wid}/messages"

    steer = await http.post(msgs, json={"kind": "steer", "text": "Leave speculative decoding."},
                            headers={"Idempotency-Key": "s1"})
    assert steer.status_code == 201, steer.text
    again = await http.post(msgs, json={"kind": "steer", "text": "Leave speculative decoding."},
                            headers={"Idempotency-Key": "s1"})
    assert again.json()["id"] == steer.json()["id"]
    query = await http.post(msgs, json={"kind": "query", "text": "How is it going?"})
    assert query.status_code == 422 and query.json()["error"]["code"] == "not_supported_by_agent"
    as_agent = await http.post(msgs, json={"kind": "steer", "text": "x"}, headers=agent)
    assert as_agent.status_code == 422, "the agent does not steer"

    blocking = await http.post(msgs, json={"kind": "ask", "text": "tp=4?", "blocking": True,
                                           "default": "stay"}, headers=agent)
    assert blocking.json()["error"]["code"] == "blocking_not_allowed"
    for invalid in ([1], {"blocking": True}):
        bad = await http.post(msgs, json={"kind": "ask", "text": "tp=4?", "default": "stay",
                                          "annotations": invalid}, headers=agent)
        assert bad.status_code == 422
    no_default = await http.post(msgs, json={"kind": "ask", "text": "tp=4?"}, headers=agent)
    assert no_default.status_code == 422
    ask = (await http.post(msgs, json={"kind": "ask", "text": "Shall I try tp=4?",
                                       "default": "Without an answer I stay at tp=2."},
                           headers=agent)).json()
    assert ask["status"] == "open" and ask["default"].startswith("Without")
    assert [m["id"] for m in (await http.get(msgs, params={"open": True})).json()["items"]] == [
        ask["id"]]
    own = await http.post(msgs, json={"kind": "answer", "text": "yes", "in_reply_to": ask["id"]},
                          headers=agent)
    assert own.status_code == 422, "the agent does not answer its own question"
    body = {"kind": "answer", "text": "Yes, try it.", "in_reply_to": ask["id"]}
    key = {"Idempotency-Key": "first-reply"}
    answer = await http.post(msgs, json=body, headers=key)
    assert answer.status_code == 201 and answer.json()["in_reply_to"] == ask["id"]
    again = await http.post(msgs, json=body, headers=key)
    assert again.status_code == 201 and again.json()["id"] == answer.json()["id"]
    for headers in (key, {}, {"Idempotency-Key": "second-tab"}):
        conflict = await http.post(msgs, json={**body, "text": "Try it later."}, headers=headers)
        assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "state_conflict"
    reused = await http.post(msgs, json={**body, "kind": "steer"}, headers=key)
    assert reused.status_code == 409
    assert (await http.get(msgs, params={"open": True})).json()["items"] == []

    inbox = (await http.get(f"/workspaces/{wid}/agent/inbox", headers=agent)).json()["items"]
    assert [m["kind"] for m in inbox] == ["notice", "steer", "answer"]
    assert inbox[0]["notice"]["type"] == "started" and "started" in inbox[0]["body"]
    assert inbox[1]["text"] == "Leave speculative decoding." and inbox[1]["from"] == "admin"

    events = (await http.get(f"/workspaces/{wid}/events", headers=agent)).json()["items"]
    kinds = [e["kind"] for e in events]
    assert kinds[:4] == ["workspace.created", "workspace.confirmed", "workspace.notice",
                         "workspace.running"]
    assert kinds.count("workspace.message") == 3, "steer, ask, answer: the retry made none"
    assert all(e["subject"] == {"type": "workspace", "id": wid} for e in events)
    later = (await http.get(f"/workspaces/{wid}/events",
                            params={"after": events[-2]["id"]})).json()["items"]
    assert [e["id"] for e in later] == [events[-1]["id"]]


async def test_pause_gives_the_cards_back_and_resume_takes_up_the_time_left(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs)
    job = (await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[1]},
                           headers=agent)).json()
    dep = (await http.post(f"/workspaces/{wid}/deployments", json={"config": configs[2]},
                           headers=agent)).json()
    _ticks(sup, 2)
    refused = await http.post(f"/workspaces/{wid}/pause", headers=agent)
    assert refused.status_code == 403, "a person pauses"
    paused = await http.post(f"/workspaces/{wid}/pause")
    assert paused.status_code == 202 and paused.json()["status"] == "paused"
    _ticks(sup, 4)
    assert (await http.get(f"/jobs/{job['id']}", headers=agent)).json()["status"] == "cancelled"
    assert (await http.get(f"/workspaces/{wid}/deployments/{dep['id']}",
                           headers=agent)).json()["status"] in ("released", "releasing")
    with factory() as s:
        first = s.scalars(select(Allocation).order_by(Allocation.id)).first()
        assert first.status == "released"
    beat = await http.post(f"/workspaces/{wid}/agent/heartbeat", json={"doing": "waiting"},
                           headers=agent)
    assert beat.status_code == 200, "a paused workspace's agent stays reachable"
    late = await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[1]}, headers=agent)
    assert late.status_code == 409

    resumed = await http.post(f"/workspaces/{wid}/resume")
    assert resumed.json()["status"] == "waiting"
    _ticks(sup, 1)
    back = (await http.get(f"/workspaces/{wid}")).json()
    assert back["status"] == "running"
    with factory() as s:
        second = s.scalars(select(Allocation).order_by(Allocation.id.desc())).first()
        assert second.id != first.id and second.status == "held"
        assert 115 <= second.minutes <= 120, "the time left, not the whole grant again"
    inbox = (await http.get(f"/workspaces/{wid}/agent/inbox", headers=agent)).json()["items"]
    assert [m["notice"]["type"] for m in inbox if m["kind"] == "notice"] == [
        "started", "pause", "resumed"]

    again = (await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[1]},
                             headers={**agent, "Idempotency-Key": "after"})).json()
    _ticks(sup, 8)
    assert (await http.get(f"/jobs/{again['id']}", headers=agent)).json()["status"] == "done"
    summary = (await http.get(f"/workspaces/{wid}/summary", headers=agent)).json()
    assert summary["status"] == "running" and summary["best"]["config"] == configs[1]
    assert summary["start"]["config"] == configs[0] and summary["start"]["runs"] == 0
    assert summary["usage"]["card_hours"] == summary["usage"]["hours"] * 4
    assert {t["direction"] for t in summary["tried"]} == {"memory and KV cache"}

    await http.post(f"/workspaces/{wid}/pause")
    stopped = await http.post(f"/workspaces/{wid}/stop")
    assert stopped.json()["status"] == "stopped", "a paused workspace stops at once"


async def test_agent_events_compare_and_the_model(stack):  # noqa: F811
    http, sup, factory, configs = stack
    wid, agent = await _running(http, sup, configs)
    base = f"/workspaces/{wid}"
    bad = await http.post(f"{base}/agent/events", json={"kind": "round"}, headers=agent)
    assert bad.status_code == 422
    person = await http.post(f"{base}/agent/events", json={"kind": "agent.round"})
    assert person.status_code == 403
    made = await http.post(f"{base}/agent/events", headers=agent, json={
        "kind": "agent.round_digest", "text": "tried cuda graphs", "data": {"gain": False}})
    assert made.status_code == 201, made.text
    assert made.json()["kind"] == "agent.round_digest"
    assert made.json()["data"]["text"] == "tried cuda graphs"
    listed = (await http.get(f"{base}/events", params={"kind": "agent.round_digest"})).json()
    assert [e["id"] for e in listed["items"]] == [made.json()["id"]]

    jobs = [(await http.post(f"{base}/jobs", json={"config": c}, headers=agent)).json()["id"]
            for c in (configs[0], configs[1])]
    _ticks(sup, 10)
    side = (await http.get(f"{base}/compare", params={"jobs": ",".join(jobs)},
                           headers=agent)).json()
    assert side["reference"] == jobs[0] and side["jobs"][1]["objective_change_pct"] == 20.0
    row = next(m for m in side["metrics"] if m["metric"].endswith("total_tpm_card_norm"))
    assert row["values"] == [100.0, 120.0] and row["change_pct"] == [20.0]
    one = await http.get(f"{base}/compare", params={"jobs": jobs[0]}, headers=agent)
    assert one.status_code == 422
    unknown = await http.get(f"{base}/compare", params={"jobs": f"{jobs[0]},999"},
                             headers=agent)
    assert unknown.status_code == 404

    model = (await http.get(f"{base}/model", headers=agent)).json()
    assert model["model_path"] == "/models/qwen" and model["status"] == "not read"


async def test_event_page_cursors_resume_without_replaying_or_skipping(stack):  # noqa: F811
    http, sup, _, configs = stack
    wid, agent = await _running(http, sup, configs, capabilities=("steer",))
    w = f"/workspaces/{wid}"
    for name in ("first", "second", "third"):
        made = await http.post(w + "/messages", json={"kind": "steer", "text": name})
        assert made.status_code == 201, made.text
    for suffix in ("/messages", "/events"):
        path = w + suffix
        items = (await http.get(path)).json()["items"]
        assert len(items) >= 3
        first = (await http.get(path, params={"limit": 2})).json()
        cursor = first["next_cursor"]
        assert cursor == first["items"][-1]["id"]
        for params in ({"after": cursor}, {"cursor": cursor}, {"cursor": cursor, "after": cursor}):
            page = (await http.get(path, params=params)).json()
            assert first["items"] + page["items"] == items
            assert page["next_cursor"] is None
        last = (await http.get(path, params={"after": items[-1]["id"]})).json()
        assert last["items"] == []
        bad = await http.get(path, params={"after": cursor, "cursor": "0"})
        assert bad.status_code == 422
        assert bad.json()["error"]["problems"][0]["path"] == "/cursor"

    inbox = (await http.get(w + "/agent/inbox", headers=agent)).json()
    page = await http.get(w + "/agent/inbox", params={"after": inbox["next"]}, headers=agent)
    assert page.json() == {"items": [], "next": inbox["next"]}


async def test_job_events_reject_bad_cursor_and_page_over_all_events(stack):  # noqa: F811
    http, sup, _, configs = stack
    wid, agent = await _running(http, sup, configs)
    made = await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[0]}, headers=agent)
    _ticks(sup, 10)
    path = f"/jobs/{made.json()['id']}/events"
    items = (await http.get(path)).json()["items"]
    assert len(items) > 1
    first = (await http.get(path, params={"limit": 1})).json()
    rest = (await http.get(path, params={"cursor": first["next_cursor"]})).json()
    assert first["items"] + rest["items"] == items
    refused = await http.get(path, params={"cursor": "bad-position"})
    assert refused.status_code == 422
    assert refused.json()["error"]["problems"][0]["path"] == "/cursor"


async def test_malformed_positions_are_never_silently_read_as_page_one(stack):  # noqa: F811
    http, sup, _, configs = stack
    wid, agent = await _running(http, sup, configs)
    w = f"/workspaces/{wid}"
    targets = [(path, "cursor", {}) for path in (
        "/jobs", "/workspaces", "/datasets", "/configs", "/models",
        "/endpoints", "/handoffs",
    )] + [
        (w + "/events", "after", {}),
        (w + "/messages", "after", {}),
        (w + "/agent/inbox", "after", agent),
    ]
    for path, name, headers in targets:
        for cursor in ("bad-position", "-1", "2147483648", "9" * 50, "²"):
            params = {name: cursor}
            if path == "/endpoints":
                params["model"] = "qwen"
            response = await http.get(path, params=params, headers=headers)
            assert response.status_code == 422, (path, name, response.status_code)
            assert response.json()["error"]["problems"][0]["path"] == "/" + name
            assert "bad-position" not in response.text
