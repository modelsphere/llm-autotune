"""model-catalog export: measured configs → `catalog.swiss/v2` variant files.

The public model catalog (github.com/modelsphere/model-catalog) describes how
a model should be served, and nothing about where. Each way of serving a model
is one variant file, `models/<name>/<id>.yaml`, edited in place with its own
`version` raised on every change; `models/<name>/metadata.yaml` says what the
model is, which variant to preselect, and what tuning measured. This module
turns N measured LaunchConfigs (a baseline and the config a campaign tuned from
it, or several tuned configs) into one variant file per config, and the
model's metadata.yaml: a new one for a model the catalog does not have, or the
published one with this export's tuning result added.

What the catalog already holds is read from its published index
(catalog_index.py): an exported id it already has becomes the next version of
that variant, or no file at all when nothing changed. Every document is
validated against the catalog's own schemas (vendored under schema/, with the
minimum chart versions in schema/pins.json; scripts/sync_catalog_schema.py
refreshes both, and with --check says when they are behind) and the rules its
validator adds on top.

What is deliberately left out, because the catalog forbids or cannot use it:
- `model.localPath`, host paths, namespaces, scheduling, replicas: site- and
  deploy-owned layers, refused by swiss. The weights are named by `source.hf`
  in metadata.yaml, never by our model_path.
- Our extra_volumes are host paths, so they are dropped unless asked for --
  except one an engine flag reads from (a draft model), which the config
  cannot start without; the catalog's kimi-k3 entry mounts its draft that way.
- env is what the run had: the launch driver's defaults plus extra_env.
- Placement flags (model path, served name, host, port) are chart-owned; the
  chart renders them from `model.*`. `--context-length` moves to
  `model.contextLength` for the same reason.
- `gpuProduct` needs the exact node label ("NVIDIA-H100-80GB-HBM3"), and the
  platform only keeps the normalized card name, so it is written only when the
  caller supplies the labels.

Evidence (by how much the optimized config won, on which workloads) goes in
metadata.yaml's `tuning` entry and the variant `description`; which run
measured what is for the pull request description (`provenance`), never a
file.
"""

from __future__ import annotations

import copy
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from app.control.engine_command import PLACEMENT_FLAGS
from app.control.engines.base import MODEL_MOUNT
from app.control.engines.flags import negated_flag, render_flag
from app.control.launch_config import LaunchConfig
from app.control.recipe import Recipe
from app.hardware import hardware_tags

from .portability import ENV_ACTIONS, Input, classify_env, plan_mounts

API_VERSION = "catalog.swiss/v2"
SCHEMA_DIR = Path(__file__).parent / "schema"
# The oldest chart release the catalog accepts a new or changed variant on, per
# engine. A variant asks for that or newer, so a chart fix reaches it without a
# new variant version.
CHART_MINIMUMS: dict[str, str] = json.loads((SCHEMA_DIR / "pins.json").read_text())[
    "minimumChartVersions"
]


def chart_range(engine: str) -> str:
    return f">={CHART_MINIMUMS.get(engine, '0.0.0')}"


# Where the sglang chart mounts the weights when an entry does not say
# (values.yaml: model.mountPath). Every path a flag reads must live under it or
# under one of the entry's own volumeMounts.
CHART_MODEL_MOUNT = "/models"
ENGINES = ("sglang", "vllm")

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.-]+)?$")
HF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")

# Chart-owned flags never go into extraArgs; context_length moves to
# model.contextLength instead of being dropped.
CHART_OWNED: frozenset[str] = frozenset(PLACEMENT_FLAGS | {"enable_metrics"})
# Every launch carries these; dropping them is expected, not worth a warning.
_ROUTINE_CHART_OWNED = frozenset({"model_path", "model", "served_model_name", "host", "port"})
_CONTEXT_KEYS = ("context_length", "max_model_len")
# Switches every entry of an engine serves with (see _variant).
SERVING_CONTRACT: dict[str, tuple[str, ...]] = {
    "sglang": ("enable_cache_report", "stream_response_default_include_usage"),
}
# requires.vendor values (version.schema.json); nvidia is the catalog's default
# and is left unwritten.
VENDORS = ("nvidia", "ascend", "cambricon", "hygon", "amd")

# requires.gpuProduct names, as the catalog's own entries spell them: the
# nvidia.com/gpu.product value for NVIDIA, <Vendor>-<model> for the others. The
# platform keeps only the normalized card name (app/hardware.py GPU_TYPES), so
# this is the one place a card is taught its catalog name; a card missing here
# gets no gpuProduct and a warning, never a guessed name that matches no node.
GPU_PRODUCTS: dict[str, list[str]] = {
    "A100": ["NVIDIA-A100-SXM4-80GB"],
    "H100": ["NVIDIA-H100-80GB-HBM3"],
    "H800": ["NVIDIA-H800"],
    "B300": ["NVIDIA-B300-SXM6-AC"],
    "ASCEND-910B4-1": ["Ascend-910B4"],
}

# Startup budget: the newest catalog entries give every model 90 minutes
# (180 x 30s). A measured load only ever raises it — the platform's load is a
# warm one (cached image, often cached weights); a cold node is slower.
STARTUP_FLOOR_MINUTES = 90
STARTUP_MEASURED_FACTOR = 3
PROBE_PERIOD_SECONDS = 30

# A tag that reads as a release (v0.5.19, 0.5.15-cu129, v0.5.10.post1). Anything
# else (dev-dsv41, latest, a branch name) is likely to be moved to another build.
_RELEASE_TAG = re.compile(r"^v?\d+\.\d+(\.\d+)?([.-][0-9A-Za-z]+)*$")
# A tag that carries its digest ("pinned@sha256:..."): it cannot move.
_PINNED_TAG = re.compile(r"@sha256:[a-f0-9]{64}$")
_DEV_WORDS = re.compile(r"dev|latest|nightly|test|tmp|wip|snapshot", re.I)

# Top-level chart values supplied by the site profile or deploy form.
_FOREIGN_VALUE_KEYS = frozenset(
    {
        "namespace",
        "replicaCount",
        "scaler",
        "modelRoute",
        "cart",
        "sloRequirement",
        "affinity",
        "nodeSelector",
        "tolerations",
        "cache",
    }
)


def fmt_value(value: Any) -> str:
    """A knob value as a flag spells it: 2.0 from a float-snapping policy is 2."""
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return str(value)


@dataclass
class VariantSource:
    """One config to publish as a variant, and what we know about it."""

    config: LaunchConfig
    role: str = ""  # baseline | optimized | "" — shapes the id and description
    label: str = ""  # a human name ("Qwen3.5 baseline v2")
    nodes: int = 1
    # {"metric", "value", "benchmark", "dataset_build", "stage", "feasible"}
    evidence: dict[str, Any] = field(default_factory=dict)
    # {"kind": "campaign_run", "campaign_id", "run_id", ...}
    origin: dict[str, Any] = field(default_factory=dict)
    # Where the config came from, for metadata.yaml's origins: "tool" (manual |
    # baseline-hub | autotune), and "by", "url", "policy" when known. Empty:
    # not recorded.
    made: dict[str, str] = field(default_factory=dict)
    id: str = ""  # explicit variant id; derived when empty
    description: str = ""  # explicit; derived when empty
    gpu_product: list[str] = field(default_factory=list)
    # How long the measured run took from launch to healthy, when known.
    load_seconds: float | None = None
    # sha256 manifest digest of the engine image the run pulled, when known.
    image_digest: str = ""
    # The tag to publish when the run's image was named by digest alone: the
    # catalog needs a tag, and the platform cannot invent one.
    image_tag: str = ""
    # The recipe the run launched, when it ran as one. Without one, `config`
    # is converted (the deprecated drivers' runs).
    recipe: Recipe | None = None
    # The catalog's published variant this config is (named by the caller):
    # exported as that variant, unchanged, so nothing is written for it.
    published_as: str = ""
    highest_slo_concurrency: int | None = None


@dataclass
class CatalogModel:
    """What the catalog already publishes for a model, from its index."""

    name: str
    metadata: dict[str, Any]
    # metadata.yaml as published, for the comments it carries; "" when only
    # the index's copy of its fields could be read.
    metadata_text: str = ""
    # id → {"version": "1.0.2", "document": the variant file, when it could be read}
    variants: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Only set if the exact HTML was found alongside metadata at the index commit.
    matching_report: str = ""


@dataclass
class CatalogOptions:
    name: str
    served_name: str = ""  # "" → derived from the configs' served_model_name
    chart_version: str = ""  # "" → the engine's minimum, as a range (>=0.8.0)
    default_variant: str = ""  # an id; "" → the published default, else the optimized one
    include_env: bool = True
    include_volumes: bool = False
    startup_minutes: int | None = None  # None → the floor, raised by a measured load
    # The model as the catalog publishes it; None for a model new to it.
    existing: CatalogModel | None = None
    # The perf report's file name, beside metadata.yaml: a tuning entry needs one.
    report_file: str = ""
    # For a model new to the catalog: its metadata.yaml.
    hf: str = ""
    hf_revision: str = ""
    display_name: str = ""
    description: str = ""
    family: str = ""
    tags: list[str] = field(default_factory=list)
    license: str = ""
    homepage: str = ""
    # The model's human name, for the drafted metadata.
    model_label: str = ""
    # Applied to every variant that has none of its own.
    gpu_product: list[str] = field(default_factory=list)
    # Env var name -> recipe | site | secret | platform: what a person settled
    # for a name the rules do not know (portability.py). Always wins.
    env_categories: dict[str, str] = field(default_factory=dict)


