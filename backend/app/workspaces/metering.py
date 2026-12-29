"""Pin the model and USD rates of a new managed workspace, never its credentials."""

from __future__ import annotations

import math
from typing import Any

from sqlalchemy.orm import Session

from app.control.orchestrator.lifecycle import as_utc, now
from app.core import platform_settings as ps
from app.core.auth import managed_evaluation
from app.db.models import LlmEndpoint, Workspace, WorkspaceStatus


def managed_llm_snapshot(session: Session, endpoint: int | None) -> dict[str, Any]:
    """Resolve the hosting default once. A missing endpoint also stays missing."""
    if endpoint is None:
        endpoint = ps.agent_hosting_settings(session).get("llm_endpoint")
    row = session.get(LlmEndpoint, int(endpoint)) if endpoint is not None else None
    rates = None
    if row is not None and row.currency == "USD":
        candidate = {
            "input_price_per_1m": row.input_price_per_1m,
            "cached_input_price_per_1m": row.cached_input_price_per_1m,
            "output_price_per_1m": row.output_price_per_1m,
        }
        if candidate["cached_input_price_per_1m"] is None:
            candidate["cached_input_price_per_1m"] = candidate["input_price_per_1m"]
        if all(v is not None and math.isfinite(v) and v >= 0 for v in candidate.values()):
            rates = candidate
    return {
        "metered": True,
        "endpoint": int(endpoint) if endpoint is not None else None,
        "model": row.model if row else None,
        "rates_usd": rates,
    }


def snapshot(ws: Workspace) -> dict[str, Any] | None:
    """Only the scheduler creates managed workspaces. Never trust ordinary agent input."""
    llm = (ws.agent or {}).get("llm") or {}
    return llm if managed_evaluation(ws) and "rates_usd" in llm else None


def endpoint_for(
    session: Session, ws: Workspace, hosting: dict[str, Any] | None = None
) -> LlmEndpoint | None:
    """Resolve live transport credentials only for the pinned endpoint and model."""
    pinned = snapshot(ws)
    chosen = ((ws.agent or {}).get("llm") or {}).get("endpoint")
    if chosen is None and pinned is None:
        settings = ps.agent_hosting_settings(session) if hosting is None else hosting
        chosen = settings.get("llm_endpoint")
    if chosen is None:
        return None
    row = session.get(LlmEndpoint, int(chosen))
    if pinned and (not row or row.model != pinned["model"]):
        return None
    return row


# Reserved for the proxy on scheduler-created workspaces only. This is separate
# from the frozen agent specification and from the user's reason for stopping.
_SETTLEMENT = "_managed_llm_usage"


def public_annotations(ws: Workspace) -> dict[str, Any]:
    annotations = dict(ws.annotations or {})
    if managed_evaluation(ws):
        annotations.pop(_SETTLEMENT, None)
    return annotations


def begin_usage(ws: Workspace) -> bool:
    if snapshot(ws):
        if (ws.annotations or {}).get(_SETTLEMENT):
            return False
        ws.annotations = {**public_annotations(ws), _SETTLEMENT: "pending"}
    return True


def finish_usage(ws: Workspace, *, missing: bool) -> None:
    if snapshot(ws):
        annotations = public_annotations(ws)
        if missing:
            annotations[_SETTLEMENT] = "unknown"
        ws.annotations = annotations


def managed_llm_pending(ws: Workspace) -> bool:
    """A settled request's short rate limit is not a pending invoice."""
    until = as_utc(ws.llm_proxy_until)
    return bool(snapshot(ws) and (ws.annotations or {}).get(_SETTLEMENT) == "pending"
                and until and until > now())


def usage_lost(ws: Workspace) -> bool:
    """An abandoned request becomes unknown at lease expiry, never free."""
    return bool(snapshot(ws) and (ws.annotations or {}).get(_SETTLEMENT)
                and not managed_llm_pending(ws))


def settle_managed_usage(session: Session, ws: Workspace) -> bool:
    """Return whether a stopped workspace's usage is ready to freeze."""
    if not snapshot(ws) or (ws.annotations or {}).get(_SETTLEMENT) != "pending":
        return True
    if managed_llm_pending(ws):
        return False
    # The proxy could be committing a bill just as its lease expires. Read
    # under the same lock and defer to the next tick if that commit is busy.
    row = session.get(Workspace, ws.id, populate_existing=True,
                      with_for_update={"skip_locked": True})
    if row is None or managed_llm_pending(row):
        return False
    if usage_lost(row):
        finish_usage(row, missing=True)
    return True


def cost_usd(ws: Workspace) -> float | None:
    pinned = snapshot(ws)
    if pinned and (
        ws.stop_reason == "missing_llm_usage" or usage_lost(ws)
        or (ws.status == WorkspaceStatus.STOPPED.value and managed_llm_pending(ws))
        or (
            pinned["rates_usd"] is None
            and (ws.llm_input_tokens or ws.llm_cached_input_tokens or ws.llm_output_tokens)
        )
    ):
        return None
    return round(float(ws.llm_cost_usd or 0.0), 6)
