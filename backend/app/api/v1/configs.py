"""Configs: find them wherever they came from, read one, import one (S1).

A config is one recipe and the files its engine mounts, named by its config
hash (app/ledger/configs.py). Its measurements are the benchmark results
linked to it, from any feature: a Hub entry's run, a campaign's run, a probe.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from typing import Any

import httpx
from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app import plugins
from app.api.v1 import ApiError
from app.control.catalog_export import catalog_index
from app.control.recipe.importer import NotARecipe, parse
from app.core import platform_settings
from app.core.auth import Principal, get_principal
from app.db.base import get_async_session
from app.db.models import ConfigRecord, Event, Job, Result, Run, Workspace
from app.ledger import configs as ledger

router = APIRouter(prefix="/configs", tags=["Ledger"])

DEFAULT_METHOD = "llmbench"


def _summaries(rows: list[Result]) -> list[dict[str, Any]]:
    """One summary per benchmark (and method): runs, and each metric's mean,
    CV, min and max over them."""
    groups: dict[tuple[str, str], list[Result]] = defaultdict(list)
    for row in rows:
        groups[(row.benchmark_hash, row.method)].append(row)
    out = []
    for (benchmark_hash, method), results in sorted(groups.items()):
        values: dict[str, list[float]] = defaultdict(list)
        for result in results:
            for key, value in (result.metrics or {}).items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    values[key].append(float(value))
        metrics = {}
        for key, series in sorted(values.items()):
            mean = statistics.fmean(series)
            cv = (statistics.pstdev(series) / abs(mean)) if len(series) > 1 and mean else 0.0
            metrics[key] = {"mean": mean, "cv": cv, "min": min(series), "max": max(series)}
        out.append({
            "benchmark_hash": benchmark_hash,
            "target_revision": None,
            "method": method,
            "runs": len(results),
            "metrics": metrics,
        })
    return out


async def _isolated_workspace_id(db: AsyncSession, principal: Principal) -> int | None:
    """Return workspace_id when the caller is an agent token on an isolated workspace."""
    if not principal.is_agent or principal.workspace_id is None:
        return None
    ws = await db.get(Workspace, principal.workspace_id)
    if ws is not None and ws.isolated:
        return ws.id
    return None


def _isolated_config_ids(session: Session, workspace_id: int) -> set[int]:
    ws = session.get(Workspace, workspace_id)
    search = ws.search or {}
    bases = [search.get("start"), *(search.get("bases") or [])]
    allowed = {int(ref) for ref in bases if str(ref or "").isdigit()}
    allowed.update(session.scalars(select(Job.config_id).where(Job.workspace_id == workspace_id)))
    allowed.update(session.scalars(select(ConfigRecord.id).where(
        ConfigRecord.origin_ref == f"workspace {workspace_id}")))
    # A content-deduplicated import may have a different first owner.
    allowed.update(event["config_id"] for event in session.scalars(select(Event.payload).where(
        Event.workspace_id == workspace_id, Event.kind == "isolated_config_imported")))
    return allowed


def check_workspace_ref(session: Session, ws: Workspace, ref: Any) -> None:
    """Resolve ledger references only inside the workspace's visible set."""
    if not ws.isolated:
        return
    allowed = _isolated_config_ids(session, ws.id)
    if isinstance(ref, dict):
        if len({"id", "config_hash", "from", "document"} & ref.keys()) != 1:
            raise ApiError(422, "invalid", "expected exactly one config reference")
        if "id" in ref:
            ref = ref["id"]
        elif "config_hash" in ref:
            ref = session.scalar(select(ConfigRecord.id).where(
                ConfigRecord.id.in_(allowed), ConfigRecord.config_hash == str(ref["config_hash"])))
        elif "from" in ref:
            ref = ref["from"]
        else:
            return  # A complete document is validated normally.
    if not str(ref or "").isdigit() or int(str(ref)) not in allowed:
        raise ApiError(404, "not_found", "unknown workspace config")


async def _workspace_run_ids(db: AsyncSession, workspace_id: int) -> set[int]:
    job_ids = select(Job.id).where(Job.workspace_id == workspace_id)
    rows = (await db.execute(select(Run.id).where(Run.job_id.in_(job_ids)))).scalars().all()
    return set(rows)


