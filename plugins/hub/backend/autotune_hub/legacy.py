"""The old /api/baseline-hub routes: counted, and marked deprecated where
/api/v1/hub already answers the same thing.

Each call is counted per route and caller (in this process), so an admin can
see who still calls what (`GET /api/v1/hub/legacy-calls`) before a route is
removed. A route with a successor answers with `Deprecation: true` and a
`Link` to it (RFC 9745, RFC 8288). No `Sunset` yet: it is added once a date is
agreed with the apps that call these routes. Every Hub route — including admin
track management, templates, recipe rules, and narrow machine metadata — now
has a successor under `/api/v1/hub`.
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
    ("POST", "/api/baseline-hub/tracks"): f"{_V1}/tracks",
    ("GET", "/api/baseline-hub/tracks/{slug}"): f"{_V1}/tracks/{{slug}}",
    ("PATCH", "/api/baseline-hub/tracks/{slug}"): f"{_V1}/tracks/{{slug}}",
    ("POST", "/api/baseline-hub/tracks/{slug}/gate"): f"{_V1}/tracks/{{slug}}/gate",
    ("POST", "/api/baseline-hub/tracks/{slug}/retry-benchmark"):
        f"{_V1}/tracks/{{slug}}/retry-benchmark",
    ("GET", "/api/baseline-hub/tracks/{slug}/benchmark"): f"{_V1}/tracks/{{slug}}/benchmark",
    ("POST", "/api/baseline-hub/tracks/{slug}/benchmark"): f"{_V1}/tracks/{{slug}}/benchmark",
    ("GET", "/api/baseline-hub/tracks/{slug}/benchmark/yaml"):
        f"{_V1}/tracks/{{slug}}/benchmark?format=yaml",
    ("POST", "/api/baseline-hub/tracks/{slug}/reference"): f"{_V1}/tracks/{{slug}}/reference",
    ("POST", "/api/baseline-hub/tracks/{slug}/redlines"): f"{_V1}/tracks/{{slug}}/redlines",
    ("POST", "/api/baseline-hub/tracks/{slug}/params"): f"{_V1}/tracks/{{slug}}/params",
    ("POST", "/api/baseline-hub/tracks/{slug}/template-sync"):
        f"{_V1}/tracks/{{slug}}/template-sync",
    ("POST", "/api/baseline-hub/tracks/{slug}/retire"): f"{_V1}/tracks/{{slug}}/retire",
    ("POST", "/api/baseline-hub/tracks/{slug}/reopen"): f"{_V1}/tracks/{{slug}}/reopen",
    ("POST", "/api/baseline-hub/tracks/{slug}/adopt-submissions"):
        f"{_V1}/tracks/{{slug}}/adopt-submissions",
    ("POST", "/api/baseline-hub/tracks/{slug}/weights/check"):
        f"{_V1}/tracks/{{slug}}/weights/check",
    ("POST", "/api/baseline-hub/weights-check"): f"{_V1}/weights-check",
    ("POST", "/api/baseline-hub/params-rollout"): f"{_V1}/params-rollout",
    ("GET", "/api/baseline-hub/pinnable-machines"): f"{_V1}/machines",
    ("GET", "/api/baseline-hub/card-types"): f"{_V1}/card-types",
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
    ("POST", "/api/baseline-hub/submissions/{submission_id}/set-reference"):
        f"{_V1}/tracks/{{slug}}/entries/{{id}}/set-reference",
    ("GET", "/api/baseline-hub/track-templates"): f"{_V1}/templates",
    ("POST", "/api/baseline-hub/track-templates/check"): f"{_V1}/templates/check",
    ("GET", "/api/baseline-hub/track-templates/{name}"): f"{_V1}/templates/{{name}}",
    ("PUT", "/api/baseline-hub/track-templates/{name}"): f"{_V1}/templates/{{name}}",
    ("PATCH", "/api/baseline-hub/track-templates/{name}"): f"{_V1}/templates/{{name}}",
    ("DELETE", "/api/baseline-hub/track-templates/{name}"): f"{_V1}/templates/{{name}}",
    ("GET", "/api/baseline-hub/recipe-rules"): f"{_V1}/recipe-rules",
    ("PUT", "/api/baseline-hub/recipe-rules/{name}"): f"{_V1}/recipe-rules/{{name}}",
    ("DELETE", "/api/baseline-hub/recipe-rules/{name}"): f"{_V1}/recipe-rules/{{name}}",
    ("GET", "/api/baseline-hub/track-defaults"): f"{_V1}/track-defaults",
    ("GET", "/api/baseline-hub/flag-catalog"): f"{_V1}/flags",
    ("GET", "/api/baseline-hub/leaderboard"): f"{_V1}/leaderboard",
    ("POST", "/api/baseline-hub/parse"): f"{_V1}/parse",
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
