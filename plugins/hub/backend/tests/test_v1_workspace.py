"""/api/v1/hub/tracks/{slug}/workspace: the body that creates a workspace on a
track, and where the TuningAgent console is.

Tuning a track is a native workspace, so the draft only names the track and the
config its reference entry ran — the platform resolves the rest from the target.
What matters here is that the body is one `POST /api/v1/workspaces` accepts, and
that a track it cannot be filled from says why instead of answering a body that
would be refused.
"""

from __future__ import annotations

import json

import pytest
from app.plugin_api import Cluster, ConfigRecord, LLMBenchClient, Node, Pool, recipe_from_fields

from autotune_hub.api import tuning_agent_link
from autotune_hub.models import BaselineTrack
from tests.test_baseline_tracks_api import (
    IMAGE,
    _measurement,
    _open_track,
    managed_bfcl,  # noqa: F401
    stack,  # noqa: F401
)

REPO, TAG = IMAGE.rsplit(":", 1)
RECIPE = {
    "engine": "sglang",
    "chart": {"name": "sglang", "version": ">=0.8.0"},
    "values": {
        "image": {"repository": REPO, "tag": TAG},
        "model": {"name": "Qwen3.8-27B", "gpus": "2"},
        "extraArgs": ["--tp-size=2", "--mem-fraction-static=0.88"],
    },
    "image_digest": "",
}
TABLE = {"/opt/moe/E=256,N=256.json": '{"1": {"BLOCK_SIZE_M": 16}}'}
WORKSPACE = "/api/v1/hub/tracks/qwen-a100/workspace"


async def _config(factory) -> int:
    async with factory() as s:
        row = ConfigRecord(config_hash="sha256:reference", recipe=RECIPE, files={})
        s.add(row)
        await s.flush()
        made = row.id
        await s.commit()
        return made


async def _reference(factory, track_id, *, config_id=None, on_entry=None, files=None) -> int:
    """The track's confirmed reference entry, measured. `on_entry` makes the
    measurement the one that entry produced, which is how a measurement with no
    config of its own still has the entry's."""
    async with factory() as s:
        m = _measurement(on_entry or 7, track_id, "reference", tpm=20000.0)
        m.recipe, m.files, m.config_id = {}, files or {}, config_id
        s.add(m)
        await s.flush()
        row = await s.get(BaselineTrack, track_id)
        row.reference = {"measurement_id": m.id}
        await s.commit()
        return m.id


async def test_the_draft_is_a_body_the_workspace_api_takes(stack):  # noqa: F811
    http, factory, _ = stack
    track = await _open_track(http)
    config_id = await _config(factory)
    mid = await _reference(factory, track["id"], config_id=config_id)
    r = await http.get(WORKSPACE)
    assert r.status_code == 200, r.text
    body = r.json()
    # The whole body: the track by slug, and the config to start from. The
    # model, cards, images, benchmark and redlines are the target's, which the
    # platform resolves from the slug.
    async with factory() as s:
        revision = (await s.get(BaselineTrack, track["id"])).current_revision_id
    assert revision
    assert body["workspace"] == {
        "target": {"track": "qwen-a100", "track_revision": revision},
        "search": {"start": {"config": str(config_id)}},
        "grant": {"cards_per_node": 2, "nodes_count": 1},
    }
    # SSH can tune but cannot receive recipe handoffs. Warn before the owner spends GPU time.
    assert body["recipe_destination_available"] is False
    assert len(body["warnings"]) == 1
    assert "starting recipe" in body["warnings"][0] and "Kubernetes" in body["warnings"][0]
    agent = {"kind": "test", "version": "1", "hosting": "external", "contract": "1"}
    assert (await http.post("/api/v1/agents", json=agent)).status_code == 201
    payload = {**body["workspace"], "grant": {"pool_id": 1, "hours": 1},
               "agent": {"kind": "test", "version": "1"}}
    payload["search"]["start_source"] = {"kind": "forged", "measurement_id": 900}
    ws = await http.post("/api/v1/workspaces", json=payload)
    assert ws.status_code == 201, ws.text
    assert ws.json()["search"]["start_source"] == {
        "kind": "track_reference", "revision": revision, "track_id": track["id"],
        "measurement_id": mid, "config_id": str(config_id),
    }
    payload["target"]["track_revision"] = "stale"
    refused = await http.post("/api/v1/workspaces", json=payload)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["problems"][0]["path"] == "/target/track_revision"


