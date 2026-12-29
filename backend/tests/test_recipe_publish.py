"""A measured recipe is published as it is.

The variant a run produces is the recipe it launched: its values are not
added to, trimmed or rewritten, so what a deploy renders from the catalog is
what the platform measured. Only what a publisher decides is added: the id,
the description, the cards it fits and the image digest the run pulled."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import HTTPException

from app.api.catalog_export import _launched_recipe
from app.control.catalog_export import (
    CatalogModel,
    CatalogOptions,
    VariantSource,
    build_catalog_entry,
)
from app.control.launch_config import LaunchConfig
from app.control.recipe import Recipe, apply

VARIANTS = Path(__file__).parent / "data" / "catalog_variants"
QWEN = VARIANTS / "qwen3.6-35b-a3b__sglang-tp2-h100.yaml"
PD = VARIANTS / "deepseek-v4-flash-0731-nvfp4__sglang-tp8-pd-6000d.yaml"
DIGEST = "sha256:" + "a" * 64


def _source(recipe: Recipe, role: str = "optimized", value: float = 125.0) -> VariantSource:
    config = LaunchConfig(
        engine=recipe.engine,
        image=recipe.image,
        served_model_name=recipe.served_name,
        engine_args=recipe.flags(),
        gpu_type="H100",
    )
    return VariantSource(
        config,
        role=role,
        recipe=recipe,
        image_digest=DIGEST,
        evidence={"metric": "tps", "value": value, "benchmark": "b"},
    )


def _opts() -> CatalogOptions:
    return CatalogOptions(
        name="qwen3.6-35b-a3b", hf="Qwen/Qwen3.6-35B-A3B", report_file="q-report.html"
    )


@pytest.mark.parametrize("path", [QWEN, PD], ids=lambda p: p.stem)
def test_the_published_variant_is_the_recipe(path):
    variant = yaml.safe_load(path.read_text())
    tuned = apply(Recipe.from_variant(variant), {"mem_fraction_static": 0.81})
    out = build_catalog_entry([_source(tuned)], _opts())
    assert out.errors == [], out.errors
    (doc,) = [v.document for v in out.variants]
    # The values, exactly: nothing the export would once have added or dropped.
    assert doc["values"] == tuned.to_variant()["values"]
    assert doc["chart"] == variant["chart"]
    assert doc["requires"]["topology"] == variant["requires"].get("topology", "single-node")
    assert doc["image"]["digest"] == DIGEST
    # And it reads back as the recipe that was measured.
    back = Recipe.from_variant(doc, model_name=doc["model"])
    assert back.hash() == tuned.hash()


def test_a_baseline_and_its_tuned_recipe_are_two_variants_with_the_uplift():
    base = Recipe.from_variant(yaml.safe_load(QWEN.read_text()))
    tuned = apply(base, {"mem_fraction_static": 0.81})
    out = build_catalog_entry(
        [_source(base, "baseline", 100.0), _source(tuned, "optimized", 125.0)], _opts()
    )
    assert out.errors == []
    assert [v.role for v in out.variants] == ["baseline", "optimized"]
    assert out.metadata["tuning"][0]["uplift"] == 25.0


def _run(command: str, image: str = "") -> SimpleNamespace:
    return SimpleNamespace(id=7, launch_command=command, image=image)


def test_only_the_measured_recipe_is_published():
    recipe = Recipe.from_variant(yaml.safe_load(QWEN.read_text()))
    campaign = SimpleNamespace(recipe=recipe.model_dump(), search_space={})
    candidate = SimpleNamespace(config={"mem_fraction_static": 0.81})
    measured = apply(recipe, candidate.config).hash()
    launched = f"kubectl apply ...\n    autotune.modelsphere.dev/recipe-hash: {measured}\n"
    assert _launched_recipe(campaign, candidate, _run(launched)).hash() == measured
    # The campaign's recipe changed after the run: refused, not republished.
    campaign.recipe = apply(recipe, {"chunked_prefill_size": 4096}).model_dump()
    with pytest.raises(HTTPException) as exc:
        _launched_recipe(campaign, candidate, _run(launched))
    assert exc.value.status_code == 409


def test_a_launch_on_another_image_publishes_that_image():
    """A launch that named another of its campaign's images ran that image
    (contract 1.9), so that is the recipe it measured and the one published."""
    recipe = Recipe.from_variant(yaml.safe_load(QWEN.read_text()))
    campaign = SimpleNamespace(recipe=recipe.model_dump(), search_space={})
    candidate = SimpleNamespace(config={"mem_fraction_static": 0.81})
    repository = recipe.values["image"]["repository"]
    other = f"{repository}:next"
    measured = apply(recipe, candidate.config)
    measured.values["image"] = {**measured.values["image"], "tag": "next"}
    launched = f"autotune.modelsphere.dev/recipe-hash: {measured.hash()}\n"
    published = _launched_recipe(campaign, candidate, _run(launched, other))
    assert published.image == other and published.hash() == measured.hash()
    # The campaign's own image would not be what that run measured.
    with pytest.raises(HTTPException):
        _launched_recipe(campaign, candidate, _run(launched))


def test_a_deprecated_drivers_run_keeps_the_conversion():
    campaign = SimpleNamespace(recipe={}, search_space={})
    candidate = SimpleNamespace(config={"tp": 2})
    assert _launched_recipe(campaign, candidate, _run("docker run ... sglang serve")) is None


# -- a published variant submitted back (model-catalog PR #73) -------------------

ASCEND = VARIANTS / "deepseek-v4.1-flash-1017-w8a8__vllm-dp2-tp8-910b4-2node.yaml"
ASCEND_META = """\
apiVersion: catalog.swiss/v2
name: deepseek-v4.1-flash-1017-w8a8
displayName: DeepSeek-V4.1-Flash-1017-w8a8
description: DeepSeek-V4.1-Flash-1017, w8a8 for Ascend, on two Atlas 800T A2 (910B4) nodes.
family: deepseek
quantization: w8a8
tags:
  - chat
  - reasoning
  - tool-use
