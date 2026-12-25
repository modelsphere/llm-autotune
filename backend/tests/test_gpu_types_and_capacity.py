"""GPU-type vocabulary, cluster capacity probe, and per-run card provenance.

The platform's comparison model leans on card type being a controlled value read
from the cluster, not a hand-typed string. These pin the three moving parts:
the normalizer (product string -> canonical), the driver's node probe (count +
type from the cluster), and the run's actual-card snapshot.
"""

import pytest

from app.control.launch.base import MachineInfo
from app.hardware import GPU_TYPES, coerce_gpu_type, hardware_tags, normalize_gpu_type
from app.schemas.core import BaselineIn, MachineCreate
from tests.test_k8s_driver import FakeK8sApi, _clone, _driver, _spec


def _node(name: str, product: str | None, gpus: int) -> dict:
    labels = {"nvidia.com/gpu.product": product} if product is not None else {}
    return {
        "metadata": {"name": name, "labels": labels},
        # Real k8s reports allocatable as a string ("8"); the reader coerces.
        "status": {"allocatable": {"nvidia.com/gpu": str(gpus)},
                   "conditions": [{"type": "Ready", "status": "True"}]},
    }


# -- the vocabulary -----------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("NVIDIA-H100-80GB-HBM3", "H100"),
        ("NVIDIA-A100-SXM4-80GB", "A100"),
        ("A100-SXM4-80GB", "A100"),  # legacy hand-typed value
        ("NVIDIA-H800", "H800"),
        ("NVIDIA-GeForce-RTX-3090", "RTX3090"),
        ("NVIDIA GeForce RTX 3090", "RTX3090"),
        ("rtx_3090", "RTX3090"),
        ("RTX3090", "RTX3090"),
        ("NVIDIA-GeForce-RTX-3090-Ti", "RTX3090TI"),
        ("RTX 3090 Ti", "RTX3090TI"),
        ("RTX3090Ti", "RTX3090TI"),
        ("RTX-30900", "RAW:RTX-30900"),
        ("nvidia-h100", "H100"),  # case-insensitive
        ("NVIDIA-B300", "B300"),
        ("NVIDIA H200 80GB", "H200"),  # space separator, not "H20"
        ("NVIDIA-H20", "H20"),  # and H20 is not read out of H200
        ("NVIDIA-L40S", "L40S"),
        ("", ""),
    ],
)
def test_normalize_maps_products_and_legacy_strings_to_canonical(raw, expected):
    assert normalize_gpu_type(raw) == expected


def test_h200_and_h20_do_not_bleed_into_each_other():
    # The boundary match is the whole point — a substring rule would call both H20.
    assert normalize_gpu_type("NVIDIA-H200-141GB") == "H200"
    assert normalize_gpu_type("NVIDIA-H20-96GB") == "H20"


def test_coerce_passes_empty_normalizes_legacy_and_rejects_unknown():
    assert coerce_gpu_type("") == ""
    assert coerce_gpu_type("   ") == ""
    assert coerce_gpu_type("A100-SXM4-80GB") == "A100"
    with pytest.raises(ValueError):
        coerce_gpu_type("definitely-not-a-gpu")


def test_schemas_canonicalize_and_reject():
    # A machine and a baseline share the vocabulary; a typo is a 422 at entry.
    assert MachineCreate(name="m", host="h", gpu_type="A100-SXM4-80GB").gpu_type == "A100"
    assert BaselineIn(served_model_name="x", card_type="NVIDIA-H100-80GB-HBM3").card_type == "H100"
    with pytest.raises(ValueError):
        MachineCreate(name="m", host="h", gpu_type="bogus")


# -- the capacity probe -------------------------------------------------------


def _probe(nodes: list[dict], selector: str) -> dict:
    settings = _clone()
    api = FakeK8sApi(settings)
    api.nodes = nodes
    driver = _driver(settings, api)
    return driver.probe_capacity(
        MachineInfo(name="pool", host="", gpu_count=0, driver="k8s", node_selector=selector)
    )


def test_probe_reads_count_and_type_of_a_single_pinned_node():
    result = _probe(
        [_node("gpu-h100-1", "NVIDIA-H100-80GB-HBM3", 8)],
        "kubernetes.io/hostname=gpu-h100-1",
    )
    assert result["supported"] is True
    assert result["gpu_count"] == 8
    assert result["gpu_type"] == "H100"
    assert result["node_count"] == 1
    assert result["warnings"] == []


