"""Cardless Ascend workspaces with the real API and worker, a fake driver and benchmark."""

from __future__ import annotations

import subprocess
import sys

import pytest
from sqlalchemy import select

from app.control.engines import references, vocabulary_store
from app.control.launch.base import MachineInfo
from app.control.recipe.legacy import from_fields
from app.core.config import get_settings
from app.db.models import EngineVocabulary, Job, Node, Pool, Workspace
from app.ledger import configs as ledger
from app.workspaces import core
from scripts.index_engine import build
from tests.test_engine_vocabulary import VLLM_ENVS
from tests.test_workspaces import _ticks, _workspace, stack  # noqa: F401

CARD = "ASCEND-910B4-1"
PLUGIN = "b" * 40
DIGEST = "sha256:" + "a" * 64


async def ascend_workspace(resources, *, engine="vllm", recipe=None):
    http, _, factory, _ = resources
    with factory() as s:
        s.get(Pool, 1).gpu_type = CARD
        configs = []
        for name in [engine, "sglang" if engine == "vllm" else "vllm"]:
            args = (
                {
                    "max_num_seqs": 32,
                    "max_num_batched_tokens": 16384,
                    "additional_config": '{"enable_cpu_binding":true,"other":1}',
                }
                if name == "vllm"
                else {"chunked_prefill_size": 4096}
            )
            base = (
                recipe
                if recipe and name == engine
                else from_fields(
                    engine=name,
                    image=f"{name}:npu",
                    served_model_name="qwen",
                    engine_args={"tp": 2, **args},
                    extra_env={"HCCL_BUFFSIZE": "512"},
                )
            )
            configs.append(str(ledger.record(s, base, model="qwen", gpu_type=CARD).id))
        s.commit()
    ws = await _workspace(http, configs, card_type=CARD, bases=configs[1:])
    return f"/workspaces/{ws['id']}", configs


def test_ascend_probe_does_not_fall_back_to_cuda(tmp_path):
    for name in ("vllm", "vllm_ascend"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "__init__.py").write_text("")
    (tmp_path / "vllm" / "envs.py").write_text(VLLM_ENVS)
    (tmp_path / "vllm" / "platforms.py").write_text("current_platform = None")
    (tmp_path / "vllm_ascend" / "envs.py").write_text('v = os.getenv("VLLM_ASCEND_EXAMPLE")\n')
    code = vocabulary_store._PROBE.read_text()
    text = subprocess.check_output(
        [sys.executable, "-c", code, "vllm", "ascend"], cwd=tmp_path, text=True
    )
    payload = vocabulary_store.parse_output(text)
    assert payload["status"] == "partial"
    assert payload["probe"]["defaults_platform"] == "unknown"
    assert any("Ascend platform not active" in n for n in payload["notes"])
    assert any(
        e["name"] == "VLLM_ASCEND_EXAMPLE" and e["where"] == "vllm_ascend/envs.py:1"
        for e in payload["entries"]
    )


def test_index_is_literal_bounded_and_digest_scoped(tmp_path, monkeypatch):
    path = tmp_path / "vllm_ascend"
    path.mkdir()
    (path / "env.py").write_text("ABC\nABC\nABC\n")
    (path / "link.py").symlink_to(path / "env.py")
    index = tmp_path / "index.db"
    build(index, tmp_path, "vllm-ascend", "plugin", PLUGIN, DIGEST)
    monkeypatch.setattr(get_settings(), "engine_reference_db", str(index))
    names = ["vllm-ascend"]
    assert not references.catalog(names, {}, "", False)
    assert not references.catalog(names, {}, DIGEST, True)
    packs = references.catalog(names, {}, DIGEST, False)
    assert packs[0]["match"] == "installed"
    assert references.lookup(packs, "source", "grep", pattern="A.*C")["hits"] == []
    assert references.lookup(packs, "source", "grep", pattern="ABC", limit=2)["truncated"]
    assert len(references.lookup(packs, "source", "ls", path=path.name)["hits"]) == 1
    for name in ("../env.py", "/etc/passwd", "vllm_ascend/link.py"):
        with pytest.raises(ValueError):
            references.lookup(packs, "source", "read", path=name)


