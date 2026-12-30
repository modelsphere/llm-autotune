"""/api/v1/hub: what the new Hub frontend reads and writes — show a track,
submit an entry, follow its job, read the board — with nothing else."""

from __future__ import annotations

import pytest
from app.plugin_api import Cluster, ConfigRecord, create_job
from sqlalchemy import select

from autotune_hub.models import BaselineMeasurement, BaselineSubmission
from tests.test_baseline_tracks_api import IMAGE, _open_track, managed_bfcl, stack  # noqa: F401
from tests.test_entry_recipes import BASE, _variant

V1 = "/api/v1/hub/tracks"


async def _known_config(http) -> str:
    """A config the platform already has: the one an earlier entry declared."""
    first = await http.post(BASE, json={"name": "first", "image": IMAGE,
                                        "recipe_text": _variant()})
    assert first.status_code == 201, first.text
    return str(first.json()["config_id"])


async def test_a_track_reads_as_its_target(stack):  # noqa: F811
    http, _, _ = stack
    await _open_track(http)
    listed = (await http.get(V1, params={"card_type": "A100"})).json()
    assert [t["slug"] for t in listed["items"]] == ["qwen-a100"]
    assert listed["next_cursor"] is None
    track = (await http.get(f"{V1}/qwen-a100")).json()
    assert track["has_registered_machine"] is True
    target = track["target"]
    assert target["model"]["hf_id"] == "Qwen/Qwen3.8-27B" and target["card_type"] == "A100"
    assert target["benchmark"] == {
        "id": "bh-qwen-a100", "benchmark_hash": "abc12345", "benchmark_id": 64,
    }
    assert target["objective"]["metric"] == "perf_guidellm_sweep.total_tpm_card_norm"
    assert {r["metric"] for r in target["redlines"]} == {"ttft_ms@p50", "request_output_tps"}
    assert target["images"][0]["tag"] == IMAGE
    missing = await http.get(f"{V1}/nope")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"


async def test_an_entry_is_submitted_by_config_and_followed_through_its_job(stack):  # noqa: F811
    http, factory, _ = stack
    await _open_track(http)
    config_id = await _known_config(http)
    body = {"config": config_id, "note": "same config, again", "annotations": {"by": "ui"}}
    made = await http.post(f"{V1}/qwen-a100/entries", json=body,
                           headers={"Idempotency-Key": "e1"})
    assert made.status_code == 202, made.text
    entry = made.json()
    assert entry["status"] == "queued" and entry["config"]["id"] == config_id
    assert entry["annotations"] == {"by": "ui"} and entry["job"] is None
    again = await http.post(f"{V1}/qwen-a100/entries", json=body,
                            headers={"Idempotency-Key": "e1"})
    assert again.json()["id"] == entry["id"], "a retried POST gets the entry it made"

    not_yet = await http.get(f"{V1}/qwen-a100/entries/{entry['id']}/job")
    assert not_yet.status_code == 404 and "no job yet" in not_yet.json()["error"]["message"]

    # The worker admits it: a job measures it.
    async with factory() as session:
        def admit(s):
            sub = s.get(BaselineSubmission, int(entry["id"]))
            assert sub.benchmark_pin["benchmark_id"] == 64
            assert sub.benchmark_pin["benchmark_hash"] == "abc12345"
            assert sub.benchmark_pin["track_revision"]
            job = create_job(s, config=s.get(ConfigRecord, int(config_id)),
                             benchmark_pin=sub.benchmark_pin,
                             benchmark_slug="bh-qwen-a100", pool_id=1, node_ids=[1],
                             origin_kind="hub_entry", origin_ref=f"entry {sub.id}")
            sub.job_id, sub.status = job.id, "running"
        await session.run_sync(admit)
        await session.commit()
    read = (await http.get(f"{V1}/qwen-a100/entries/{entry['id']}")).json()
    assert read["status"] == "measuring" and read["job_status"] == "queued"
    job = (await http.get(f"{V1}/qwen-a100/entries/{entry['id']}/job")).json()
    assert job["id"] == read["job"] and job["config"]["id"] == config_id
    assert job["benchmark"] == "bh-qwen-a100" and job["status"] == "queued"
    target = (await http.get(f"{V1}/qwen-a100")).json()["target"]
    assert job["target_revision"] == target["revision"] == 1
    assert str(job["benchmark_pin"]["target_id"]) == target["id"]

    listed = (await http.get(f"{V1}/qwen-a100/entries", params={"status": "measuring"})).json()
    assert [e["id"] for e in listed["items"]] == [entry["id"]]