def test_geforce_capacity_and_catalog_use_the_same_product():
    from app.control.catalog_export import GPU_PRODUCTS

    label = "NVIDIA-GeForce-RTX-3090"
    result = _probe([_node("gpu-1", label, 8)], "kubernetes.io/hostname=gpu-1")
    assert (result["gpu_type"], result["gpu_count"], result["warnings"]) == ("RTX3090", 8, [])
    assert hardware_tags(result["gpu_type"]) == {"nvidia", "ampere"}
    assert GPU_PRODUCTS[result["gpu_type"]] == [label]


def test_probe_sums_a_type_pool_and_reports_the_shared_type():
    result = _probe(
        [_node("gpu-h100-1", "NVIDIA-H100-80GB-HBM3", 8),
         _node("gpu-h100-2", "NVIDIA-H100-80GB-HBM3", 8)],
        "nvidia.com/gpu.product=NVIDIA-H100-80GB-HBM3",
    )
    assert result["gpu_count"] == 16
    assert result["gpu_type"] == "H100"
    assert result["node_count"] == 2


def test_probe_warns_and_withholds_a_type_when_a_pool_spans_two_cards():
    result = _probe(
        [_node("gpu-a100-1", "NVIDIA-A100-SXM4-80GB", 8),
         _node("gpu-h100-1", "NVIDIA-H100-80GB-HBM3", 8)],
        "some-shared-label=true",
    )
    # Summed capacity is still meaningful, but a single card type is not — so it
    # is withheld and the mismatch is surfaced loudly.
    assert result["gpu_count"] == 16
    assert result["gpu_type"] == ""
    assert any("multiple card types" in w for w in result["warnings"])


def test_probe_warns_on_an_unknown_card_and_on_no_selector():
    unknown = _probe([_node("gpu-x", "NVIDIA-NewCard-48GB", 8)], "kubernetes.io/hostname=gpu-x")
    assert unknown["gpu_type"] == "RAW:NVIDIA-NEWCARD-48GB"
    assert any("unrecognized GPU product" in w for w in unknown["warnings"])

    none = _probe([_node("gpu-h100-1", "NVIDIA-H100-80GB-HBM3", 8)], "")
    assert none["node_count"] == 0
    assert any("no node selector" in w for w in none["warnings"])


def test_bare_metal_driver_cannot_probe():
    from app.control.launch import get_driver

    result = get_driver("ssh_docker").probe_capacity(
        MachineInfo(name="node-24", host="10.0.0.1", gpu_count=8)
    )
    assert result == {"supported": False}


# -- per-run card provenance (Layer C) ----------------------------------------


def test_environment_records_the_card_the_run_actually_landed_on():
    settings = _clone(k8s_workload_kind="deployment")
    api = FakeK8sApi(settings)
    api.nodes = [_node("gpu-h100-1", "NVIDIA-H100-80GB-HBM3", 8)]
    driver = _driver(settings, api)
    handle, _ = driver.launch(_spec())
    # The pod landed on gpu-h100-1, which the node read says is an H100.
    api.pods = [{"spec": {"nodeName": "gpu-h100-1"}, "status": {}}]

    snapshot = driver.environment(handle)
    assert snapshot["k8s_node"] == "gpu-h100-1"
    assert snapshot["card_type"] == "H100"


def test_environment_records_the_image_digest_the_kubelet_ran():
    settings = _clone(k8s_workload_kind="deployment")
    api = FakeK8sApi(settings)
    api.nodes = [_node("gpu-051", "NVIDIA-H100-80GB-HBM3", 8)]
    driver = _driver(settings, api)
    handle, _ = driver.launch(_spec())
    digest = "registry.example.com/team/sglang@sha256:" + "a" * 64
    api.pods = [
        {
            "spec": {"nodeName": "gpu-051"},
            "status": {
                "containerStatuses": [
                    {"name": "sidecar", "imageID": "registry.example.com/x/hw@sha256:" + "b" * 64},
                    {"name": "engine", "imageID": "docker-pullable://" + digest},
                ]
            },
        }
    ]
    assert driver.environment(handle)["image_digest"] == digest


def test_pick_digest_keeps_the_tags_repository():
    from app.control.launch.ssh_docker import pick_digest

    tag = "registry.example.com:5000/team/sglang:v0.5.19"
    mine = "registry.example.com:5000/team/sglang@sha256:" + "c" * 64
    assert pick_digest(["other/repo@sha256:" + "d" * 64, mine], tag) == mine
    assert pick_digest(["other/repo@sha256:1"], tag) == "other/repo@sha256:1"
    assert pick_digest([], tag) == ""


def test_gpu_types_vocabulary_is_exposed_for_the_forms():
    # The dropdowns read this list; the four the cluster will grow into are in it.
    for card in ("A100", "H100", "H800", "B300"):
        assert card in GPU_TYPES


