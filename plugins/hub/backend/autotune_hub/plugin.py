"""The Hub's Plugin object: every hook it uses, in one place."""

from pathlib import Path

from app.plugin_api import PLUGIN_API_VERSION, Plugin
from fastapi import APIRouter, Depends

from autotune_hub import agent, configs, legacy, recipe_rules
from autotune_hub.api import (
    agent_tracks,
    contest_token,
    submissions,
    templates,
    tracks,
    tuning_agent_link,
    v1_hub,
    v1_workspace,
)
from autotune_hub.api import (
    recipe_rules as recipe_rules_api,
)
from autotune_hub.contest import submission_extras
from autotune_hub.migrations.track_archive import check_upgrade
from autotune_hub.orchestrator import queue
from autotune_hub.orchestrator.controller import advance_hub
from autotune_hub.publications import track_binding
from autotune_hub.weights import check_weights

# The old /api/baseline-hub routes: counted, and deprecated where /api/v1/hub
# answers the same (autotune_hub/legacy.py).
old_routes = APIRouter(dependencies=[Depends(legacy.mark)])
for _router in (submissions.router, tracks.router, templates.router,
                recipe_rules_api.router, tuning_agent_link.router):
    old_routes.include_router(_router)

plugin = Plugin(
    name="hub",
    api_version=PLUGIN_API_VERSION,
    routers=(
        old_routes,
        contest_token.router,
        agent_tracks.router,
        v1_hub.router,
        v1_workspace.router,
    ),
    tick_steps=(check_weights, advance_hub),
    migrations=str(Path(__file__).parent / "migrations"),
    queue_waiters=queue.queue_waiters,
    submission_extras=submission_extras,
    run_overlay=agent.run_overlay,
    run_selector=agent.run_selector,
    catalog_export_check=recipe_rules.catalog_export_check,
    config_sources={"hub_entry": configs.hub_entry_source},
    track_targets=v1_hub.track_target,
    track_binding=track_binding,
    handoff_destinations={"track": v1_hub.handoff_to_track},
    check_upgrade=check_upgrade,
    on_bootstrap=configs.bootstrap,
)
