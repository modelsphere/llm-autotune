"""Replay breaking switches with a running workspace and a shared Track."""

import pytest
from app.db.models import Workspace
from autotune_hub.public import BaselineTrack
from sqlalchemy import select

from autotune_arena.models import ArenaAgentCheck, ArenaRun

from .test_arena_e2e import ARENA_HOST, _fresh_reference, _switch, hosted
from .test_arena_e2e import stack as stack

BASE = "/api/v1/arena/tournaments"
SPRING = BASE + "/spring"
AUTUMN = BASE + "/autumn"
TRACK = "qwen-h100"
SYNC = SPRING + f"/tracks/{TRACK}/sync"
ENTRY = {"agent_kind": "replay", "agent_version": "1"}


async def _upgrade_with_running_workspace(stack):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    setup = await c.put(
        "/api/v1/agents/hosting",
        headers=admin,
        json={"cluster": 2, "api_url": "http://test/api/v1", "arena": ARENA_HOST},
    )
    assert setup.is_success
    assert (await c.post("/api/v1/agents", headers=alice, json=hosted("replay", "1"))).is_success
    with stack["factory"].begin() as s:
        s.add(ArenaAgentCheck(**ENTRY, status="passed"))
    pins = []
    for tour in (SPRING, AUTUMN):
        name = tour.rsplit("/", 1)[-1]
        result = await c.post(
            BASE,
            headers=admin,
            json={
                "slug": name,
                "name": name.title(),
                "pool": "arena-h100",
                "pin_sync_policy": "manual",
                "budget": {"max_gpus": 2},
                "rules": {"hub_handoff": "approve"},
            },
        )
        assert result.status_code == 201, result.text
        added = await c.post(tour + "/tracks", headers=admin, json={"track_slug": TRACK})
        assert added.status_code == 201, added.text
        pins.append(added.json())
        assert (await c.post(tour + "/open", headers=admin)).is_success
    assert pins[0]["track_id"] == pins[1]["track_id"]
    assert pins[0]["id"] != pins[1]["id"]
    assert pins[0]["pinned_revision_id"] == pins[1]["pinned_revision_id"]
    enrolled = await c.post(SPRING + "/enrollments", headers=alice, json=ENTRY)
    assert enrolled.status_code == 201, enrolled.text
    for _ in range(3):
        stack["sup"].tick()
    with stack["factory"].begin() as s:
        run = s.scalar(select(ArenaRun))
        assert run.workspace_id and run.status == "running", run.error
        tr = s.get(BaselineTrack, pins[0]["track_id"])
        tr.benchmark_slug = "bh-qwen-h100-v2"
        tr.benchmark_config_hash = "hash_v2"
        tr.benchmark_id = 42
        tr.slo = {**tr.slo, "ttft_ms": 300}
        s.flush()
        _fresh_reference(s, tr, 120.0)
    changed = await _switch(c, admin, SYNC)
    assert changed["impact"] == "breaking" and changed["scheduled_reruns"] == 1
    assert changed["retain_ids"] == [run.id]
    return pins[0], run, changed["to_revision"]


async def test_upgrade_after_rollback_replaces_only_cancelled_attempt(stack):
    c, admin = stack["client"], stack["admin"]
    old, active, new_rev = await _upgrade_with_running_workspace(stack)
    rollback = await _switch(c, admin, SYNC, revision_id=old["pinned_revision_id"])
    assert not rollback["scheduled_reruns"]
    with stack["factory"]() as s:
        other = s.scalar(select(ArenaRun).where(ArenaRun.id != active.id))
        assert other.status == "cancelled" and not other.workspace_id
        assert other.pinned_revision_id == new_rev
    upgraded = await _switch(c, admin, SYNC, revision_id=new_rev)
    assert upgraded["retune_enrollment_ids"] == [active.enrollment_id]
    assert upgraded["scheduled_reruns"] == 1
    with stack["factory"]() as s:
        runs = list(s.scalars(select(ArenaRun).order_by(ArenaRun.id)))
        assert [r.status for r in runs] == ["running", "cancelled", "scheduled"]
        assert runs[0].workspace_id == active.workspace_id
        assert runs[-1].pinned_revision_id == new_rev