@pytest.mark.parametrize("product,card,arch", [
    ("NVIDIA-GeForce-RTX-3060", "RTX3060", "ampere"),
    ("RTX 3060 12 GB", "RTX3060", "ampere"),
    ("NVIDIA GeForce RTX 3060 Ti", "RTX3060TI", "ampere"),
    ("GeForce RTX 3060 Laptop GPU", "RTX3060-LAPTOP", "ampere"),
    ("NVIDIA GeForce RTX 3090", "RTX3090", "ampere"),
    ("NVIDIA-GeForce-RTX-3090-Ti", "RTX3090TI", "ampere"),
    ("NVIDIA GeForce RTX 4070 Ti SUPER", "RTX4070TISUPER", "ada"),
    ("NVIDIA-GeForce-RTX-5090-D", "RTX5090D", "blackwell"),
    ("NVIDIA-Quadro-RTX-6000", "QUADRO-RTX-6000", "turing"),
    ("NVIDIA RTX A6000", "RTX-A6000", "ampere"),
    ("NVIDIA RTX 6000 Ada Generation", "RTX-6000-ADA", "ada"),
    ("NVIDIA RTX PRO 6000 Blackwell Server Edition", "RTX-PRO-6000-BLACKWELL-SERVER",
     "blackwell"),
    ("NVIDIA-L40S-48GB", "L40S", "ada"),
    ("Tesla V100-SXM2-32GB", "V100", "volta"),
    ("NVIDIA-B300-SXM6-AC", "B300", "blackwell"),
    ("AMD Instinct MI300X", "MI300X", "cdna3"),
    ("AMD Radeon PRO W7900", "RADEON-PRO-W7900", "rdna3"),
    ("Ascend-910B3", "ASCEND-910B3", "ascend"),
    ("910B4-1", "ASCEND-910B4-1", "ascend"),
])
def test_same_card_for_labels_smi_and_baselines(product, card, arch):
    from app.hardware import hardware_tags

    assert normalize_gpu_type(product) == coerce_gpu_type(product) == card
    assert coerce_gpu_type(card) == card
    assert arch in hardware_tags(product)
    assert BaselineIn(served_model_name="m", card_type=product).card_type == card


def test_names_round_trip_and_unseen_variants_remain_distinct():
    for name in GPU_TYPES:
        assert normalize_gpu_type(name) == name
    for name in ["H2000", "NVIDIA-H20-H200", "NVIDIA-RTX-3060-New", "910B4-10",
                 "NVIDIA-" + "FUTURE" * 12, "New GPU (v2)"]:
        key = normalize_gpu_type(name)
        assert key.startswith("RAW:") and len(key) <= 64
        assert normalize_gpu_type(key) == coerce_gpu_type(key) == key
    assert normalize_gpu_type("NVIDIA-A1000") != "A100"


def test_site_corrections_are_exact_and_reject_collisions(tmp_path, monkeypatch):
    from app.core.config import get_settings
    from app.hardware import gpu_aliases, hardware_tags

    settings = get_settings()
    path = tmp_path / "aliases.yaml"
    path.write_text("site_3090: RTX3090\nsite-B3: ASCEND-910B3\n")
    monkeypatch.setattr(settings, "gpu_aliases", {"lab-a": "RTX3060"})
    monkeypatch.setattr(settings, "gpu_aliases_file", str(path))
    gpu_aliases.cache_clear()
    try:
        assert coerce_gpu_type("LAB A") == "RTX3060"
        assert coerce_gpu_type("Site-3090") == "RTX3090"
        assert normalize_gpu_type("site-3090-ti") != "RTX3090"
        assert "ascend" in hardware_tags("site-b3")
        for bad in ["lab_a: H100", "H20: H200", "test: typo", "x: H20\nx: H200"]:
            path.write_text(bad)
            gpu_aliases.cache_clear()
            with pytest.raises(ValueError):
                gpu_aliases()
    finally:
        gpu_aliases.cache_clear()


@pytest.mark.parametrize("second", ["NVIDIA-L40S", "FutureDevice", None])
def test_mixed_pool_clears_a_stale_machine_type(second):
    from types import SimpleNamespace

    from app.hardware import record_capacity

    machine = SimpleNamespace(gpu_type="A100", gpu_count=8)
    probe = _probe([_node("a", "NVIDIA-A100", 8), _node("b", second, 8)], "pool=all")
    assert record_capacity(machine, probe)
    assert machine.gpu_count == 16
    assert machine.gpu_type == "" and len(probe["gpu_types"]) == 2


def test_a_product_label_alone_never_creates_capacity():
    probe = _probe([_node("cpu", "RTX 3060", 0)], "kubernetes.io/hostname=cpu")
    assert (probe["gpu_count"], probe["gpu_type"]) == (0, "")
