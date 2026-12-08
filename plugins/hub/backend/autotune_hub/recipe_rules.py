"""Recipe rules: what a Hub recipe may not say, kept in the database and
edited from the Hub's Recipe rules tab.

A rule names one chart value by its dotted path under the recipe's `values`
(`hostNetwork`, `securityContext.privileged`, `lifecycle.preStop.enabled`),
and matches when that value equals the rule's (`match: equals`) or is set at
all (`match: present`). `topologies` narrows a rule to recipes of those shapes
— single-node, lws, pd, as the catalog's `requires.topology` names them —
and is empty for any shape.

A `block` rule refuses: a Hub entry is answered 422 with the rule's reason,
and a catalog export that would write the variant is invalid (it can be
neither published nor archived). A `warn` rule lets it through and says why
someone should look.

The same rules are read in two places with one evaluator:

- every recipe entry — a submit, its preflight, a resubmit, a TuningAgent
  result — through `tracks._read_entry` and `submissions` (the recipe's own
  values and topology);
- every new or updated variant of a catalog export, through the platform's
  `catalog_export_check` hook (the variant's values and requires.topology).

A value compares the way the chart reads it: true, "true" and "True" are the
same; so are 1 and "1". The starter rules are seeded by migration hub_008 and
are ordinary rows after that.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from app.plugin_api import ExportFindings
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from autotune_hub.models import RecipeRule

MATCHES = ("equals", "present")
SEVERITIES = ("block", "warn")
TOPOLOGIES = ("single-node", "lws", "pd")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
PATH_RE = re.compile(r"^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$")


class RuleError(ValueError):
    """A rule that cannot be saved as written."""


@dataclass(frozen=True)
class Rule:
    name: str
    path: str
    match: str = "equals"
    value: Any = None
    topologies: tuple[str, ...] = ()
    severity: str = "block"
    reason: str = ""
    enabled: bool = True

    @classmethod
    def of(cls, row: RecipeRule) -> Rule:
        return cls(
            name=row.name, path=row.path, match=row.match, value=row.value,
            topologies=tuple(row.topologies or ()), severity=row.severity,
            reason=row.reason or "", enabled=bool(row.enabled),
        )


@dataclass
class Findings:
    """What the rules found on one recipe: messages to refuse with, and to
    show."""

    blocked: list[str] = field(default_factory=list)
    warned: list[str] = field(default_factory=list)


# The rules the Hub starts with (migration hub_008). Each came from a review
# of a published variant: host networking and privileged mode on single-node
# Ascend recipes, which collide on the node's port and, on a node shared with
# another tenant, open every card on it.
SEED: tuple[Rule, ...] = (
    Rule(
        name="host-network-single-node",
        path="hostNetwork", value=True, topologies=("single-node",),
        reason="a single-node recipe has no use for the host network, and with it two "
               "pods on one node bind the same port; the platform reaches the engine "
               "through its Service. Remove hostNetwork",
    ),
    Rule(
        name="host-net-dns-single-node",
        path="dnsPolicy", value="ClusterFirstWithHostNet", topologies=("single-node",),
        reason="ClusterFirstWithHostNet only belongs with hostNetwork, which a "
               "single-node recipe does not use. Remove dnsPolicy",
    ),
    Rule(
        name="privileged-single-node",
        path="securityContext.privileged", value=True, topologies=("single-node",),
        reason="a privileged pod sees every card on its node, not the ones it was "
               "given; on a node shared with another workload the engine opens cards "
               "that are not its own. Remove securityContext.privileged",
    ),
    Rule(
        name="prestop-drain-off",
        path="lifecycle.preStop.enabled", value=False,
        reason="without the preStop drain, requests still running when the pod is "
               "stopped are cut off. Leave lifecycle.preStop to the chart",
    ),
    Rule(
        name="hang-watcher-off",
        path="hangWatcher.enabled", value=False, severity="warn",
        reason="the hang watcher is off, so a hung engine is only caught by its own "
               "liveness probe. Fine where its image cannot be pulled; otherwise "
               "leave it on",
    ),
)


def seed_rows() -> list[dict[str, Any]]:
    return [
        {"name": r.name, "path": r.path, "match": r.match, "value": r.value,
         "topologies": list(r.topologies), "severity": r.severity, "reason": r.reason,
         "enabled": r.enabled}
        for r in SEED
    ]


def check_rule(rule: Rule) -> Rule:
    """The rule if it can be saved, else RuleError saying why."""
    if not NAME_RE.match(rule.name):
        raise RuleError("a rule's name is lowercase letters, digits and dashes, "
                        "up to 63 characters")
    if not PATH_RE.match(rule.path):
        raise RuleError(f"path {rule.path!r}: dotted chart value keys under values, "
                        "e.g. securityContext.privileged")
    if rule.match not in MATCHES:
        raise RuleError(f"match is one of {', '.join(MATCHES)}")
    if rule.severity not in SEVERITIES:
        raise RuleError(f"severity is one of {', '.join(SEVERITIES)}")
    unknown = [t for t in rule.topologies if t not in TOPOLOGIES]
    if unknown:
        raise RuleError(f"topology {', '.join(unknown)}: one of {', '.join(TOPOLOGIES)}")
    if rule.match == "equals" and (rule.value is None or isinstance(rule.value, (dict, list))):
        raise RuleError("an equals rule needs one value to compare with (true, a number "
                        "or a string)")
    if not rule.reason.strip():
        raise RuleError("a rule needs a reason: it is what the submitter reads")
    return rule


_MISSING = object()


def _lookup(values: dict[str, Any], path: str) -> Any:
    node: Any = values
    for key in path.split("."):
        if not isinstance(node, dict) or key not in node:
            return _MISSING
        node = node[key]
    return node


def _norm(value: Any) -> str:
    """A scalar as the chart would read it, for comparing."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip().lower()


