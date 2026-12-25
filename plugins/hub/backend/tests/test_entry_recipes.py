"""An entry given as a recipe (a catalog variant, an LLMService, recipe YAML):
kept whole, run as the campaign's recipe, frozen into the measurement, so a
catalog export publishes every chart value it had.
"""

import yaml
from app.db.models import Cluster, Job, Run
from sqlalchemy import select

from autotune_hub.models import BaselineMeasurement, BaselineSubmission, BaselineSubmissionStatus
from tests.test_baseline_hub_controller import _advance, _machine, _stack
from tests.test_baseline_tracks_api import IMAGE, _open_track, stack  # noqa: F401

BASE = "/api/baseline-hub/tracks/qwen-a100/submissions"

# A published catalog variant, trimmed. Its chart values are kept as written:
# the Hub neither adds nor removes any.
VARIANT = {
    "apiVersion": "catalog.swiss/v2",
    "kind": "Variant",
    "model": "qwen3.8-27b",
    "id": "sglang-tp2-a100-baseline",
    "version": "1.0.5",
    "servedName": "qwen3.8-27b",
    "engine": "sglang",
    "chart": {"name": "sglang", "version": ">=0.8.0"},
    "image": {"repository": "lmsysorg/sglang", "tag": "v0.5.19",
              "digest": "sha256:" + "d" * 64},
    "requires": {"gpus": 2, "topology": "single-node"},
    "values": {
        "model": {"mountPath": "/model", "hostPathType": "Directory"},
        "extraArgs": ["--tp-size=2", "--mem-fraction-static=0.85"],
        "env": [{"name": "SGLANG_X", "value": "1"}],
        "volumes": [{"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "32Gi"}}],
        "volumeMounts": [{"name": "dshm", "mountPath": "/dev/shm"}],
        "startupProbe": {"httpGet": {"path": "/health", "port": "http"},
                         "periodSeconds": 30, "failureThreshold": 310},
        "hangWatcher": {"enabled": True},
    },
}


def _variant(gpus: int = 2, **values) -> str:
    doc = yaml.safe_load(yaml.safe_dump(VARIANT))
    doc["requires"]["gpus"] = gpus
    doc["values"].update(values)
    return yaml.safe_dump(doc, sort_keys=False)


async def test_a_catalog_variant_enters_whole_with_the_tracks_image(stack):  # noqa: F811
    http, _, as_user = stack
    await _open_track(http)
    r = await http.post(BASE, headers=as_user, json={
        "name": "catalog baseline", "image": IMAGE, "recipe_text": _variant(),
        "recipe_source": "qwen3.8-27b/sglang-tp2-a100-baseline@1.0.5",
    })
    assert r.status_code == 201, r.text
    entry = r.json()
    values = entry["recipe"]["values"]
    # Every chart value the variant had, unchanged.
    assert values["startupProbe"]["failureThreshold"] == 310
    assert values["volumes"][0]["name"] == "dshm" and values["hangWatcher"] == {"enabled": True}
    assert values["model"]["hostPathType"] == "Directory"
    # The track's verified image replaces the variant's, digest and all.
    assert values["image"] == {"repository": IMAGE.rsplit(":", 1)[0], "tag": "v0.5.15-cu129"}
    assert entry["recipe"]["image_digest"] == ""
    assert entry["image"] == IMAGE
    # Clients call the model by the recipe's served name, so it is kept.
    assert entry["served_model_name"] == "qwen3.8-27b"
    # The flat fields describe the recipe, for the board and the queue.
    assert entry["engine_args"] == {"tp": 2, "mem_fraction_static": 0.85}
    assert entry["extra_env"] == {"SGLANG_X": "1"} and entry["extra_volumes"] == {}
    assert (entry["gpu_count"], entry["machine_count"], entry["cards"]) == (2, 1, 2)
    assert entry["recipe_source"] == "qwen3.8-27b/sglang-tp2-a100-baseline@1.0.5"


async def test_a_recipe_entry_is_held_to_the_same_rules(stack):  # noqa: F811
    http, _, _ = stack
    await _open_track(http)

    mixed = await http.post(BASE, json={"name": "x", "image": IMAGE, "recipe_text": _variant(),
                                        "command": "sglang serve --tp-size 2"})
    assert mixed.status_code == 422 and "not both" in mixed.json()["detail"]

    unverified = await http.post(BASE, json={"name": "x", "recipe_text": _variant()})
    assert unverified.status_code == 422
    assert "lmsysorg/sglang:v0.5.19 is not a verified image" in unverified.json()["detail"]

    too_wide = await http.post(BASE, json={
        "name": "x", "image": IMAGE,
        "recipe_text": _variant(16, extraArgs=["--tp-size=16"]),
    })
    assert too_wide.status_code == 422 and "claim 16 cards" in too_wide.json()["detail"]

    pd = await http.post(BASE, json={"name": "x", "image": IMAGE,
                                     "recipe_text": _variant(pd={"enabled": True})})
    assert pd.status_code == 422 and "prefill/decode" in pd.json()["detail"]

    garbage = await http.post(BASE, json={"name": "x", "image": IMAGE,
                                          "recipe_text": "kind: Deployment\nspec: {}"})
    assert garbage.status_code == 422 and garbage.json()["detail"].startswith("recipe:")


async def test_a_leader_worker_recipe_asks_for_its_nodes(stack):  # noqa: F811
    http, _, _ = stack
    await _open_track(http)
    r = await http.post(BASE, json={
        "name": "pp2", "image": IMAGE,
        "recipe_text": _variant(4, extraArgs=["--tp-size=4", "--pp-size=2"],
                                lws={"enabled": True, "size": 2}),
    })
    assert r.status_code == 201, r.text
    assert (r.json()["gpu_count"], r.json()["machine_count"]) == (4, 2)


async def test_a_new_version_of_a_recipe_entry_changes_by_its_recipe(stack):  # noqa: F811
    http, _, _ = stack
    await _open_track(http)
    table = {"/opt/moe/E=256,N=256.json": '{"1": {"BLOCK_SIZE_M": 16}}'}
    first = (await http.post(BASE, json={"name": "v1", "image": IMAGE,
                                         "recipe_text": _variant(),
                                         "recipe_source": "catalog@1.0.5",
                                         "files": table})).json()
    assert first["config_hash"].startswith("sha256:") and list(first["files"]) == list(table)
    url = f"/api/baseline-hub/submissions/{first['id']}/resubmit"

    flat = await http.post(url, json={"engine_args": {"tp": 4}})
    assert flat.status_code == 422 and "changes by its recipe" in flat.json()["detail"]

    renamed = await http.post(url, json={"name": "v2"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["recipe"] == first["recipe"]
    assert renamed.json()["recipe_source"] == "catalog@1.0.5"

    edited = await http.post(url, json={
        "recipe_text": _variant(extraArgs=["--tp-size=2", "--mem-fraction-static=0.8"]),
        "image": IMAGE,
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["engine_args"]["mem_fraction_static"] == 0.8
    assert edited.json()["recipe"]["values"]["startupProbe"]["failureThreshold"] == 310
    assert edited.json()["recipe_source"] == ""
    # Its files go with it, and it says which config it is, as a submission does.
    assert edited.json()["files"] == first["files"]
    assert edited.json()["config_hash"].startswith("sha256:")
    assert edited.json()["config_hash"] not in ("", first["config_hash"])
    assert renamed.json()["config_hash"] == first["config_hash"], "the same recipe and files"

    unverified = await http.post(url, json={"recipe_text": _variant()})
    assert unverified.status_code == 422 and "not a verified image" in unverified.json()["detail"]


def _recipe_submission() -> BaselineSubmission:
    recipe = {"engine": "sglang", "chart": {"name": "sglang", "version": ">=0.8.0"},
              "values": {"image": {"repository": "img", "tag": "v1"},
                         "model": {"name": "glm-5", "gpus": "2", "mountPath": "/model"},
                         "extraArgs": ["--tp-size=2"],
                         "startupProbe": {"failureThreshold": 310}},
              "image_digest": ""}
    return BaselineSubmission(
        id=1, name="recipe", served_model_name="glm-5", model_path="/m", engine="sglang",
        image="img:v1", engine_args={"tp": 2}, gpu_type="A100", gpu_count=2,
        benchmark_slug="bench-v1", objective={"target_metric": "perf_mock.output_tps"},
        status=BaselineSubmissionStatus.QUEUED.value, created_by=1,
        recipe=recipe, recipe_source="glm/sglang-tp2@1.0.0",
    )


def _pool(**overrides):
    """A k8s machine on an LLMService cluster: where a recipe runs as written."""
    return _machine(driver="k8s", cluster_id=5, **overrides)


def _llmservice_cluster(kind="llmservice"):
    return Cluster(id=5, name="pool", workload_kind=kind)


def test_a_recipe_entry_runs_its_recipe_unchanged():
    ctrl, factory = _stack([_llmservice_cluster(), _pool(), _recipe_submission()])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.RUNNING.value, sub.error
        job = s.get(Job, sub.job_id)
        recipe = job.config.recipe
        assert recipe["values"]["startupProbe"] == {"failureThreshold": 310}
        assert recipe["values"] == sub.recipe["values"], "the values as entered, unchanged"
        run = s.scalars(select(Run).where(Run.job_id == job.id)).one()
        spec = ctrl.sup._spec_for(s, run)
        assert spec.recipe["values"]["startupProbe"] == {"failureThreshold": 310}
        assert spec.served_model_name == "glm-5" and spec.env == {}


def test_a_measured_recipe_entry_freezes_its_recipe():
    from tests.test_baseline_hub_controller import _finished_campaign_rows

    rows = _finished_campaign_rows()
    sub = _recipe_submission()
    sub.status = BaselineSubmissionStatus.RUNNING.value
    sub.job_id, sub.machine_name = 40, "gpu-1"
    rows[1] = sub
    ctrl, factory = _stack(rows)
    _advance(ctrl, factory)
    with factory() as s:
        m = s.scalars(select(BaselineMeasurement)).one()
        assert m.recipe["values"]["startupProbe"] == {"failureThreshold": 310}
        assert m.recipe_source == "glm/sglang-tp2@1.0.0"


def test_an_entry_s_files_are_mounted_by_its_run():
    sub = _recipe_submission()
    sub.files = {"/opt/moe/E=256.json": "{}"}
    ctrl, factory = _stack([_llmservice_cluster(), _pool(), sub])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.RUNNING.value, sub.error
        job = s.get(Job, sub.job_id)
        assert job.config.files == {"/opt/moe/E=256.json": "{}"}
        run = s.scalars(select(Run).where(Run.job_id == job.id)).one()
        assert run.files == {"/opt/moe/E=256.json": "{}"}


def test_a_measurement_records_what_its_run_ran_and_where_the_entry_came_from():
    from tests.test_baseline_hub_controller import _finished_campaign_rows

    rows = _finished_campaign_rows()
    sub = _recipe_submission()
    sub.status = BaselineSubmissionStatus.RUNNING.value
    sub.job_id, sub.machine_name = 40, "gpu-1"
    sub.files = {"/opt/a.json": "1"}
    sub.source = {"kind": "tuning_agent", "workspace": "ws_1", "benchmark_hash": "aaaa1111"}
    rows[1] = sub
    ctrl, factory = _stack(rows)
    _advance(ctrl, factory)
    with factory() as s:
        m = s.scalars(select(BaselineMeasurement)).one()
        assert m.files == {"/opt/a.json": "1"}
        assert m.source["kind"] == "tuning_agent"
        assert m.config_hash.startswith("sha256:")


def test_lossless_command_import_can_run_on_deployment():
    from app.plugin_api import recipe_from_fields

    recipe = recipe_from_fields(
        engine="vllm", image="img:v1", served_model_name="glm-5",
        engine_args={"tp": 1, "max_model_len": 2048, "max_num_seqs": 4, "enforce_eager": True},
        extra_env={"FOO": "bar"}, extra_volumes={"/input": "/data:ro"},
    )
    sub = _recipe_submission()
    sub.recipe, sub.engine, sub.gpu_count = recipe.model_dump(), "vllm", 1
    sub.engine_args = recipe.flags()
    ctrl, factory = _stack([_llmservice_cluster("deployment"), _pool(), sub])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.RUNNING.value, sub.error
        job = s.get(Job, sub.job_id)
        assert job.config.recipe == sub.recipe
        run = s.scalars(select(Run).where(Run.job_id == job.id)).one()
        spec = ctrl.sup._spec_for(s, run)
        assert spec.engine_args == {**recipe.flags(), "max_model_len": "2048"}
        assert spec.env["FOO"] == "bar"
        assert spec.volumes == {"/input": "/data:ro"}


def test_command_deployment_does_not_silently_discard_chart_settings():
    from app.plugin_api import command_recipe, recipe_from_fields

    recipe = recipe_from_fields(
        engine="sglang", image="img:v1", served_model_name="glm", engine_args={"tp": 2}
    ).model_dump()
    assert command_recipe(recipe)
    assert not command_recipe(recipe, {"/opt/special": "value"})
    for setting in (
        {"commandOverride": "run-custom"},
        {"startupProbe": {"failureThreshold": 310}},
        {"env": [{"name": "EXTRA", "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}}]},
        {"lws": {"enabled": True, "size": 2}},
    ):
        assert not command_recipe({**recipe, "values": {**recipe["values"], **setting}})


def test_a_recipe_entry_waits_for_an_llmservice_cluster():
    """Anywhere else only its flags, env and volumes would reach the engine."""
    for rows in ([_machine()], [_llmservice_cluster("deployment"), _pool()]):
        ctrl, factory = _stack([*rows, _recipe_submission()])
        _advance(ctrl, factory)
        with factory() as s:
            sub = s.get(BaselineSubmission, 1)
            assert sub.status == BaselineSubmissionStatus.QUEUED.value
            from autotune_hub.orchestrator.controller import queued_reason
            assert "not on an LLMService cluster" in queued_reason(s, sub)


def test_a_leader_worker_recipe_runs_on_one_pool_that_holds_every_pod():
    sub = _recipe_submission()
    sub.machine_count, sub.gpu_count = 2, 8
    ctrl, factory = _stack([_llmservice_cluster(), _pool(gpu_count=16), sub])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.RUNNING.value, sub.error
        job = s.get(Job, sub.job_id)
        assert job.node_ids == [1] and job.gang_name == ""

    small = _recipe_submission()
    small.machine_count, small.gpu_count = 2, 8
    ctrl, factory = _stack([_llmservice_cluster(), _pool(gpu_count=8), small])
    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).status == BaselineSubmissionStatus.QUEUED.value


# An Ascend variant (model-catalog#69, trimmed): vLLM over two nodes, every
# flag in a commandOverride script, cards named under resources, the image
# pinned by a digest in its tag.
ASCEND_IMAGE = "quay.io/ascend/vllm-ascend:pinned@sha256:" + "7" * 64
ASCEND = {
    "apiVersion": "catalog.swiss/v2", "kind": "Variant", "model": "deepseek-v4.1-flash",
    "id": "vllm-dp2-tp8-910b4-2node", "version": "1.0.2", "servedName": "deepseek-v41",
    "engine": "vllm", "chart": {"name": "vllm", "version": ">=0.8.23"},
    "image": {"repository": "quay.io/ascend/vllm-ascend", "tag": "pinned@sha256:" + "7" * 64},
    "requires": {"gpus": 0, "nodes": 2, "topology": "lws"},
    "values": {
        "model": {"mountPath": "/models"},
        "lws": {"enabled": True, "size": 2},
        "resources": {"limits": {"volcano.sh/Ascend910B4-1": "8", "cpu": "32"}},
        "commandOverride": ["bash", "-c", (
            "set -- /models --data-parallel-size 2 --tensor-parallel-size 8 \\\n"
            "  --enable-expert-parallel\n"
            'if [ "$RANK" = 1 ]; then set -- "$@" --headless; fi\n'
            'exec vllm serve "$@"\n')],
    },
}


async def test_an_ascend_script_recipe_enters_as_written(stack):  # noqa: F811
    http, _, _ = stack
    await _open_track(http, images=[{"engine": "vllm", "image": ASCEND_IMAGE}])
    async with stack[1]() as s:
        from app.db.models import Cluster, Node, Pool
        cl = Cluster(name="ssh-ascend", driver="ssh_docker")
        s.add(cl)
        await s.flush()
        p = Pool(name="ascend-pool", cluster_id=cl.id, gpu_type="A100")
        s.add(p)
        await s.flush()
        s.add(Node(name="ascend-pool", pool_id=p.id, host="-", gpu_count=16))
        await s.commit()
    r = await http.post(BASE, json={"name": "as published", "image": ASCEND_IMAGE,
                                    "recipe_text": yaml.safe_dump(ASCEND)})
    assert r.status_code == 201, r.text
    entry = r.json()
    values = entry["recipe"]["values"]
    assert values["model"]["gpus"] == "0", "an explicit 0 keeps nvidia.com/gpu off the pods"
    assert values["image"]["tag"] == "pinned@sha256:" + "7" * 64, "the pinned digest stays"
    assert (entry["gpu_count"], entry["machine_count"]) == (8, 2)
    # Read off the script for the board; the worker-only flag is not there.
    assert entry["engine_args"] == {"dp": 2, "tp": 8, "enable_expert_parallel": True}
    assert entry["engine"] == "vllm", "vLLM over two nodes: the chart's LWS spreads it"


async def test_digest_only_override_and_recipe_capacity_on_resubmit(stack):  # noqa: F811
    http, _, user = stack
    await _open_track(http, allow_custom_image=True, images=[])
    image = "local:5000/repo/app@sha256:" + "a" * 64
    result = await http.post(BASE, headers=user, json={
        "name": "digest", "recipe_text": _variant(), "image": image,
    })
    assert result.status_code == 201, result.text
    entry = result.json()
    assert entry["image"] == image
    url = f"/api/baseline-hub/submissions/{entry['id']}/resubmit"
    again = await http.post(url, headers=user, json={})
    assert again.json()["image"] == image
    wide = await http.post(url, headers=user, json={
        "recipe_text": _variant(16, extraArgs=["--tp-size=16"]),
    })
    assert wide.status_code == 422 and "claim 16 cards" in wide.json()["detail"]