async def test_context_and_references_without_a_card(stack, tmp_path, monkeypatch):  # noqa: F811
    http, _, factory, _ = stack
    base, configs = await ascend_workspace(stack)
    path = tmp_path / "docs"
    path.mkdir()
    (path / "配置.md").write_text("Plugin\nexample key\n")
    index = tmp_path / "index.db"
    build(index, tmp_path, "vllm-ascend", "plugin", PLUGIN)
    monkeypatch.setattr(get_settings(), "engine_reference_db", str(index))
    with factory() as s:
        ws = s.get(Workspace, int(base.split("/")[-1]))
        assert core.engine_images(s, ws) == [("vllm", "vllm:npu"), ("sglang", "sglang:npu")]
        assert vocabulary_store.accelerator_of(MachineInfo.of(s.get(Node, 1))) == "ascend"
    info = (await http.get(base + "/engine/context")).json()
    assert info["accelerator"]["vendor"] == "ascend"
    assert info["tools"]["docs"] and not info["tools"]["profile"]
    assert info["components"]["vllm-ascend"] is None
    assert info["tools"]["vocab"] == "missing"
    other = (await http.get(base + "/engine/context?base=config-" + configs[1])).json()
    assert other["engine"] == "sglang" and not other["references"]
    assert (await http.get(base + "/engine/context?base=config-0")).status_code == 422
    assert (await http.get(base + "/engine/context?image=unknown")).status_code == 422
    hit = (await http.get(base + "/engine/docs?op=search&pattern=key")).json()["hits"][0]
    assert hit["line"] == 2 and hit["match"] == "reference_only" and hit["revision"] == PLUGIN
    read = (
        await http.get(
            base + "/engine/docs",
            params={"op": "read", "path": hit["path"], "component": "vllm-ascend", "start": 2},
        )
    ).json()
    assert read["content_hash"] == hit["content_hash"] and read["text"] == "example key"
    assert not (await http.get(base)).json()["allocation"]


async def test_hardware_scoped_vocab(stack):  # noqa: F811
    http, _, factory, _ = stack
    base, configs = await ascend_workspace(stack, engine="sglang")
    with factory() as s:
        for vendor in ("ascend", "nvidia"):
            s.add(
                EngineVocabulary(
                    engine="sglang",
                    image="sglang:npu",
                    status="ok",
                    probe={"accelerator": vendor},
                    entries=[
                        {"kind": "env", "name": "SGLANG_USE_FIA_NZ", "hardware": ["npu"]},
                        {"kind": "env", "name": "OTHER", "hardware": ["amd"]},
                        {"kind": "flag", "name": "max_running_requests"},
                    ],
                )
            )
        s.commit()
        assert not vocabulary_store.needs_reading(s, "sglang", "sglang:npu", "ascend")
    row = (await http.get(base + "/engine/vocabulary?kind=env&limit=1")).json()
    assert row["probe"]["accelerator"] == "ascend"
    assert row["total"] == 1 and row["env"][0]["direction"] == "kernels and backends"
    assert not (await http.get(base + "/engine/vocabulary?level=high&kind=env")).json()["env"]
    data = (await http.get(base + "/insights/directions")).json()
    assert "env.other" not in str(data)