def matches(rule: Rule, values: dict[str, Any], topology: str) -> Any:
    """The value the rule found, or _MISSING when it does not apply."""
    if not rule.enabled or (rule.topologies and topology not in rule.topologies):
        return _MISSING
    found = _lookup(values or {}, rule.path)
    if found is _MISSING or found is None:
        return _MISSING
    if rule.match == "present":
        return found
    if isinstance(found, (dict, list)):
        return _MISSING
    return found if _norm(found) == _norm(rule.value) else _MISSING


def _shown(value: Any) -> str:
    return _norm(value) if isinstance(value, bool) else str(value)


def evaluate(rules: list[Rule], values: dict[str, Any], topology: str) -> Findings:
    """What these rules say about a recipe with these values and this shape."""
    out = Findings()
    for rule in rules:
        found = matches(rule, values, topology)
        if found is _MISSING:
            continue
        said = f"{rule.path}: {_shown(found)} — {rule.reason} (rule {rule.name})"
        (out.blocked if rule.severity == "block" else out.warned).append(said)
    return out


def _query():
    return select(RecipeRule).where(RecipeRule.enabled.is_(True)).order_by(RecipeRule.name)


async def load(session: AsyncSession) -> list[Rule]:
    return [Rule.of(r) for r in (await session.execute(_query())).scalars()]


def load_sync(session: Session) -> list[Rule]:
    return [Rule.of(r) for r in session.execute(_query()).scalars()]


def recipe_findings(rules: list[Rule], recipe: Any) -> Findings:
    """The rules on a recipe (app.control.recipe.Recipe)."""
    return evaluate(rules, recipe.values, recipe.topology)


def catalog_export_check(session: Session, variants: list[dict[str, Any]]) -> ExportFindings:
    """The platform's catalog_export_check hook: every variant an export
    would write, against the same rules a Hub entry meets."""
    rules = load_sync(session)
    found = ExportFindings()
    for doc in variants:
        topology = str((doc.get("requires") or {}).get("topology") or "single-node")
        said = evaluate(rules, doc.get("values") or {}, topology)
        vid = doc.get("id") or "a variant"
        found.errors += [f"{vid}: {m}" for m in said.blocked]
        found.warnings += [f"{vid}: {m}" for m in said.warned]
    return found


async def enforce(session: AsyncSession, recipe: Any) -> list[str]:
    """A recipe entry against the rules: 422 with every blocking rule it
    breaks, else what the warning rules say about it."""
    said = recipe_findings(await load(session), recipe)
    if said.blocked:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "recipe: " + "; ".join(said.blocked)
        )
    return said.warned