async def _finish(stack, run, score, ttft):
    c, sup = stack["client"], stack["sup"]
    wid = run.workspace_id
    path = f"/api/v1/workspaces/{wid}"
    token = stack["kube"].objects["secret", f"agent-ws{wid}"]["stringData"]["token"]
    auth = {"Authorization": "Bearer " + token}
    stack["eval"].ttft = ttft
    stack["eval"].next_val = score + 10
    job = await c.post(
        path + "/jobs",
        headers=auth,
        json={
            "config": {
                "from": stack["cfg_base"],
                "changes": {"mem-fraction-static": 0.92},
            }
        },
    )
    assert job.status_code == 202, job.text
    for _ in range(6):
        sup.tick()
    results = (await c.get(path + "/results", headers=auth)).json()["items"]
    tuned = next(x for x in results if x["config"]["id"] == stack["cfg_tuned"])
    assert tuned["feasible"]
    stack["eval"].next_val = score
    declared = await c.post(
        path + f"/results/{tuned['id']}/declare",
        headers=auth,
        json={"as": "final"},
    )
    assert declared.status_code == 200, declared.text
    for _ in range(6):
        sup.tick()
    assert (await c.post(path + "/stop", headers=auth)).status_code == 202
    for _ in range(4):
        sup.tick()
    with stack["factory"]() as s:
        final = s.get(ArenaRun, run.id)
        assert final.status == "completed" and final.feasible, final.error
        assert final.final_job_id and final.final_result_id and final.raw_objective == score
        assert final.scoring_revision_id == run.pinned_revision_id
        ws = s.get(Workspace, wid)
        assert ws.track_revision_id == final.pinned_revision_id
        assert ws.search["start_source"]["revision"] == final.pinned_revision_id
        assert ws.search["start_source"]["slot_id"] == final.track_slot_id
        return final


async def _board(stack, tour, run, ratio=None):
    c, alice = stack["client"], stack["alice"]
    board = (await c.get(tour + "/leaderboard", headers=alice)).json()
    matrix = (await c.get(tour + "/matrix", headers=alice)).json()
    progression = (await c.get(tour + "/convergence", headers=alice)).json()["series"]
    (slot,) = board["active_tracks"]
    assert matrix["tracks"] == [slot] and slot["slug"] == TRACK
    assert slot["pinned_revision_id"] == run.pinned_revision_id
    assert slot["reference_value"] == run.reference_value
    (row,) = board["rows"]
    cell = row["tracks"][TRACK]
    assert cell == matrix["rows"][0]["cells"][TRACK]
    assert cell["run_id"] == run.id and cell["pinned_revision_id"] == run.pinned_revision_id
    if ratio is None:
        assert row["rank"] is None and row["completed_tracks"] == 0
        assert cell["status"] == "scheduled" and progression == {}
    else:
        assert row["rank"] == 1 and row["completed_tracks"] == 1
        assert cell["reference_value"] == run.reference_value
        assert cell["scoring_revision_id"] == run.pinned_revision_id
        assert cell["workspace_id"] == str(run.workspace_id)
        assert cell["normalized_score"] == pytest.approx(ratio)
        assert row["score"] == pytest.approx(ratio)
        assert list(progression) == ["replay@1"]
        (point,) = progression["replay@1"]
        assert point["run_id"] == run.id and point["normalized_score"] == pytest.approx(ratio)
    return row