@router.get("", summary="Find configs, wherever they came from")
async def list_configs(
    model: str | None = None,
    gpu_type: str | None = None,
    image: str | None = None,
    origin: str | None = None,
    benchmark_hash: str | None = None,
    method: str = DEFAULT_METHOD,
    limit: int = Query(50, ge=1, le=500),
    cursor: str | None = None,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    isolated_ws = await _isolated_workspace_id(db, principal)
    query = select(ConfigRecord).order_by(ConfigRecord.id.desc())
    if isolated_ws is not None:
        allowed_ids = await db.run_sync(_isolated_config_ids, isolated_ws)
        if not allowed_ids:
            return {"items": [], "next_cursor": None}
        query = query.where(ConfigRecord.id.in_(allowed_ids))
    if model:
        query = query.where(ConfigRecord.model == model)
    if gpu_type:
        query = query.where(func.lower(ConfigRecord.gpu_type) == gpu_type.lower())
    if image:
        query = query.where(ConfigRecord.image == image)
    if origin:
        query = query.where(ConfigRecord.origin_kind == origin)
    if benchmark_hash:
        measured = select(Result.config_id).where(
            Result.benchmark_hash == benchmark_hash, Result.method == method
        )
        if isolated_ws is not None:
            ws_runs = await _workspace_run_ids(db, isolated_ws)
            measured = measured.where(Result.run_id.in_(ws_runs or {-1}))
        query = query.where(ConfigRecord.id.in_(measured))
    if cursor:
        try:
            query = query.where(ConfigRecord.id < int(cursor))
        except ValueError as exc:
            raise ApiError(422, "invalid", "cursor is not one this API gave") from exc
    rows = (await db.execute(query.limit(limit + 1))).scalars().all()
    page, more = rows[:limit], len(rows) > limit
    if page:
        res_query = select(Result).where(
            Result.config_id.in_([r.id for r in page]), Result.method == method
        )
        if isolated_ws is not None:
            ws_runs = await _workspace_run_ids(db, isolated_ws)
            res_query = res_query.where(Result.run_id.in_(ws_runs or {-1}))
        results = (await db.execute(res_query)).scalars().all()
    else:
        results = []
    by_config: dict[int, list[Result]] = defaultdict(list)
    for result in results:
        by_config[result.config_id].append(result)
    return {
        "items": [ledger.out(row, _summaries(by_config.get(row.id, []))) for row in page],
        "next_cursor": str(page[-1].id) if more else None,
    }


@router.get("/{config_id}", summary="A config document, and its measurements on each benchmark")
async def get_config(
    config_id: int,
    method: str = DEFAULT_METHOD,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    isolated_ws = await _isolated_workspace_id(db, principal)
    if isolated_ws is not None:
        allowed_ids = await db.run_sync(_isolated_config_ids, isolated_ws)
        if config_id not in allowed_ids:
            raise ApiError(404, "not_found", f"no config {config_id}")
    row = await db.get(ConfigRecord, config_id)
    if row is None:
        raise ApiError(404, "not_found", f"no config {config_id}")
    res_query = select(Result).where(Result.config_id == row.id, Result.method == method)
    if isolated_ws is not None:
        ws_runs = await _workspace_run_ids(db, isolated_ws)
        res_query = res_query.where(Result.run_id.in_(ws_runs or {-1}))
    results = (await db.execute(res_query)).scalars().all()
    item = ledger.out(row, _summaries(list(results)))
    if not principal.managed:
        item["measurements"] = [
            {
                "result_id": r.id,
                "run_id": r.run_id,
                "config_id": row.id,
                "benchmark_hash": r.benchmark_hash,
                "submission_id": (r.raw or {}).get("id"),
                "historical_evidence": r.historical_evidence,
            }
            for r in sorted(results, key=lambda x: x.id)
        ]
    if principal.managed:
        item.pop("origin", None)
        item.pop("actor", None)
        values = item["document"]["values"]
        item["document"]["values"] = {
            k: values[k] for k in ("model", "extraArgs", "image") if k in values
        }
        item["document"].pop("inputs", None)
        item["document"].pop("files", None)
    return item


def _one_key(body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if not isinstance(body, dict) or len(body) != 1:
        raise ApiError(
            422, "invalid", 'name exactly one source, e.g. {"recipe": {"text": ...}}'
        )
    key, settings = next(iter(body.items()))
    if not isinstance(settings, dict):
        raise ApiError(422, "invalid", f"{key} takes an object of settings",
                       [{"path": f"/{key}", "message": "expected an object"}])
    return key, settings


def _parsed(text: str, path: str) -> ledger.Found:
    try:
        imported = parse(text)
    except NotARecipe as exc:
        raise ApiError(422, "invalid", str(exc), [{"path": path, "message": str(exc)}]) from exc
    return ledger.Found(recipe=imported.recipe, notes=list(imported.notes))


async def _catalog(db: AsyncSession, settings: dict[str, Any]) -> ledger.Found:
    name, variant = str(settings.get("model") or ""), str(settings.get("variant") or "")
    if not name or not variant:
        raise ApiError(422, "invalid", "catalog takes model and variant")
    url = (await platform_settings.resolve(db)).catalog_index_url
    if not url:
        raise ApiError(404, "not_found", "no model catalog is set (Settings)")
    try:
        found = await catalog_index.variant(url, name, variant)
    except (httpx.HTTPError, ValueError) as exc:
        raise ApiError(502, "catalog_unreachable", f"could not read the catalog: {exc}") from exc
    if found is None:
        raise ApiError(404, "not_found", f"the catalog has no {name}/{variant}")
    if settings.get("version") and str(settings["version"]) != found["version"]:
        raise ApiError(
            404, "not_found",
            f"the catalog publishes {name}/{variant} at {found['version']},"
            f" not {settings['version']}",
        )
    read = _parsed(found["text"], "/catalog")
    read.model, read.origin_ref = name, found["ref"]
    return read


@router.post("/import", summary="S1: turn something that already runs into a config")
async def import_config(
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    kind, settings = _one_key(body)
    isolated_ws = await _isolated_workspace_id(db, principal)
    if isolated_ws is not None and kind not in ("recipe", "command"):
        raise ApiError(
            403,
            "forbidden",
            f"isolated workspace may only import recipe or command configs (not {kind!r})",
        )
    sources = {
        name: source
        for plugin in plugins.enabled()
        for name, source in (plugin.config_sources or {}).items()
    }
    if kind == "recipe":
        found = _parsed(str(settings.get("text") or ""), "/recipe/text")
    elif kind == "command":
        found = _parsed(str(settings.get("text") or ""), "/command/text")
        if settings.get("image"):
            from app.control.recipe.campaign import with_image

            found.recipe = with_image(found.recipe, str(settings["image"]))
    elif kind == "catalog":
        found = await _catalog(db, settings)
    elif kind == "live":
        from app.workspaces import live

        def _live(session: Session) -> ledger.Found:
            return live.import_live(session, str(settings.get("endpoint") or ""),
                                    str(settings.get("image") or ""))

        try:
            found = await db.run_sync(_live)
        except live.LiveImportRefused as exc:
            raise ApiError(exc.status, exc.code, str(exc),
                           [{"path": "/live", "message": str(exc)}]) from exc
    elif kind in sources:
        source = sources[kind]

        def _read(session: Session) -> ledger.Found:
            return source(session, settings)

        try:
            found = await db.run_sync(_read)
        except ValueError as exc:
            raise ApiError(422, "invalid", str(exc)) from exc
    else:
        known = ["recipe", "command", "catalog", "live", *sorted(sources)]
        raise ApiError(422, "invalid", f"unknown source {kind!r}; known: {', '.join(known)}")

    def _record(session: Session) -> tuple[ConfigRecord, bool]:
        _, existing = ledger.identify(session, found.recipe, found.files)
        origin_ref = f"workspace {isolated_ws}" if isolated_ws is not None else found.origin_ref
        row = ledger.record(
            session, found.recipe, found.files, model=found.model, gpu_type=found.gpu_type,
            origin_kind=kind, origin_ref=origin_ref, actor=principal.actor,
        )
        if isolated_ws is not None and row.id not in _isolated_config_ids(session, isolated_ws):
            session.add(Event(actor=principal.actor, workspace_id=isolated_ws,
                              kind="isolated_config_imported", payload={"config_id": row.id}))
        return row, existing is not None

    row, existed = await db.run_sync(_record)
    await db.commit()
    await db.refresh(row)
    return {
        "config": ledger.out(row),
        "existed": existed,
        "dropped": [{"what": note} for note in found.notes],
    }


# -- would it launch --------------------------------------------------------------------


def _vocabulary_row(session: Session, image: str):
    from app.db.models import EngineVocabulary

    return session.scalars(select(EngineVocabulary).where(EngineVocabulary.image == image)
                           .order_by(EngineVocabulary.id.desc()).limit(1)).first()


def check(session: Session, ref: Any, cards: int | None = None) -> dict[str, Any]:
    """Everything a launch of the config would meet, without launching it or
    storing it. Never refuses: the answer is the point."""
    from fnmatch import fnmatch

    from app.control.engines import ALLOWED_ENGINES, rules
    from app.control.engines import vocabulary as vocab_mod
    from app.control.recipe.render import chart_commands
    from app.control.recipe.shape import shape
    from app.ledger import refs

    try:
        recipe, files, _ = refs.build(session, ref)
    except refs.RefRefused as exc:
        if exc.status == 404:
            raise ApiError(404, exc.code, str(exc),
                           [{"path": exc.path, "message": str(exc)}]) from exc
        return {"ok": False, "problems": [{"path": exc.path, "message": str(exc)}]}
    problems: list[dict[str, Any]] = []
    if recipe.engine not in ALLOWED_ENGINES:
        problems.append({"path": "/config/engine",
                         "message": f"engine must be {'|'.join(sorted(ALLOWED_ENGINES))}"})
    flags = recipe.flags()
    env = {f"env.{k}": v for k, v in recipe.env().items()}
    keys = [*(f"--{k.lstrip('-')}" for k in flags), *env]
    for key in keys:
        hit = next((p for p in rules.never() if fnmatch(key, p) or fnmatch(key.lstrip("-"), p)),
                   None)
        if hit:
            problems.append({"path": f"/config/{key}",
                             "message": f"{key} is the platform's to set ({hit})"})
    row = _vocabulary_row(session, recipe.image)
    vocabulary_status = "none"
    if row is not None and row.status != "failed":
        vocabulary_status = row.status
        vocab = vocab_mod.from_row(row)
        # Only the engine's own variables, and only when the image's list of
        # them was read: the container's other env (the GPU runtime's) is not
        # the engine's to read.
        mine = {k: v for k, v in env.items()
                if k.split(".", 1)[1].startswith(f"{recipe.engine.upper()}_")}
        env_problems = vocab_mod.unknown_env_problems(mine, vocab) if vocab.names("env") else []
        for p in vocab_mod.unknown_flag_problems(flags, vocab, recipe.engine) + env_problems:
            problems.append({"path": f"/config/{p['param']}", "message": p["message"]})
    try:
        world = shape(recipe).total_gpus
    except Exception as exc:  # noqa: BLE001
        world = None
        problems.append({"path": "/config/values", "message": f"no parallel layout: {exc}"})
    if cards is not None and world is not None and world != cards:
        problems.append({"path": "/cards", "message": f"the config launches on {world} card(s), "
                                                       f"not {cards}"})
    try:
        commands = chart_commands(recipe)
    except Exception as exc:  # noqa: BLE001
        commands = {}
        problems.append({"path": "/config", "message": f"cannot render the command: {exc}"})
    return {
        "ok": not problems, "problems": problems, "cards": world, "engine": recipe.engine,
        "image": recipe.image, "flags": flags, "env": recipe.env(), "files": sorted(files),
        "commands": commands, "vocabulary": vocabulary_status,
        "config_hash": ledger.identify(session, recipe, files)[0],
    }


@router.post("/check", summary="Whether a config would launch, without launching it")
async def check_config(body: dict[str, Any] = Body(...),
                       db: AsyncSession = Depends(get_async_session),
                       principal: Principal = Depends(get_principal)):
    if principal.managed:
        from app.api.v1.workspaces import workspace_check

        return await workspace_check(principal.workspace_id, body, db, principal)
    isolated = await _isolated_workspace_id(db, principal)
    if isolated is not None:
        ws = await db.get(Workspace, isolated)
        await db.run_sync(check_workspace_ref, ws, body.get("config"))
    cards = body.get("cards")
    if cards is not None and (not isinstance(cards, int) or isinstance(cards, bool)):
        raise ApiError(422, "invalid", "cards is a whole number",
                       [{"path": "/cards", "message": "expected an integer"}])
    return await db.run_sync(lambda s: check(s, body.get("config"), cards))


engine_router = APIRouter(prefix="/engine", tags=["Ledger"])


@engine_router.get("/vocabulary", summary="What an engine image accepts")
async def engine_vocabulary(image: str = Query(..., max_length=512),
                            kind: str = Query("", pattern="^(|flag|env)$"),
                            query: str = Query("", max_length=200),
                            direction: str | None = None,
                            db: AsyncSession = Depends(get_async_session),
                            principal: Principal = Depends(get_principal)):
    """Flags and env vars, read once per image digest, each with its
    direction (the rules, else what an agent classified)."""
    from app.control.engines import vocabulary as vocab_mod
    from app.workspaces import insights

    def _read(session: Session) -> dict[str, Any]:
        if principal.managed:
            from app.workspaces import core

            ws = session.get(Workspace, principal.workspace_id)
            if image not in {i for _, i in core.engine_images(session, ws)}:
                raise ApiError(404, "not_found", "unknown workspace image")
        row = _vocabulary_row(session, image)
        if row is None or row.status == "failed":
            raise ApiError(404, "not_found", f"no vocabulary for {image}: the image has not "
                           "been read" + (f" ({'; '.join(row.notes or [])})" if row else ""))
        directions = insights.image_flags(row) or {}
        entries = []
        for e in vocab_mod.lookup(vocab_mod.annotate(vocab_mod.from_row(row)),
                                  kind=kind, query=query, level=""):
            name = e.get("name", "")
            flag = insights.normal_flag(name if e.get("kind") != "env" else f"env.{name}")
            d = directions.get(flag)
            if direction and d != direction:
                continue
            entries.append({**e, "direction": d})
        return {"image": {"tag": row.image, "digest": row.image_digest}, "engine": row.engine,
                "version": row.engine_version, "status": row.status,
                "flags": [e for e in entries if e.get("kind") != "env"],
                "env": [e for e in entries if e.get("kind") == "env"],
                "notes": list(row.notes or [])}

    return await db.run_sync(_read)
