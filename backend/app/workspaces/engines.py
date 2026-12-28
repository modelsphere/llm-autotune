"""Workspace-scoped image, hardware and evidence selection."""

from __future__ import annotations

import sqlite3
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control.engines import references, vocabulary
from app.control.recipe import Recipe
from app.control.recipe.campaign import with_image
from app.control.recipe.legacy import split_image
from app.db.models import Allocation, ConfigRecord, EngineVocabulary, Job, Node, Pool, Workspace
from app.hardware import hardware_tags, normalize_gpu_type
from app.workspaces import core, insights


def resolve(
    session: Session, ws: Workspace, base: str = "", image: str = "", deployment: Job | None = None
) -> tuple[Recipe, bool]:
    if deployment is not None:
        if base or image:
            raise ValueError("select a deployment or a base and image")
        row = deployment.config
    else:
        key = ws.search.get("start") if base in ("", "start") else base.removeprefix("config-")
        if not key or str(key) not in {ws.search.get("start"), *ws.search.get("bases", [])}:
            raise ValueError("unknown workspace base")
        row = session.get(ConfigRecord, int(key))
    recipe = Recipe.model_validate(row.recipe)
    if image and image != recipe.image:
        if (recipe.engine, image) not in core.engine_images(session, ws):
            raise ValueError("image not available for this engine in this workspace")
        recipe = with_image(recipe, image)
    return recipe, bool(row.files)


def hardware(session: Session, ws: Workspace) -> dict:
    card = normalize_gpu_type(core.target_document(session, ws).get("card_type", ""))
    allocation = session.get(Allocation, ws.allocation_id) if ws.allocation_id else None
    held = (allocation.held_cards or {}) if allocation else {}
    if allocation and (allocation.annotations or {}).get("cpu_only"):
        held = {}
    types = (
        sorted(
            {
                normalize_gpu_type(t) or "unknown"
                for t in session.scalars(
                    select(Pool.gpu_type)
                    .join(Node, Node.pool_id == Pool.id)
                    .where(Node.name.in_(held))
                )
            }
        )
        if held
        else []
    )
    if not card and len(types) == 1:
        card = normalize_gpu_type(types[0])
    tags = hardware_tags(card)
    vendor = next((v for v in ("ascend", "nvidia") if v in tags), "unknown")
    return {
        "card_type": card or None,
        "allocated_types": types,
        "vendor": vendor,
        "device": {"ascend": "npu", "nvidia": "cuda"}.get(vendor),
        "observed": False,
    }


def placement_error(session: Session, job: Job, snapshot: dict) -> str:
    ws = session.get(Workspace, job.workspace_id)
    card = normalize_gpu_type(core.target_document(session, ws).get("card_type", ""))
    allocation = session.get(Allocation, ws.allocation_id) if ws.allocation_id else None
    if allocation and (allocation.annotations or {}).get("cpu_only"):
        return ""
    actual = normalize_gpu_type(snapshot.get("card_type", ""))
    if "ascend" not in hardware_tags(card) | hardware_tags(actual):
        return ""
    if card and actual and actual != card:
        return f"workspace requested {card}, engine landed on {actual}"
    recipe = Recipe.model_validate(job.config.recipe)
    expected = split_image(recipe.image)[2]
    observed = str(snapshot.get("image_digest") or "").split("@")[-1]
    if expected and observed.startswith("sha256:") and expected != observed:
        return "Ascend image digest differs from the pinned manifest, verify the architecture"
    return ""


def scoped_row(session: Session, ws: Workspace, image: str) -> EngineVocabulary | None:
    pair = next((item for item in core.engine_images(session, ws) if item[1] == image), None)
    if not pair:
        raise core.WorkspaceRefused("unknown workspace image")
    recipe = with_image(Recipe(engine=pair[0]), image)
    return image_row(session, recipe, hardware(session, ws)["vendor"])


