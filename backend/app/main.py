import os

from fastapi import Depends, FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import plugins
from app.api import (
    agent,
    api_keys,
    auth,
    baselines,
    benchmarks,
    campaigns,
    catalog,
    catalog_export,
    clusters,
    datasets,
    leases,
    machine_groups,
    machines,
    objectives,
    policies,
    policy_sessions,
    runs,
    search_spaces,
    settings,
    v1,
)
from app.api.v1 import benchmarks as v1_benchmarks
from app.api.v1 import configs as v1_configs
from app.api.v1 import handoffs as v1_handoffs
from app.api.v1 import jobs as v1_jobs
from app.api.v1 import setup as v1_setup
from app.api.v1 import workspaces as v1_workspaces
from app.core.config import get_settings

DESCRIPTION = """
Measures and tunes LLM serving (sglang, vLLM) on GPU cards the platform holds.

* **Product API, `/api/v1`**: the contract for clients and agents. A
  **workspace** is one tuning run: Setup turns a model and a workload into a
  locked benchmark, an agent launches **deployments** on the workspace's cards
  and measures configs with **jobs**, the platform checks the best one and
  **hands it off**. Its errors are `{"error": {"code", "message", "problems"}}`.
* **Platform routes, `/api/...`**: machines and their leases, clusters, datasets,
  benchmarks, runs, catalog export, settings.
* **Plugins** add their own routes, e.g. the Baseline Hub under
  `/api/baseline-hub` (moving to `/api/v1/hub`).

Campaigns, policies, search spaces and objectives are deprecated. They are
listed here only while the install keeps them on
(`AUTOTUNE_LEGACY_CAMPAIGNS`, on by default), and answer with a `Deprecation`
header.

### Authentication

* **`Authorization: Bearer <jwt>`**, for people: `POST /api/auth/login`.
* **An API key `atk_...`**, for services: minted at `POST /api/api-keys`, shown
  once, sent as `X-API-Key` or as `Authorization: Bearer atk_...`.

### Integrating a fleet manager

The **machine leases** section is the surface built for external callers:

```
POST /api/machines/lease           {"name": "node-24", "host": "...", "due_at": ...}
GET  /api/machines/node-24/lease     -> readiness: busy | idle | returnable
POST /api/machines/node-24/lease/end {"mode": "polite"}
```

Ending a lease is asynchronous. The machine is yours when `readiness` reads
`returnable`: nothing the platform started is left on it.
"""

def _cors_origins() -> list[str]:
    """Browser origins allowed to call this API.

    The default is permissive because the API and the SPA are normally the same
    origin, and a fresh install should not fail with an opaque CORS error. Set
    AUTOTUNE_CORS_ORIGINS to a comma-separated list to tighten it.
    """
    configured = (get_settings().cors_origins or "").strip()
    if not configured or configured == "*":
        return ["*"]
    return [o.strip() for o in configured.split(",") if o.strip()]


TAGS = [
    {
        "name": "machine leases",
        "description": "Hand GPU machines to the platform and take them back. "
        "Designed to be driven by another system: machines are addressed by name, "
        "leasing is idempotent, and both credential types are accepted.",
    },
    {"name": "api keys", "description": "Mint and revoke service credentials."},
    {"name": "machines", "description": "Fleet inventory and the production-baseline lifecycle."},
    {
        "name": "datasets",
        "description": "Replay datasets: samples of production traffic, collected by LLMBench "
        "from the gateway's request logs in VictoriaLogs.",
    },
    {"name": "runs", "description": "Individual benchmarked deployments."},
    {
        "name": "catalog-export",
        "description": "Measured runs as model-catalog files (catalog.swiss/v2), to publish "
        "by pull request.",
    },
    {"name": "Setup", "description": "Product API: what a tuning run is built from (models, "
     "endpoints, machines, pools, datasets, benchmarks, targets) and a workspace's setup "
     "and brief."},
    {"name": "Workspaces", "description": "Product API: tuning runs, their agent, "
     "deployments, results, messages, events and report."},
    {"name": "Ledger", "description": "Product API: configs, jobs (one measurement each) and "
     "the engine vocabulary."},
    {"name": "Hand-off", "description": "Product API: a checked config sent to a Hub track, "
     "the model catalog or a pull request."},
    {"name": "auth", "description": "Login and the current user."},
    {
        "name": "agent",
        "description": "Read models an LLM agent writes performance reports from: runs, "
        "comparisons, saved reports. Contract: docs/api/agent-api.md.",
    },
]


