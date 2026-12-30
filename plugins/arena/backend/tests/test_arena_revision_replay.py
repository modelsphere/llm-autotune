"""Replay breaking switches with a running workspace and a shared Track."""

import pytest
from app.db.models import Job, Workspace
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


async def _start_shared_track(stack, *, split_references=False):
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
        if split_references and tour == AUTUMN:
            # A reference-only publication shares the original execution Target.
            with stack["factory"].begin() as s:
                _fresh_reference(s, s.get(BaselineTrack, pins[0]["track_id"]), 112.0)
        added = await c.post(tour + "/tracks", headers=admin, json={"track_slug": TRACK})
        assert added.status_code == 201, added.text
        pins.append(added.json())
        assert (await c.post(tour + "/open", headers=admin)).is_success
    assert pins[0]["track_id"] == pins[1]["track_id"]
    assert pins[0]["id"] != pins[1]["id"]
    assert pins[0]["target_id"] == pins[1]["target_id"]
    assert pins[0]["target_revision"] == pins[1]["target_revision"]
    if split_references:
        assert pins[0]["pinned_revision_id"] != pins[1]["pinned_revision_id"]
    else:
        assert pins[0]["pinned_revision_id"] == pins[1]["pinned_revision_id"]
    enrolled = await c.post(SPRING + "/enrollments", headers=alice, json=ENTRY)
    assert enrolled.status_code == 201, enrolled.text
    for _ in range(3):
        stack["sup"].tick()
    with stack["factory"]() as s:
        run = s.scalar(select(ArenaRun))
        assert run.workspace_id and run.status == "running", run.error
    return pins, run


async def _upgrade_with_running_workspace(stack, *, split_references=False):
    c, admin = stack["client"], stack["admin"]
    pins, run = await _start_shared_track(stack, split_references=split_references)
    with stack["factory"].begin() as s:
        tr = s.get(BaselineTrack, pins[0]["track_id"])
        tr.benchmark_slug = "bh-qwen-h100-v2"
        tr.benchmark_config_hash = "hash_v2"
        tr.benchmark_id = 42
        tr.slo = {**tr.slo, "ttft_ms": 300}
    if split_references:
        # The SLO publication needs fresh evidence. Neither tournament can
        # borrow the previous reference while that measurement is pending.
        blocked = (await c.post(SYNC, headers=admin)).json()
        assert blocked["reference_required"] and blocked["impact"] == "breaking"
        refused = await c.post(SYNC, headers=admin, params={
            "dry_run": False, "preview_id": blocked["preview_id"],
        })
        assert refused.status_code == 409, refused.text
        assert refused.json()["error"]["code"] == "reference_required"
        for tour, pin in zip((SPRING, AUTUMN), pins, strict=True):
            (slot,) = (await c.get(tour, headers=admin)).json()["tracks"]
            assert slot["pinned_revision_id"] == pin["pinned_revision_id"]
            assert slot["live_revision_id"] == blocked["to_revision"]
    with stack["factory"].begin() as s:
        _fresh_reference(s, s.get(BaselineTrack, pins[0]["track_id"]), 120.0)
    changed = await _switch(c, admin, SYNC)
    assert changed["impact"] == "breaking" and changed["scheduled_reruns"] == 1
    assert changed["retain_ids"] == [run.id]
    assert changed["retune_enrollment_ids"] == [run.enrollment_id]
    assert not changed["rejudge_ids"] and not changed["remeasure_config_ids"]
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
        pin = s.get(Job, final.final_job_id).benchmark_pin
        assert pin["track_revision"] == ws.track_revision_id
        assert pin["target_id"] == ws.target_id and pin["target_revision"] == ws.target_revision
        return final


