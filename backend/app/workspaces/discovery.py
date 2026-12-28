"""What Setup starts from (plan P4): the models the platform knows, the
production replicas serving one, and the machines and pools a grant's cards
can come from.

A replica is what the gateway's request log shows a model being forwarded to
(VictoriaLogs today, read through LLMBench's dataset service). Its id carries
the model and the address, so every later step (a dataset sampled from it, a
config imported from it) names it without a table of replicas to keep in
step with the log.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control.orchestrator import allocations as alloc_book
from app.core import platform_settings
from app.db.models import (
    TERMINAL_RUN_STATES,
    ConfigRecord,
    Node,
    NodeState,
    Pool,
    Run,
    RunNode,
    Target,
    TargetRevision,
)

SOURCE = "victorialogs"


class DiscoveryError(ValueError):
    """The log store could not be read; `code` says why."""

    def __init__(self, message: str, code: str = "log_store_unavailable"):
        super().__init__(message)
        self.code = code


# -- replicas ----------------------------------------------------------------------


@dataclass(frozen=True)
class EndpointRef:
    model: str  # the name the gateway logs (the served name)
    address: str  # host:port the gateway forwards to

    @property
    def id(self) -> str:
        raw = f"{self.model}|{self.address}".encode()
        return "ep_" + base64.b32encode(raw).decode().rstrip("=").lower()


def endpoint_ref(endpoint_id: str) -> EndpointRef:
    """The replica an endpoint id names; ValueError when it names none."""
    if not endpoint_id.startswith("ep_"):
        raise ValueError(f"{endpoint_id!r} is not an endpoint id (ep_…)")
    body = endpoint_id[3:].upper()
    try:
        raw = base64.b32decode(body + "=" * (-len(body) % 8)).decode()
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"{endpoint_id!r} is not an endpoint id") from exc
    model, sep, address = raw.partition("|")
    if not sep or not model or not address:
        raise ValueError(f"{endpoint_id!r} is not an endpoint id")
    return EndpointRef(model, address)


def served_names(session: Session, model: str) -> list[str]:
    """The names a model is served under: the targets' served names for an HF
    id, and the name itself (a gateway may log either)."""
    names = [model]
    for doc in session.scalars(select(TargetRevision.document)):
        m = (doc or {}).get("model") or {}
        if m.get("hf_id") == model and m.get("served_name") and m["served_name"] not in names:
            names.append(m["served_name"])
    return names


def _values(session: Session, field: str, models: list[str], hours: float) -> list[dict]:
    from app.datasets.profiles import DatasetProfileClient

    url = platform_settings.resolve_sync(session).victorialogs_url
    if not url:
        raise DiscoveryError("no log store is set (Settings → External platforms)",
                             code="not_configured")
    try:
        result = DatasetProfileClient().values({
            "source_type": SOURCE, "source_url": url, "field": field,
            "models": models, "hours": hours,
        })
    except Exception as exc:  # LLMBench or the store down: said, not raised raw
        raise DiscoveryError(f"could not read the log store: {exc}") from exc
    if result.get("error"):
        raise DiscoveryError(f"the log store said: {result['error']}")
    return list(result.get("values") or [])


def endpoints(session: Session, model: str, *, hours: float = 24.0,
              loads: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """The replicas serving `model` (an HF id or a served name), busiest first.
    `loads` maps an endpoint id to the load reading of a dataset sampled from
    it; a replica nothing was sampled from reads `unclear`."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in served_names(session, model):
        for row in _values(session, "forwarded_to", [name], hours):
            ref = EndpointRef(name, str(row.get("value") or ""))
            if not ref.address or ref.id in seen:
                continue
            seen.add(ref.id)
            out.append({
                "id": ref.id, "model": model, "served_name": name, "address": ref.address,
                "source": SOURCE, "requests_24h": int(row.get("count") or 0),
                "load": (loads or {}).get(ref.id) or {"category": "unclear"},
            })
    out.sort(key=lambda e: -e["requests_24h"])
    return out


# -- models ------------------------------------------------------------------------


def models(session: Session) -> list[dict[str, Any]]:
    """The models the platform has records of (targets and configs), with the
    names they are served under and the checkpoints their targets allow."""
    found: dict[str, dict[str, Any]] = {}

    def entry(hf_id: str) -> dict[str, Any]:
        return found.setdefault(hf_id, {"hf_id": hf_id, "served_names": [], "checkpoints": [],
                                        "targets": []})

    latest = {t.id: t.latest_revision for t in session.scalars(select(Target))}
    for rev in session.scalars(select(TargetRevision)):
        if latest.get(rev.target_id) != rev.revision:
            continue
        m = (rev.document or {}).get("model") or {}
        if not m.get("hf_id"):
            continue
        e = entry(str(m["hf_id"]))
        if m.get("served_name") and m["served_name"] not in e["served_names"]:
            e["served_names"].append(m["served_name"])
        for c in (rev.document or {}).get("checkpoints") or []:
            if c not in e["checkpoints"]:
                e["checkpoints"].append(c)
        e["targets"].append(str(rev.target_id))
    for (name,) in session.execute(select(ConfigRecord.model).distinct()):
        if name:
            entry(str(name))
    return sorted(found.values(), key=lambda e: e["hf_id"].lower())


# -- machines and pools ------------------------------------------------------------


def _busy(session: Session) -> dict[int, int]:
    busy: dict[int, int] = {}
    for node in session.scalars(select(RunNode).join(Run, Run.id == RunNode.run_id).where(
        Run.status.not_in([s.value for s in TERMINAL_RUN_STATES])
    )):
        if node.node_id is not None:
            busy[node.node_id] = busy.get(node.node_id, 0) + len(node.gpu_indices or [])
    return busy


def _status(node: Node) -> str:
    if node.needs_attention:
        return "unreachable"
    if node.state == NodeState.AWAY.value:
        return "cordoned"
    return "ready"


def node_out(node: Node, busy: int, held: int) -> dict[str, Any]:
    total = int(node.gpu_count or 0)
    return {
        "id": node.name,
        "node_id": node.id,
        "pool_id": node.pool_id,
        "pool": node.pool.name if node.pool is not None else "",
        "cluster_id": node.cluster_id,
        "card_type": node.gpu_type or "",
        "cards_total": total,
        "cards_free": max(0, total - max(busy, held)),
        "status": _status(node),
        "images": [],
    }


machine_out = node_out


def nodes(session: Session, card_type: str = "") -> list[dict[str, Any]]:
    busy = _busy(session)
    out = []
    for n in session.scalars(select(Node).order_by(Node.name)):
        if card_type and (n.gpu_type or "").lower() != card_type.lower():
            continue
        out.append(node_out(n, busy.get(n.id, 0), len(alloc_book.taken_on(session, n))))
    return out


machines = nodes


def pools(session: Session, card_type: str = "") -> list[dict[str, Any]]:
    """Every Pool in the strict Cluster -> Pool -> Node hierarchy."""
    from app.control import pools as pool_book

    out = []
    for p in session.scalars(select(Pool).order_by(Pool.name)):
        if card_type and (p.gpu_type or "").lower() != card_type.lower():
            continue
        out.append(pool_book.pool_out(session, p))
    return out