async def test_an_entry_is_refused_with_what_is_wrong(stack):  # noqa: F811
    http, _, _ = stack
    await _open_track(http)
    for body, status, path in (
        ({}, 422, "/config"),
        ({"config": "999"}, 404, None),
        ({"config": {"recipe": {"text": "x"}}}, 422, "/config"),
        ({"config": "1", "machine": "gpu-5"}, 422, "/machine"),
    ):
        r = await http.post(f"{V1}/qwen-a100/entries", json=body)
        assert r.status_code == status, (body, r.text)
        if path:
            assert r.json()["error"]["problems"][0]["path"] == path


async def test_the_board_ranks_as_the_hub_page_does(stack):  # noqa: F811
    http, factory, _ = stack
    track = await _open_track(http)
    await _known_config(http)
    async with factory() as session:
        sub = (await session.execute(select(BaselineSubmission))).scalars().first()
        for i, value in enumerate((900.0, 1200.0)):
            session.add(BaselineMeasurement(
                submission_id=sub.id, track_id=track["id"], name=f"m{i}", version=1,
                served_model_name="Qwen3.8-27B", engine="sglang", gpu_type="A100",
                gpu_count=2, benchmark_slug="bh-qwen-a100", benchmark_config_hash="abc12345",
                metrics={"perf_guidellm_sweep.total_tpm_card_norm": value},
                passed=True, feasible=True, config_id=sub.config_id, job_id=7 if i else None,
                source={"measurement_batch": 0} if i else {},
            ))
        await session.commit()
    page = (await http.get(f"/api/baseline-hub/tracks/{track['slug']}")).json()["board"]
    v1 = (await http.get(f"{V1}/{track['slug']}/board")).json()
    assert [r["measurement"] for r in v1["rows"]] == [str(r["measurement_id"]) for r in page]
    assert [r["rank"] for r in v1["rows"]] == [r["rank"] for r in page]
    top = v1["rows"][0]
    assert top["entry"] == str(sub.id) and top["verdict"] == "pass"
    assert top["measurement_batch"] == 0
    assert v1["rows"][1]["measurement_batch"] is None  # No batch recorded for the old result.
    assert top["benchmark_hash"] == "abc12345" and top["job"] == "7"
    wrong = await http.get(f"{V1}/{track['slug']}/board", params={"method": "other"})
    assert wrong.status_code == 422


async def _k8s(session, kind="llmservice"):
    cluster = await session.get(Cluster, 1)
    cluster.driver = "k8s"
    cluster.workload_kind = kind
    await session.flush()


@pytest.mark.parametrize(
    "driver,kind,files,accepted",
    [
        ("ssh_docker", "", {}, False),
        ("k8s", "deployment", {"/opt/config.json": "{}"}, False),
        ("k8s", "deployment", {}, True),
        ("k8s", "llmservice", {"/opt/config.json": "{}"}, True),
    ],
)
async def test_handoff_checks_pinned_runtime_before_creating_an_entry(
    stack, driver, kind, files, accepted,  # noqa: F811
):
    from app.plugin_api import Node, Pool, recipe_from_fields

    http, factory, _ = stack
    track = await _open_track(http, pool_id=1, pinned_node_ids=[1])
    async with factory() as session:
        if driver == "k8s":
            await _k8s(session, kind)
        # A compatible cluster outside this Track cannot make the transfer runnable.
        session.add(Cluster(id=2, name="other", driver="k8s", workload_kind="llmservice"))
        await session.flush()
        session.add(Pool(id=2, name="other", cluster_id=2, gpu_type="A100"))
        await session.flush()
        session.add(Node(id=2, name="other", pool_id=2, gpu_count=8, state="available"))
        # No live capacity is required. The Track's own node is still away.
        assert (await session.get(Node, 1)).state == "away"
        recipe = recipe_from_fields(
            engine="sglang", image=IMAGE, served_model_name="Qwen3.8-27B", engine_args={"tp": 2},
        )
        config = ConfigRecord(config_hash="sha256:handoff", recipe=recipe.model_dump(), files=files)
        session.add(config)
        await session.flush()

        def measured(sync):
            job = create_job(sync, config=config, benchmark_pin={"benchmark_hash": "abc12345"},
                             benchmark_slug="bh-qwen-a100", pool_id=1, node_ids=[1],
                             origin_kind="workspace", origin_ref="test")
            job.status = "done"
            return str(job.id)

        job_id = await session.run_sync(measured)
        await session.commit()
    body = {"config": str(config.id), "evidence": {"job": job_id}, "to": {"track": track["slug"]}}
    headers = {"Idempotency-Key": "transfer"}
    response = await http.post("/api/v1/handoffs", json=body, headers=headers)
    assert response.status_code == 202, response.text
    result = response.json()
    assert result["status"] == ("done" if accepted else "failed"), result
    if not accepted:
        assert not result.get("outcome")
        message = result["problems"][0]["message"]
        assert "LLMService" in message and "administrator" in message
        assert ("Deployment" in message) is (not files)
    repeated = await http.post("/api/v1/handoffs", json=body, headers=headers)
    assert repeated.json()["id"] == result["id"]
    async with factory() as session:
        entries = (await session.scalars(select(BaselineSubmission))).all()
        assert len(entries) == int(accepted)
        if accepted:
            assert entries[0].status == "queued"
            assert entries[0].files == files
            assert entries[0].benchmark_pin["track_revision"] == track["current_revision_id"]