async def _board(stack, tour, run, ratio=None, *, slug=TRACK):
    c, alice = stack["client"], stack["alice"]
    board = (await c.get(tour + "/leaderboard", headers=alice)).json()
    matrix = (await c.get(tour + "/matrix", headers=alice)).json()
    progression = (await c.get(tour + "/convergence", headers=alice)).json()["series"]
    (slot,) = board["active_tracks"]
    assert matrix["tracks"] == [slot] and slot["slug"] == slug
    assert slot["pinned_revision_id"] == run.pinned_revision_id
    assert slot["reference_value"] == run.reference_value
    (row,) = board["rows"]
    cell = row["tracks"][slug]
    assert cell == matrix["rows"][0]["cells"][slug]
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
    old, spring, new_rev = await _upgrade_with_running_workspace(stack, split_references=True)
    # Pause scheduling but keep the original workspace and its final measurement alive.
    assert (await c.post(SPRING + "/pause", headers=admin)).is_success
    (autumn_pin,) = (await c.get(AUTUMN, headers=admin)).json()["tracks"]
    assert autumn_pin["pinned_reference_value"] == 112
    assert len({old["pinned_revision_id"], autumn_pin["pinned_revision_id"], new_rev}) == 3
    # Both old addresses must still route to the same slots after two renames.
    slug = TRACK
    for name in ("via", "latest"):
        hub = f"/api/v1/hub/tracks/{slug}/changes"
        change = {"update": {"slug": name}}
        plan = (await c.post(hub + "/preview", headers=admin, json=change)).json()
        assert plan["impact"] == "metadata"
        edited = await c.post(hub + "/apply", headers=admin, json={
            **change, "preview_id": plan["preview_id"],
        })
        assert edited.status_code == 200, edited.text
        assert edited.json()["to_revision"] == new_rev
        slug = name
    with stack["factory"]() as s:
        replacement = s.scalar(select(ArenaRun).where(ArenaRun.id != spring.id))
        assert replacement.pinned_revision_id == new_rev
    stack["sup"].tick()  # Publish the pause reason before comparing board snapshots.
    pending = await _board(stack, SPRING, replacement, slug=slug)
    options = {"revision_id": old["pinned_revision_id"]}
    preview = await c.post(SYNC, headers=admin, params=options)
    assert preview.status_code == 200
    # 410 ms qualifies only under the old 500 ms SLO. The new revision requires 300 ms.
    previous = await _finish(stack, spring, 150.0, 410.0)
    assert previous.reference_value == 100 and previous.normalized_score == 1.5
    assert previous.hub_handoff_status == "skipped"
    reference = old["pinned_reference_measurement_id"]
    assert previous.judgement["reference_measurement_id"] == reference
    assert await _board(stack, SPRING, replacement, slug=slug) == pending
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
        assert autumn.pinned_revision_id == autumn_pin["pinned_revision_id"] and autumn.workspace_id
    independent = await _finish(stack, autumn, 140.0, 410.0)
    assert independent.judgement["reference_measurement_id"] == (
        autumn_pin["pinned_reference_measurement_id"]
    )
    other = await _board(stack, AUTUMN, independent, 1.25, slug=slug)
    assert (await c.post(SPRING + "/open", headers=admin)).is_success
    for _ in range(3):
        stack["sup"].tick()
    with stack["factory"]() as s:
        active = s.get(ArenaRun, replacement.id)
        assert active.workspace_id, active.error
    assert active.pinned_benchmark_hash == "hash_v2"
    if rollback_early:
        assert not (await _switch(c, admin, SYNC, **options))["scheduled_reruns"]
        restored = await _board(stack, SPRING, previous, 1.5, slug=slug)
    else:
        _stop_attempt(stack, active.id)
        path = SPRING + f"/runs/{active.id}/retry"
        retried = await c.post(path, headers=admin)
        assert retried.status_code == 201, retried.text
        assert retried.json()["track_slug"] == slug and retried.json()["reference_value"] == 120
        assert (await c.post(path, headers=admin)).status_code == 409
        for _ in range(3):
            stack["sup"].tick()
        with stack["factory"]() as s:
            active = s.get(ArenaRun, retried.json()["id"])
            assert active.workspace_id and active.pinned_revision_id == new_rev
    current = await _finish(stack, active, 210.0, 200.0)
    assert current.reference_value == 120 and current.normalized_score == 1.75
    assert current.judgement["reference_measurement_id"] not in (None, reference)
    if rollback_early:
        assert current.hub_handoff_status == "skipped"
        assert await _board(stack, SPRING, previous, 1.5, slug=slug) == restored
    else:
        assert current.hub_handoff_status == "pending_approval"
        await _board(stack, SPRING, current, 1.75, slug=slug)
        rollback = await _switch(c, admin, SYNC, **options)
        assert rollback["retain_ids"] == [replacement.id, current.id]
        assert rollback["remeasure_config_ids"] == [current.final_config_id]
        assert not rollback["scheduled_reruns"]
        await _board(stack, SPRING, previous, 1.5, slug=slug)
    handoff = SPRING + f"/runs/{current.id}/approve-handoff"
    assert (await c.post(handoff, headers=admin)).status_code == 409
    assert await _board(stack, AUTUMN, independent, 1.25, slug=slug) == other
    forward = await _switch(c, admin, SPRING + "/tracks/via/sync", revision_id=new_rev)
    assert not forward["scheduled_reruns"]
    await _board(stack, SPRING, current, 1.75, slug=slug)
    assert await _board(stack, AUTUMN, independent, 1.25, slug=slug) == other
    history = (await c.get(SPRING + "/runs", headers=alice)).json()["items"]
    by_id = {current.id: current.final_result_id, previous.id: previous.final_result_id}
    if not rollback_early:
        by_id[replacement.id] = None
    assert {r["id"]: r["final_result_id"] for r in history} == by_id
    for run in (previous, independent, current):
        ws = (await c.get(f"/api/v1/workspaces/{run.workspace_id}", headers=admin)).json()
        assert ws["target"]["track_id"] == old["track_id"]
        assert ws["target"]["track_revision"] == run.pinned_revision_id
        assert ws["target"]["id"] == str(run.evidence["target_id"])
        assert ws["target"]["revision"] == run.evidence["target_revision"]
        assert ws["target"]["benchmark_hash"] == run.pinned_benchmark_hash
        assert ws["search"]["start_source"]["revision"] == run.pinned_revision_id
        assert ws["search"]["start"] == str(run.evidence["start_config_id"])
        assert ws["agent"]["version"] == ENTRY["agent_version"]


