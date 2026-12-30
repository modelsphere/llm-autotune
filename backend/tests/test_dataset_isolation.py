"""Keep the scheduling tick independent of LLMBench dataset maintenance."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from app.db.models import DatasetRecord, Event, ReplayDataset
from app.evaluation.llmbench import LLMBenchClient
from app.workspaces import datasets
from tests.test_replay_datasets import _profile, _supervisor
from tests.test_workspaces import stack  # noqa: F401


def _mock_bench(monkeypatch, handler):
    calls = []
    waits = []

    def send(request):
        calls.append((request.method, request.url.path, request.extensions["timeout"]["read"]))
        return handler(request)

    init = LLMBenchClient.__init__

    def mocked(client, *args, **kwargs):
        init(client, *args, **kwargs, base_url="https://bench.invalid", api_key="test",
             sleep=waits.append, transport=httpx.MockTransport(send))

    monkeypatch.setattr(LLMBenchClient, "__init__", mocked)
    return calls, waits


def _stack(monkeypatch, handler, *, refresh_hours=0):
    calls, waits = _mock_bench(monkeypatch, handler)
    sup, factory = _supervisor([], refresh_hours=refresh_hours)
    sup._dataset_profiles = None
    return sup, factory, calls, waits


def _expired(name):
    return DatasetRecord(
        name=name, status="frozen", retention_days=1,
        frozen_at=datetime.now(UTC) - timedelta(days=2),
        origin={"online": {}}, frozen_name=name, profile_name=name, profile_id=10,
        frozen_build_id="b1", sha256="0" * 64,
    )


@pytest.mark.parametrize("status,stage", [(307, "release"), (200, "release"), (302, "delete"),
                                          (200, "delete"), (404, "release"), (502, "release")])
def test_retention_requires_a_real_deletion_receipt(monkeypatch, status, stage):
    def gateway(request):
        if request.url.path.endswith("/other/release"):
            return httpx.Response(204)
        if request.method == "POST" and stage == "delete":
            return httpx.Response(204)
        return httpx.Response(status, text="<html>Sign in</html>")

    sup, factory, calls, waits = _stack(monkeypatch, gateway)
    with factory() as session:
        other = _expired("other")
        other.profile_id = None
        session.add_all([_expired("busy"), other])
        session.commit()
    sup.tick()
    with factory() as session:
        busy, other = session.scalars(select(DatasetRecord).order_by(DatasetRecord.id)).all()
        assert busy.status == "frozen" and busy.cleanup_status == "retry"
        if status < 400:
            assert "<html>" not in busy.cleanup_error
        assert busy.cleanup_attempts == 1 and busy.cleanup_retry_at and not busy.content_deleted_at
        assert other.status == "content_deleted"
    assert [method for method, _, _ in calls] == (
        ["POST", "POST"] if stage == "release" else ["POST", "DELETE", "POST"]
    )
    assert not waits, "the next tick owns retries"


def test_long_retention_does_not_overflow_or_skip_a_later_sample(monkeypatch):
    sup, factory, calls, _ = _stack(monkeypatch, lambda _: httpx.Response(204))
    with factory() as session:
        long_lived = _expired("long-lived")
        long_lived.retention_days = 2_147_483_647
        session.add_all([long_lived, _expired("due")])
        session.commit()
    sup.tick()
    with factory() as session:
        kept, due = session.scalars(select(DatasetRecord).order_by(DatasetRecord.id)).all()
        assert kept.status == "frozen" and not kept.cleanup_attempts
        assert due.status == "content_deleted"
        assert not any("/long-lived/" in path for _, path, _ in calls)
        for value in [True, 2_147_483_648]:
            with pytest.raises(datasets.DatasetRefused, match="retention_days"):
                datasets.create(session, {"synthetic": {}, "retention_days": value}, actor="test")


@pytest.mark.parametrize("problem", ["timeout", "bad_json", "bad_current"])
def test_one_bad_refresh_cannot_cancel_scheduling_or_another_build(monkeypatch, problem):
    def handle(request):
        if request.method == "GET":
            first = _profile()
            if problem == "bad_current":
                first["current"] = {"build_id": "b1", "records": "broken"}
            return httpx.Response(200, json=[first, _profile("other", 2)])
        if request.url.path.endswith("/1/build"):
            if problem == "timeout":
                raise httpx.ReadTimeout("sample unavailable", request=request)
            return httpx.Response(200, text="bad response")
        return httpx.Response(200, json={"build_row_id": 12})

    sup, factory, calls, waits = _stack(monkeypatch, handle, refresh_hours=1)
    with factory() as session:
        session.add(ReplayDataset(name="other", refresh_hours=1, created_by_id=1))
        session.commit()
    scheduled = []
    monkeypatch.setattr(sup, "_schedule", lambda _: scheduled.append(True))
    sup.tick()
    assert scheduled == [True]
    assert not waits and len(calls) <= 3
    assert all(timeout <= 5 for _, _, timeout in calls)
    with factory() as session:
        events = session.scalars(select(Event).where(Event.kind == "dataset_refresh_requested"))
        assert [event.payload["profile"] for event in events] == ["other"]


async def test_repeated_maintenance_failures_allow_hosting_and_card_release(
    stack, monkeypatch,  # noqa: F811
):
    from app.db.models import Allocation, Cluster, Node, NodeState
    from app.workspaces import core, hosting
    from tests.test_hosting import FakeKube

    http, sup, factory, configs = stack
    kube = FakeKube()
    monkeypatch.setattr(hosting, "kube_for", lambda session, conf: kube)
    with factory.begin() as db:
        db.add(Cluster(id=7, name="agents", namespace="agents"))
        db.add(ReplayDataset(name="qwen3-8b", refresh_hours=1, created_by_id=1))
        busy = _expired("busy")
        db.add(busy)

    configured = await http.put("/agents/hosting", json={
        "cluster": 7, "namespace": "agents", "api_url": "http://plat/api/v1",
    })
    assert configured.status_code == 200, configured.text
    registered = await http.post("/agents", json={
        "kind": "ta", "version": "1", "contract": "1", "hosting": "hosted",
        "pod": {"containers": [{"name": "agent", "image": "reg/agent:1"}]},
    })
    assert registered.status_code == 201, registered.text
    target = await http.post("/targets", json={
        "model": {"hf_id": "Qwen/Qwen3.6"}, "card_type": "H100", "benchmark": "bench",
        "objective": "x", "model_path": "/models/qwen",
    })
    ws = await http.post("/workspaces", json={
        "target": {"id": target.json()["id"]}, "search": {"start": {"config": configs[0]}},
        "grant": {"pool": "test", "hours": 2}, "agent": {"kind": "ta"},
    })
    assert ws.status_code == 201, ws.text
    path, name = f"/workspaces/{ws.json()['id']}", f"agent-ws{ws.json()['id']}"
    await http.post(f"{path}/confirm")

    def fail_one(request):
        if request.method == "GET":
            return httpx.Response(200, json=[_profile()])
        if request.url.path.endswith("/build"):
            raise httpx.ReadTimeout("collector unavailable", request=request)
        if request.url.path.endswith("/busy/release"):
            return httpx.Response(409, json={"detail": "still referenced"})
        return httpx.Response(204)

    moment = core.now()
    monkeypatch.setattr(datasets, "now", lambda: moment)
    monkeypatch.setattr(core, "STOP_GRACE", timedelta(0))
    calls, waits = _mock_bench(monkeypatch, fail_one)
    sup.tick()
    assert (await http.get(path)).json()["status"] == "running"
    assert ("statefulset", name) in kube.objects
    token = kube.objects["secret", name]["stringData"]["token"]
    auth = {"Authorization": "Bearer " + token}
    assert (await http.delete(f"/datasets/{busy.id}", headers=auth)).status_code == 403
    with factory.begin() as db:
        other = _expired("other")
        other.profile_id = 11
        db.add(other)

    await http.post(f"{path}/stop")
    moment += timedelta(seconds=31)
    # Force another refresh even when the runner's monotonic clock is below 300 s.
    sup._datasets_checked_at = float("-inf")
    for _ in range(3):
        sup.tick()
    done = (await http.get(path)).json()
    assert done["status"] == "stopped"
    assert ("statefulset", name) not in kube.objects and ("secret", name) not in kube.objects
    assert (await http.get(path, headers=auth)).status_code == 401
    with factory() as db:
        failed = db.get(DatasetRecord, busy.id)
        assert failed.cleanup_attempts == 2 and failed.cleanup_status == "in_use"
        assert db.get(DatasetRecord, other.id).status == "content_deleted"
        assert db.get(Allocation, int(done["allocation"]["id"])).status == "released"
        assert db.get(Node, 1).state == NodeState.AVAILABLE
    assert sum(url.endswith("/build") for _, url, _ in calls) == 2
    assert not waits and all(timeout <= 5 for _, _, timeout in calls)


def test_slow_build_and_release_do_not_use_submission_retry_policy(monkeypatch):
    def timeout(request):
        raise httpx.ReadTimeout("temporarily unavailable", request=request)

    sup, factory, calls, waits = _stack(monkeypatch, timeout)
    with factory() as session:
        session.add_all([_expired("due"), DatasetRecord(
            name="pending", origin={"online": {}}, status="building",
            profile_id=30, build_row_id=40,
        )])
        session.commit()
    sup.tick()
    assert not waits and len(calls) == 2
    assert all(timeout <= 5 for _, _, timeout in calls)
    with factory() as session:
        due, pending = session.scalars(select(DatasetRecord).order_by(DatasetRecord.id)).all()
        assert due.status == "frozen" and due.cleanup_status == "retry" and due.cleanup_retry_at
        assert pending.status == "building" and "temporarily unavailable" in pending.error


def test_refresh_event_error_is_rolled_back_in_its_own_savepoint(monkeypatch):
    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json=[_profile(), _profile("other", 2)])
        return httpx.Response(200, json={"build_row_id": 12})

    sup, factory, _, _ = _stack(monkeypatch, handle, refresh_hours=1)
    with factory() as session:
        session.add(ReplayDataset(name="other", refresh_hours=1, created_by_id=1))
        session.commit()

    original = sup._event

    def event(session, kind, **kwargs):
        if kind == "dataset_refresh_requested" and kwargs["payload"]["profile"] == "qwen3-8b":
            # Force a constraint error when the savepoint is flushed.
            session.add(ReplayDataset(id=1, name="duplicate", refresh_hours=1))
        original(session, kind, **kwargs)

    monkeypatch.setattr(sup, "_event", event)
    sup.tick()
    with factory() as session:
        events = session.scalars(select(Event).where(Event.kind == "dataset_refresh_requested"))
        assert [event.payload["profile"] for event in events] == ["other"]


def test_retention_recovers_after_an_ambiguous_profile_delete(monkeypatch):
    attempts = []

    def handle(request):
        if request.method == "POST":
            return httpx.Response(204)
        attempts.append(request.url.path)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("lost reply", request=request)
        return httpx.Response(404, json={"detail": "Profile not found"})

    moment = datetime.now(UTC)
    monkeypatch.setattr(datasets, "now", lambda: moment)
    sup, factory, calls, waits = _stack(monkeypatch, handle)
    with factory() as session:
        session.add(_expired("due"))
        session.commit()
    sup.tick()
    sup.tick()
    assert len(calls) == 2 and not waits
    moment += timedelta(seconds=31)
    sup.tick()
    assert len(calls) == 4 and not waits
    with factory() as session:
        due = session.scalars(select(DatasetRecord)).one()
        assert due.status == "content_deleted"
        assert not due.cleanup_retry_at and not due.cleanup_error