def image_row(
    session: Session, recipe: Recipe, vendor: str, actual: str = ""
) -> EngineVocabulary | None:
    query = select(EngineVocabulary).where(
        EngineVocabulary.engine == recipe.engine, EngineVocabulary.image == recipe.image
    )
    if vendor != "unknown":
        # A previous non-Ascend probe may have used CUDA defaults on a cardless host.
        tag = EngineVocabulary.probe["accelerator"].as_string()
        match = tag == vendor
        if vendor == "nvidia":
            match = match | tag.is_(None)
        query = query.where(match)
    if actual:
        query = query.where(
            (EngineVocabulary.image_digest == actual)
            | EngineVocabulary.image_digest.endswith("@" + actual, autoescape=True)
        )
    row = session.scalars(query.order_by(EngineVocabulary.id.desc()).limit(1)).first()
    pin = split_image(recipe.image)[2]
    if row and pin and row.image_digest:
        if row.image_digest.split("@")[-1] != pin:
            return None
    return row


def context(
    session: Session, ws: Workspace, recipe: Recipe, mounted: bool, snapshot: dict | None = None
) -> dict[str, Any]:
    hw = hardware(session, ws)
    snapshot = snapshot or {}
    pin = split_image(recipe.image)[2]
    actual = str(snapshot.get("image_digest") or "").split("@")[-1]
    digest = actual if actual.startswith("sha256:") else pin
    # Old runs could fall back to the machine record without recording a source.
    hw["card_type_source"] = snapshot.get("card_type_source", "unknown")
    hw["observed"] = hw["card_type_source"] == "driver" and bool(snapshot.get("card_type"))
    hw["runtime_card_type"] = snapshot.get("card_type") if hw["observed"] else None
    ascend = hw["vendor"] == "ascend"
    row = image_row(session, recipe, hw["vendor"], actual)
    probe = row.probe if row and row.probe else {}
    names = references.components(recipe.engine, ascend)
    versions = dict.fromkeys(names)
    versions.update(probe.get("components") or {})
    if row and row.engine_version:
        versions[recipe.engine] = row.engine_version
    notes = []
    if mounted:
        notes.append("Mounted files may change code. Image-only snapshots excluded.")
    if not digest and row:
        notes.append("Probe matched by tag only. Recheck the running image.")
    try:
        packs = references.catalog(names, versions, digest, mounted)
    except (OSError, sqlite3.Error):
        packs = []
        notes.append("Reference index unavailable")
    missing = [name for name in names if not any(p["component"] == name for p in packs)]
    return {
        "engine": recipe.engine,
        "image": recipe.image,
        "accelerator": hw,
        "image_digest": digest or None,
        "components": versions,
        "digest_source": "deployment" if actual else ("recipe" if pin else None),
        "probe_digest": row.image_digest if row else None,
        "defaults_platform": probe.get("defaults_platform", "unknown"),
        "tools": {
            "vocab": row.status if row else "missing",
            "docs": any(p["docs"] for p in packs),
            "source": any(p["source"] for p in packs),
            "config_check": True,
            "profile": False,
            "metrics_window": False,
        },
        "references": packs,
        "missing_references": missing,
        "notes": notes,
    }


def flags(
    session: Session,
    ws: Workspace,
    recipe: Recipe,
    *,
    kind: str,
    query: str,
    level: str,
    direction: str,
    limit: int,
    offset: int,
    snapshot: dict | None = None,
) -> dict:
    hw = hardware(session, ws)
    actual = str((snapshot or {}).get("image_digest") or "").split("@")[-1]
    row = image_row(session, recipe, hw["vendor"], actual)
    if row is None or row.status == "failed":
        return {
            "status": row.status if row else "missing",
            "image": {"tag": recipe.image},
            "engine": recipe.engine,
            "flags": [],
            "env": [],
            "notes": row.notes if row else ["No probe for this image and accelerator."],
        }
    entries = vocabulary.annotate(vocabulary.from_row(row), hw["card_type"] or "")
    known = insights.image_flags(row) or {}
    matches = []
    for entry in vocabulary.lookup(entries, kind=kind, query=query, level=level):
        flag = ("env." if entry["kind"] == "env" else "") + entry["name"]
        entry["direction"] = known.get(insights.normal_flag(flag))
        if not direction or entry["direction"] == direction:
            matches.append(entry)
    page = matches[offset : offset + limit]
    return {
        "image": {"tag": row.image, "digest": row.image_digest},
        "engine": row.engine,
        "version": row.engine_version,
        "status": row.status,
        "probe": row.probe,
        "notes": row.notes,
        "total": len(matches),
        "next_offset": offset + limit if offset + limit < len(matches) else None,
        "flags": [e for e in page if e["kind"] == "flag"],
        "env": [e for e in page if e["kind"] == "env"],
    }