async def _finish_both_revisions(stack):
    c, admin = stack["client"], stack["admin"]
    old, spring, measured_rev = await _upgrade_with_running_workspace(stack)
    assert (await c.post(SPRING + "/pause", headers=admin)).is_success
    previous = await _finish(stack, spring, 150.0, 410.0)
    assert (await c.post(SPRING + "/open", headers=admin)).is_success
    for _ in range(3):
        stack["sup"].tick()
    with stack["factory"]() as s:
        active = s.scalar(select(ArenaRun).where(ArenaRun.id != previous.id))
        assert active.workspace_id and active.pinned_revision_id == measured_rev
    measured = await _finish(stack, active, 210.0, 200.0)
    await _board(stack, SPRING, measured, 1.75)

    return old, previous, measured


async def _failed_retry(stack, measured):
    c, admin = stack["client"], stack["admin"]
    retry = await c.post(SPRING + f"/runs/{measured.id}/retry", headers=admin)
    assert retry.is_success, retry.text
    retry_id = retry.json()["id"]
    for _ in range(3):
        stack["sup"].tick()
    _stop_attempt(stack, retry_id)
    return retry_id


def _stop_attempt(stack, retry_id):
    from app.plugin_api import stop_workspace

    with stack["factory"].begin() as s:
        failed = s.get(ArenaRun, retry_id)
        assert failed.status == "running" and failed.workspace_id
        stop_workspace(s, s.get(Workspace, failed.workspace_id), by="admin", reason="user")
    for _ in range(4):
        stack["sup"].tick()
    with stack["factory"]() as s:
        failed = s.get(ArenaRun, retry_id)
        assert failed.status == "failed" and not failed.feasible


