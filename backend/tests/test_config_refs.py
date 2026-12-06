"""Naming a config (plan P3): by id, by hash, as a whole document, or as
another config with changes, the way an agent thinks of a new one; and
asking whether one would launch before spending a launch on it."""

from __future__ import annotations

from app.db.models import ConfigRecord, EngineVocabulary
from app.workspaces.insights import config_levers
from tests.test_workspaces import _ticks, _workspace, stack  # noqa: F401

FLAGS = [{"kind": "flag", "name": n, "flag": f"--{n.replace('_', '-')}"}
         for n in ("tp_size", "mem_fraction_static", "cuda_graph_max_bs", "served_model_name",
                   "model_path", "host", "port", "context_length")]


async def test_an_agent_measures_the_start_with_changes_and_gets_one_config_per_hash(stack):  # noqa: F811
    http, sup, factory, configs = stack
    ws = await _workspace(http, configs)
    wid = ws["id"]
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 1)
    agent = {"Authorization":
             f"Bearer {(await http.post(f'/workspaces/{wid}/agent/token')).json()['token']}"}
    derived = {"from": configs[0], "changes": {"cuda-graph-max-bs": 256,
                                               "env.SGLANG_ENABLE_X": True}}
    one = await http.post(f"/workspaces/{wid}/jobs", json={"config": derived}, headers=agent)
    assert one.status_code == 202, one.text
    two = await http.post(f"/workspaces/{wid}/jobs", json={"config": derived}, headers=agent)
    made = one.json()["config"]
    assert two.json()["config"] == made, "the same config, stored once"
    assert made["id"] not in configs
    with factory() as s:
        row = s.get(ConfigRecord, int(made["id"]))
        levers = config_levers(row)
        assert levers["cuda_graph_max_bs"] == 256 and levers["env.SGLANG_ENABLE_X"] == "1"
        assert levers["mem_fraction_static"] == 0.85, "the rest of the start, unchanged"
        assert row.origin_kind == "workspace" and row.model == "qwen"
    back = await http.post(f"/workspaces/{wid}/jobs", headers=agent, json={
        "config": {"from": made["id"], "changes": {"cuda-graph-max-bs": None,
                                                   "env.SGLANG_ENABLE_X": None}}})
    assert back.json()["config"]["id"] == configs[0], "changes undone is the start again"
    by_hash = await http.post(f"/workspaces/{wid}/deployments", headers=agent,
                              json={"config": {"config_hash": made["config_hash"]}})
    assert by_hash.status_code == 202 and by_hash.json()["config"] == made["id"]
    missing = await http.post(f"/workspaces/{wid}/jobs", headers=agent,
                              json={"config": {"from": "999", "changes": {}}})
    assert missing.status_code == 404
    assert missing.json()["error"]["problems"][0]["path"] == "/config/from"
    nonsense = await http.post(f"/workspaces/{wid}/jobs", headers=agent,
                               json={"config": {"what": 1}})
    assert nonsense.status_code == 422


async def test_a_check_says_what_a_launch_would_meet_without_storing_it(stack):  # noqa: F811
    http, sup, factory, configs = stack
    with factory() as s:
        s.add(EngineVocabulary(engine="sglang", image="img:1", status="ok", entries=FLAGS))
        count = s.query(ConfigRecord).count()
        s.commit()
    fine = (await http.post("/configs/check", json={
        "config": {"from": configs[0], "changes": {"cuda-graph-max-bs": 128}},
        "cards": 2})).json()
    assert fine["problems"] == [] and fine["ok"] and fine["cards"] == 2
    assert fine["vocabulary"] == "ok" and fine["flags"]["cuda_graph_max_bs"] == 128
    bad = (await http.post("/configs/check", json={
        "config": {"from": configs[0], "changes": {"cuda-graph-max-bz": 128,
                                                   "env.CUDA_VISIBLE_DEVICES": "0"}},
        "cards": 4})).json()
    assert not bad["ok"]
    messages = " | ".join(p["message"] for p in bad["problems"])
    assert "did you mean --cuda-graph-max-bs" in messages
    assert "platform's to set" in messages and "launches on 2 card(s), not 4" in messages
    with factory() as s:
        assert s.query(ConfigRecord).count() == count, "a check stores nothing"

    vocab = (await http.get("/engine/vocabulary", params={"image": "img:1"})).json()
    by = {f["name"]: f["direction"] for f in vocab["flags"]}
    assert by["mem_fraction_static"] == "memory and KV cache" and by["host"] == "not tuning"
    cuda = (await http.get("/engine/vocabulary",
                           params={"image": "img:1",
                                   "direction": "CUDA graphs and compilation"})).json()
    assert [f["name"] for f in cuda["flags"]] == ["cuda_graph_max_bs"]
    none = await http.get("/engine/vocabulary", params={"image": "img:2"})
    assert none.status_code == 404
