"""Config records: one row per configuration, named by its config hash.

`record` is the one way a row is written. Whoever sees a configuration first
(an import, a Hub entry, a campaign's run) creates the row with the facets it
knows; a later writer of the same configuration only fills facets that are
still empty. The identity is `config_hash` (app/control/recipe/campaign.py):
the recipe, its explicit image pin and the files the engine mounts.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.control.recipe.campaign import config_hash, file_digests, run_recipe
from app.control.recipe.model import Recipe
from app.db.models import ConfigRecord, Node, Run

logger = logging.getLogger(__name__)

SCHEMA = "config/v1"


@dataclass
class Found:
    """What an import source read: the recipe, the files it mounts, and what
    it knows about the configuration besides."""

    recipe: Recipe
    files: dict[str, str] = field(default_factory=dict)
    model: str = ""
    gpu_type: str = ""
    origin_ref: str = ""
    # What could not be carried over, or was read in a way worth saying.
    notes: list[str] = field(default_factory=list)


# A plugin's import source: (session, settings) -> Found. Raise ValueError
# with a message for the caller when the settings name nothing it can read.
ImportSource = Callable[[Session, dict[str, Any]], Found]


def _image_ref(recipe: Recipe) -> str:
    image = recipe.values.get("image") or {}
    repository, tag = str(image.get("repository") or ""), str(image.get("tag") or "")
    return f"{repository}:{tag}" if tag else repository


def _gpus(recipe: Recipe) -> int:
    from app.control.recipe.shape import shape

    try:
        return int(shape(recipe).total_gpus)
    except Exception:
        return recipe.gpus


def identify(
    session: Session, recipe: Recipe, files: dict[str, str] | None = None,
) -> tuple[str, ConfigRecord | None]:
    """Reuse legacy pins without letting a first import decide future hashes.

    Old rows used the tag hash even when the launch specified a digest.
    Only the stored recipe establishes intent. The image_digest facet may
    describe a build observed later.
    """
    digest = config_hash(recipe, files)
    row = session.scalar(select(ConfigRecord).where(ConfigRecord.config_hash == digest))
    if recipe.image_digest and row is None:
        legacy = config_hash(recipe.model_copy(update={"image_digest": ""}), files)
        old = session.scalar(select(ConfigRecord).where(ConfigRecord.config_hash == legacy))
        if old is not None and old.recipe.get("image_digest") == recipe.image_digest:
            return legacy, old
    elif row is not None and not recipe.image_digest and row.recipe.get("image_digest"):
        # A historical pinned row occupies this unpinned ID. Leave all
        # references to it intact and give new tag-only launches their own ID.
        digest = "sha256:" + hashlib.sha256(f"{digest}\nimage_digest=".encode()).hexdigest()
        row = session.scalar(select(ConfigRecord).where(ConfigRecord.config_hash == digest))
    return digest, row


def record(
    session: Session,
    recipe: Recipe,
    files: Mapping[str, str] | None = None,
    *,
    model: str = "",
    gpu_type: str = "",
    origin_kind: str = "",
    origin_ref: str = "",
    actor: str = "",
) -> ConfigRecord:
    """The config row for this recipe and files, created if it is new."""
    files = dict(files or {})
    digest, row = identify(session, recipe, files)
    if row is None:
        row = ConfigRecord(
            config_hash=digest,
            schema=SCHEMA,
            engine=recipe.engine,
            recipe=recipe.model_dump(mode="json"),
            files=files,
            image=_image_ref(recipe),
            image_digest=recipe.image_digest,
            model=model,
            gpu_type=gpu_type,
            gpus=_gpus(recipe),
            origin_kind=origin_kind,
            origin_ref=origin_ref[:255],
            created_by=actor[:128],
        )
        try:
            with session.begin_nested():
                session.add(row)
        except IntegrityError:
            # Another writer may have inserted the same launch concurrently.
            row = session.scalar(select(ConfigRecord).where(ConfigRecord.config_hash == digest))
            if row is None:
                raise
        else:
            return row
    if model and not row.model:
        row.model = model
    if gpu_type and not row.gpu_type:
        row.gpu_type = gpu_type
    return row


def of_run(session: Session, run: Run) -> ConfigRecord | None:
    """The config a run ran: its campaign's recipe (or the recipe its fields
    make) with its candidate's config and its own image applied, and the
    files it mounted. None, logged, for a run whose shape the recipe code
    cannot read: a record must never cost a measurement. A job's run ran its
    job's config."""
    if run.job_id is not None:
        return run.job.config if run.job is not None else None
    campaign, candidate = run.campaign, run.candidate
    if campaign is None:
        return None
    try:
        recipe = run_recipe(campaign, dict((candidate.config if candidate else None) or {}),
                            run.image or "")
    except Exception:
        logger.exception("could not read what run %s ran; its result has no config", run.id)
        return None
    node = session.get(Node, run.node_id) if run.node_id else None
    return record(
        session,
        recipe,
        dict(run.files or {}),
        model=str(getattr(campaign, "served_model_name", "") or ""),
        gpu_type=str(getattr(node, "gpu_type", "") or ""),
        origin_kind="run",
        origin_ref=f"campaign {campaign.id}, run {run.id}",
    )


def document(row: ConfigRecord) -> dict[str, Any]:
    """The config as the product API returns it."""
    recipe = Recipe.model_validate(row.recipe or {})
    digests = file_digests(row.files)
    return {
        "schema": row.schema,
        "model": row.model,
        "card_type": row.gpu_type,
        "cards": row.gpus,
        "engine": row.engine,
        "chart": recipe.chart.model_dump(),
        "image": {"tag": row.image, "digest": row.image_digest},
        "values": recipe.values,
        "inputs": recipe.inputs,
        "files": [
            {"path": path, "sha256": digests[path], "size": len(content.encode("utf-8"))}
            for path, content in sorted((row.files or {}).items())
        ],
    }


def out(row: ConfigRecord, measurements: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": str(row.id),
        "config_hash": row.config_hash,
        "document": document(row),
        "origin": {"kind": row.origin_kind, "ref": row.origin_ref},
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "actor": row.created_by,
    }
    if measurements is not None:
        body["measurements"] = measurements
    return body
