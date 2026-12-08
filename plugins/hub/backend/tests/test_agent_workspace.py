"""A track for TuningAgent: the export, and its results coming back as entries."""

import pytest_asyncio

from autotune_hub.api import agent_workspace
from autotune_hub.models import BaselineTrack
from tests.test_baseline_tracks_api import (
    IMAGE,
    FakeBinder,
    _measurement,
    _open_track,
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


@pytest_asyncio.fixture
async def hub(stack, monkeypatch):  # noqa: F811
    monkeypatch.setattr(agent_workspace, "BenchmarkBinder", FakeBinder)
    return stack


def _result(**overrides):
    return {
        "name": "tp2, mem 0.88", "recipe": RECIPE, "workspace": "ws_8d02a1c4e7f3",
        "result_id": "cfg_9c41d7e2", "run_id": 812, "benchmark_hash": "abc12345",
        "config_hash": "sha256:tuned", "contributor": "alice", **overrides,
    }


async def test_a_track_exports_as_a_workspace_target(hub):
    http, _, _ = hub
    track = await _open_track(http)
    r = await http.get("/api/agent/v1/tracks/qwen-a100/workspace")
    assert r.status_code == 200, r.text
    body = r.json()
    target = body["target"]
    assert target["model"]["path"] == track["model_path"]
    assert target["model"]["served_model_name"] == track["served_model_name"]
    assert target["hardware"] == {"gpu_type": "A100"}
    assert target["images"] == [IMAGE]
    assert target["benchmark"] == {"slug": "bh-qwen-a100"}
    objective = target["objective"]
    assert objective["target_metric"] == "perf_guidellm_sweep.total_tpm_card_norm"
    assert objective["direction"] == "maximize"
    # Every redline the benchmark judges, as the LLMBench key it judges.
    assert objective["redlines"] == [
        {"metric": "opencompass.gpqa_diamond", "op": ">=", "value": 0.7}]
    assert target["track"] == {
        "slug": "qwen-a100", "benchmark": "bh-qwen-a100", "benchmark_hash": "abc12345",
        "accepted_benchmark_hashes": ["abc12345"]}
    assert body["search"] == {"bases": []}
    assert "no confirmed reference" in body["warnings"][0]


async def test_the_reference_entry_is_the_start_config(hub):
    http, factory, _ = hub
    track = await _open_track(http)
    entry = await http.post("/api/baseline-hub/tracks/qwen-a100/submissions",
                            json={"name": "reference", "image": IMAGE,
                                  "recipe_text": agent_workspace.json.dumps(RECIPE)})
    assert entry.status_code == 201, entry.text
    async with factory() as s:
        m = _measurement(entry.json()["id"], track["id"], "reference", tpm=20000.0)
        m.recipe, m.files = entry.json()["recipe"], TABLE
        s.add(m)
        await s.flush()
        row = await s.get(BaselineTrack, track["id"])
        row.reference = {"measurement_id": m.id}
        row.benchmark_config_hashes = ["0ld0ld00"]
        await s.commit()
    body = (await http.get("/api/agent/v1/tracks/qwen-a100/workspace")).json()
    [base] = body["search"]["bases"]
    assert base["name"] == f"reference (entry {entry.json()['id']})"
    assert base["recipe"]["values"]["extraArgs"] == RECIPE["values"]["extraArgs"]
    assert "mounts files" in body["warnings"][0]
    assert body["target"]["track"]["accepted_benchmark_hashes"] == ["abc12345", "0ld0ld00"]


async def test_a_result_is_entered_with_its_mark(hub):
    http, _, _ = hub
    await _open_track(http)
    r = await http.post("/api/agent/v1/tracks/qwen-a100/submissions",
                        json=_result(files=TABLE))
    assert r.status_code == 201, r.text
    sub = r.json()
    assert sub["status"] == "queued" and sub["track"] == "qwen-a100"
    assert sub["source"]["kind"] == "tuning_agent"
    assert sub["source"]["workspace"] == "ws_8d02a1c4e7f3"
    assert sub["source"]["config_hash"] == "sha256:tuned"
    assert sub["config_hash"].startswith("sha256:")
    assert sub["warnings"] == [] and sub["verdict"] is None
    again = (await http.get(f"/api/agent/v1/submissions/{sub['id']}")).json()
    assert again["id"] == sub["id"] and again["status"] == "queued"
    # The Hub's own page sees the entry as it is: a recipe with its files.
    page = (await http.get(f"/api/baseline-hub/submissions/{sub['id']}")).json()
    assert list(page["files"]) == list(TABLE)
    assert page["recipe_source"] == "TuningAgent ws_8d02a1c4e7f3 cfg_9c41d7e2"


async def test_a_changed_benchmark_is_a_warning_not_a_refusal(hub):
    http, factory, _ = hub
    track = await _open_track(http)
    r = await http.post("/api/agent/v1/tracks/qwen-a100/submissions",
                        json=_result(benchmark_hash="0ld0ld00"))
    assert r.status_code == 201, r.text
    sub = r.json()
    assert sub["warnings"] == [
        "tuned under benchmark 0ld0ld00, measured under abc12345: the track's benchmark "
        "changed after the workspace was bound"]
    # Measured under the track's current benchmark: the board carries the mark
    # and the warning, and the verdict comes back.
    async with factory() as s:
        m = _measurement(sub["id"], track["id"], "tp2, mem 0.88", tpm=24000.0)
        m.source = {"kind": "tuning_agent", "benchmark_hash": "0ld0ld00"}
        m.benchmark_config_hash = "abc12345"
        s.add(m)
        await s.commit()
    measured = (await http.get(f"/api/agent/v1/submissions/{sub['id']}")).json()
    assert measured["verdict"]["passed"] is True
    assert measured["verdict"]["value"] == 24000.0
    assert "tuned under benchmark 0ld0ld00" in measured["warnings"][0]
    board = (await http.get("/api/baseline-hub/tracks/qwen-a100")).json()["board"]
    row = next(r for r in board if r["submission_id"] == sub["id"])
    assert row["source"]["kind"] == "tuning_agent" and row["warnings"]


async def test_another_image_or_files_than_the_reference_s_is_a_warning(hub):
    http, factory, _ = hub
    track = await _open_track(http)
    async with factory() as s:
        ref = _measurement(0, track["id"], "reference", tpm=20000.0)
        s.add(ref)
        await s.flush()
        row = await s.get(BaselineTrack, track["id"])
        row.reference = {"measurement_id": ref.id}
        await s.commit()
    same = (await http.post("/api/agent/v1/tracks/qwen-a100/submissions",
                            json=_result())).json()
    assert same["warnings"] == []
    with_files = (await http.post("/api/agent/v1/tracks/qwen-a100/submissions",
                                  json=_result(files=TABLE))).json()
    assert with_files["warnings"] == [
        "other files than the reference's: /opt/moe/E=256,N=256.json"]


async def test_only_what_the_hub_cannot_run_is_refused(hub):
    http, _, _ = hub
    await _open_track(http)
    other = {**RECIPE, "values": {**RECIPE["values"],
                                  "image": {"repository": "elsewhere/sglang", "tag": "x"}}}
    r = await http.post("/api/agent/v1/tracks/qwen-a100/submissions",
                        json=_result(recipe=other))
    assert r.status_code == 422 and "not a verified image" in r.json()["detail"]