@pytest.mark.parametrize("scenario", ["active", "withdrawn", "failed_retry"])
async def test_rollback_restores_final_after_rejudge_and_breaking_switch(stack, scenario):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    old, previous, measured = await _finish_both_revisions(stack)
    measured_rev = measured.pinned_revision_id
    restored_ids = [measured.id]
    if scenario == "failed_retry":
        restored_ids.append(await _failed_retry(stack, measured))
    with stack["factory"].begin() as s:
        tr = s.get(BaselineTrack, old["track_id"])
        tr.quality_floors = {"gpqa": 0.8}
    stricter = await _switch(c, admin, SYNC)
    assert stricter["impact"] == "rejudge" and stricter["rejudge_ids"] == [measured.id]
    assert stricter["scheduled_reruns"] == 0
    rows = (await c.get(SPRING + "/leaderboard", headers=alice)).json()["rows"]
    assert rows[0]["rank"] is None
    if scenario == "withdrawn":
        path = SPRING + f"/enrollments/{measured.enrollment_id}/withdraw"
        assert (await c.post(path, headers=alice)).is_success
    switch = await _switch(c, admin, SYNC, revision_id=old["pinned_revision_id"])
    assert switch["impact"] == "breaking" and switch["scheduled_reruns"] == 0
    await _board(stack, SPRING, previous, 1.5)

    params = {"revision_id": measured_rev}
    plan = (await c.post(SYNC, headers=admin, params=params)).json()
    assert plan["rejudge_ids"] == [measured.id]
    assert plan["retain_ids"] == [previous.id]
    assert plan["restore_ids"] == restored_ids and plan["scheduled_reruns"] == 0
    assert plan["affected_runs"] == 1 + len(restored_ids)
    with stack["factory"]() as s:
        # A preview cannot change the previous ruling.
        assert s.get(ArenaRun, measured.id).scoring_revision_id == stricter["to_revision"]
    if scenario == "active":
        # Loss of final attribution invalidates confirmation and requires a new trial.
        with stack["factory"].begin() as s:
            s.get(ArenaRun, measured.id).final_job_id = None
        refused = await c.post(
            SYNC,
            headers=admin,
            params={**params, "dry_run": False, "preview_id": plan["preview_id"]},
        )
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "preview_stale"
        changed = (await c.post(SYNC, headers=admin, params=params)).json()
        assert changed["missing_evidence_ids"] == [measured.id]
        assert not changed["restore_ids"] and changed["scheduled_reruns"] == 1
        with stack["factory"].begin() as s:
            s.get(ArenaRun, measured.id).final_job_id = measured.final_job_id
    restored = await _switch(c, admin, SYNC, **params)
    assert restored["scheduled_reruns"] == 0 and restored["rejudged_runs"] == 1
    if scenario == "failed_retry":
        (row,) = (await c.get(SPRING + "/leaderboard", headers=alice)).json()["rows"]
        assert row["rank"] is None and row["completed_tracks"] == 1
        assert row["tracks"][TRACK]["run_id"] == restored_ids[-1]
        assert row["tracks"][TRACK]["status"] == "failed"
    else:
        row = await _board(stack, SPRING, measured, 1.75)
        assert row["status"] == scenario
    with stack["factory"]() as s:
        restored_run = s.get(ArenaRun, measured.id)
        assert restored_run.final_result_id == measured.final_result_id
        assert restored_run.final_job_id == measured.final_job_id
        assert restored_run.pinned_revision_id == measured_rev
        assert restored_run.scoring_revision_id == measured_rev
        assert any(
            j["revision_id"] == stricter["to_revision"] and not j["feasible"]
            for j in restored_run.judgement_history
        )
        assert len(list(s.scalars(select(ArenaRun)))) == 1 + len(restored_ids)

    # Switching back to the stricter revision must recover its rejection too.
    await _switch(c, admin, SYNC, revision_id=old["pinned_revision_id"])
    again = await _switch(c, admin, SYNC, revision_id=stricter["to_revision"])
    assert again["scheduled_reruns"] == 0 and again["rejudge_ids"] == [measured.id]
    (row,) = (await c.get(SPRING + "/leaderboard", headers=alice)).json()["rows"]
    assert row["completed_tracks"] == 1 and row["rank"] is None
    assert row["tracks"][TRACK]["run_id"] == restored_ids[-1]
    assert row["tracks"][TRACK]["feasible"] is False


