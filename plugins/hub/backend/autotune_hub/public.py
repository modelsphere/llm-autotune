"""What another plugin may import from the Hub, and nothing else.

A plugin that `requires` the Hub (pricing, arena) imports from here only; the
rest of `autotune_hub` can change in any release of the Hub. The same rule as
the platform's `app.plugin_api`, one level up.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from app.plugin_api import ConfigRecord, Principal, record_event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from autotune_hub.api import tracks as tracks_api
from autotune_hub.api.tracks import _rank_rules as rank_rules
from autotune_hub.api.tracks import enter_track
from autotune_hub.api.v1_hub import handoff_to_track
from autotune_hub.board import rank
from autotune_hub.models import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineSubmissionStatus,
    BaselineTrack,
    BaselineTrackStatus,
    HubBase,
)
from autotune_hub.revisions import (
    TrackDiff,
    classify_track_diff,
    track_machines,
    track_reference_summary,
    track_revision_id,
    track_snapshot,
)
from autotune_hub.schemas import (
    BaselineTrackCreate,
    BaselineTrackOut,
    BaselineTrackUpdate,
    TrackEntryCreate,
    TrackGateSet,
    TrackRedlinesSet,
    TrackReferenceSet,
    TrackScenario,
)


def create_tables(bind) -> None:
    """The Hub's tables with the rows its migrations seed (track templates,
    hub_005; recipe rules, hub_008): a test database for a plugin that
    requires the Hub. `bind` is an Engine or a Connection."""
    from autotune_hub.models import RecipeRule, TrackTemplate
    from autotune_hub.recipe_rules import seed_rows
    from autotune_hub.templates import seed_templates

    HubBase.metadata.create_all(bind)
    if hasattr(bind, "begin") and not hasattr(bind, "execute"):  # an Engine
        with bind.begin() as conn:
            conn.execute(TrackTemplate.__table__.insert(), seed_templates())
            conn.execute(RecipeRule.__table__.insert(), seed_rows())
    else:
        bind.execute(TrackTemplate.__table__.insert(), seed_templates())
        bind.execute(RecipeRule.__table__.insert(), seed_rows())


async def create_track_for_arena(
    session: AsyncSession, principal: Principal, payload: dict[str, Any]
) -> BaselineTrackOut:
    """Create a Baseline Hub Track directly from an Arena Tournament."""
    return await tracks_api.create_track(
        BaselineTrackCreate.model_validate(payload), principal, session
    )


async def update_track_for_arena(
    session: AsyncSession, principal: Principal, slug: str, payload: dict[str, Any]
) -> BaselineTrackOut:
    """Edit a Baseline Hub Track's metadata/images/pool/ranking_metric from an Arena Tournament."""
    return await tracks_api.update_track(
        slug, BaselineTrackUpdate.model_validate(payload), principal, session
    )


async def set_track_gate_for_arena(
    session: AsyncSession, principal: Principal, slug: str, payload: dict[str, Any]
) -> BaselineTrackOut:
    """Update a Baseline Hub Track's SLO gate from an Arena Tournament."""
    return await tracks_api.set_track_gate(
        slug, TrackGateSet.model_validate(payload), principal, session
    )


async def set_track_redlines_for_arena(
    session: AsyncSession, principal: Principal, slug: str, payload: dict[str, Any]
) -> BaselineTrackOut:
    """Update a Baseline Hub Track's quality redlines from an Arena Tournament."""
    return await tracks_api.set_track_redlines(
        slug, TrackRedlinesSet.model_validate(payload), principal, session
    )


async def submit_baseline_init_entry(
    session: AsyncSession,
    principal: Principal,
    slug: str,
    *,
    config: ConfigRecord,
    name: str = "",
    notes: str = "Arena fresh track baseline initialization",
) -> BaselineSubmission:
    """Submit an `is_baseline=True` entry to measure a fresh Track's reference baseline."""
    entry = TrackEntryCreate(
        name=(name or f"{slug}-baseline")[:128],
        notes=notes,
        recipe_text=json.dumps(config.recipe or {}),
        recipe_source=f"config {config.id}",
        files=dict(config.files or {}),
        is_baseline=True,
    )
    source = {
        "kind": "arena_init",
        "config_id": config.id,
        "config_hash": config.config_hash,
    }
    out = await enter_track(slug, entry, principal, session, source=source)
    sub = await session.get(BaselineSubmission, out.id)
    assert sub is not None
    return sub


def confirm_track_reference_sync(
    session: Session,
    track: BaselineTrack,
    measurement: BaselineMeasurement,
    *,
    margin_points: float = 2.0,
    actor: str = "plugin:arena",
) -> dict[str, Any]:
    """Confirm `measurement` as `track.reference` (sync, for the Arena tick worker).

    Computes quality floors from any accuracy/quality metrics present on `measurement`
    with `margin_points` headroom (without requiring a live LLMBench round-trip when
    no quality modules exist or when running locally/in tests).
    """
    floors: dict[str, float] = {}
    scores: dict[str, float] = {}
    for k, v in (measurement.metrics or {}).items():
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            continue
        if any(tok in k.lower() for tok in ("accuracy", "score", "pass_rate", "gpqa", "mmlu")):
            val = float(v)
            scores[k] = val
            # Margin is in percentage points when scores are 0..100, or fraction when 0..1.
            delta = margin_points / 100.0 if val <= 1.0 else margin_points
            floors[k] = max(0.0, round(val - delta, 6))
    if floors:
        track.quality_floors = {**dict(track.quality_floors or {}), **floors}
    ref = {
        "measurement_id": measurement.id,
        "submission_id": measurement.submission_id,
        "name": measurement.name,
        "version": measurement.version,
        "margin_points": margin_points,
        "scores": scores,
        "confirmed_by": actor,
        "confirmed_at": datetime.now(UTC).isoformat(),
    }
    track.reference = ref
    record_event(
        session,
        "baseline_track_reference_confirmed",
        plugin="hub",
        actor=actor,
        payload={
            "track": track.id,
            "measurement": measurement.id,
            "floors": floors,
            "benchmark": track.benchmark_slug,
            "source": "arena_auto_init",
        },
    )
    session.flush()
    return ref


def latest_measurement_for_submission(
    session: Session, submission_id: int
) -> BaselineMeasurement | None:
    return session.scalars(
        select(BaselineMeasurement)
        .where(BaselineMeasurement.submission_id == submission_id)
        .order_by(BaselineMeasurement.id.desc())
        .limit(1)
    ).first()


async def confirm_track_reference_async(
    session: AsyncSession,
    principal: Principal,
    slug: str,
    *,
    measurement_id: int,
    margin_points: float = 2.0,
) -> Any:
    return await tracks_api.confirm_reference(
        slug,
        TrackReferenceSet(
            measurement_id=measurement_id, margin_points=margin_points, confirm=True
        ),
        principal,
        session,
    )


__all__ = [
    "BaselineMeasurement",
    "BaselineSubmission",
    "BaselineSubmissionStatus",
    "BaselineTrack",
    "BaselineTrackStatus",
    "HubBase",
    "TrackDiff",
    "TrackScenario",
    "classify_track_diff",
    "confirm_track_reference_async",
    "confirm_track_reference_sync",
    "create_tables",
    "create_track_for_arena",
    "handoff_to_track",
    "latest_measurement_for_submission",
    "rank",
    "rank_rules",
    "set_track_gate_for_arena",
    "set_track_redlines_for_arena",
    "submit_baseline_init_entry",
    "track_machines",
    "track_reference_summary",
    "track_revision_id",
    "track_snapshot",
    "update_track_for_arena",
]
