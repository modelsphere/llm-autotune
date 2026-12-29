"""Pin the model and USD rates of a new managed workspace, never its credentials."""

from __future__ import annotations

import math
from typing import Any

from sqlalchemy.orm import Session

from app.core import platform_settings as ps
from app.core.auth import managed_evaluation
from app.db.models import LlmEndpoint, Workspace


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


def cost_usd(ws: Workspace) -> float | None:
    pinned = snapshot(ws)
    if pinned and (
        ws.stop_reason == "missing_llm_usage"
        or (
            pinned["rates_usd"] is None
            and (ws.llm_input_tokens or ws.llm_cached_input_tokens or ws.llm_output_tokens)
        )
    ):
        return None
    return round(float(ws.llm_cost_usd or 0.0), 6)