# The deprecated routes' tags, only while they are served.
if get_settings().legacy_campaigns:
    TAGS += [
        {"name": "campaigns", "description": "Deprecated (workspaces replace them): search "
         "runs, their schedule, candidates, results and reports."},
        {"name": "search-spaces", "description": "Deprecated: reusable parameter grids."},
        {"name": "objectives", "description": "Deprecated: what 'better' means, a target "
         "metric plus redlines."},
    ]


class SpaStaticFiles(StaticFiles):
    """StaticFiles with SPA history-mode fallback: unknown paths (a hard
    refresh on /campaigns, a direct link to /runs) serve index.html instead
    of a bare 404 that looks like a dead platform."""

    async def get_response(self, path: str, scope):
        try:
            return await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            # Unknown API routes must stay real 404s, not index.html.
            if exc.status_code == 404 and not path.startswith("api/"):
                return await super().get_response("index.html", scope)
            raise

app = FastAPI(
    title="LLM AutoTune",
    version="0.3.0",
    description=DESCRIPTION,
    openapi_tags=TAGS,
    # The interactive docs are the integration guide for the lease API, so they
    # are served from the same origin as the API itself — an external team gets
    # one URL, not a doc site that can drift from the deployment.
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)

api_prefix = "/api"
app.include_router(auth.router, prefix=api_prefix)
# Before machines: both mount under /machines, and the lease routes use literal
# path segments ("/lease") that must not be swallowed by an id parameter.
app.include_router(leases.router, prefix=api_prefix)
app.include_router(api_keys.router, prefix=api_prefix)
app.include_router(machines.router, prefix=api_prefix)
app.include_router(machine_groups.router, prefix=api_prefix)
app.include_router(clusters.router, prefix=api_prefix)
app.include_router(runs.router, prefix=api_prefix)
app.include_router(datasets.router, prefix=api_prefix)
app.include_router(benchmarks.router, prefix=api_prefix)
app.include_router(baselines.router, prefix=api_prefix)
app.include_router(catalog.router, prefix=api_prefix)
app.include_router(catalog_export.router, prefix=api_prefix)
app.include_router(agent.router, prefix=api_prefix)
app.include_router(settings.router, prefix=api_prefix)


def _deprecated(response: Response) -> None:
    """Campaigns, policies, search spaces and objectives are deprecated:
    workspaces and jobs (/api/v1) replace them (RFC 9745's header)."""
    response.headers["Deprecation"] = "true"
    response.headers["Link"] = '</api/v1/workspaces>; rel="successor-version"'


# Served only while the install keeps them on (Settings.legacy_campaigns).
if get_settings().legacy_campaigns:
    for _router in (campaigns.router, search_spaces.router, objectives.router,
                    policies.router, policy_sessions.router):
        app.include_router(_router, prefix=api_prefix, dependencies=[Depends(_deprecated)])
# The product API (docs/rework/openapi.yaml), with its own error shape.
v1.install(app)
app.include_router(v1_setup.router, prefix=v1.V1_PREFIX)
app.include_router(v1_configs.router, prefix=v1.V1_PREFIX)
app.include_router(v1_configs.engine_router, prefix=v1.V1_PREFIX)
app.include_router(v1_benchmarks.router, prefix=v1.V1_PREFIX)
app.include_router(v1_jobs.router, prefix=v1.V1_PREFIX)
app.include_router(v1_workspaces.router, prefix=v1.V1_PREFIX)
app.include_router(v1_handoffs.router, prefix=v1.V1_PREFIX)
# After the platform's own, so a plugin cannot shadow a platform route.
plugins.mount(app, plugins.enabled(), api_prefix)


@app.get("/api/health")
async def health():
    return {"status": "ok"}


# Serve the built SPA when configured (routers above win for /api/*).
_static_dir = get_settings().static_dir
if _static_dir and os.path.isdir(_static_dir):
    app.mount("/", SpaStaticFiles(directory=_static_dir, html=True), name="frontend")
