"""Published Track revisions are optional preconditions on independent entry writes."""

import pytest
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from autotune_hub.models import BaselineSubmission
from tests.test_baseline_tracks_api import IMAGE, NEW_GATE, _open_track, stack  # noqa: F401
from tests.test_entry_recipes import BASE
from tests.test_v1_hub import V1, _known_config

ENTRIES = f"{V1}/qwen-a100/entries"
GATE = "/api/baseline-hub/tracks/qwen-a100/gate"


async def _publish(http, revision):
    changed = await http.post(GATE, json={"gate": NEW_GATE})
    assert changed.status_code == 200, changed.text
    current = changed.json()["current_revision_id"]
    assert current != revision
    return current


@pytest.mark.parametrize("evolve", [False, True])
async def test_v1_entry_replays_before_revision_check(stack, evolve):  # noqa: F811
    http, factory, as_user = stack
    revision = (await _open_track(http))["current_revision_id"]
    config = await _known_config(http)
    async with factory() as session:
        prior = await session.scalar(select(BaselineSubmission.id))
    payload = {"from": {"entry": str(prior)}} if evolve else {"config": config}
    payload["expected_track_revision"] = revision
    headers = {"Idempotency-Key": "draft-key"}
    accepted = await http.post(ENTRIES, json=payload, headers=headers)
    assert accepted.status_code == 202, accepted.text
    ident = int(accepted.json()["id"])
    current = await _publish(http, revision)
    again = await http.post(ENTRIES, json=payload, headers=headers)
    assert again.status_code == 202 and int(again.json()["id"]) == ident
    other = await http.post(ENTRIES, json=payload, headers={**headers, **as_user})
    assert other.status_code == 409, "another actor must not receive the saved entry"
    refused = await http.post(ENTRIES, json=payload, headers={"Idempotency-Key": "other"})
    assert refused.status_code == 409
    assert refused.json()["error"]["details"]["code"] == "track_revision_changed"
    async with factory() as session:
        rows = (await session.scalars(select(BaselineSubmission))).all()
        assert {row.id for row in rows} == {prior, ident}
        assert all(row.benchmark_pin["track_revision"] == revision for row in rows)
    payload["expected_track_revision"] = current
    retry = await http.post(ENTRIES, json=payload, headers={"Idempotency-Key": "other"})
    assert retry.status_code == 202, retry.text
    async with factory() as session:
        new = await session.get(BaselineSubmission, int(retry.json()["id"]))
        assert new.benchmark_pin["track_revision"] == current
        assert new.source["idempotency_key"] == "other"


async def test_command_submission_and_evolution_check_the_same_revision(stack):  # noqa: F811
    http, factory, _ = stack
    revision = (await _open_track(http))["current_revision_id"]
    body = {"expected_track_revision": revision, "name": "draft", "image": IMAGE,
            "engine_args": {"tp": 2}}
    original = await http.post(BASE, json=body)
    assert original.status_code == 201, original.text
    ident = original.json()["id"]
    evolve = f"/api/baseline-hub/submissions/{ident}/resubmit"
    current = await _publish(http, revision)
    for path in (BASE, evolve):
        stale = await http.post(path, json=body)
        assert stale.status_code == 409, stale.text
        assert stale.json()["detail"]["code"] == "track_revision_changed"
    async with factory() as session:
        assert (await session.scalars(select(BaselineSubmission.id))).all() == [ident]
    for path in (BASE, evolve):
        new = await http.post(path, json={**body, "expected_track_revision": current})
        assert new.is_success, new.text
        async with factory() as session:
            row = await session.get(BaselineSubmission, new.json()["id"])
            assert row.benchmark_pin["track_revision"] == current


async def test_v1_does_not_ignore_malformed_revision(stack):  # noqa: F811
    http, _, _ = stack
    await _open_track(http)
    for invalid in ("", False, 123, {}, "a" * 33):
        reply = await http.post(ENTRIES, json={"config": 1, "expected_track_revision": invalid})
        assert reply.status_code == 422, reply.text


async def test_track_lock_covers_the_first_flush_including_the_version_key(stack):  # noqa: F811
    http, factory, _ = stack
    revision = (await _open_track(http))["current_revision_id"]
    config = await _known_config(http)
    async with factory() as session:
        prior = await session.scalar(select(BaselineSubmission.id))
    locked, inserted = set(), []

    def inspect_lock(state):
        # SQLite drops row locks. Verify the production dialect and transaction.
        if state.is_select:
            query = str(state.statement.compile(dialect=postgresql.dialect()))
            if "FOR UPDATE OF baseline_tracks" in query:
                locked.add(state.session.get_transaction())

    def inspect_insert(session, *_):
        for row in session.new:
            if isinstance(row, BaselineSubmission):
                assert session.get_transaction() in locked
                inserted.append((row.source or {}).get("idempotency_key"))

    event.listen(Session, "do_orm_execute", inspect_lock)
    event.listen(Session, "before_flush", inspect_insert)
    try:
        for url, body, key in [
            (BASE, {"name": "manual", "image": IMAGE, "engine_args": {"tp": 2}}, None),
            (f"/api/baseline-hub/submissions/{prior}/resubmit", {}, None),
            (ENTRIES, {"config": config}, "new"),
            (ENTRIES, {"from": {"entry": str(prior)}}, "version"),
        ]:
            response = await http.post(
                url, json={**body, "expected_track_revision": revision},
                headers={"Idempotency-Key": key} if key else {},
            )
            assert response.is_success, response.text
    finally:
        event.remove(Session, "before_flush", inspect_insert)
        event.remove(Session, "do_orm_execute", inspect_lock)
    assert inserted == [None, None, "new", "version"]
