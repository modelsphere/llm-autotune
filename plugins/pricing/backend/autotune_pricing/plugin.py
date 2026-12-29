"""The pricing plugin's Plugin object."""

from pathlib import Path

from app.plugin_api import PLUGIN_API_VERSION, Plugin

from autotune_pricing import api
from autotune_pricing.catalog import seed

plugin = Plugin(
    name="pricing",
    api_version=PLUGIN_API_VERSION,
    requires=("hub",),
    routers=(api.router, api.tracks_router),
    migrations=str(Path(__file__).parent / "migrations"),
    on_bootstrap=seed,
)
