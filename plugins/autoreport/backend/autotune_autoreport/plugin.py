"""The autoreport plugin's Plugin object."""

from pathlib import Path

from app.plugin_api import PLUGIN_API_VERSION, Plugin

from autotune_autoreport import api, jobs

plugin = Plugin(
    name="autoreport",
    api_version=PLUGIN_API_VERSION,
    routers=(api.router,),
    openapi_tags=({"name": "auto reports",
                   "description": "Performance reports written by an LLM, end to end."},),
    migrations=str(Path(__file__).parent / "migrations"),
    on_bootstrap=jobs.interrupted,
)