@dataclass
class CatalogFile:
    path: str  # models/<name>/...
    kind: str  # variant | metadata | report | validation
    text: str


@dataclass
class ExportedVariant:
    """One source's variant: where it stands against the published catalog."""

    id: str
    version: str
    role: str
    # new: not in the catalog; updated: a new version of a published variant;
    # unchanged: identical to the published version, so no file is written.
    status: str
    path: str
    document: dict[str, Any]
    # Each env var and mount the run had, and what the export did with it.
    inputs: list[Input] = field(default_factory=list)
    # A tuned variant's result in metadata.yaml: recorded, no_report (recorded,
    # without a report to link: none was saved on these runs), no_baseline (not
    # recorded); "" for any other variant.
    tuning: str = ""
    uplift: float | None = None
    # The card type the run measured, and the gpuProduct names written ([]
    # when none are: an unknown card, or requires.gpus 0).
    gpu_type: str = ""
    gpu_product: list[str] = field(default_factory=list)


@dataclass
class CatalogExport:
    name: str
    variants: list[ExportedVariant] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    files: list[CatalogFile] = field(default_factory=list)
    # What someone should look at before publishing.
    warnings: list[str] = field(default_factory=list)
    # What the export did that needs no action, for whoever wants to know.
    details: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Where each variant came from (campaign / run ids, measured numbers).
    # Platform ids have no place in a public file, so this is for the pull
    # request description.
    provenance: list[str] = field(default_factory=list)
    # True when the catalog already has this model.
    existing: bool = False
    # found | new | unreachable: what the catalog's index said about the model.
    catalog: str = "new"
    # A source.hf read off the weights path, offered to confirm, never written.
    hf_suggestion: str = ""
    # Where the perf report came from: "saved:<report id>"; "" when none ships.
    report_source: str = ""

    @property
    def valid(self) -> bool:
        return not self.errors

    def file(self, kind: str) -> CatalogFile | None:
        return next((f for f in self.files if f.kind == kind), None)

    def payload(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "existing": self.existing,
            "catalog": self.catalog,
            "variants": [
                {
                    "id": v.id,
                    "version": v.version,
                    "role": v.role,
                    "status": v.status,
                    "path": v.path,
                    "inputs": [i.payload() for i in v.inputs],
                    "tuning": v.tuning,
                    "uplift": v.uplift,
                    "gpu_type": v.gpu_type,
                    "gpu_product": list(v.gpu_product),
                }
                for v in self.variants
            ],
            "gpu_products": {k: list(v) for k, v in GPU_PRODUCTS.items()},
            "metadata": self.metadata,
            "files": [{"path": f.path, "kind": f.kind, "text": f.text} for f in self.files],
            "warnings": list(self.warnings),
            "details": list(self.details),
            "errors": list(self.errors),
            "valid": self.valid,
            "provenance": list(self.provenance),
            "hf_suggestion": self.hf_suggestion,
            "report_source": self.report_source,
        }


# -- small derivations ---------------------------------------------------------


def slug(text: str, limit: int = 63) -> str:
    """A catalog id: lowercase, [a-z0-9._-], starting alphanumeric."""
    out = re.sub(r"[^a-z0-9._-]+", "-", (text or "").lower()).strip("-._")
    return out[:limit].rstrip("-._")


def _id_slug(text: str) -> str:
    """A variant id segment: [a-z0-9-] only (no dots)."""
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def guess_hf(model_path: str) -> str:
    """`org/name` from a weights path like /models/Qwen/Qwen3.5-35B-A3B, when
    its last two segments look like one. A guess — the caller confirms it."""
    parts = [p for p in (model_path or "").rstrip("/").split("/") if p]
    if len(parts) >= 2:
        candidate = f"{parts[-2]}/{parts[-1]}"
        if HF_RE.match(candidate) and parts[-2] not in ("models", "model", "data", "mnt", "root"):
            return candidate
    return ""


def split_image(image: str) -> tuple[str, str, str]:
    """repository, tag, digest from `repo[:tag][@sha256:…]`. The tag separator
    is the last colon after the last slash, so a registry port survives."""
    ref, _, digest = (image or "").partition("@")
    slash = ref.rfind("/")
    colon = ref.rfind(":")
    if colon > slash:
        return ref[:colon], ref[colon + 1 :], digest
    return ref, "", digest


def _int(args: dict[str, Any], keys: tuple[str, ...]) -> int:
    for key in keys:
        if key in args:
            try:
                return max(1, int(float(args[key])))
            except (TypeError, ValueError):
                return 1
    return 1


def parallelism(args: dict[str, Any]) -> str:
    """ "tp8", "tp8-pp2", "tp4-dp4" — the id segment a variant is known by."""
    tp = _int(args, ("tp", "tp_size", "tensor_parallel_size"))
    pp = _int(args, ("pp", "pp_size", "pipeline_parallel_size"))
    dp = _int(args, ("dp", "dp_size", "data_parallel_size"))
    parts = [f"tp{tp}"]
    if pp > 1:
        parts.append(f"pp{pp}")
    if dp > 1:
        parts.append(f"dp{dp}")
    return "-".join(parts)


def extra_args(engine: str, args: dict[str, Any]) -> tuple[list[str], str, list[str]]:
    """Engine args as `--flag=value` items (the catalog's spelling), the
    context length pulled out for model.contextLength, and what was dropped.

    Sorted like render_args, so the same config always renders the same list.
    False switches render the engine's --no-x where one exists and are
    omitted otherwise — the same rule the launch command follows."""
    items: list[str] = []
    dropped: list[str] = []
    context = ""
    for key, value in sorted(args.items()):
        if key in _CONTEXT_KEYS:
            context = fmt_value(value)
            continue
        if key in CHART_OWNED:
            dropped.append(key)
            continue
        flag = render_flag(engine, key)
        if isinstance(value, bool):
            if value:
                items.append(flag)
            else:
                negated = negated_flag(engine, key)
                if negated is not None:
                    items.append(negated)
        elif value is None or value == "":
            continue
        else:
            items.append(f"{flag}={fmt_value(value)}")
    return items, context, dropped


# -- the builder ---------------------------------------------------------------


def source_nodes(src: VariantSource) -> int:
    """Nodes one instance spans: a recipe's LeaderWorkerSet size, else what
    the caller said."""
    if src.recipe is not None:
        return int(src.recipe.to_variant()["requires"].get("nodes") or 1)
    return max(1, int(src.nodes or 1))


# Resource names a pod requests that are not its accelerator.
_NOT_CARDS = re.compile(r"^(cpu|memory|ephemeral-storage|hugepages-.*|rdma/.*)$")


def recipe_cards(requires: dict[str, Any], values: dict[str, Any]) -> tuple[int, str]:
    """Cards per node and what to call them. requires.gpus when it is set;
    else the accelerator the values request under resources -- an Ascend
    variant keeps requires.gpus at 0 so the chart asks for no nvidia.com/gpu
    (swiss#41) and requests its cards there."""
    gpus = int(requires.get("gpus") or 0)
    if gpus:
        return gpus, "GPU"
    resources = values.get("resources") or {}
    for part in ("limits", "requests"):
        for key, value in (resources.get(part) or {}).items():
            if _NOT_CARDS.match(str(key)):
                continue
            try:
                count = int(str(value))
            except ValueError:
                continue
            if count > 0:
                return count, "GPU" if "gpu" in str(key).lower() else "card"
    return 0, "GPU"


def _variant_id(src: VariantSource, gpus: int, nodes: int | None = None) -> str:
    if src.id:
        return _id_slug(src.id)[:63]
    cfg = src.config
    parts = [cfg.engine, parallelism(cfg.engine_args)]
    if cfg.gpu_type:
        parts.append(cfg.gpu_type)
    if (nodes if nodes is not None else src.nodes) > 1:
        parts.append("lws")
    if src.role:
        parts.append(src.role)
    return _id_slug("-".join(parts))[:63] or f"variant-{gpus}"


def _fmt_metric(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:,.4g}" if abs(value) < 1000 else f"{value:,.0f}"
    return str(value)


_WORDS = {1: "one", 2: "two", 4: "four", 8: "eight"}


def features(args: dict[str, Any]) -> list[str]:
    """What a config does beyond its parallelism, in the catalog's words."""
    out = []
    quant = str(args.get("quantization") or "")
    if quant:
        out.append(f"{quant} weights")
    kv = str(args.get("kv_cache_dtype") or "")
    if kv and kv != "auto":
        out.append(f"{kv.split('_')[0]} KV cache")
    spec = str(args.get("speculative_algorithm") or "")
    if spec:
        out.append(f"{spec.upper()} speculative decoding")
    if args.get("enable_hierarchical_cache") is True:
        out.append("hierarchical KV cache")
    if args.get("enable_dp_attention") is True:
        out.append("DP attention")
    return out