async def test_a_track_is_a_target_and_takes_a_hand_off(stack):  # noqa: F811
    from app.plugin_api import ConfigRecord, Principal, User, Workspace

    from autotune_hub.api.v1_hub import handoff_to_track, track_target

    http, factory, _ = stack
    await _open_track(http)
    config_id = await _known_config(http)
    async with factory() as session:
        await _k8s(session)
        doc = await session.run_sync(lambda s: track_target(s, "qwen-a100"))
        assert doc["benchmark"] == {
            "id": "bh-qwen-a100", "benchmark_hash": "abc12345", "benchmark_id": 64,
        }
        assert doc["track_revision"]
        assert doc["model"]["hf_id"] == "Qwen/Qwen3.8-27B" and doc["card_type"] == "A100"
        assert doc["model_path"] == "/mnt/disk0/models/Qwen3.8-27B-FP8"
        assert await session.run_sync(lambda s: track_target(s, "nope")) is None

        config = await session.get(ConfigRecord, int(config_id))
        admin = await session.get(User, 1)
        principal = Principal(user=admin, actor="admin")
        out = await handoff_to_track(session, principal, config,
                                     {"job": "5"}, {"slug": "qwen-a100"})
        sub = await session.get(BaselineSubmission, int(out["entry"]))
        assert sub.config_id == config.id and sub.source["kind"] == "handoff"
        assert sub.source["job"] == "5" and sub.status == "queued"
        ws = Workspace(owner_id=1, track_revision_id="previous", target_revision=3,
                       search={"start": 54}, agent={"kind": "agent", "version": "2"})
        session.add(ws)
        await session.flush()
        evidence = {"workspace": {"id": str(ws.id), "result": "52"}}
        posted = await handoff_to_track(session, principal, config, evidence, {"slug": "qwen-a100"})
        received = await session.get(BaselineSubmission, int(posted["entry"]))
        assert received.source["workspace"] == {
            **evidence["workspace"], "track_revision": "previous",
            "target_id": None, "target_revision": 3, "start_config_id": 54,
        }
        assert received.benchmark_pin["track_revision"] == doc["track_revision"] != "previous"
        try:
            await handoff_to_track(session, principal, config, {}, {"slug": "nope"})
        except ValueError as exc:
            assert "nope" in str(exc) or "track" in str(exc)
        else:
            raise AssertionError("an unknown track is refused")