async def test_preview_and_submission_share_ascend_checks(stack):  # noqa: F811
    http, sup, factory, _ = stack
    base, configs = await ascend_workspace(stack)
    await http.post(base + "/confirm")
    _ticks(sup, 1)
    token = (await http.post(base + "/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    assert (await http.get("/workspaces/777/engine/context", headers=agent)).status_code == 403
    for changes in [
        {"tensor_parallel_size": 4},
        {"additional_config": "{"},
        {"additional_config": '{"k":1,"k":2}'},
        {"env.HCCL_SOCKET_IFNAME": "eth9"},
        {"env.ASCEND_RT_VISIBLE_DEVICES": "0"},
        {"env.HCCL_BUFFSIZE": "128"},
        {"env.VAR": {"valueFrom": {"fieldRef": {"fieldPath": "status.hostIP"}}}},
        {"values.hostNetwork": True},
        {"dtype": "float16"},
        {"max_model_len": 16},
    ]:
        body = {"config": {"from": configs[0], "changes": changes}}
        preview = (await http.post(base + "/configs/check", json=body, headers=agent)).json()
        assert not preview["ok"], changes
        for route in ("/deployments", "/jobs"):
            response = await http.post(base + route, json=body, headers=agent)
            assert response.status_code == 422, response.text
            assert response.json()["error"]["problems"] == preview["problems"]
    body = {
        "config": {
            "from": configs[0],
            "changes": {"additional_config": '{"enable_cpu_binding":false}'},
        }
    }
    preview = (await http.post(base + "/configs/check", json=body, headers=agent)).json()
    assert preview["ok"], preview
    assert preview["effective_diff"]["additional_config.other"]["after"] is None
    assert preview["warnings"] and preview["not_checked"]
    with factory() as s:
        assert not s.scalars(select(Job)).first()


@pytest.mark.parametrize("engine", ["vllm", "sglang"])
async def test_ascend_dry_run(stack, engine):  # noqa: F811
    http, sup, _, _ = stack
    base, configs = await ascend_workspace(stack, engine=engine)
    await http.post(base + "/confirm")
    _ticks(sup, 1)
    token = (await http.post(base + "/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    trial = (
        {"max_num_batched_tokens": 24576} if engine == "vllm" else {"chunked_prefill_size": 8192}
    )
    for changes in ({}, trial):
        body = {"config": {"from": configs[0], "changes": changes}}
        preview = (await http.post(base + "/configs/check", json=body, headers=agent)).json()
        assert preview["ok"], preview
        deployed = await http.post(base + "/deployments", json=body, headers=agent)
        assert deployed.status_code == 202, deployed.text
        d = deployed.json()["id"]
        _ticks(sup, 4)
        info = (await http.get(base + "/engine/context?deployment=" + d, headers=agent)).json()
        assert info["accelerator"]["allocated_types"] == [CARD]
        assert info["accelerator"]["card_type_source"] == "machine"
        assert not info["accelerator"]["observed"]
        assert info["accelerator"]["runtime_card_type"] is None
        assert info["engine"] == engine and not info["tools"]["profile"]
        result = await http.post(f"{base}/deployments/{d}/benchmarks", headers=agent)
        assert result.status_code == 202, result.text
        job = result.json()
        assert job["config"]["config_hash"] == preview["config_hash"]
        _ticks(sup, 6)
        assert (await http.get(f"/jobs/{job['id']}", headers=agent)).json()["status"] == "done"
        await http.delete(f"{base}/deployments/{d}", headers=agent)
        _ticks(sup, 4)
    results = (await http.get(base + "/results", headers=agent)).json()["items"]
    assert len(results) == 2
    candidate = next(r for r in results if r["config"]["id"] == job["config"]["id"])
    url = f"{base}/results/{candidate['id']}"
    reply = await http.post(url + "/declare", json={"as": "final"}, headers=agent)
    assert reply.json()["final_check"]["status"] == "running"
    _ticks(sup, 8)
    assert (await http.get(url, headers=agent)).json()["final_check"]["status"] == "passed"
    await http.post(base + "/stop")
    _ticks(sup, 3)
    assert (await http.get(base)).json()["allocation"]["status"] == "released"


@pytest.mark.parametrize(
    "snapshot, message",
    [
        ({"card_type": "H100"}, "landed on H100"),
        ({"card_type": CARD, "image_digest": "vllm@sha256:" + "c" * 64}, "digest differs"),
    ],
)
async def test_wrong_runtime_blocks_bench(stack, monkeypatch, snapshot, message):  # noqa: F811
    http, sup, _, _ = stack
    recipe = from_fields(
        engine="vllm", image=f"vllm:npu@{DIGEST}", served_model_name="qwen", engine_args={"tp": 2}
    )
    # A previous import of the same tag must not silently unpin this launch.
    with stack[2]() as session:
        plain = ledger.record(session, recipe.model_copy(update={"image_digest": ""}))
        session.commit()
        plain_id = plain.id
    base, configs = await ascend_workspace(stack, recipe=recipe)
    assert configs[0] != str(plain_id)
    info = (await http.get(base + "/engine/context")).json()
    assert info["image_digest"] == DIGEST and info["digest_source"] == "recipe"
    monkeypatch.setattr(sup.driver, "environment", lambda _handle: snapshot)
    await http.post(base + "/confirm")
    _ticks(sup, 1)
    job = await http.post(base + "/jobs", json={"config": configs[0]})
    assert job.status_code == 202, job.text
    _ticks(sup, 9)
    result = (await http.get("/jobs/" + job.json()["id"])).json()
    assert result["status"] == "failed", result
    assert message in str(result)


def test_hardware_from_direct_read_path():
    entries, _ = vocabulary_store.ingest(
        "sglang",
        {
            "entries": [
                {
                    "kind": "env",
                    "name": "SGLANG_USE_FIA_NZ",
                    "where": "srt/hardware_backend/npu/attention/mla_preprocess.py:26",
                }
            ]
        },
        None,
    )
    assert entries[0]["hardware"] == ["npu"]