@pytest.mark.parametrize("rollback_early", [False, True], ids=["after-final", "before-final"])
async def test_late_result_stays_on_original_revision_across_two_tournaments(stack, rollback_early):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    old, spring, new_rev = await _upgrade_with_running_workspace(stack)
    # Pause scheduling but keep the original workspace and its final measurement alive.
    assert (await c.post(SPRING + "/pause", headers=admin)).is_success
    with stack["factory"]() as s:
        replacement = s.scalar(select(ArenaRun).where(ArenaRun.id != spring.id))
        assert replacement.pinned_revision_id == new_rev
    stack["sup"].tick()  # Publish the pause reason before comparing board snapshots.
    pending = await _board(stack, SPRING, replacement)
    options = {"revision_id": old["pinned_revision_id"]}
    preview = await c.post(SYNC, headers=admin, params=options)
    assert preview.status_code == 200
    # 410 ms qualifies only under the old 500 ms SLO. The new revision requires 300 ms.
    previous = await _finish(stack, spring, 150.0, 410.0)
    assert previous.reference_value == 100 and previous.normalized_score == 1.5
    assert previous.hub_handoff_status == "skipped"
    reference = old["pinned_reference_measurement_id"]
    assert previous.judgement["reference_measurement_id"] == reference
    assert await _board(stack, SPRING, replacement) == pending
    expired = await c.post(
        SYNC,
        headers=admin,
        params={
            **options,
            "dry_run": False,
            "preview_id": preview.json()["preview_id"],
        },
    )
    assert expired.status_code == 409 and expired.json()["error"]["code"] == "preview_stale"
    assert (await c.get(AUTUMN + f"/runs/{spring.id}", headers=alice)).status_code == 404
    stale = SPRING + f"/runs/{spring.id}"
    assert (await c.post(stale + "/approve-handoff", headers=admin)).status_code == 409
    assert (await c.post(stale + "/retry", headers=admin)).status_code == 409
    # This other slot dispatches the old revision after spring has already advanced.
    enrolled = await c.post(AUTUMN + "/enrollments", headers=alice, json=ENTRY)
    assert enrolled.status_code == 201, enrolled.text
    for _ in range(3):
        stack["sup"].tick()
    with stack["factory"]() as s:
        autumn = s.scalar(select(ArenaRun).where(ArenaRun.tournament_id != spring.tournament_id))
        assert autumn.pinned_revision_id == old["pinned_revision_id"] and autumn.workspace_id
    independent = await _finish(stack, autumn, 130.0, 410.0)
    assert independent.judgement["reference_measurement_id"] == reference
    other = await _board(stack, AUTUMN, independent, 1.3)
    assert (await c.post(SPRING + "/open", headers=admin)).is_success
    for _ in range(3):
        stack["sup"].tick()
    with stack["factory"]() as s:
        active = s.get(ArenaRun, replacement.id)
        assert active.workspace_id, active.error
    assert active.pinned_benchmark_hash == "hash_v2"
    if rollback_early:
        assert not (await _switch(c, admin, SYNC, **options))["scheduled_reruns"]
        restored = await _board(stack, SPRING, previous, 1.5)
    current = await _finish(stack, active, 210.0, 200.0)
    assert current.reference_value == 120 and current.normalized_score == 1.75
    assert current.judgement["reference_measurement_id"] not in (None, reference)
    if rollback_early:
        assert current.hub_handoff_status == "skipped"
        assert await _board(stack, SPRING, previous, 1.5) == restored
    else:
        assert current.hub_handoff_status == "pending_approval"
        await _board(stack, SPRING, current, 1.75)
        assert not (await _switch(c, admin, SYNC, **options))["scheduled_reruns"]
        await _board(stack, SPRING, previous, 1.5)
    handoff = SPRING + f"/runs/{current.id}/approve-handoff"
    assert (await c.post(handoff, headers=admin)).status_code == 409
    assert await _board(stack, AUTUMN, independent, 1.3) == other
    forward = await _switch(c, admin, SYNC, revision_id=new_rev)
    assert not forward["scheduled_reruns"]
    await _board(stack, SPRING, current, 1.75)
    assert await _board(stack, AUTUMN, independent, 1.3) == other
    history = (await c.get(SPRING + "/runs", headers=alice)).json()["items"]
    assert [r["id"] for r in history] == [current.id, previous.id]
    assert [r["final_result_id"] for r in history] == [
        current.final_result_id,
        previous.final_result_id,
    ]
