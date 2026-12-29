"""A plugin that measures a config as a job and records active jobs on each tick."""

from pathlib import Path

from app.plugin_api import PLUGIN_API_VERSION, Plugin

from example_plugin.api import router
from example_plugin.seed import seed
from example_plugin.tick import note_active_jobs

plugin = Plugin(
    name="example",
    api_version=PLUGIN_API_VERSION,
    routers=(router,),
    tick_steps=(note_active_jobs,),
    migrations=str(Path(__file__).parent / "migrations"),
    on_bootstrap=seed,
)