def gain_pct(src: VariantSource, reference: VariantSource | None) -> float | None:
    """How much better this variant measured than the baseline one, in percent
    along the objective's own direction, when both were measured on the same
    metric and benchmark."""
    ev = src.evidence or {}
    ref = (reference.evidence or {}) if reference is not None else {}
    if (
        reference is None
        or reference is src
        or ev.get("not_comparable")
        or not ev.get("metric")
        or ref.get("metric") != ev.get("metric")
        or ref.get("benchmark", "") != ev.get("benchmark", "")
        or not isinstance(ev.get("value"), (int, float))
        or not isinstance(ref.get("value"), (int, float))
        or not ref["value"]
    ):
        return None
    raw = (float(ev["value"]) / float(ref["value"]) - 1.0) * 100.0
    return -raw if ev.get("direction") == "minimize" else raw


def _describe(
    src: VariantSource,
    gpus: int,
    reference: VariantSource | None,
    nodes: int | None = None,
    unit: str = "GPU",
) -> str:
    """Hardware and features, the way the catalog's entries read ("TP8 with
    DCP8 on one eight-GPU B300 node, fp8 KV cache"), plus the measured gain over
    the baseline variant. No metric keys or benchmark names: the file is public
    and frozen, and those are specific to one installation. `gpus` is per
    node; `unit` is "card" for an accelerator that is not a GPU."""
    if src.description:
        return src.description[:512]
    cfg = src.config
    nodes = src.nodes if nodes is None else nodes
    shape = parallelism(cfg.engine_args).upper().replace("-", " ")
    card = cfg.gpu_type or unit
    count = _WORDS.get(gpus, str(gpus))
    noun = unit if gpus == 1 else f"{unit}s"
    if not gpus:
        # A count we could not read is left out, never written as 0.
        count, noun = "", "" if card == unit else f"{unit}s"
    cards = " ".join(p for p in (count, card, noun) if p)
    if nodes > 1:
        where = f"{cards} per node, {nodes} nodes"
    else:
        where = f"{cards}, single node"
    head = {"baseline": "Baseline", "optimized": "Tuned by LLM AutoTune"}.get(src.role, "")
    body = f"{shape} on {where}"
    extra = features(cfg.engine_args)
    if extra:
        body += ", " + ", ".join(extra)
    text = f"{head}: {body}." if head else f"{body}."
    scenarios = (src.evidence or {}).get("scenarios") or []
    if src.role == "optimized" and scenarios:
        # Every scenario, not only the ranking one: a +89% headline on the long
        # sweep next to +5% on the short one is a different claim.
        parts = [
            f"{pct_text(s['pct'])} ({s['label']})" for s in scenarios if s.get("pct") is not None
        ]
        if parts:
            text += (
                " Normalized throughput within the SLO vs the baseline variant: "
                + ", ".join(parts)
                + "."
            )
        return text[:512]
    gain = gain_pct(src, reference)
    if gain is not None:
        ev = src.evidence or {}
        lower = ", lower is better" if ev.get("direction") == "minimize" else ""
        on = f" ({ev['metric']}{lower})" if ev.get("metric") else ""
        text += f" {gain:+.1f}% on the tuning benchmark{on} vs the baseline variant."
    return text[:512]


def card_vendor(gpu_type: str) -> str:
    """requires.vendor for a card: what decides the extended resource a pod
    requests (nvidia.com/gpu, huawei.com/Ascend910, ...). "" for an unknown card."""
    tags = hardware_tags(gpu_type)
    return next((v for v in VENDORS if v in tags), "")


def runtime_env(vendor: str = "nvidia") -> dict[str, str]:
    """Env every launch driver sets under a config's own extra_env. Both
    defaults are CUDA ones the k8s driver sets only on NVIDIA cards."""
    if vendor not in ("", "nvidia"):
        return {}
    from app.control.launch import k8s, ssh_docker

    return {**ssh_docker.DEFAULT_ENV, **k8s.DEFAULT_ENV}


def startup_minutes(src: VariantSource, opts: CatalogOptions) -> int:
    """The startup budget: the caller's, else the catalog's 90-minute floor,
    raised to 3x the measured load when that is longer. Rounded up to 5."""
    if opts.startup_minutes:
        return int(opts.startup_minutes)
    minutes = STARTUP_FLOOR_MINUTES
    if src.load_seconds:
        minutes = max(minutes, math.ceil(src.load_seconds * STARTUP_MEASURED_FACTOR / 60))
    return min(240, 5 * math.ceil(minutes / 5))


def _variant_from_recipe(
    src: VariantSource,
    opts: CatalogOptions,
    reference: VariantSource | None,
    warnings: list[str],
    errors: list[str],
    details: list[str],
) -> dict[str, Any]:
    """Start with the measured recipe and attach its catalog identity and image digest."""
    assert src.recipe is not None
    body = src.recipe.to_variant()
    requires = dict(body["requires"])
    nodes = int(requires.get("nodes") or 1)
    cards, unit = recipe_cards(requires, body["values"])
    vid = _variant_id(src, cards, nodes)
    description = _describe(src, cards, reference, nodes, unit)
    variant: dict[str, Any] = {"id": vid, "description": description}
    variant["engine"] = body["engine"]
    variant["chart"] = {
        "name": body["chart"]["name"],
        "version": opts.chart_version or body["chart"]["version"] or chart_range(body["engine"]),
    }
    image = dict(body.get("image") or {})
    if not image.get("tag") and src.image_tag.strip():
        image["tag"] = src.image_tag.strip()
    digest = image.get("digest") or src.image_digest
    if image.get("repository") and image.get("tag"):
        tag = image["tag"]
        if _PINNED_TAG.search(tag):
            # The tag already names the digest (a chart without a digest key
            # pulls "<repository>:<tag>"): a second copy only adds a diff.
            image.pop("digest", None)
        elif digest:
            if re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
                image["digest"] = digest
            else:
                image.pop("digest", None)
                errors.append(
                    f"{vid}: the catalog accepts only sha256 image digests"
                    f" (got {digest.partition(':')[0] or digest})"
                )
        if (
            (not _RELEASE_TAG.match(tag) or _DEV_WORDS.search(tag))
            and "digest" not in image
            and not _PINNED_TAG.search(tag)
        ):
            warnings.append(f"{vid}: image tag {tag} isn't a release tag and may move")
        variant["image"] = image
    else:
        errors.append(f"{vid}: the recipe's image has no tag; the catalog names an image by tag")
    if not requires.get("gpus"):
        # The catalog reads gpus 0 as CPU only and refuses a gpuProduct beside
        # it; an Ascend recipe sets 0 on purpose (swiss#41) and requests its
        # cards under resources. The export-wide list simply does not apply.
        if src.gpu_product:
            errors.append(
                f"{vid}: gpuProduct is set, but requires.gpus is 0, which the catalog reads"
                " as CPU only and refuses a gpuProduct beside"
            )
        details.append(f"{vid}: no gpuProduct, as requires.gpus is 0")
    else:
        # The card's brand, when it is not the catalog's default: with a count
        # under requires.gpus it is what tells a deploy which resource to
        # request, since the variant names none.
        vendor = card_vendor(src.config.gpu_type)
        if vendor not in ("", "nvidia"):
            requires["vendor"] = vendor
        products = (
            src.gpu_product or opts.gpu_product or GPU_PRODUCTS.get(src.config.gpu_type, [])
        )
        if products:
            requires["gpuProduct"] = list(dict.fromkeys(products))
        else:
            warnings.append(
                f"{vid}: no catalog name known for {src.config.gpu_type or 'this card'}: set"
                " gpuProduct under Advanced"
            )
    variant["requires"] = requires
    if body.get("inputs"):
        # What the recipe left to the deploy stays left to it: the answers this
        # site gave were its site layer's and are in no value below.
        variant["inputs"] = body["inputs"]
    values, left_out = _portable_values(body["values"], opts, warnings, vid)
    variant["values"] = values
    if left_out:
        details.append(f"{vid}: the recipe the run measured, without what belongs to the site "
                       f"that measured it: {'; '.join(left_out)}")
    else:
        details.append(f"{vid}: the recipe the run measured, published unchanged")
    registry = _private_registry(str((variant.get("image") or {}).get("repository") or ""))
    if registry:
        errors.append(f"{vid}: the image is on {registry}, a registry the catalog cannot pull "
                      "from without a login; publish the same build from a public registry")
    return variant


# Where the catalog's entries keep weights on a node (model.localPath).
CATALOG_MODELS_DIR = "/data/models/"
# Registries the catalog's image check pulls from without a login.
_PUBLIC_REGISTRIES = ("docker.io", "ghcr.io", "quay.io", "nvcr.io", "registry.k8s.io",
                      "public.ecr.aws", "registry.gitlab.com", "mcr.microsoft.com")


def _private_registry(repository: str) -> str:
    """The registry host when it is not one the catalog pulls from publicly
    (no host at all is Docker Hub)."""
    first = repository.split("/", 1)[0] if "/" in repository else ""
    if not first or ("." not in first and ":" not in first and first != "localhost"):
        return ""
    return "" if first in _PUBLIC_REGISTRIES else first


