"""Tuning a track, on the product API: /api/v1/hub.

    GET /api/v1/hub/tracks/{slug}/workspace   a workspace create body for the track
    GET /api/v1/hub/tuning-agent              where the TuningAgent console is

Tuning for a track is a native workspace (`POST /api/v1/workspaces` with
`target: {"track": "<slug>"}`), so this route is only a way to fill that call
in: it answers the body, ready to POST, and a creation form prefills from it.

It stays deliberately thin. The track decides the target, but a workspace names
that target by slug and the platform resolves it (`app/targets`), so a model,
card type, images, the benchmark and its redlines have no business being copied
here — `GET /api/v1/hub/tracks/{slug}` is where a form reads them to show. What
this route adds is the one thing a caller cannot work out on its own: the config
the track's reference entry ran, as `search.start`.

`warnings` name what the body could not be filled with, so a form can say so
instead of posting something the workspace API will refuse.

The campaign era had `GET /api/agent/v1/tracks/{slug}/workspace` here, which
answered TuningAgent's own workspace shape — model, images and redlines copied
out of the track for a console to bind against. That shape goes with the
campaign code; a console creates a platform workspace now.
"""

from __future__ import annotations

from typing import Any

from app.plugin_api import (
    ConfigRecord,
    Principal,
    get_async_session,
    get_principal,
)
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_hub.api.tracks import _has_recipe_destination, _track_or_404
from autotune_hub.api.tuning_agent_link import browser_base, console_link
from autotune_hub.models import BaselineMeasurement, BaselineSubmission

router = APIRouter(prefix="/v1/hub", tags=["Hub plugin"])


async def _start_config(
    session: AsyncSession, measurement: BaselineMeasurement
) -> int | None:
    """The config the reference entry ran: the one its measurement points at,
    else the one its entry was submitted as. A measurement from before configs
    were records has neither, and the draft says so."""
    if (measurement.source or {}).get("config_status") in ("conflict", "unverified"):
        return None
    if measurement.config_id:
        return measurement.config_id
    sub = (await session.get(BaselineSubmission, measurement.submission_id)
           if measurement.submission_id else None)
    if sub is not None and sub.config_id:
        return sub.config_id
    return None


@router.get("/tracks/{slug}/workspace",
            summary="A workspace create body for the track, ready to POST to /v1/workspaces")
async def track_workspace(
    slug: str,
    session: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
) -> dict[str, Any]:
    track = await _track_or_404(session, slug)
    warnings: list[str] = []
    body: dict[str, Any] = {"target": {"track": track.slug}}
    if track.current_revision_id:
        body["target"]["track_revision"] = track.current_revision_id
    start: ConfigRecord | None = None
    ref_id = (track.reference or {}).get("measurement_id")
    reference = await session.get(BaselineMeasurement, ref_id) if ref_id else None
    if reference is None or reference.track_id != track.id:
        warnings.append("the track has no confirmed reference entry: name the config to "
                        "start from in search.start")
    else:
        config_id = await _start_config(session, reference)
        if config_id is None:
            warnings.append(f"the reference entry (measurement {reference.id}) has no config "
                            "on record: name the config to start from in search.start")
        elif (start := await session.get(ConfigRecord, config_id)) is None:
            # The Hub's own install is the one that must hold it; another
            # install's id would be refused at creation, with no hint why.
            warnings.append(f"the reference entry names config {config_id}, which this "
                            "install does not hold: name the config to start from in "
                            "search.start")
        else:
            body["search"] = {"start": {"config": str(config_id)}}
            if reference.gpu_count > 0 and reference.machine_count > 0:
                body["grant"] = {
                    "cards_per_node": reference.gpu_count, "nodes_count": reference.machine_count,
                }
        if reference.files:
            warnings.append("the reference entry mounts files ("
                            + ", ".join(sorted(reference.files))
                            + "): the start config carries them as the config it is, and a "
                            "launch mounts them again")
    # A UI can explain the existing placement check without parsing a warning.
    # This is not a reservation. Non-open tracks skip the check.
    recipe_destination = None
    if track.status != "open":
        warnings.append(f"the track is {track.status}: a result can still be measured, but "
                        "entering it may be refused")
    else:
        recipe_destination = await _has_recipe_destination(
            session, track, start.recipe if start else None, start.files if start else None,
        )
    if recipe_destination is False:
        scope = "the starting recipe" if start else "recipes"
        warnings.append(
            f"This track cannot currently receive {scope} from a workspace. "
            "You can still tune independently. Before sending a result to Hub, ask an "
            "administrator to assign a compatible Kubernetes node to this track."
        )
    return {
        "workspace": body,
        "recipe_destination_available": recipe_destination,
        "placement": {"pool_id": track.pool_id, "node_ids": list(track.pinned_node_ids or []),
                      "gpu_type": track.gpu_type},
        "warnings": warnings,
    }


@router.get("/tuning-agent", summary="The TuningAgent console this install points at")
async def tuning_agent(_: Principal = Depends(get_principal)) -> dict[str, str]:
    """Empty when the install names no console; a page shows no link then."""
    links = console_link()
    ui = browser_base("AUTOTUNE_PUBLIC_UI_URL")
    if ui:
        links["native_workspace"] = f"{ui}/workspaces/new?track={{slug}}"
    return links
