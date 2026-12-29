"""The autoreport plugin's Plugin object."""

from pathlib import Path

from app.plugin_api import PLUGIN_API_VERSION, Plugin

from autotune_autoreport import api, jobs
from autotune_autoreport.bfcl_comparison import finalize_comparison

plugin = Plugin(
    name="autoreport",
    api_version=PLUGIN_API_VERSION,
    routers=(api.router,),
    openapi_tags=({"name": "auto reports",
                   "description": "Performance reports written by an LLM, end to end."},),
    migrations=str(Path(__file__).parent / "migrations"),
    on_bootstrap=jobs.interrupted,
    **({"finalize_comparison": finalize_comparison}
       if hasattr(Plugin, "finalize_comparison") else {}),
)