defaultVariant: vllm-dp2-tp8-910b4-2node
source:
  # A ModelScope repo id; the build is not on Hugging Face.
  hf: Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8
"""


def _ascend(port: int = 8000) -> tuple[dict, Recipe]:
    variant = yaml.safe_load(ASCEND.read_text())
    recipe = Recipe.from_variant(variant)
    if port != 8000:
        values = recipe.values
        values["service"] = {**(values.get("service") or {}), "port": port}
        script = values["commandOverride"][2]
        values["commandOverride"][2] = script.replace("--port 8000", f"--port {port}")
    return variant, recipe


def _ascend_source(recipe: Recipe, role: str = "baseline", value: float = 100.0):
    config = LaunchConfig(
        engine="vllm",
        image=recipe.image,
        served_model_name=recipe.served_name,
        engine_args={"tensor_parallel_size": 8, "data_parallel_size": 2},
        gpu_type="ASCEND-910B4-1",
    )
    return VariantSource(
        config,
        role=role,
        recipe=recipe,
        image_digest="sha256:" + "7" * 64,
        evidence={"metric": "tps", "value": value, "benchmark": "b"},
    )


def _ascend_catalog(variant: dict) -> CatalogModel:
    return CatalogModel(
        name="deepseek-v4.1-flash-1017-w8a8",
        metadata=yaml.safe_load(ASCEND_META),
        metadata_text=ASCEND_META,
        variants={variant["id"]: {"version": variant["version"], "document": variant}},
    )


def _ascend_opts(variant: dict, **kw) -> CatalogOptions:
    return CatalogOptions(
        name="deepseek-v4.1-flash-1017-w8a8", existing=_ascend_catalog(variant), **kw
    )


def test_cards_requested_under_resources_are_counted_per_node():
    _, recipe = _ascend(port=18000)
    out = build_catalog_entry(
        [_ascend_source(recipe)],
        CatalogOptions(
            name="deepseek-v4.1-flash-1017-w8a8", hf="Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8"
        ),
    )
    (doc,) = [v.document for v in out.variants]
    assert doc["requires"]["gpus"] == 0, "the recipe's 0 (swiss#41) is published as it is"
    assert "eight ASCEND-910B4-1 cards per node, 2 nodes" in doc["description"]
    assert " 0 " not in doc["description"] and "GPU" not in doc["description"]
    assert doc["id"] == "vllm-tp8-dp2-ascend-910b4-1-lws-baseline"


def test_a_multi_line_command_is_a_literal_block_and_a_pinned_tag_gets_no_second_digest():
    _, recipe = _ascend(port=18000)
    out = build_catalog_entry(
        [_ascend_source(recipe)],
        CatalogOptions(
            name="deepseek-v4.1-flash-1017-w8a8", hf="Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8"
        ),
    )
    (file,) = [f for f in out.files if f.kind == "variant"]
    assert "    - |\n      set -euo pipefail\n" in file.text
    assert "\\n" not in file.text
    assert "        --host 0.0.0.0 --port 18000 \\\n" in file.text
    image = out.variants[0].document["image"]
    assert image["tag"].startswith("pinned@sha256:") and "digest" not in image
    assert not any("release tag" in w for w in out.warnings), "a digest in the tag cannot move"
    assert yaml.safe_load(file.text) == out.variants[0].document


def test_the_published_variant_measured_again_is_that_variant_and_nothing_is_written():
    variant, recipe = _ascend()
    out = build_catalog_entry([_ascend_source(recipe)], _ascend_opts(variant))
    assert out.errors == [], out.errors
    (v,) = out.variants
    assert (v.id, v.status, v.version) == ("vllm-dp2-tp8-910b4-2node", "unchanged", "1.0.2")
    assert [f.kind for f in out.files] == ["metadata"]
    assert out.files[0].text == ASCEND_META, "nothing changed, byte for byte"


def test_a_site_port_change_is_named_as_a_near_copy_of_the_published_variant():
    variant, recipe = _ascend(port=18000)
    out = build_catalog_entry([_ascend_source(recipe)], _ascend_opts(variant))
    (warning,) = [w for w in out.warnings if "the same as the published" in w]
    assert "vllm-dp2-tp8-910b4-2node but for commandOverride, service.port" in warning
    assert out.variants[0].status == "new"


def test_an_untuned_variant_does_not_take_the_published_default():
    variant, recipe = _ascend(port=18000)
    new_id = "vllm-tp8-dp2-ascend-910b4-1-lws-baseline"
    out = build_catalog_entry(
        [_ascend_source(recipe)], _ascend_opts(variant, default_variant=new_id)
    )
    assert any("no tuning result names it" in e for e in out.errors)
    assert out.metadata["defaultVariant"] == "vllm-dp2-tp8-910b4-2node"
    # Without the request, the published default simply stays and so does the file.
    out = build_catalog_entry([_ascend_source(recipe)], _ascend_opts(variant))
    assert out.errors == [], out.errors
    (meta,) = [f for f in out.files if f.kind == "metadata"]
    assert meta.text == ASCEND_META


def test_a_tuning_result_is_added_to_the_published_metadata_without_touching_the_rest():
    variant, base = _ascend()
    tuned = apply(base, {"max_num_seqs": 64})
    out = build_catalog_entry(
        [_ascend_source(base), _ascend_source(tuned, "optimized", 120.0)],
        _ascend_opts(variant, report_file="ds-report.html"),
    )
    (meta,) = [f for f in out.files if f.kind == "metadata"]
    assert meta.text.startswith(ASCEND_META.split("defaultVariant")[0])
    assert "  # A ModelScope repo id; the build is not on Hugging Face.\n" in meta.text
    assert yaml.safe_load(meta.text) == out.metadata
    assert out.metadata["tuning"][0]["baseline"] == "vllm-dp2-tp8-910b4-2node@1.0.2"


def test_gpus_0_gets_no_gpu_product_and_refuses_one_given_for_it():
    _, recipe = _ascend(port=18000)
    opts = CatalogOptions(
        name="deepseek-v4.1-flash-1017-w8a8",
        hf="Eco-Tech/DeepSeek-V4.1-Flash-1017-w8a8",
        gpu_product=["NVIDIA-H100-80GB-HBM3"],
    )
    out = build_catalog_entry([_ascend_source(recipe)], opts)
    assert out.errors == [], "the export-wide list does not apply to it"
    (v,) = out.variants
    assert "gpuProduct" not in v.document["requires"]
    assert (v.gpu_type, v.gpu_product) == ("ASCEND-910B4-1", [])
    assert not any("gpuProduct" in w for w in out.warnings), "nothing asks for one"
    assert out.payload()["gpu_products"]["ASCEND-910B4-1"] == ["Ascend-910B4"]

    source = _ascend_source(recipe)
    source.gpu_product = ["Ascend-910B4"]
    out = build_catalog_entry([source], opts)
    assert any("requires.gpus is 0" in e for e in out.errors)


def test_the_measured_cards_names_are_written_and_reported():
    variant = yaml.safe_load(QWEN.read_text())
    out = build_catalog_entry([_source(Recipe.from_variant(variant))], _opts())
    (row,) = out.payload()["variants"]
    assert (row["gpu_type"], row["gpu_product"]) == ("H100", ["NVIDIA-H100-80GB-HBM3"])


def test_inputs_and_a_cards_brand_are_published_with_the_recipe():
    variant = yaml.safe_load(QWEN.read_text())
    variant["inputs"] = [
        {
            "key": "storageKVOffload.mooncake.master",
            "title": "Mooncake master",
            "pattern": r"[^\s:/]+:[0-9]+",
            "example": "mooncake-master.example:50051",
        }
    ]
    recipe = Recipe.from_variant(variant)
    out = build_catalog_entry([_source(recipe)], _opts())
    assert out.errors == [], out.errors
    (doc,) = [v.document for v in out.variants]
    assert doc["inputs"] == variant["inputs"]
    assert "vendor" not in doc["requires"], "nvidia is the catalog's default"

    # Cards counted under requires.gpus on another brand: the variant names no
    # resource, so the brand is what a deploy picks one by.
    source = _source(recipe)
    source.config.gpu_type = "ASCEND-910B4-1"
    out = build_catalog_entry([source], _opts())
    assert out.errors == [], out.errors
    (doc,) = [v.document for v in out.variants]
    assert doc["requires"]["vendor"] == "ascend"
    assert doc["requires"]["gpuProduct"] == ["Ascend-910B4"]


async def test_a_run_with_files_is_not_published_yet():
    """The catalog has no place for files mounted into the engine, and a
    variant without them is not what was measured: refused, saying so."""
    from app.api.catalog_export import _from_run
    from app.db.models import Campaign, Candidate, Run

    rows = {
        Run: SimpleNamespace(id=7, campaign_id=1, candidate_id=2, files={"/opt/moe.json": "{}"}),
        Campaign: SimpleNamespace(id=1),
        Candidate: SimpleNamespace(id=2),
    }

    class Session:
        async def get(self, model, _id):
            return rows[model]

    with pytest.raises(HTTPException) as exc:
        await _from_run(Session(), SimpleNamespace(run_id=7))
    assert exc.value.status_code == 422
    assert "/opt/moe.json" in exc.value.detail and "not supported" in exc.value.detail


def test_a_new_flag_named_with_its_dashes_is_added_once():
    from app.control.recipe.convert import apply
    from app.control.recipe.model import Recipe

    r = Recipe.model_validate({"engine": "sglang", "chart": {"name": "sglang", "version": "0.8.0"},
                               "values": {"image": {"repository": "x", "tag": "1"},
                                          "extraArgs": ["--page-size=1"]}})
    for key in ("--max-running-requests", "max-running-requests", "max_running_requests"):
        assert apply(r, {key: 8}).values["extraArgs"] == ["--page-size=1",
                                                         "--max-running-requests=8"], key


def test_a_recipe_from_a_site_leaves_its_site_out_of_the_catalog():
    from app.control.catalog_export import CatalogOptions, _portable_values, _private_registry

    values = {"model": {"name": "site-name", "localPath": "/mnt/disk0/models/x",
                        "mountPath": "/models"},
              "service": {"port": 8050},
              "env": [{"name": "PYTORCH_ALLOC_CONF", "value": "expandable_segments:True"},
                      {"name": "NCCL_SOCKET_IFNAME", "value": "eth0"},
                      {"name": "HF_TOKEN", "value": "hf_x"}]}
    warnings: list[str] = []
    out, left = _portable_values(values, CatalogOptions(name="m"), warnings, "v")
    assert out["model"] == {"mountPath": "/models"} and out["service"] == {"port": 8050}
    assert [e["name"] for e in out["env"]] == ["PYTORCH_ALLOC_CONF"]
    assert any("localPath" in x for x in left) and any("HF_TOKEN" in x for x in left)
    kept, _ = _portable_values({"model": {"localPath": "/data/models/x"}}, CatalogOptions(name="m"),
                               [], "v")
    assert kept["model"]["localPath"] == "/data/models/x", "the catalog's own convention stays"
    assert _private_registry("registry.corp.example.com/team/sglang") == "registry.corp.example.com"
    assert _private_registry("lmsysorg/sglang") == "" and _private_registry("ghcr.io/x/y") == ""