async def test_rollback_to_intermediate_metadata_keeps_evidence_and_validates_retry_hash(stack):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    old, previous, measured = await _finish_both_revisions(stack)
    retry_id = await _failed_retry(stack, measured)
    revisions = []
    for image in ["sglang:v2", "sglang:v3"]:
        with stack["factory"].begin() as s:
            tr = s.get(BaselineTrack, old["track_id"])
            tr.images = [*tr.images, {"engine": "sglang", "image": image}]
            tr.benchmark_config_hashes = ["accepted-alias"]
        change = await _switch(c, admin, SYNC)
        assert change["impact"] == "metadata" and change["rejudged_runs"] == 0
        assert not change["scheduled_reruns"] and not change["in_sync"]
        revisions.append(change["to_revision"])
    await _switch(c, admin, SYNC, revision_id=old["pinned_revision_id"])
    await _board(stack, SPRING, previous, 1.5)
    target = {"revision_id": revisions[0]}
    plan = (await c.post(SYNC, headers=admin, params=target)).json()
    assert plan["restore_ids"] == [measured.id, retry_id]
    assert plan["rejudge_ids"] == [measured.id]
    assert plan["scheduled_reruns"] == 0

    # A missing or incompatible retry cannot count toward coverage. Never
    # promote its older success instead. A declared alias remains compatible.
    for digest in ["", "incompatible", "accepted-alias"]:
        with stack["factory"].begin() as s:
            s.get(ArenaRun, retry_id).pinned_benchmark_hash = digest
        plan = (await c.post(SYNC, headers=admin, params=target)).json()
        if digest != "accepted-alias":
            assert plan["restore_ids"] == [] and plan["rejudge_ids"] == []
            assert plan["missing_evidence_ids"] == [retry_id]
            assert plan["scheduled_reruns"] == 1
    result = await _switch(c, admin, SYNC, **target)
    assert result["restore_ids"] == [measured.id, retry_id]
    assert result["rejudged_runs"] == 1 and result["scheduled_reruns"] == 0
    (row,) = (await c.get(SPRING + "/leaderboard", headers=alice)).json()["rows"]
    assert row["rank"] is None and row["coverage"] == 1
    assert row["tracks"][TRACK]["run_id"] == retry_id
    assert row["tracks"][TRACK]["status"] == "failed"


async def test_intermediate_track_address_preserves_history_and_publication_labels(stack):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    old, previous, measured = await _finish_both_revisions(stack)
    measured_rev = measured.pinned_revision_id
    with stack["factory"].begin() as s:
        track = s.get(BaselineTrack, old["track_id"])
        number = track.publication_no
        floors = track.quality_floors
        track.slug = "second-address"
    with stack["factory"].begin() as s:
        track = s.get(BaselineTrack, old["track_id"])
        track.slug = "latest-address"
        track.quality_floors = {"gpqa": 0.8}
    switch = await _switch(c, admin, SPRING + "/tracks/second-address/sync")
    judged = switch["to_revision"]
    assert switch["rejudge_ids"] == [measured.id]

    for slug in (TRACK, "second-address", "latest-address"):
        params = {"track": slug}
        items = (await c.get(SPRING + "/runs", params=params, headers=alice)).json()["items"]
        assert [r["id"] for r in items] == [measured.id, previous.id]
        assert all(r["track_slug"] == "latest-address" for r in items)
        result = await c.get(SPRING + "/convergence", params=params, headers=alice)
        (point,) = result.json()["series"]["replay@1"]
        assert point["run_id"] == measured.id and point["track_slug"] == "latest-address"
    for tour, slug in ((SPRING, "unknown-address"), (AUTUMN, "second-address")):
        params = {"track": slug}
        assert not (await c.get(tour + "/runs", params=params, headers=alice)).json()["items"]
        no_match = await c.get(tour + "/convergence", params=params, headers=alice)
        assert not no_match.json()["series"]

    # Re-publishing an earlier ruleset must not relabel its historical runs.
    with stack["factory"].begin() as s:
        track = s.get(BaselineTrack, old["track_id"])
        track.quality_floors = floors
        s.flush()
        assert track.current_revision_id == measured_rev and track.publication_no == number + 2
    (slot,) = (await c.get(SPRING, headers=alice)).json()["tracks"]
    assert slot["revision_numbers"][measured_rev] == number
    assert slot["revision_numbers"][judged] == number + 1
    assert slot["revision_numbers"][old["pinned_revision_id"]] == old["revision_numbers"][
        old["pinned_revision_id"]
    ]
    board = (await c.get(SPRING + "/leaderboard", headers=alice)).json()
    (active,) = board["active_tracks"]
    assert active["revision_numbers"] == {measured_rev: number, judged: number + 1}
    cell = board["rows"][0]["tracks"]["latest-address"]
    assert cell["pinned_revision_id"] == measured_rev and cell["scoring_revision_id"] == judged