def _portable_values(values: dict[str, Any], opts: CatalogOptions, warnings: list[str],
                     vid: str) -> tuple[dict[str, Any], list[str]]:
    """A recipe's values without what the measuring site added: where its
    weights live on that host (a path outside the catalog's /data/models/
    convention), the served name (servedName says it), its site, secret and
    platform env (portability.py). What is left out is listed for the
    reviewer; an env var nothing says anything about is kept and flagged."""
    out = copy.deepcopy(values)
    left: list[str] = []
    model = out.get("model")
    if isinstance(model, dict):
        path = str(model.get("localPath") or "")
        if path and not path.startswith(CATALOG_MODELS_DIR):
            model.pop("localPath")
            left.append(f"model.localPath {path} (a host path of that site; the catalog's "
                        f"convention is {CATALOG_MODELS_DIR}<name>)")
        if model.pop("name", None):
            left.append("model.name (the served name: servedName says it)")
    env = out.get("env")
    if isinstance(env, list):
        provided = [str(m.get("mountPath")) for m in out.get("volumeMounts") or []
                    if isinstance(m, dict)]
        kept = []
        for item in env:
            name, value = str(item.get("name") or ""), str(item.get("value") or "")
            category, reason = classify_env(name, value, provided, opts.env_categories)
            if ENV_ACTIONS.get(category) == "left out":
                left.append(f"env {name} ({reason})")
                continue
            if category == "unknown":
                warnings.append(f"{vid}: env {name} is kept, but nothing says whether it tunes "
                                "the engine or belongs to the site; settle it before publishing")
            kept.append(item)
        if kept:
            out["env"] = kept
        else:
            out.pop("env")
    return out, left


def _variant(
    src: VariantSource,
    opts: CatalogOptions,
    reference: VariantSource | None,
    warnings: list[str],
    errors: list[str],
    inputs: list[Input],
    details: list[str],
) -> dict[str, Any]:
    if src.recipe is not None:
        return _variant_from_recipe(src, opts, reference, warnings, errors, details)
    # Keys as a pasted command spells them (max-model-len) would slip past
    # every check below that reads the canonical snake_case key.
    cfg = src.config.model_copy(
        update={
            "engine_args": {
                str(k).lstrip("-").replace("-", "_"): v
                for k, v in (src.config.engine_args or {}).items()
            }
        }
    ).normalized()
    vendor = card_vendor(cfg.gpu_type)
    nodes = max(1, int(src.nodes or 1))
    total = max(1, cfg.cards)
    gpus = total // nodes if total % nodes == 0 else total
    if total % nodes:
        warnings.append(f"{total} GPUs don't split evenly over {nodes} nodes")
    vid = _variant_id(src, gpus)

    variant: dict[str, Any] = {"id": vid}
    variant["description"] = _describe(src, gpus, reference)
    variant["engine"] = cfg.engine
    variant["chart"] = {
        "name": cfg.engine,
        "version": opts.chart_version or chart_range(cfg.engine),
    }

    repository, tag, digest = split_image(cfg.image)
    tag = tag or src.image_tag.strip()
    digest = digest or src.image_digest
    if repository and tag:
        variant["image"] = {"repository": repository, "tag": tag}
        if re.fullmatch(r"sha256:[a-f0-9]{64}", digest or ""):
            variant["image"]["digest"] = digest
        if not _RELEASE_TAG.match(tag) or _DEV_WORDS.search(tag):
            if "digest" in variant["image"]:
                details.append(f"{vid}: image tag {tag} isn't a release tag; its digest is pinned")
            else:
                warnings.append(f"{vid}: image tag {tag} isn't a release tag and may move")
    else:
        # Without an image the chart's default engine would deploy, which is
        # not what was measured.
        errors.append(
            f"{vid}: image {cfg.image!r} has no tag, and the catalog names an image by"
            " repository and tag: give the tag this build is published under"
        )

    requires: dict[str, Any] = {"gpus": gpus}
    if nodes > 1:
        requires.update({"nodes": nodes, "topology": "lws", "rdma": True})
    else:
        requires["topology"] = "single-node"
    if vendor not in ("", "nvidia"):
        requires["vendor"] = vendor
    products = src.gpu_product or opts.gpu_product or GPU_PRODUCTS.get(cfg.gpu_type, [])
    if products:
        requires["gpuProduct"] = list(dict.fromkeys(products))
    else:
        warnings.append(
            f"{vid}: no catalog name known for {cfg.gpu_type or 'this card'}: set gpuProduct"
            " under Advanced"
        )
    variant["requires"] = requires

    engine_args = dict(cfg.engine_args)
    # The serving contract every catalog entry carries: clients read cached
    # tokens and streamed usage from the response. A config measured
    # without them still measured the same throughput (they only add fields),
    # so they are added rather than leaving an entry that answers differently
    # from every other one. An explicit False is the config's choice and stays.
    missing = [key for key in SERVING_CONTRACT.get(cfg.engine, ()) if key not in engine_args]
    if missing:
        engine_args.update(dict.fromkeys(missing, True))
        details.append(f"{vid}: added {', '.join(missing)}, which every catalog entry serves with")
    args, context, dropped = extra_args(cfg.engine, engine_args)
    dropped = [key for key in dropped if key not in _ROUTINE_CHART_OWNED]
    if dropped:
        details.append(f"{vid}: left to the chart: {', '.join(dropped)}")

    # The chart-0.7.1 shape of the catalog's newest entries (qwen3.6-35b-a3b,
    # kimi-k3, glm5.3): weights preflight, scratch and shm volumes, ephemeral
    # storage, a startup budget sized for a cold load, and a drain on the way
    # out so a scale-down or rollout does not cut requests in flight.
    values: dict[str, Any] = {
        # Never pinned unless the config pinned it: a number here silently caps
        # the model.
        "model": {"hostPathType": "Directory", "contextLength": context},
        "modelCheck": {"enabled": True, "requiredGlobs": ["config.json", "*.safetensors"]},
    }
    # A flag that reads a file out of the weights (--chat-template=/model/...)
    # depends on where the chart mounts them, so the mount is pinned whenever
    # one does, as the catalog's hand-written entries pin it.
    if any(str(v).startswith(MODEL_MOUNT + "/") for v in engine_args.values()):
        values["model"] = {"mountPath": MODEL_MOUNT, **values["model"]}
    if nodes > 1:
        values["lws"] = {"enabled": True, "size": nodes}
    values["extraArgs"] = args
    # The env the run actually had: the launch driver's defaults under the
    # config's own. A config measured without extra_env still ran with the
    # defaults, and an entry that drops them is not what was measured.
    env = {**runtime_env(vendor), **cfg.extra_env}
    # A mount an env var points into is kept only when that env var itself
    # could be: one named for this site's setup takes its files with it.
    readers = {
        k: v
        for k, v in env.items()
        if classify_env(k, "", [], opts.env_categories)[0] in ("recipe", "unknown")
    }
    plan = plan_mounts(
        dict(cfg.extra_volumes),
        dict(cfg.engine_args),
        readers,
        MODEL_MOUNT,
        keep_all=opts.include_volumes,
    )
    provided = [MODEL_MOUNT, "/dev/shm", "/root/.cache", *plan.provided]
    kept_env = []
    for name, value in env.items():
        category, reason = classify_env(name, str(value), provided, opts.env_categories)
        action = ENV_ACTIONS[category] if opts.include_env else "left out"
        if action == "kept":
            kept_env.append({"name": name, "value": str(value)})
        inputs.append(Input("env", name, str(value), category, action, reason))
    if kept_env:
        values["env"] = kept_env
    inputs.extend(plan.inputs)
    if opts.include_volumes and cfg.extra_volumes:
        warnings.append(f"{vid}: host paths are published as they are")

    shm = "32Gi" if gpus >= 4 else "16Gi"
    volumes: list[dict[str, Any]] = [
        *plan.volumes,
        {"name": "dot-cache", "emptyDir": {"sizeLimit": "10Gi"}},
        {"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": shm}},
    ]
    mounts: list[dict[str, Any]] = [
        *plan.mounts,
        {"name": "dot-cache", "mountPath": "/root/.cache"},
        {"name": "dshm", "mountPath": "/dev/shm"},
    ]
    values["volumes"] = volumes
    values["volumeMounts"] = mounts

    storage = "28Gi" if nodes > 1 else "16Gi"
    values["resources"] = {
        "requests": {"ephemeral-storage": storage},
        "limits": {"ephemeral-storage": storage},
    }
    if nodes > 1:
        values["resources"]["limits"]["rdma/hca_shared"] = "1"

    # Cold-load time is a property of the model, which is why probes live in
    # the catalog: a default failureThreshold kills a long load in 45 seconds.
    minutes = startup_minutes(src, opts)
    values["progressDeadlineSeconds"] = minutes * 60 + 1800
    values["startupProbe"] = {
        "httpGet": {"path": "/health", "port": "http"},
        "periodSeconds": PROBE_PERIOD_SECONDS,
        "timeoutSeconds": 10,
        "failureThreshold": math.ceil(minutes * 60 / PROBE_PERIOD_SECONDS),
    }
    values["terminationGracePeriodSeconds"] = 3600
    lifecycle: dict[str, Any] = {"preStop": {"drainSeconds": 600, "pollIntervalSeconds": 5}}
    if cfg.engine == "sglang":
        # sglang's switch; the vllm chart has no such key and already aborts
        # on SIGTERM (its shutdownTimeout defaults to 0), draining only in preStop.
        lifecycle["forceShutdown"] = True
    lifecycle["preStopKill"] = True
    values["lifecycle"] = lifecycle
    values["hangWatcher"] = {"enabled": True}
    variant["values"] = values
    return variant


