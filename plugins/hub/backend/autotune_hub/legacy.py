"""The old /api/baseline-hub routes: counted, and marked deprecated where
/api/v1/hub already answers the same thing.

Each call is counted per route and caller (in this process), so an admin can
see who still calls what (`GET /api/v1/hub/legacy-calls`) before a route is
removed. A route with a successor answers with `Deprecation: true` and a
`Link` to it (RFC 9745, RFC 8288). No `Sunset` yet: it is added once a date is
agreed with the apps that call these routes. The admin routes (track editing,
templates, recipe rules) have no successor yet, so they are counted only.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

from app.plugin_api import Principal, get_principal
from fastapi import Depends, Request, Response

_V1 = "/api/v1/hub"

# (method, old route) -> its successor on /api/v1/hub.
SUCCESSORS: dict[tuple[str, str], str] = {
    ("GET", "/api/baseline-hub/tracks"): f"{_V1}/tracks",
    ("GET", "/api/baseline-hub/tracks/{slug}"): f"{_V1}/tracks/{{slug}}",
    ("GET", "/api/baseline-hub/tracks/{slug}/benchmark"): f"{_V1}/tracks/{{slug}}/benchmark",
    ("GET", "/api/baseline-hub/tracks/{slug}/benchmark/yaml"):
        f"{_V1}/tracks/{{slug}}/benchmark?format=yaml",
    ("POST", "/api/baseline-hub/tracks/{slug}/submissions"): f"{_V1}/tracks/{{slug}}/entries",
    ("POST", "/api/baseline-hub/tracks/{slug}/preflight"):
        f"{_V1}/tracks/{{slug}}/entries/check",
    ("GET", "/api/baseline-hub/submissions"): f"{_V1}/entries",
    ("GET", "/api/baseline-hub/submissions/{submission_id}"):
        f"{_V1}/tracks/{{slug}}/entries/{{id}}",
    ("POST", "/api/baseline-hub/submissions/{submission_id}/abort"):
        f"{_V1}/tracks/{{slug}}/entries/{{id}}/cancel",
    ("POST", "/api/baseline-hub/submissions/{submission_id}/resubmit"):
        f"{_V1}/tracks/{{slug}}/entries",
    ("POST", "/api/baseline-hub/submissions/{submission_id}/preflight"):
        f"{_V1}/tracks/{{slug}}/entries/check",
    ("GET", "/api/baseline-hub/track-templates"): f"{_V1}/templates",
    ("GET", "/api/baseline-hub/track-templates/{name}"): f"{_V1}/templates/{{name}}",
    ("GET", "/api/baseline-hub/track-defaults"): f"{_V1}/track-defaults",
    ("GET", "/api/baseline-hub/flag-catalog"): f"{_V1}/flags",
    ("GET", "/api/baseline-hub/leaderboard"): f"{_V1}/leaderboard",
    ("POST", "/api/baseline-hub/parse"): "/api/v1/configs/import",
    ("GET", "/api/baseline-hub/tuning-agent"): f"{_V1}/tuning-agent",
}

_calls: Counter[tuple[str, str, str]] = Counter()
_last: dict[tuple[str, str, str], datetime] = {}


async def mark(
    request: Request, response: Response, principal: Principal = Depends(get_principal)
) -> None:
    """A router dependency on every old Hub router."""
    route = getattr(request.scope.get("route"), "path", request.url.path)
    # An included router's route keeps its own path; plugins mount under /api.
    if not route.startswith("/api/"):
        route = "/api" + route
    key = (request.method, route, principal.actor)
    _calls[key] += 1
    _last[key] = datetime.now(UTC)
    successor = SUCCESSORS.get((request.method, route))
    if successor:
        response.headers["Deprecation"] = "true"
        response.headers["Link"] = f'<{successor}>; rel="successor-version"'


def calls() -> list[dict]:
    return [
        {"method": m, "route": r, "actor": a, "calls": n,
         "last": _last[(m, r, a)].isoformat(),
         "successor": SUCCESSORS.get((m, r))}
        for (m, r, a), n in sorted(_calls.items(), key=lambda kv: -kv[1])
    ]
