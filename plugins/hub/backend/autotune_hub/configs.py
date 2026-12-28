"""Hub entries and measurements on the platform's shared config record.

An entry declares a config: its recipe, or for an entry of flags the recipe
its fields make (exactly what its hidden campaign launches), with the files it
mounts. Its measurement records the config its run actually ran, which the
platform has already linked to the run's result. Both are a `config_id` into
the platform's `configs` (app/ledger), so a Hub entry and a tuning result for
the same config are the same row.

Linking never costs an entry or a measurement: a config that cannot be read
leaves `config_id` empty and is logged.
"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

from app.plugin_api import (
    ConfigFound,
    ConfigRecord,
    Recipe,
    Result,
    Run,
    config_of_run,
    record_config,
    run_recipe,
)
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from autotune_hub.models import BaselineMeasurement, BaselineSubmission, BaselineTrack

logger = logging.getLogger(__name__)


def declared_recipe(row: BaselineSubmission | BaselineMeasurement) -> Recipe:
    """The recipe an entry (or the copy a measurement keeps of it) declares:
    its recipe as entered, or the one its hidden campaign builds from its
    flags, env and volumes."""
    recipe = dict(row.recipe or {})
    campaign = SimpleNamespace(
        recipe=recipe or None,
        engine=row.engine or "sglang",
        image=row.image or "",
        served_model_name=row.served_model_name or "",
        extra_env=dict(row.extra_env or {}),
        extra_volumes=dict(row.extra_volumes or {}),
    )
    return run_recipe(campaign, {} if recipe else dict(row.engine_args or {}))


def _model(db: Session, track_id: int | None, fallback: str) -> str:
    track = db.get(BaselineTrack, track_id) if track_id else None
    return (track.model_name if track is not None else "") or fallback


def link_entry(db: Session, sub: BaselineSubmission) -> ConfigRecord | None:
    """Point the entry at the config it declares; the config, or None."""
    try:
        recipe = declared_recipe(sub)
        config = record_config(
            db, recipe, dict(sub.files or {}),
            model=_model(db, sub.track_id, sub.served_model_name),
            gpu_type=sub.gpu_type or "",
            origin_kind="hub_entry",
            origin_ref=f"entry {sub.id}" if sub.id else "",
            actor=sub.created_by_name or "",
        )
    except Exception:
        logger.exception("could not read the config entry %s declares", sub.id)
        return None
    sub.config_id = config.id
    return config


def link_measurement(
    db: Session, measurement: BaselineMeasurement, result: Result | None = None, run=None
) -> None:
    """Keep declared recipes separate from verified run/result mappings."""
    origin = dict(measurement.source or {})
    linked = result.config_id if result is not None else None
    actual = run.job.config_id if run is not None and getattr(run, "job", None) else None
    if result is not None:
        origin["measured_result_id"] = result.id
    if linked and actual and actual != linked:
        measurement.source = {
            **origin,
            "config_status": "conflict",
            "run_config_id": actual,
            "result_config_id": linked,
        }
        # Retain Result's exact link for inspection, but refuse it as a reference.
        measurement.config_id = linked
        return
    if linked or actual:
        measurement.source = {**origin, "config_status": "result" if linked else "run"}
        measurement.config_id = linked or actual
        return
    try:
        config = config_of_run(db, run) if run is not None else None
        measurement.source = {**origin,"config_status":"run" if config else "unverified"}
        if config is None:
            config = record_config(
                db, declared_recipe(measurement), dict(measurement.files or {}),
                model=_model(db, measurement.track_id, measurement.served_model_name),
                gpu_type=measurement.gpu_type or "",
                origin_kind="hub_entry",
                origin_ref=f"entry {measurement.submission_id}",
            )
    except Exception:
        logger.exception("could not read the config measurement %s ran", measurement.id)
        return
    measurement.config_id = config.id


def hub_entry_source(db: Session, settings: dict[str, Any]) -> ConfigFound:
    """`POST /api/v1/configs/import` with `{"hub_entry": {"id": <entry id>}}`."""
    try:
        entry_id = int(settings.get("id"))
    except (TypeError, ValueError) as exc:
        raise ValueError("hub_entry takes the entry's id") from exc
    sub = db.get(BaselineSubmission, entry_id)
    if sub is None:
        raise ValueError(f"no Hub entry {entry_id}")
    return ConfigFound(
        recipe=declared_recipe(sub),
        files=dict(sub.files or {}),
        model=_model(db, sub.track_id, sub.served_model_name),
        gpu_type=sub.gpu_type or "",
        origin_ref=f"entry {sub.id}",
    )


BATCH = 200


def link_existing(db: Session, batch: int = BATCH) -> tuple[int, int]:
    """Link every entry and measurement made before config ids existed. Only
    rows with no config_id are read, so a deploy does nothing twice except
    retry a row whose config could not be read. (entries, measurements) linked."""
    entries = measured = 0
    last = 0
    while True:
        subs = db.execute(
            select(BaselineSubmission)
            .where(BaselineSubmission.config_id.is_(None), BaselineSubmission.id > last)
            .order_by(BaselineSubmission.id).limit(batch)
        ).scalars().all()
        if not subs:
            break
        for sub in subs:
            entries += link_entry(db, sub) is not None
        last = subs[-1].id
        db.commit()
    last = 0
    while True:
        rows = db.execute(
            select(BaselineMeasurement)
            .where(BaselineMeasurement.config_id.is_(None), BaselineMeasurement.id > last)
            .order_by(BaselineMeasurement.id).limit(batch)
        ).scalars().all()
        if not rows:
            break
        results = {
            r.run_id: r
            for r in db.execute(
                select(Result).where(
                    Result.run_id.in_([m.run_id for m in rows if m.run_id]),
                    Result.method == "llmbench",
                    Result.config_id.is_not(None),
                )
            ).scalars()
        }
        for m in rows:
            result = results.get(m.run_id)
            run = db.get(Run, m.run_id) if result is None and m.run_id else None
            link_measurement(db, m, result, run)
            measured += m.config_id is not None
        last = rows[-1].id
        db.commit()
    return entries, measured


def bootstrap(engine: Engine) -> None:
    """On every deploy, after the platform has linked its own results."""
    with Session(engine) as db:
        entries, measured = link_existing(db)
    if entries or measured:
        logger.info("linked %d entr(ies) and %d measurement(s) to their configs",
                    entries, measured)