async def test_an_entry_is_cancelled_by_its_owner_only(stack):  # noqa: F811
    http, _, as_user = stack
    await _open_track(http)
    config_id = await _known_config(http)
    entry = (await http.post(f"{V1}/qwen-a100/entries", json={"config": config_id})).json()
    assert entry["submitted_by_id"] == "1" and entry["cancel_requested"] is False
    theirs = await http.post(f"{V1}/qwen-a100/entries/{entry['id']}/cancel", headers=as_user)
    assert theirs.status_code == 403 and theirs.json()["error"]["code"] == "forbidden"
    done = await http.post(f"{V1}/qwen-a100/entries/{entry['id']}/cancel")
    assert done.status_code == 202, done.text
    assert done.json()["status"] == "aborted" and done.json()["cancel_requested"] is True
    again = await http.post(f"{V1}/qwen-a100/entries/{entry['id']}/cancel")
    assert again.status_code == 409 and "already aborted" in again.json()["error"]["message"]

    mine = (await http.get("/api/v1/hub/entries", params={"submitted_by": "me"})).json()
    assert {e["id"] for e in mine["items"]} >= {entry["id"]}
    assert all(e["track"] == "qwen-a100" for e in mine["items"])
    theirs = (await http.get("/api/v1/hub/entries", params={"submitted_by": "me"},
                             headers=as_user)).json()
    assert theirs["items"] == []
    aborted = (await http.get("/api/v1/hub/entries", params={"status": "aborted"})).json()
    assert [e["id"] for e in aborted["items"]] == [entry["id"]]


async def test_a_new_version_comes_from_an_entry(stack):  # noqa: F811
    http, factory, as_user = stack
    await _open_track(http)
    config_id = await _known_config(http)
    first = (await http.post(f"{V1}/qwen-a100/entries", json={"config": config_id})).json()
    body = {"from": {"entry": first["id"]}, "note": "again", "annotations": {"by": "ui"}}
    refused = await http.post(f"{V1}/qwen-a100/entries", json=body, headers=as_user)
    assert refused.status_code == 403
    made = await http.post(f"{V1}/qwen-a100/entries", json=body)
    assert made.status_code == 202, made.text
    second = made.json()
    assert second["version"] == first["version"] + 1 and second["supersedes"] == first["id"]
    assert second["config"]["config_hash"] == first["config"]["config_hash"]
    assert second["annotations"] == {"by": "ui"}

    async with factory() as session:
        other = ConfigRecord(config_hash="f" * 64, recipe={"engine": "sglang"},
                             files={"/etc/x.json": "{}"})
        session.add(other)
        await session.commit()
        other_id = other.id
    files = await http.post(f"{V1}/qwen-a100/entries",
                            json={"from": {"entry": first["id"]}, "config": str(other_id)})
    assert files.status_code == 422 and files.json()["error"]["code"] == "not_supported"
    bad = await http.post(f"{V1}/qwen-a100/entries", json={"from": "1"})
    assert bad.status_code == 422 and bad.json()["error"]["problems"][0]["path"] == "/from"


