"""Where TuningAgent's console is, for the track page's "Tune with TuningAgent"
button and the platform's own TuningAgent tab: the console opens its
new-workspace form filled from the track's own draft (GET
/api/v1/hub/tracks/{slug}/workspace), so a person starts a tuning run with the
track's model, card type, benchmark and gate already set.

The install sets it (AUTOTUNE_HUB_TUNING_AGENT_URL, the console's address as a
person's browser reaches it). Unset, the answer is empty and the page shows no
button.

This is the old route; `GET /api/v1/hub/tuning-agent` answers the same
(autotune_hub/api/v1_workspace.py)."""

from __future__ import annotations

import os

from app.plugin_api import Principal, get_principal
from fastapi import APIRouter, Depends

ENV = "AUTOTUNE_HUB_TUNING_AGENT_URL"

router = APIRouter(prefix="/baseline-hub", tags=["baseline hub"])


def console_link() -> dict[str, str]:
    """The console's address, and its new-workspace form with `{slug}` left for
    a track to fill. Both empty when the install names no console."""
    url = os.environ.get(ENV, "").strip().rstrip("/")
    return {"url": url, "new_workspace": f"{url}/new?track={{slug}}" if url else ""}


@router.get("/tuning-agent")
async def tuning_agent_link(_: Principal = Depends(get_principal)) -> dict[str, str]:
    return console_link()