async def test_retirement_refuses_only_new_bindings(stack, managed_bfcl, monkeypatch):  # noqa: F811
    http, factory, user = stack
    await _open_track(http, template="bfcl-v4-tool-use-v1", ranking_metric="bfcl_v4.total_tpm")
    track = (await http.get("/api/v1/hub/tracks/qwen-a100", headers=user)).json()
    target = track["target"]
    bench = target["benchmark"]
    monkeypatch.setattr(LLMBenchClient, "get_benchmark", lambda self, slug: {
        "id": bench["benchmark_id"], "slug": slug, "config_hash": bench["benchmark_hash"],
        "is_locked": True, "measurement_only": True, "sealed_digest": bench["benchmark_digest"],
    })
    agent = {"kind": "test", "version": "1", "hosting": "external", "contract": "1"}
    assert (await http.post("/api/v1/agents", json=agent)).status_code == 201
    config = str(await _config(factory))
    ref = {"id": target["id"], "revision": target["revision"]}
    workspace = {
        "target": {"track": "qwen-a100", "track_revision": track["current_revision_id"]},
        "agent": {"kind": "test", "version": "1"}, "search": {"start": {"config": config}},
        "grant": {"pool_id": 1, "hours": 1},
    }
    job = {"config": config, "target": ref, "benchmark": bench["id"], "pool_id": 1,
           "model_path": target["model_path"]}
    old = []
    for path, body in (("/api/v1/workspaces", workspace), ("/api/v1/jobs", job)):
        headers = {**user, "Idempotency-Key": f"before-{path.rsplit('/', 1)[1]}"}
        made = await http.post(path, json=body, headers=headers)
        assert made.is_success, made.text
        old.append((path, body, headers, made.json()["id"]))

    lifecycle = "/api/baseline-hub/tracks/qwen-a100"
    assert (await http.post(lifecycle + "/retire")).is_success
    for path, body, headers, ident in old:
        assert (await http.get(f"{path}/{ident}", headers=user)).is_success
        again = await http.post(path, json=body, headers=headers)
        assert again.is_success and again.json()["id"] == ident
        refused = await http.post(path, json=body, headers=user)
        assert refused.status_code == 409, refused.text
    by_id = await http.post("/api/v1/workspaces", json={**workspace, "target": ref}, headers=user)
    assert by_id.status_code == 409 and "retired" in by_id.text
    assert (await http.post(lifecycle + "/reopen")).is_success
    assert (await http.post("/api/v1/jobs", json=job, headers=user)).status_code == 202


async def test_a_track_with_no_reference_says_what_to_name(stack):  # noqa: F811
    http, _, _ = stack
    track = await _open_track(http)
    body = (await http.get(WORKSPACE)).json()
    # No start config to be had: the target alone, and a warning rather than a
    # body the workspace API would refuse.
    assert body["workspace"] == {"target": {
        "track": "qwen-a100", "track_revision": track["current_revision_id"],
    }}
    assert "no confirmed reference entry" in body["warnings"][0]
    assert "search.start" in body["warnings"][0]


@pytest.mark.parametrize(
    "kind,files,blocked",
    [("llmservice", TABLE, False), ("deployment", {}, False), ("deployment", TABLE, True)],
)
async def test_workspace_checks_a_handoff_against_the_start_config_and_files(
    stack, kind, files, blocked,  # noqa: F811
):
    http, factory, user = stack
    track = await _open_track(http, pool_id=1, pinned_node_ids=[1])
    async with factory() as session:
        cluster = await session.get(Cluster, 1)
        cluster.driver = "k8s"
        cluster.workload_kind = kind
        # The track can use this node, even though it currently has no lease.
        assert (await session.get(Node, 1)).state == "away"
        recipe = recipe_from_fields(
            engine="sglang", image=IMAGE, served_model_name="Qwen3.8-27B", engine_args={"tp": 2},
        )
        cfg = ConfigRecord(config_hash="sha256:preview", recipe=recipe.model_dump(), files=files)
        session.add(cfg)
        await session.flush()
        config_id = cfg.id
        await session.commit()
    await _reference(factory, track["id"], config_id=config_id)
    response = await http.get(WORKSPACE, headers=user)
    assert response.status_code == 200, response.text
    draft = response.json()
    assert draft["workspace"]["search"]["start"]["config"] == str(config_id)
    assert draft["recipe_destination_available"] is (not blocked)
    assert bool(draft["warnings"]) is blocked
    if blocked:
        assert "starting recipe" in draft["warnings"][0]


async def test_an_unrelated_kubernetes_pool_cannot_receive_the_handoff(stack):  # noqa: F811
    http, factory, user = stack
    await _open_track(http, pool_id=1, pinned_node_ids=[1])
    async with factory() as session:
        session.add(Cluster(id=2, name="other", driver="k8s", workload_kind="llmservice"))
        await session.flush()
        session.add(Pool(id=2, name="other", cluster_id=2, gpu_type="A100"))
        await session.flush()
        session.add(Node(id=2, name="other", pool_id=2, gpu_count=8, state="available"))
        await session.commit()
    draft = (await http.get(WORKSPACE, headers=user)).json()
    assert "search" not in draft["workspace"]
    assert draft["recipe_destination_available"] is False
    assert any("receive recipes" in w and "Kubernetes" in w for w in draft["warnings"])


