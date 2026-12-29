"""Where TuningAgent's console is, for the track page's "Tune with TuningAgent"
button and the platform's own TuningAgent tab: the console opens its
new-workspace form filled from the track's own draft (GET
/api/v1/hub/tracks/{slug}/workspace), so a person starts a tuning run with the
track's model, card type, benchmark and gate already set.

The install sets it (AUTOTUNE_HUB_TUNING_AGENT_URL, the console's address as a
person's browser reaches it). Unset, the answer is empty and the page shows no
button.

The v1 route also advertises the native Workspace form when configured
(autotune_hub/api/v1_workspace.py)."""

from __future__ import annotations

import os
from urllib.parse import urlsplit

from app.plugin_api import Principal, get_principal
from fastapi import APIRouter, Depends

ENV = "AUTOTUNE_HUB_TUNING_AGENT_URL"

router = APIRouter(prefix="/baseline-hub", tags=["baseline hub"])


def browser_base(name: str) -> str:
    """Only operator-configured browser addresses, including a deployment subpath."""
    base = os.environ.get(name, "").strip().rstrip("/")
    if any(c.isspace() or c in "\\?#{}" or ord(c) < 32 for c in base):
        return ""
    try:
        url = urlsplit(base)
        if (url.scheme in ("http", "https") and url.hostname and url.username is None
                and url.port != 0):
            return base
    except ValueError:
        pass
    return ""


def console_link() -> dict[str, str]:
    """The console's address, and its new-workspace form with `{slug}` left for
    a track to fill. Both empty when the install names no console."""
    url = browser_base(ENV)
    return {"url": url, "new_workspace": f"{url}/new?track={{slug}}" if url else ""}


@router.get("/tuning-agent")
async def tuning_agent_link(_: Principal = Depends(get_principal)) -> dict[str, str]:
    return console_link()