def build_catalog_entry(sources: list[VariantSource], opts: CatalogOptions) -> CatalogExport:
    """The variant files and metadata.yaml for these configs, validated."""
    warnings: list[str] = []
    details: list[str] = []
    errors: list[str] = []
    if not sources:
        raise ValueError("at least one config is needed")

    existing = opts.existing
    if existing is not None:
        # The catalog's own name wins: a second spelling would be a second model.
        name = existing.name
        if opts.name and slug(opts.name) != name:
            details.append(f"the catalog has this model as {name}")
    else:
        name = opts.name if NAME_RE.match(opts.name or "") else slug(opts.name)
        if not name:
            raise ValueError(f"catalog name {opts.name!r} has nothing usable in it")
        if name != opts.name:
            details.append(f"name {opts.name} written as {name}")

    for src in sources:
        if src.config.engine not in ENGINES:
            errors.append(f"engine {src.config.engine!r} is not one the catalog serves")

    served = opts.served_name or next(
        (s.config.served_model_name for s in sources if s.config.served_model_name), ""
    )
    others = {s.config.served_model_name for s in sources if s.config.served_model_name}
    if len(others) > 1:
        warnings.append(f"the runs serve different names; all variants serve {served}")

    reference = next((s for s in sources if s.role == "baseline"), None)
    inputs: list[list[Input]] = [[] for _ in sources]
    bodies = [
        _variant(s, opts, reference, warnings, errors, ins, details)
        for s, ins in zip(sources, inputs, strict=True)
    ]
    for body, src in zip(bodies, sources, strict=True):
        warnings += judge(body["id"], src)
    seen: dict[str, int] = {}
    for body in bodies:
        base = body["id"]
        seen[base] = seen.get(base, 0) + 1
        if seen[base] > 1:
            body["id"] = f"{base[:60]}-{seen[base]}"
    if existing is not None:
        _own_lineage(bodies, sources, name, existing, details)

    exported: list[ExportedVariant] = []
    for body, src, ins in zip(bodies, sources, inputs, strict=True):
        doc: dict[str, Any] = {
            "apiVersion": API_VERSION,
            "kind": "Variant",
            "model": name,
            "id": body["id"],
            "version": "1.0.0",
        }
        if served and served != name:
            doc["servedName"] = served
        doc.update({k: v for k, v in body.items() if k != "id"})
        status = "new"
        published = (existing.variants if existing else {}).get(doc["id"])
        concurrency = src.highest_slo_concurrency
        twin, differs = ("", [])
        if src.published_as:
            if existing is None or src.published_as not in existing.variants:
                errors.append(
                    f"{src.published_as}: the catalog publishes no such variant of {name}")
            elif existing.variants[src.published_as].get("document") is None:
                errors.append(f"{src.published_as}: the published variant could not be read")
            else:
                twin = src.published_as
                if not _same_variant(existing.variants[twin]["document"], doc):
                    warnings.append(
                        f"{twin}: named as the published variant this config is, but the"
                        " measured recipe differs from it; the export names the published one")
        elif src.recipe is not None and existing is not None:
            twin, differs = _published_twin(doc, existing, refresh_limit=concurrency is not None)
        if twin and not differs:
            # A published variant measured again (a recipe submitted from
            # the catalog): it is that variant, under its own id and words.
            # Whether it is unchanged is decided below, once a measured route
            # limit is set.
            published = existing.variants[twin]
            doc = copy.deepcopy(published["document"])
            details.append(f"{twin}: the published {published.get('version')} is this "
                           + ("config, as named" if src.published_as else "recipe"))
        elif twin and twin != doc["id"]:
            warnings.append(
                f"{doc['id']}: the same as the published {twin} but for {', '.join(differs)}."
                " If that is this site's own setting (a port, a host path), deploy"
                f" {twin} with an override instead of publishing a new variant"
            )
        old = published.get("document") if published is not None else None
        with_measured_route = False
        if concurrency is not None:
            max_concurrency = (3 * concurrency + 1) // 2  # 1.5x, rounded up
            _set_measured_route_limit(doc["values"], max_concurrency)
            with_measured_route = True
        elif src.recipe is None and isinstance(old, dict):
            measured_peers = _published_measured_peers(old.get("values") or {})
            if (
                measured_peers is not None
                and doc.get("image") == old.get("image")
                and doc.get("chart") == old.get("chart")
                and _serving(doc) == _serving(old, omit_measured_peers=True)
            ):
                _set_measured_route_limit(doc["values"], measured_peers[0]["maxConcurrency"])
                with_measured_route = True
        if published is not None:
            was = str(published.get("version") or "1.0.0")
            if old is not None and _same_variant(old, doc):
                doc["version"] = was
                status = "unchanged"
                details.append(f"{doc['id']}: the same as the published {was}")
            else:
                doc["version"] = bump_minor(was)
                status = "updated"
                if old is None:
                    details.append(f"{doc['id']}: the published {was} could not be read to compare")
        errors += [f"{doc['id']}: {e}" for e in validate(doc, "variant")]
        # Our own rules guard the conversion of a deprecated driver's config
        # (no site path leaking into a variant). A recipe was not converted: it
        # meets the catalog's own rules, the schema above, and nothing stricter.
        if src.recipe is None:
            errors += [f"{doc['id']}: {e}" for e in variant_problems(
                doc, with_measured_route=with_measured_route
            )]
        exported.append(
            ExportedVariant(
                id=doc["id"],
                version=doc["version"],
                role=src.role,
                status=status,
                path=f"models/{name}/{doc['id']}.yaml",
                document=doc,
                inputs=ins,
                gpu_type=src.config.gpu_type,
                gpu_product=list((doc.get("requires") or {}).get("gpuProduct") or []),
            )
        )

    meta, suggestion = _metadata(name, sources, exported, opts, warnings, errors)
    by_path: dict[str, ExportedVariant] = {}
    conflicts: set[str] = set()
    for variant in exported:
        first = by_path.setdefault(variant.path, variant)
        if first.document != variant.document:
            conflicts.add(variant.path)
    errors.extend(
        f"{path}: selected runs produce conflicting versions or values for the same variant"
        for path in sorted(conflicts)
    )
    files = [
        CatalogFile(v.path, "variant", HEADER + dump(v.document))
        for v in by_path.values()
        if v.status != "unchanged" and v.path not in conflicts
    ]
    meta_text = dump(meta)
    if existing is not None and existing.metadata_text:
        patched = edit_top_level(existing.metadata_text, meta)
        if patched is not None:
            meta_text = patched
        elif "#" in existing.metadata_text:
            details.append("metadata.yaml is rewritten from its fields, without its comments")
    files.append(CatalogFile(f"models/{name}/metadata.yaml", "metadata", meta_text))
    return CatalogExport(
        name=name,
        variants=exported,
        metadata=meta,
        files=files,
        warnings=warnings,
        errors=errors,
        provenance=provenance(sources),
        existing=existing is not None,
        catalog="found" if existing is not None else "new",
        details=details,
        hf_suggestion=suggestion,
    )


def _deployment(doc: dict[str, Any]) -> tuple[str, str, int, int]:
    """What makes a variant another deployment rather than another version of
    the same one: the image it runs, the weights it loads and the cards it
    takes. Flags and env are what a new version changes."""
    values = doc.get("values") or {}
    requires = doc.get("requires") or {}
    return (
        str((doc.get("image") or {}).get("repository") or ""),
        str((values.get("model") or {}).get("localPath") or ""),
        int(requires.get("gpus") or 0),
        int(requires.get("nodes") or 1),
    )


def _own_lineage(
    bodies: list[dict[str, Any]],
    sources: list[VariantSource],
    name: str,
    existing: CatalogModel,
    details: list[str],
) -> None:
    """Rename a derived id that a published variant of another deployment
    already holds. Its generic id (engine, parallelism, card, role) names a
    shape, not a deployment: two images or two sets of weights of one model
    derive the same one, and a new version under it would replace the other
    deployment's file. The new id follows the published variant this export's
    baseline is a near copy of (the recipe it was measured from), else the
    weights' directory. An id the caller chose is theirs."""
    clash = []
    for body, src in zip(bodies, sources, strict=True):
        published = existing.variants.get(body["id"])
        old = (published or {}).get("document")
        if src.id or not isinstance(old, dict):
            continue
        if _deployment(old) != _deployment(body):
            clash.append((body, src))
    if not clash:
        return
    lineage = ""
    base = next(
        (b for b, s in zip(bodies, sources, strict=True) if s.role == "baseline"), None
    )
    if base is not None:
        doc = {"apiVersion": API_VERSION, "kind": "Variant", "model": name, **base}
        lineage, _ = _published_twin(doc, existing, frozenset(b["id"] for b, _ in clash))
    taken = set(existing.variants) | {b["id"] for b in bodies}
    for body, src in clash:
        weights = (
            (body.get("values") or {}).get("model", {}).get("localPath")
            or src.config.model_path
            or ""
        )
        stem = lineage or "-".join(
            p for p in (body["id"].removesuffix(f"-{src.role}") if src.role else body["id"],
                        _id_slug(weights.rstrip("/").rsplit("/", 1)[-1])) if p
        )
        new = _id_slug("-".join(p for p in (stem, src.role) if p))[:63]
        n = 2
        while new in taken:
            new = f"{new[:60]}-{n}"
            n += 1
        details.append(
            f"{new}: not {body['id']}, which the catalog publishes for another deployment"
            " (another image, weights or card count)"
        )
        taken.add(new)
        body["id"] = new


