"""Arena plugin definition: routes under /api/v1/arena, tick controller, and alembic migrations."""

from pathlib import Path

from app.plugin_api import PLUGIN_API_VERSION, Plugin

from autotune_arena.api import router
from autotune_arena.controller import advance_arena

plugin = Plugin(
    name="arena",
    api_version=PLUGIN_API_VERSION,
    requires=("hub",),
    routers=(router,),
    openapi_tags=(
        {
            "name": "Arena",
            "description": "TuningAgent Arena: multi-track Tournaments, agent contract "
            "smoke checks, pull-based external claiming, Pin & Sync Track evolution, "
            "and pluggable scoring leaderboards.",
        },
    ),
    tick_steps=(advance_arena,),
    migrations=str(Path(__file__).parent / "migrations"),
)
