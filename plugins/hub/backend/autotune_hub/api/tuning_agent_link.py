"""Where TuningAgent's console is, for the track page's "Tune with TuningAgent"
button: the console opens its new-workspace form filled from the track's own
export (GET /agent/v1/tracks/{slug}/workspace), so a person starts a tuning
run with the track's model, card type, benchmark and gate already set.

The install sets it (AUTOTUNE_HUB_TUNING_AGENT_URL, the console's address as a
person's browser reaches it). Unset, the answer is empty and the page shows no
button."""

from __future__ import annotations

import os

from app.plugin_api import Principal, get_principal
from fastapi import APIRouter, Depends

ENV = "AUTOTUNE_HUB_TUNING_AGENT_URL"

router = APIRouter(prefix="/baseline-hub", tags=["baseline hub"])


@router.get("/tuning-agent")
async def tuning_agent_link(_: Principal = Depends(get_principal)) -> dict[str, str]:
    url = os.environ.get(ENV, "").strip().rstrip("/")
    return {"url": url, "new_workspace": f"{url}/new?track={{slug}}" if url else ""}