async def test_v1_freezes_and_replays_bfcl_sweeps(stack, managed_bfcl):  # noqa: F811
    http, factory, user = stack
    await _open_track(http, template="bfcl-v4-tool-use-v1", ranking_metric="bfcl_v4.total_tpm")
    config = await _known_config(http)
    path = f"{V1}/qwen-a100/entries"
    grid = {"mode": "linear", "min": 1, "max": 8, "points": 5}

    async def submit(body, expected, key):
        headers = {**user, "Idempotency-Key": key}
        made = await http.post(path, json=body, headers=headers)
        assert made.status_code == 202, made.text
        item = made.json()
        ident = item["id"]
        sweep = item["bfcl_sweep"]
        assert sweep.get("resolved_concurrencies") == expected
        if expected is None:
            assert sweep == {}
        read = await http.get(f"{path}/{ident}", headers=user)
        assert read.json()["bfcl_sweep"] == sweep
        again = await http.post(path, json=body, headers=headers)
        assert again.json()["id"] == ident and again.json()["bfcl_sweep"] == sweep
        async with factory() as session:
            sub = await session.get(BaselineSubmission, int(ident))
            assert sub.benchmark_pin.get("bfcl_concurrency_grid") == expected
            assert sub.benchmark_pin["evaluation"]["objective"]["metric"] == "bfcl_v4.total_tpm"
        return ident

    levels = [1, 3, 5, 6, 8]
    original = await submit({"config": config, "bfcl_sweep": grid}, levels, "new")
    conflict = await http.post(
        path, json={"config": config, "bfcl_sweep": None},
        headers={**user, "Idempotency-Key": "new"},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["problems"][0]["path"] == "/bfcl_sweep"
    evolve = {"from": {"entry": original}}
    await submit(evolve, levels, "inherit")
    changed = {"bfcl_sweep": {**grid, "max": 12}}
    await submit({**evolve, **changed, "config": config}, [1, 4, 7, 9, 12], "change")
    await submit({**evolve, "bfcl_sweep": None}, None, "clear")
    await submit({"config": config, "bfcl_sweep": None}, None, "fixed")
    assert (await http.post("/api/baseline-hub/tracks/qwen-a100/retire")).is_success
    assert await submit({"config": config, "bfcl_sweep": grid}, levels, "new") == original


async def test_v1_rejects_invalid_or_unsupported_sweep_inputs_before_queueing(stack):  # noqa: F811
    http, factory, user = stack
    await _open_track(http, template="sweep-bfcl-v1")
    config = await _known_config(http)
    path = f"{V1}/qwen-a100/entries"
    grid = {"min": 1, "max": 8, "points": 5}
    async with factory() as session:
        original = await session.scalar(select(BaselineSubmission.id))
    for fields, problem in [
        ({"bfcl_sweep": {**grid, "points": True}}, "/bfcl_sweep/points"),
        ({"bfcl_sweep": {**grid, "max": 2}}, "/bfcl_sweep"),
        ({"bfcl_sweep": {**grid, "step": 1}}, "/bfcl_sweep/step"),
        ({"bfcl_concurrency_grid": [1, 8]}, "/bfcl_concurrency_grid"),
        ({"concurrency_grid": [1, 8]}, "/concurrency_grid"),
        ({"extra_params": {"bfcl_concurrency_grid": [1, 8]}}, "/extra_params"),
    ]:
        for ref in ({"config": config}, {"from": {"entry": original}}):
            for endpoint in (path, path + "/check"):
                response = await http.post(endpoint, json={**ref, **fields}, headers=user)
                assert response.status_code == 422, response.text
                assert response.json()["error"]["problems"][0]["path"] == problem
                if "bfcl_sweep" not in fields:
                    assert "bfcl_sweep" in response.json()["error"]["message"]
    for endpoint in (path, path + "/check"):
        invalid = await http.post(endpoint, json={"config": config, "bfcl_sweep": grid},
                                  headers=user)
        assert invalid.status_code == 422 and "standalone BFCL" in invalid.text
    async with factory() as session:
        assert (await session.scalars(select(BaselineSubmission.id))).all() == [original]


async def test_an_entry_is_checked_without_submitting(stack, monkeypatch):  # noqa: F811
    from app.plugin_api import preflight as pf

    from autotune_hub import weights
    from autotune_hub.api import tracks as tracks_api

    class Node:
        name = "k8s"

        def preflight(self, info, *, image, model_path, widest_candidate_cards):
            return [pf.Check("image", "Container image", pf.PASS, f"pulled {image}")]

    monkeypatch.setattr(weights, "probe", lambda *a, **k: [])
    monkeypatch.setattr(tracks_api, "_benchmark_check", lambda track: {
        "key": "benchmark", "label": "Benchmark", "status": "pass", "detail": "ok",
        "hint": "", "group": ""})
    monkeypatch.setattr(tracks_api, "get_driver", lambda *a, **k: Node())
    http, factory, _ = stack
    await _open_track(http)
    config_id = await _known_config(http)
    check = f"{V1}/qwen-a100/entries/check"
    # A previous entry can carry a scan from before a change of benchmark.
    async with factory() as session:
        entry = await session.scalar(select(BaselineSubmission))
        entry.bfcl_sweep = {"mode": "linear", "min": 1, "max": 8, "points": 5}
        previous = {"from": {"entry": entry.id}}
        await session.commit()
    refused = await http.post(check, json=previous)
    assert refused.status_code == 422 and "standalone BFCL" in refused.text
    for body in ({"config": config_id}, {}, None, {**previous, "bfcl_sweep": None}):
        checked = await http.post(check, json=body)
        assert checked.status_code == 200, checked.text
        out = checked.json()
        assert out["event"] == "done" and out["steps"][0]["key"] == "entry"
        assert out["steps"][0]["status"] == "pass", out["steps"][0]


async def test_the_hub_reads_without_the_old_routes(stack):  # noqa: F811
    http, _, as_user = stack
    await _open_track(http)
    bench = (await http.get(f"{V1}/qwen-a100/benchmark")).json()
    assert bench["id"] == "bh-qwen-a100" and bench["benchmark_hash"] == "abc12345"
    assert "drifted" in bench and "recorded_config_hash" not in bench
    yaml_ = await http.get(f"{V1}/qwen-a100/benchmark", params={"format": "yaml"},
                           headers=as_user)
    assert yaml_.status_code == 403
    templates = (await http.get(f"{V1.removesuffix('/tracks')}/templates")).json()["items"]
    assert templates and "name" in templates[0]
    named = await http.get(f"{V1.removesuffix('/tracks')}/templates/{templates[0]['name']}")
    assert named.status_code == 200
    defaults = (await http.get("/api/v1/hub/track-defaults")).json()
    assert defaults["ranking_metric"] and defaults["gate"]
    flags = (await http.get("/api/v1/hub/flags")).json()
    assert "sglang" in flags["engines"]
    board = await http.get("/api/v1/hub/leaderboard", params={"model": "Qwen3.8-27B"})
    assert board.status_code == 200 and board.json() == {"items": []}


async def test_the_old_routes_are_counted_and_point_at_their_successor(stack):  # noqa: F811
    http, _, as_user = stack
    await _open_track(http)
    old = await http.get("/api/baseline-hub/tracks", headers=as_user)
    assert old.headers["Deprecation"] == "true"
    assert old.headers["Link"] == '</api/v1/hub/tracks>; rel="successor-version"'
    admin_only = await http.get("/api/baseline-hub/recipe-rules")
    assert admin_only.headers["Deprecation"] == "true"
    assert admin_only.headers["Link"] == '</api/v1/hub/recipe-rules>; rel="successor-version"'
    assert (await http.get("/api/v1/hub/legacy-calls", headers=as_user)).status_code == 403
    calls = (await http.get("/api/v1/hub/legacy-calls")).json()["items"]
    mine = [c for c in calls if c["route"] == "/api/baseline-hub/tracks" and c["actor"] == "dev"]
    assert mine and mine[0]["calls"] >= 1 and mine[0]["successor"] == "/api/v1/hub/tracks"


async def test_a_new_version_is_measured_as_the_track_stands_now(stack):  # noqa: F811
    # Found on a live install: the track's weights moved, the check (which
    # reads the track) passed, and the new version launched from the old path.
    http, factory, _ = stack
    await _open_track(http)
    config_id = await _known_config(http)
    first = (await http.post(f"{V1}/qwen-a100/entries", json={"config": config_id})).json()
    # Finished before the track changed (a queued entry follows the track).
    await http.post(f"{V1}/qwen-a100/entries/{first['id']}/cancel")
    moved = await http.patch("/api/baseline-hub/tracks/qwen-a100",
                             json={"model_path": "/mnt/disk0/models/Qwen3.8-27B-moved"})
    assert moved.status_code == 200, moved.text
    second = (await http.post(f"{V1}/qwen-a100/entries",
                              json={"from": {"entry": first["id"]}})).json()
    async with factory() as session:
        old = await session.get(BaselineSubmission, int(first["id"]))
        new = await session.get(BaselineSubmission, int(second["id"]))
    assert old.model_path == "/mnt/disk0/models/Qwen3.8-27B-FP8"
    assert new.model_path == "/mnt/disk0/models/Qwen3.8-27B-moved"
    assert (new.benchmark_slug, new.gpu_type) == (old.benchmark_slug, old.gpu_type)


async def test_narrow_hub_metadata_and_v1_admin_routes(stack):  # noqa: F811
    http, _, as_user = stack
    await _open_track(http)

    # Narrow machine selector: admin-only and never exposes hosts or SSH fields.
    assert (await http.get("/api/v1/hub/machines", headers=as_user)).status_code == 403
    old_machines = await http.get("/api/baseline-hub/pinnable-machines", headers=as_user)
    assert old_machines.status_code == 403
    v1_machines = (await http.get("/api/v1/hub/machines")).json()["items"]
    legacy_machines = (await http.get("/api/baseline-hub/pinnable-machines")).json()
    assert v1_machines == legacy_machines and v1_machines
    assert set(v1_machines[0]) == {"id", "name", "gpu_type", "pool_id"}

    # Canonical card types via Hub plugin API.
    cards = (await http.get("/api/v1/hub/card-types", headers=as_user)).json()["card_types"]
    assert "A100" in cards
    legacy_cards = (await http.get("/api/baseline-hub/card-types", headers=as_user)).json()
    assert legacy_cards["gpu_types"] == cards

    # Track admin edits, retire/reopen, and recipe rules work on /api/v1/hub (admin only).
    denied = await http.patch(f"{V1}/qwen-a100", json={"notes": "x"}, headers=as_user)
    assert denied.status_code == 403
    updated = await http.patch(f"{V1}/qwen-a100", json={"notes": "updated via v1"})
    assert updated.status_code == 200 and updated.json()["notes"] == "updated via v1"

    retired = await http.post(f"{V1}/qwen-a100/retire")
    assert retired.status_code == 200 and retired.json()["status"] == "retired"
    reopened = await http.post(f"{V1}/qwen-a100/reopen")
    assert reopened.status_code == 200 and reopened.json()["status"] == "open"

    # Recipe rules CRUD on /api/v1/hub.
    rule_body = {
        "path": "securityContext.privileged",
        "match": "equals",
        "value": True,
        "topologies": ["single-node"],
        "severity": "block",
        "reason": "no privileged pods",
        "enabled": True,
    }
    assert (
        await http.put("/api/v1/hub/recipe-rules/no-priv", json=rule_body, headers=as_user)
    ).status_code == 403
    saved = await http.put("/api/v1/hub/recipe-rules/no-priv", json=rule_body)
    assert saved.status_code == 200 and saved.json()["name"] == "no-priv"
    listed_rules = (await http.get("/api/v1/hub/recipe-rules", headers=as_user)).json()["items"]
    assert any(r["name"] == "no-priv" for r in listed_rules)
    assert (await http.delete("/api/v1/hub/recipe-rules/no-priv")).status_code == 204

    # Parse endpoint on /api/v1/hub.
    parsed = await http.post(
        "/api/v1/hub/parse",
        headers=as_user,
        json={"track": "qwen-a100", "command": f"docker run {IMAGE} sglang serve --tp 2"},
    )
    assert parsed.status_code == 200 and parsed.json()["engine"] == "sglang"


async def test_track_target_document_matches_core_target_contract(stack):  # noqa: F811
    from app.plugin_api import TARGET_DOCUMENT_KEYS

    from autotune_hub.api.v1_hub import track_target

    http, factory, _ = stack
    await _open_track(http)
    async with factory() as session:
        await _k8s(session)
        doc = await session.run_sync(lambda s: track_target(s, "qwen-a100"))
    assert set(doc) == set(TARGET_DOCUMENT_KEYS)
    r = await http.get("/api/v1/hub/tracks/qwen-a100")
    assert r.status_code == 200
    assert r.json()["allow_custom_image"] is False
    assert "allow_custom_image" not in r.json()["target"]


async def test_handoff_tracks_the_receiver_and_rolls_back_with_approval(
    stack, monkeypatch,  # noqa: F811
):
    from app.plugin_api import Principal, User

    from autotune_hub.api.v1_hub import handoff_to_track
    from autotune_hub.models import TrackAddress

    http, factory, _ = stack
    track = await _open_track(http)
    cid = await _known_config(http)
    monkeypatch.setenv("AUTOTUNE_HUB_PUBLIC_URL", "https://hub.test/site/")
    async with factory() as session:
        await _k8s(session)
        session.add(TrackAddress(slug="old-address", track_id=track["id"]))
        await session.flush()
        principal = Principal(user=await session.get(User, 1), actor="admin")
        config = await session.get(ConfigRecord, int(cid))
        dest = {"slug": "old-address", "track_id": track["id"]}
        with pytest.raises(ValueError, match="destination"):
            await handoff_to_track(session, principal, config, {}, {**dest, "track_id": -1})
        receipt = await handoff_to_track(session, principal, config, {}, dest)
        assert receipt["track"] == "qwen-a100" and receipt["track_id"] == track["id"]
        assert receipt["track_revision"] == track["current_revision_id"]
        assert receipt["entry_url"] == f"https://hub.test/site/baseline-hub/{receipt['entry']}"
        await session.rollback()
    async with factory() as session:
        assert await session.get(BaselineSubmission, int(receipt["entry"])) is None
