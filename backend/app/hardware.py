"""Use one accelerator identity for discovery, recipes, baselines and run snapshots."""

import hashlib
import re
from functools import cache
from pathlib import Path

import yaml

from app.core.accelerators import TAGS, builtin_card, product_key
from app.core.config import get_settings

GPU_TYPES = tuple(TAGS)
_RAW = "RAW:"


def _raw_type(key: str) -> str:
    # Keep unseen products distinct even in the existing VARCHAR(64) columns.
    # Only discovery mints these keys. Forms must send the explicit identity.
    if not key or key in {"UNKNOWN", "NONE", "N/A", "MIXED", "ANY"}:
        return ""
    if len(key) > 60 or not re.fullmatch(r"[A-Z0-9][A-Z0-9.+-]*", key):
        slug = re.sub(r"[^A-Z0-9.+]+", "-", key).strip("-.+")[:39].rstrip("-") or "GPU"
        key = f"{slug}-{hashlib.sha256(key.encode()).hexdigest()[:20].upper()}"
    return _RAW + key


def _aliases(entries: list[tuple[str, str]]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for source, target in entries:
        if not (isinstance(source, str) and isinstance(target, str)):
            raise ValueError("GPU aliases must map product strings to card names")
        key = product_key(source)
        card = builtin_card(product_key(target))
        if target.startswith(_RAW) and target == _raw_type(product_key(target[len(_RAW):])):
            card = target
        if not key or key.startswith(_RAW) or not card:
            raise ValueError(f"invalid GPU alias {source!r} or unknown target {target!r}")
        # Preserve stored canonical identities, even across a configuration change.
        if (key in TAGS and key != card) or aliases.setdefault(key, card) != card:
            raise ValueError(f"conflicting GPU alias {source!r}")
    return aliases


@cache
def gpu_aliases() -> dict[str, str]:
    settings = get_settings()
    entries = list(settings.gpu_aliases.items())
    if settings.gpu_aliases_file:
        # compose() preserves duplicate keys so conflicting entries cannot silently win.
        root = yaml.compose(Path(settings.gpu_aliases_file).read_text(), Loader=yaml.SafeLoader)
        if not isinstance(root, yaml.MappingNode) or any(
            not isinstance(item, yaml.ScalarNode) for pair in root.value for item in pair
        ):
            raise ValueError("GPU aliases file must be a mapping of products to card names")
        entries.extend((key.value, value.value) for key, value in root.value)
    return _aliases(entries)


def normalize_gpu_type(raw: str) -> str:
    """Resolve a product or snapshot. Only an absent identity yields the empty string."""
    key = product_key(raw or "")
    if key.startswith(_RAW):
        return _raw_type(key[len(_RAW):])
    return gpu_aliases().get(key) or builtin_card(key) or _raw_type(key)


def hardware_tags(gpu_type: str) -> frozenset[str]:
    """Missing metadata never prevents exact product matching."""
    return TAGS.get(normalize_gpu_type(gpu_type), frozenset())


def is_known_gpu_type(value: str) -> bool:
    return value in TAGS


def coerce_gpu_type(raw: str) -> str:
    """Reject free-form typos while accepting discovered identities and explicit Any."""
    if not raw or not raw.strip():
        return ""
    canonical = normalize_gpu_type(raw)
    if not canonical or (
        canonical.startswith(_RAW) and raw != canonical and product_key(raw) not in gpu_aliases()
    ):
        raise ValueError(f"unknown GPU type {raw!r}; select a discovered card or a built-in type")
    return canonical


_HOSTNAME_LABEL = "kubernetes.io/hostname"


def is_node_pool(machine) -> bool:
    """A k8s machine whose selector does not pin one node by hostname: a GPU
    type label, or no selector at all. Its runs go wherever the scheduler finds
    room among the matching nodes, so a session takes a share of it rather than
    the whole of it. Takes a Machine row or a MachineInfo."""
    if (getattr(machine, "driver", "") or "") != "k8s":
        return False
    selector = getattr(machine, "node_selector", "") or ""
    return not any(
        pair.split("=", 1)[0].strip() == _HOSTNAME_LABEL for pair in selector.split(",")
    )


def record_capacity(machine, probe: dict) -> bool:
    """Write a capacity probe onto a machine row; True if it said anything.
    A probe that matched no nodes leaves the row alone: that is a selector
    mistake, not a reason to zero what was there. One read from the namespace
    quota (no node access) says the card count and what is free, nothing more."""
    from datetime import UTC, datetime

    if not (probe.get("supported") and (probe.get("node_count") or probe.get("quota"))):
        return False
    machine.gpu_count = probe.get("gpu_count", machine.gpu_count)
    if "gpu_type" in probe and not probe.get("quota"):
        machine.gpu_type = probe["gpu_type"]
    machine.node_count = int(probe.get("node_count") or 0)
    machine.node_gpu_max = int(probe.get("node_gpu_max") or 0)
    machine.gpu_free = probe.get("gpu_free")
    machine.capacity_checked_at = datetime.now(UTC)
    return True