def _same_variant(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """The same file but for its version: re-exporting it needs no new one."""
    strip = ("version",)
    return {k: v for k, v in old.items() if k not in strip} == {
        k: v for k, v in new.items() if k not in strip
    }


def _leaves(value: Any, prefix: str = "") -> dict[str, Any]:
    """A document's leaves by dotted path; a list is one leaf."""
    if isinstance(value, dict) and value:
        out: dict[str, Any] = {}
        for key, item in value.items():
            out |= _leaves(item, f"{prefix}.{key}" if prefix else str(key))
        return out
    return {prefix: value}


def _measured_route_peers(max_concurrency: int) -> list[dict[str, Any]]:
    return [
        {"use": "backend", "priority": 2, "maxConcurrency": max_concurrency},
        {"use": "backend-svc", "priority": 1},
    ]


def _set_measured_route_limit(values: dict[str, Any], max_concurrency: int) -> None:
    route = values.setdefault("modelRoute", {})
    nginx = route.setdefault("nginx", {}) if isinstance(route, dict) else None
    if not isinstance(nginx, dict):
        raise ValueError("measured route needs values.modelRoute and nginx to be mappings")
    peers = nginx.get("peers")
    if peers is None:
        nginx["peers"] = _measured_route_peers(max_concurrency)
        return
    if not isinstance(peers, list) or any(not isinstance(peer, dict) for peer in peers):
        raise ValueError("values.modelRoute.nginx.peers must be a list of mappings")
    for peer in peers:
        if peer.get("use") == "backend":
            peer["maxConcurrency"] = max_concurrency
            return
    peers.append(_measured_route_peers(max_concurrency)[0])


def _published_measured_peers(values: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Recognize the exact peer layout emitted by this exporter."""
    route = values.get("modelRoute")
    nginx = route.get("nginx") if isinstance(route, dict) else None
    peers = nginx.get("peers") if isinstance(nginx, dict) else None
    if not isinstance(peers, list) or len(peers) != 2 or not isinstance(peers[0], dict):
        return None
    limit = peers[0].get("maxConcurrency")
    if type(limit) is int and limit > 0 and peers == _measured_route_peers(limit):
        return peers
    return None


def _serving(
    doc: dict[str, Any], *, omit_measured_peers: bool = False, refresh_limit: bool = False,
) -> dict[str, Any]:
    """What a variant serves, as the recipe identity reads it (flags and env by
    meaning), plus the image by repository and tag."""
    identity = Recipe.from_variant(doc, model_name=str(doc.get("model") or "")).identity()
    values = identity["values"]
    if omit_measured_peers and _published_measured_peers(values) is not None:
        route = values["modelRoute"]
        nginx = route["nginx"]
        del nginx["peers"]
        if not nginx:
            del route["nginx"]
        if not route:
            del values["modelRoute"]
    elif refresh_limit:
        route = values.get("modelRoute")
        nginx = route.get("nginx") if isinstance(route, dict) else None
        peers = nginx.get("peers") if isinstance(nginx, dict) else None
        if isinstance(peers, list):
            for peer in peers:
                if isinstance(peer, dict) and peer.get("use") == "backend":
                    peer.pop("maxConcurrency", None)
                    break
    image = doc.get("image") or {}
    identity["image"] = f"{image.get('repository', '')}:{image.get('tag', '')}"
    identity["nodes"] = (doc.get("requires") or {}).get("nodes") or 1
    return identity


# A variant this close to a published one is named as a near copy of it.
TWIN_MAX_DIFFERENCES = 3


def _published_twin(
    doc: dict[str, Any], existing: CatalogModel, exclude: frozenset[str] = frozenset(),
    *, refresh_limit: bool = False,
) -> tuple[str, list[str]]:
    """The published variant closest to this one, and the paths they differ in,
    when it is within TWIN_MAX_DIFFERENCES of them ("", [] when none is)."""
    try:
        mine = _leaves(_serving(doc, refresh_limit=refresh_limit))
    except Exception:
        return "", []
    best: tuple[str, list[str]] = ("", [])
    for vid, published in existing.variants.items():
        if vid in exclude:
            continue
        old = published.get("document")
        if not isinstance(old, dict):
            continue
        try:
            theirs = _leaves(_serving(
                old, omit_measured_peers="values.modelRoute.nginx.peers" not in mine,
                refresh_limit=refresh_limit,
            ))
        except Exception:
            continue
        differs = sorted(
            path.removeprefix("values.")
            for path in mine.keys() | theirs.keys()
            if mine.get(path) != theirs.get(path)
        )
        if len(differs) > TWIN_MAX_DIFFERENCES:
            continue
        if not best[0] or len(differs) < len(best[1]):
            best = (vid, differs)
    return best


def _metadata(
    name: str,
    sources: list[VariantSource],
    exported: list[ExportedVariant],
    opts: CatalogOptions,
    warnings: list[str],
    errors: list[str],
) -> tuple[dict[str, Any], str]:
    """metadata.yaml: the published one with this export's results added, or
    a new one. Returns it and a source.hf suggestion (never written)."""
    existing = opts.existing
    suggestion = ""
    if existing is not None:
        meta = copy.deepcopy(existing.metadata)
        if meta.get("apiVersion") != API_VERSION:
            errors.append(
                f"the catalog still describes {name} in the v1 format: it moves to v2"
                " (model-catalog's hack/migrate-v2.js) before v2 variants can be added"
            )
    else:
        hf = opts.hf.strip()
        draft = suggest_metadata(sources, opts.model_label or name)
        meta = {"apiVersion": API_VERSION, "name": name}
        display = opts.display_name or draft["display_name"]
        description = opts.description or draft["description"]
        family = opts.family or draft["family"]
        tags = opts.tags or draft["tags"]
        if display:
            meta["displayName"] = display[:128]
        if description:
            meta["description"] = description[:2048]
        if opts.homepage:
            meta["homepage"] = opts.homepage
        if opts.license:
            meta["license"] = opts.license
        if family:
            meta["family"] = _id_slug(family)
        if tags:
            meta["tags"] = list(dict.fromkeys(_id_slug(t) for t in tags if _id_slug(t)))
        if hf:
            meta["source"] = {"hf": hf}
            if opts.hf_revision:
                meta["source"]["revision"] = opts.hf_revision
        else:
            # Each site finds the weights from this id, so it is asked for,
            # never read off our own weights path.
            suggestion = next(
                (g for g in (guess_hf(s.config.model_path) for s in sources) if g), ""
            )
            errors.append(
                "source.hf: the model is new to the catalog, and every site finds its"
                " weights by its Hugging Face repo id: give it"
                + (f" (the weights path suggests {suggestion})" if suggestion else "")
            )

    tuning = _tuning(sources, exported, opts, warnings)
    if tuning:
        recorded = [t for t in meta.get("tuning") or [] if t not in tuning]
        meta["tuning"] = recorded + tuning
    made = _origins(sources, exported)
    # A version published already, exported unchanged, keeps the origin it was
    # recorded with: what made that revision, not a later measurement of it.
    recorded = {o.get("variant") for o in meta.get("origins") or []}
    unchanged = {f"{v.id}@{v.version}" for v in exported if v.status == "unchanged"}
    made = [o for o in made if not (o["variant"] in unchanged and o["variant"] in recorded)]
    if made:
        # One origin per variant version: this export's replaces a recorded one.
        ours = {o["variant"] for o in made}
        kept = [o for o in meta.get("origins") or [] if o.get("variant") not in ours]
        meta["origins"] = kept + made
    named = re.compile(r"(^|-)optimi[sz]ed(-|$)")
    covered = {str(t.get("optimized", "")).split("@")[0] for t in meta.get("tuning") or []}

    ids = {v.id for v in exported} | set(existing.variants if existing else {})
    published_default = str(meta.get("defaultVariant") or "") if existing else ""
    default = (
        opts.default_variant
        or meta.get("defaultVariant")
        or next((v.id for v in exported if v.role == "optimized"), "")
    )
    if default and published_default and default != published_default and default not in covered:
        # The default is what a deploy of the model gets: only a measured
        # gain over a baseline, with its report, takes it from the published one.
        errors.append(
            f"default variant {default!r}: no tuning result names it, so it does not replace"
            f" the published default {published_default!r}; leave the default as it is, or"
            " publish it as an optimized variant with its baseline and report"
        )
        default = published_default
    if default:
        if default not in ids:
            errors.append(f"default variant {default!r} is not a variant of {name}")
        meta["defaultVariant"] = default

    for v in exported:
        # An optimized variant was already warned about by _tuning.
        if named.search(v.id) and v.id not in covered and v.role != "optimized":
            warnings.append(
                f"{v.id}: the id says optimized; the catalog will want its tuning result"
            )
    if "source" in meta:
        errors += [f"metadata: {e}" for e in validate(meta, "metadata.v2")]
    # Key order as the catalog's own files have it.
    order = (
        "apiVersion",
        "name",
        "displayName",
        "description",
        "homepage",
        "license",
        "family",
        "series",
        "quantization",
        "tags",
        "deprecated",
        "defaultVariant",
        "origins",
        "tuning",
        "source",
    )
    return {k: meta[k] for k in order if k in meta} | {
        k: v for k, v in meta.items() if k not in order
    }, suggestion


def _tuning(
    sources: list[VariantSource],
    exported: list[ExportedVariant],
    opts: CatalogOptions,
    warnings: list[str],
) -> list[dict[str, Any]]:
    """One entry per optimized variant: what it gained over the baseline
    exported with it, on the benchmark and on each workload, the measure that
    is of, and the report when one was saved. Without a baseline there is no
    entry, and the variant says why (ExportedVariant.tuning): the catalog's own
    check asks for one before the pull request passes."""
    pairs = list(zip(exported, sources, strict=True))
    base = next(((v, s) for v, s in pairs if v.role == "baseline"), None)
    out = []
    for v, src in pairs:
        if v.role != "optimized":
            continue
        if base is None:
            v.tuning = "no_baseline"
            continue
        gain = gain_pct(src, base[1])
        v.uplift = round_pct(gain) if gain is not None else None
        v.tuning = "recorded" if opts.report_file else "no_report"
        entry: dict[str, Any] = {
            "baseline": f"{base[0].id}@{base[0].version}",
            "optimized": f"{v.id}@{v.version}",
        }
        if v.uplift is not None:
            entry["uplift"] = v.uplift
            metric = str((src.evidence or {}).get("metric") or "")
            if CATALOG_METRIC.fullmatch(metric):
                entry["metric"] = metric
        workloads: list[dict[str, Any]] = []
        for sc in (src.evidence or {}).get("scenarios") or []:
            label = str(sc.get("label") or sc.get("key") or "")[:64]
            if label and sc.get("pct") is not None and label not in {w["name"] for w in workloads}:
                workloads.append({"name": label, "uplift": round_pct(float(sc["pct"]))})
        if workloads:
            entry["workloads"] = workloads
        if opts.report_file:
            entry["report"] = opts.report_file
        out.append(entry)
    return out


# The measures a catalog tuning entry may name as its metric: those an uplift
# reads naturally for (model-catalog's metadata.v2 schema, $defs.metric).
CATALOG_METRIC = re.compile(
    r"(?:(?:output|input|uncached_input|cached_input|total)_tpm(?:_per_gpu)?|request_rate"
    r"|(?:request_output_tps|request_prefill_tps|ttft_ms|itl_ms|tpot_ms)(?:@(?:mean|p50|p90|p99))?)"
)


def rewrite_url(url: str, rules: list[dict[str, str]]) -> str:
    """`url` with the first matching rule's `from` prefix replaced by its `to`
    (Settings → catalog link rules); unchanged when no rule matches. The
    catalog is read outside this platform, where its own addresses may not
    resolve, so links are published at the address the public uses."""
    for rule in rules:
        prefix = rule.get("from") or ""
        if prefix and url.startswith(prefix):
            return (rule.get("to") or "") + url[len(prefix):]
    return url


def rewrite_origin_urls(sources: list[VariantSource], rules: list[dict[str, str]]) -> list[str]:
    """Apply the link rules to each source's origin link, in place; one line
    per link changed, for the export's details."""
    changed = []
    for src in sources:
        url = (src.made or {}).get("url")
        if not url:
            continue
        public = rewrite_url(url, rules)
        if public != url:
            src.made = {**src.made, "url": public}
            changed.append(f"origin link {url} published as {public}")
    return changed


def _origins(sources: list[VariantSource], exported: list[ExportedVariant]) -> list[dict[str, Any]]:
    """metadata.yaml's origins: where each exported variant version came from,
    when the source says (VariantSource.made). A tuned one names the baseline
    exported with it as what it was made from, and a measured one the platform
    and run that measured it (`source`, once the catalog's schema has it)."""
    pairs = list(zip(exported, sources, strict=True))
    base = next((v for v, _ in pairs if v.role == "baseline"), None)
    out = []
    for v, src in pairs:
        made = src.made or {}
        if made.get("tool") not in ("manual", "baseline-hub", "autotune"):
            continue
        entry: dict[str, Any] = {"variant": f"{v.id}@{v.version}", "tool": made["tool"]}
        for key in ("by", "url"):
            if made.get(key):
                entry[key] = str(made[key])[:64] if key == "by" else str(made[key])
        if made["tool"] == "autotune" and made.get("policy"):
            entry["policy"] = made["policy"]
        if v.role == "optimized" and base is not None and base is not v:
            entry["from"] = f"{base.id}@{base.version}"
        run = src.origin.get("run_id")
        if made.get("platform") and run and origin_takes_source():
            # The measurement behind this version, for a tool to trace it back.
            entry["source"] = {"platform": str(made["platform"]), "run": str(run)}
        out.append(entry)
    return out


def origin_takes_source() -> bool:
    """Whether the catalog's schema (our copy of it) has an origin's `source`:
    until it does, writing one would fail the catalog's validation."""
    origin = (schema("metadata.v2").get("$defs") or {}).get("origin") or {}
    return "source" in (origin.get("properties") or {})


def round_pct(pct: float) -> float:
    """Half up to one decimal, as pct_text prints it."""
    rounded = math.floor(abs(pct) * 10 + 0.5 + 1e-6) / 10
    return rounded if pct >= 0 else -rounded


def bump_minor(version: str) -> str:
    major, minor, _ = _version_tuple(version)
    return f"{major}.{minor + 1}.0"


def pct_text(pct: float) -> str:
    """A change rounded the way the perf report prints it (frontend/src/report/
    data.ts pctText: half up to one decimal), so an entry and its report never
    differ in the last digit -- 119.85 is +119.9%, where Python's own float
    formatting gives +119.8%."""
    rounded = math.floor(abs(pct) * 10 + 0.5 + 1e-6) / 10
    sign = "" if rounded == 0 else "+" if pct > 0 else "-"
    return f"{sign}{rounded:.1f}%"


def judge(vid: str, src: VariantSource) -> list[str]:
    """What a reviewer must see before this variant is published as better than
    the baseline: a scenario it does not win, answer quality it loses, or a
    comparison the platform itself calls not comparable."""
    ev = src.evidence or {}
    out = []
    for reason in ev.get("not_comparable") or []:
        out.append(f"{vid}: the baseline and this config are not comparable -- {reason}")
    if src.role != "optimized":
        return out
    for sc in ev.get("scenarios") or []:
        pct = sc.get("pct")
        if pct is not None and pct <= 0:
            out.append(
                f"{vid}: does NOT beat the baseline on {sc['label']} "
                f"({pct_text(pct)} normalized throughput within the SLO)"
            )
    for q in ev.get("quality") or []:
        points = (q["attempt"] - q["baseline"]) * 100
        if points < 0:
            out.append(
                f"{vid}: answer quality drops on {q['name']}: "
                f"{q['baseline']:.2%} -> {q['attempt']:.2%} ({points:+.2f} points)"
            )
    return out


def _version_tuple(v: str) -> tuple[int, int, int]:
    m = VERSION_RE.match(v or "")
    if not m:
        return (0, 0, 0)
    major, minor, patch = (int(x) for x in v.split("-", 1)[0].split("."))
    return (major, minor, patch)


HEADER = "# Serving configs measured, and where marked tuned, by LLM AutoTune.\n"


def provenance(sources: list[VariantSource]) -> list[str]:
    """One line per variant: which campaign and run measured it and what it
    scored. For the pull request description -- never the file."""
    lines = []
    for src in sources:
        origin = src.origin or {}
        ev = src.evidence or {}
        who = src.label or src.role or src.config.engine
        refs = ", ".join(
            f"{k.replace('_id', '')} {origin[k]}"
            for k in ("campaign_id", "run_id")
            if origin.get(k)
        )
        metric = (
            f"; {ev['metric']}={_fmt_metric(ev['value'])}"
            if ev.get("metric") and ev.get("value") is not None
            else ""
        )
        extra = "".join(
            f"; {k}={ev[k]}" for k in ("benchmark", "dataset_build", "stage") if ev.get(k)
        )
        load = f"; loaded in {src.load_seconds / 60:.0f} min" if src.load_seconds else ""
        lines.append(f"{who}: {refs or 'no run on record'}{metric}{extra}{load}")
    return lines


def suggest_metadata(sources: list[VariantSource], model_label: str) -> dict[str, Any]:
    """A first draft of metadata.yaml's cosmetic fields, from what the platform
    knows: the model's name and the configs being published. Every field is
    only a default — the caller's value always wins — and nothing is invented
    that the configs do not show (a reasoning tag needs a reasoning parser)."""
    label = (model_label or "").strip()
    lowered = label.lower()
    family_match = re.match(r"[a-z]+", lowered)
    family = family_match.group(0) if family_match else ""

    tags = ["chat"]
    if re.search(r"(?<![a-z0-9])a\d+(\.\d+)?b(?![a-z0-9])", lowered) or "moe" in lowered:
        tags.append("moe")
    args_all = [s.config.engine_args or {} for s in sources]
    if any(a.get("reasoning_parser") for a in args_all):
        tags.append("reasoning")
    if any(a.get("tool_call_parser") for a in args_all):
        tags.append("tool-use")
    if re.search(r"(?<![a-z])(vl|vision)(?![a-z])", lowered):
        tags.append("vision")
    if any(source_nodes(s) > 1 for s in sources):
        tags.append("multi-node")
    if any(a.get("speculative_algorithm") for a in args_all):
        tags.append("speculative-decoding")
    for quant in ("fp8", "fp4"):
        if any(quant in str(a.get("quantization") or "") for a in args_all):
            tags.append(quant)

    # Metadata is shared by every version, so it describes the model and the
    # hardware it runs on -- never "2 variants: ...", which the next version
    # would make wrong.
    cards = []
    for src in sources:
        cfg = src.config
        noun = "GPU" if cfg.cards == 1 else "GPUs"
        where = f"{cfg.cards} {cfg.gpu_type} {noun}" if cfg.gpu_type else f"{cfg.cards} {noun}"
        nodes = source_nodes(src)
        if nodes > 1:
            where = f"{nodes} nodes of {cfg.cards // nodes} {cfg.gpu_type or ''} GPUs"
        if where not in cards:
            cards.append(where)
    feats = []
    for src in sources:
        for f in features(src.config.engine_args):
            if f not in feats:
                feats.append(f)
    served = next(
        (src.config.served_model_name for src in sources if src.config.served_model_name), ""
    )
    parts = [
        f"{label or 'This model'} on {' or '.join(cards)}"
        + (f', served as "{served}"' if served and served != label else "")
        + "."
    ]
    if feats:
        parts.append("Configs use " + ", ".join(feats) + ".")
    if any(source_nodes(src) > 1 for src in sources):
        parts.append(
            "Does not fit on one node: a LeaderWorkerSet group, which needs the LWS"
            " controller and RDMA (rdma-shared-dev-plugin)."
        )
    return {
        "display_name": label,
        "description": " ".join(parts),
        "family": family,
        "tags": tags,
    }


# -- serialization and validation ---------------------------------------------


class _Dumper(yaml.SafeDumper):
    """Block style with sequences indented under their key, the way the
    catalog's hand-written entries are."""

    def increase_indent(self, flow: bool = False, indentless: bool = False):
        return super().increase_indent(flow, False)


def _str(dumper: yaml.SafeDumper, value: str) -> yaml.ScalarNode:
    """A multi-line string (a commandOverride script) as a literal block, the
    way a person writes it, not one quoted line of \\n escapes. PyYAML still
    quotes one it cannot write as a block (trailing spaces on a line)."""
    style = "|" if "\n" in value else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _str)

_TOP_KEY = re.compile(r"^([A-Za-z_][\w.-]*):(\s|$)")


def edit_top_level(text: str, document: dict[str, Any]) -> str | None:
    """`text` (a published file) changed into `document` key by key: a
    top-level key whose value differs is rewritten, a new one inserted after
    the key it follows in `document`, a dropped one removed, and every other
    line -- comments, wrapping, quoting -- left as the author wrote it. None
    when the text cannot be split that way or the result would not read back
    as `document`."""
    try:
        old = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(old, dict):
        return None
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    keys = [(i, m.group(1)) for i, line in enumerate(lines) if (m := _TOP_KEY.match(line))]
    if [k for _, k in keys] != list(old):
        return None
    # Each key's span: its own lines, from the key line to the next key's
    # leading comments, which stay with that next key.
    spans: dict[str, tuple[int, int]] = {}
    for n, (start, key) in enumerate(keys):
        end = keys[n + 1][0] if n + 1 < len(keys) else len(lines)
        while end > start + 1 and lines[end - 1].startswith("#"):
            end -= 1
        spans[key] = (start, end)
    chunks: dict[str, list[str]] = {k: lines[s:e] for k, (s, e) in spans.items()}
    for key in old:
        if key not in document:
            chunks[key] = []
        elif document[key] != old[key]:
            chunks[key] = dump({key: document[key]}).splitlines(keepends=True)
    inserted: dict[str, list[str]] = {}
    after = ""
    for key in document:
        if key in old:
            after = key
        else:
            inserted.setdefault(after, []).extend(dump({key: document[key]}).splitlines(True))
    out = lines[: keys[0][0]] if keys else list(lines)
    out += inserted.get("", [])
    for n, (_, key) in enumerate(keys):
        e = spans[key][1]
        out += chunks[key]
        out += inserted.get(key, [])
        # The next key's leading comments.
        nxt = keys[n + 1][0] if n + 1 < len(keys) else len(lines)
        out += lines[e:nxt]
    result = "".join(out)
    try:
        if yaml.safe_load(result) != document:
            return None
    except yaml.YAMLError:
        return None
    return result


def dump(document: dict[str, Any]) -> str:
    return yaml.dump(
        document,
        Dumper=_Dumper,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
        width=4096,
    )


_SCHEMAS: dict[str, dict[str, Any]] = {}


def schema(kind: str) -> dict[str, Any]:
    if kind not in _SCHEMAS:
        _SCHEMAS[kind] = json.loads((SCHEMA_DIR / f"{kind}.schema.json").read_text())
    return _SCHEMAS[kind]


def _registry():
    """Every vendored schema by its $id: the v2 schemas refer to each other."""
    from referencing import Registry, Resource

    docs = [json.loads(p.read_text()) for p in sorted(SCHEMA_DIR.glob("*.schema.json"))]
    return Registry().with_resources((d["$id"], Resource.from_contents(d)) for d in docs)


def validate(document: dict[str, Any], kind: str) -> list[str]:
    """Schema errors (kind: variant | metadata.v2), as `path: message` lines.
    Empty means it validates."""
    from jsonschema import Draft202012Validator

    validator = Draft202012Validator(schema(kind), registry=_registry())
    out = []
    for error in sorted(validator.iter_errors(document), key=lambda e: list(e.absolute_path)):
        where = "/".join(str(p) for p in error.absolute_path) or "(root)"
        out.append(f"{where}: {error.message}")
    return out


def variant_problems(variant: dict[str, Any], *, with_measured_route: bool = False) -> list[str]:
    """The rules model-catalog's validator adds on top of the schema for one
    variant file, plus the layer ownership swiss enforces when it loads one."""
    out = []
    values = variant.get("values") or {}
    requires = variant.get("requires") or {}
    lws = values.get("lws") or {}
    if lws.get("enabled") and lws.get("size") != requires.get("nodes"):
        out.append(
            f"values.lws.size {lws.get('size')} is not requires.nodes {requires.get('nodes')}"
        )
    chart = (variant.get("chart") or {}).get("name")
    if chart and chart != variant.get("engine"):
        out.append(f"chart.name {chart} is not its engine, {variant.get('engine')}")
    topology = requires.get("topology")
    if topology in ("lws", "pd") and (values.get(topology) or {}).get("enabled") is not True:
        out.append(f"requires.topology {topology} needs values.{topology}.enabled: true")
    foreign = _FOREIGN_VALUE_KEYS & set(values)
    if with_measured_route:
        foreign -= {"modelRoute"}
    if foreign:
        out.append(f"values writes site/deploy-owned keys: {', '.join(sorted(foreign))}")
    model = values.get("model") or {}
    for key in ("localPath", "gpus"):
        if key in model:
            out.append(f"values.model.{key} is not the catalog's to set")
    for arg in unmounted_paths(variant):
        out.append(
            f"{arg} reads a path no mount provides (weights at "
            f"{model.get('mountPath') or CHART_MODEL_MOUNT}); the engine would not find it"
        )
    return out


def unmounted_paths(variant: dict[str, Any]) -> list[str]:
    """extraArgs whose absolute path lies under neither the weights mount (the
    chart's default when the entry pins none) nor one of the entry's volumes --
    the flag names a file that will not exist in the container."""
    values = variant.get("values") or {}
    mounts = [((values.get("model") or {}).get("mountPath")) or CHART_MODEL_MOUNT]
    mounts += [str(m.get("mountPath") or "") for m in values.get("volumeMounts") or []]
    roots = [m.rstrip("/") for m in mounts if m]
    out = []
    for arg in values.get("extraArgs") or []:
        _, eq, value = str(arg).partition("=")
        if (
            eq
            and value.startswith("/")
            and not any(value == r or value.startswith(r + "/") for r in roots)
        ):
            out.append(str(arg))
    return out
