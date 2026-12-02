"""Labels and annotations a cluster puts on every engine pod.

Some schedulers pick where a pod goes from keys on the pod itself (a HAMi
resource pool reads `hami.io/resource-pool`), so a cluster can name keys its
engine pods carry. They are written as "key=value" pairs, one per line or
comma-separated, like a node selector.
"""

from __future__ import annotations

import re

# A qualified name: an optional DNS-subdomain prefix and "/", then a name of at
# most 63 characters (what Kubernetes accepts as a label or annotation key).
_NAME = re.compile(r"^[A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?$")
_PREFIX = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$")
_LABEL_VALUE = re.compile(r"^([A-Za-z0-9]([-A-Za-z0-9_.]{0,61}[A-Za-z0-9])?)?$")
# Keys AutoTune sets itself, which a cluster's keys must not replace.
_OWN_PREFIXES = ("autotune.modelsphere.dev/", "tuning.modelsphere.dev/")


def _key_problem(key: str) -> str:
    prefix, _, name = key.rpartition("/")
    if prefix and (len(prefix) > 253 or not _PREFIX.match(prefix)):
        return f"{key!r}: the part before '/' must be a DNS subdomain"
    if not _NAME.match(name):
        return (f"{key!r}: a key name is at most 63 letters, digits, '-', '_' or '.',"
                " starting and ending with a letter or digit")
    if key.startswith(_OWN_PREFIXES):
        return f"{key!r}: AutoTune sets the keys under {key.split('/')[0]}/ itself"
    return ""


def parse_pod_keys(raw: str, *, labels: bool) -> dict[str, str]:
    """`raw` as a dict. Raises ValueError naming every entry Kubernetes would
    refuse (label values are limited to 63 name characters; an annotation's
    value is free text)."""
    out: dict[str, str] = {}
    problems: list[str] = []
    for entry in re.split(r"[,\n]", raw or ""):
        entry = entry.strip()
        if not entry:
            continue
        if "=" not in entry:
            problems.append(f"{entry!r}: write key=value")
            continue
        key, value = (part.strip() for part in entry.split("=", 1))
        if problem := _key_problem(key):
            problems.append(problem)
            continue
        if labels and not _LABEL_VALUE.match(value):
            problems.append(f"{key}={value!r}: a label value is at most 63 letters, digits,"
                            " '-', '_' or '.', starting and ending with a letter or digit")
            continue
        if key in out and out[key] != value:
            problems.append(f"{key}: given twice")
            continue
        out[key] = value
    if problems:
        raise ValueError("; ".join(problems))
    return out


def normalize_pod_keys(raw: str, *, labels: bool) -> str:
    """`raw` checked and written back one pair per line, as it is stored."""
    return "\n".join(f"{k}={v}" for k, v in parse_pod_keys(raw, labels=labels).items())