async def test_a_reference_the_entry_knows_the_config_of(stack):  # noqa: F811
    """A measurement from before configs were records still has its entry's."""
    http, factory, _ = stack
    track = await _open_track(http)
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "reference", "image": IMAGE,
                                  "recipe_text": json.dumps(RECIPE)})
    assert entry.status_code == 201, entry.text
    submitted = entry.json()
    await _reference(factory, track["id"], on_entry=submitted["id"])
    body = (await http.get(WORKSPACE)).json()
    assert body["workspace"]["search"] == {"start": {"config": str(submitted["config_id"])}}


async def test_a_reference_with_no_config_on_record_says_so(stack):  # noqa: F811
    http, factory, _ = stack
    track = await _open_track(http)
    measurement_id = await _reference(factory, track["id"])
    body = (await http.get(WORKSPACE)).json()
    assert "search" not in body["workspace"]
    assert f"measurement {measurement_id}" in body["warnings"][0]
    assert "no config on record" in body["warnings"][0]


async def test_a_config_this_install_does_not_hold_is_not_offered(stack):  # noqa: F811
    """An id that would be refused at creation, with no hint why."""
    http, factory, _ = stack
    track = await _open_track(http)
    await _reference(factory, track["id"], config_id=4242)
    body = (await http.get(WORKSPACE)).json()
    assert "search" not in body["workspace"]
    assert "this install does not hold" in body["warnings"][0]


async def test_files_the_reference_mounts_are_named(stack):  # noqa: F811
    http, factory, _ = stack
    track = await _open_track(http)
    config_id = await _config(factory)
    await _reference(factory, track["id"], config_id=config_id, files=TABLE)
    body = (await http.get(WORKSPACE)).json()
    assert body["workspace"]["search"] == {"start": {"config": str(config_id)}}
    assert "mounts files" in body["warnings"][0]


async def test_a_retired_track_is_a_warning_not_a_refusal(stack):  # noqa: F811
    http, factory, _ = stack
    track = await _open_track(http)
    config_id = await _config(factory)
    await _reference(factory, track["id"], config_id=config_id)
    retired = await http.post("/api/baseline-hub/tracks/qwen-a100/retire")
    assert retired.status_code == 200, retired.text
    body = (await http.get(WORKSPACE)).json()
    assert body["workspace"]["search"] == {"start": {"config": str(config_id)}}
    assert body["recipe_destination_available"] is None
    assert any("the track is retired" in w for w in body["warnings"])


async def test_an_unknown_track_is_a_v1_error(stack):  # noqa: F811
    http, _, _ = stack
    r = await http.get("/api/v1/hub/tracks/nope/workspace")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


async def test_the_console_link_is_on_v1_too(stack, monkeypatch):  # noqa: F811
    http, _, _ = stack
    monkeypatch.delenv("AUTOTUNE_PUBLIC_UI_URL", raising=False)
    monkeypatch.setenv(tuning_agent_link.ENV, "http://ta.example:32581/ ")
    assert (await http.get("/api/v1/hub/tuning-agent")).json() == {
        "url": "http://ta.example:32581",
        "new_workspace": "http://ta.example:32581/new?track={slug}",
    }
    monkeypatch.delenv(tuning_agent_link.ENV)
    assert (await http.get("/api/v1/hub/tuning-agent")).json() == {
        "url": "", "new_workspace": ""}


async def test_the_draft_needs_a_signed_in_caller(stack):  # noqa: F811
    http, _, _ = stack
    await _open_track(http)
    r = await http.get(WORKSPACE, headers={"Authorization": ""})
    assert r.status_code == 401


async def test_native_link_respects_the_browser_base(stack, monkeypatch):  # noqa: F811
    http, _, _ = stack
    for bad in ("javascript:alert(1)", "//server", "https://user@server", "http://host?q=x",
                "http://[", "http://host:invalid", "https://site/a#anchor"):
        monkeypatch.setenv("AUTOTUNE_PUBLIC_UI_URL", bad)
        assert "native_workspace" not in (await http.get("/api/v1/hub/tuning-agent")).json()
    monkeypatch.setenv("AUTOTUNE_PUBLIC_UI_URL", "https://ui.example/app/")
    links = (await http.get("/api/v1/hub/tuning-agent")).json()
    assert links["native_workspace"] == "https://ui.example/app/workspaces/new?track={slug}"
