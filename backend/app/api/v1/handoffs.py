"""Hand-off: a config, with its evidence, sent to one destination.

The evidence is a workspace's final result (its final check held) or a standalone job
that measured the config. Destinations come from plugins
(`Plugin.handoff_destinations`): the Hub's `track` makes an entry, which the
Hub measures on the track's benchmark. The platform's own:

    catalog        {model, variant?, hf?, include?, baseline_variant?,
                   published_baseline?}: the catalog variant files built from
                   the config (the export the Hub site uses), shown as a
                   preview; `POST /handoffs/{id}/publish` writes them to the
                   catalog server set in Settings. `include` picks what is
                   exported: ["baseline", "optimized"] (the default: the
                   workspace's start and this config), either one alone.
                   `published_baseline`: the start is that variant the catalog
                   already publishes; nothing is written for it, and the
                   tuning entry names it.
    pull_request   {…the catalog's, base?}: the same files as
                   a pull request to the model catalog's repository
                   (models/<model>/), a dry run against its base branch first;
                   publish opens the pull request (app/workspaces/catalog_pr.py).
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy import String, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app import plugins
from app.api.v1 import ApiError, IdempotencyKey
from app.core.auth import Principal, get_principal, managed_evaluation, owner_or_admin
from app.db.base import get_async_session
from app.db.models import (
    ConfigRecord,
    Handoff,
    Job,
    JobStatus,
    User,
    Workspace,
    WorkspaceResult,
)

router = APIRouter(prefix="/handoffs", tags=["Hand-off"])


def _out(row: Handoff) -> dict[str, Any]:
    outcome = dict(row.outcome or {})
    preview = outcome.pop("preview", None)
    return {"id": str(row.id), "status": row.status, "config": str(row.config_id),
            "evidence": dict(row.evidence or {}), "to": dict(row.to or {}), "preview": preview,
            "outcome": outcome or None, "problems": list(row.problems or []),
            "actor": row.actor,
            "created_at": row.created_at.isoformat() if row.created_at else None}


def _visible_handoffs(principal: Principal):
    """Private receipts and previews follow the evidence owner, even on replay.

    Actor names are audit labels. API keys from different accounts can share one.
    Filter before pagination. The ledger's public measurement reads are separate.
    """
    query = select(Handoff)
    if principal.user.role == "admin":
        return query
    owned = select(Workspace.id).where(Workspace.owner_id == principal.user.id)
    jobs = select(cast(Job.id, String)).where(or_(
        Job.workspace_id.in_(owned),
        Job.workspace_id.is_(None) & (Job.submitted_by_id == principal.user.id),
    ))
    return query.where(or_(
        Handoff.evidence["workspace"]["id"].as_string().in_(
            owned.with_only_columns(cast(Workspace.id, String))),
        Handoff.evidence["job"].as_string().in_(jobs),
    ))


async def _receipt(
    db: AsyncSession, principal: Principal, handoff_id: int, *, for_update: bool = False,
) -> Handoff:
    query = _visible_handoffs(principal).where(Handoff.id == handoff_id)
    row = await db.scalar(query.with_for_update() if for_update else query)
    if row is None:
        raise ApiError(404, "not_found", f"no hand-off {handoff_id}")
    return row


def _destinations() -> dict[str, Any]:
    return {name: fn for plugin in plugins.enabled()
            for name, fn in (plugin.handoff_destinations or {}).items()}


def _normalized_to(raw: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(raw, dict) or len(raw) != 1:
        raise ApiError(422, "invalid", 'name one destination, e.g. {"track": "<slug>"}',
                       [{"path": "/to", "message": "expected one key"}])
    name, settings = next(iter(raw.items()))
    if name == "track" and isinstance(settings, str):
        settings = {"slug": settings}
    if not isinstance(settings, dict):
        raise ApiError(422, "invalid", f"{name} takes an object",
                       [{"path": f"/to/{name}", "message": "expected an object"}])
    return name, settings


def _evidence(session: Session, config: ConfigRecord, raw: Any,
              principal: Principal) -> dict[str, Any]:
    """The evidence, checked: it measured this config, and it holds."""
    if isinstance(raw, dict) and isinstance(raw.get("workspace"), dict):
        ref = raw["workspace"]
        ws = session.get(Workspace, int(ref["id"])) if str(ref.get("id", "")).isdigit() else None
        if ws is None or not owner_or_admin(principal.user, ws.owner_id):
            raise ApiError(404, "not_found", f"no workspace {ref.get('id')}",
                           [{"path": "/evidence/workspace/id", "message": "unknown"}])
        if managed_evaluation(ws):
            raise ApiError(403, "forbidden", "managed evaluations require tournament approval")
        row = (session.get(WorkspaceResult, int(ref["result"]))
               if str(ref.get("result", "")).isdigit() else None)
        if row is None or row.workspace_id != ws.id:
            raise ApiError(404, "not_found", f"workspace {ws.id} has no result {ref.get('result')}",
                           [{"path": "/evidence/workspace/result", "message": "unknown"}])
        if row.config_id != config.id:
            raise ApiError(422, "invalid", "the result measured another config",
                           [{"path": "/config", "message": "not the result's config"}])
        if row.declared != "final" or row.final_check_status != "passed":
            raise ApiError(409, "conflict", "only a final result is handed on: declare it "
                           "final and let its final check hold",
                           [{"path": "/evidence/workspace/result", "message": "not final"}])
        return {"workspace": {"id": str(ws.id), "result": str(row.id)}}
    if isinstance(raw, dict) and "job" in raw:
        job = session.get(Job, int(raw["job"])) if str(raw["job"]).isdigit() else None
        ws = session.get(Workspace, job.workspace_id) if job and job.workspace_id else None
        if job is None or not owner_or_admin(
            principal.user, ws.owner_id if ws else job.submitted_by_id
        ):
            raise ApiError(404, "not_found", f"no job {raw['job']}",
                           [{"path": "/evidence/job", "message": "unknown"}])
        if job.workspace_id is not None:
            raise ApiError(409, "conflict", "use the workspace's verified final result",
                           [{"path": "/evidence", "message": "expected {workspace}"}])
        if job.config_id != config.id or job.status != JobStatus.DONE.value:
            raise ApiError(409, "conflict", "the job must have measured this config",
                           [{"path": "/evidence/job", "message": "not a measurement of it"}])
        return {"job": str(job.id)}
    raise ApiError(422, "invalid", "evidence is a workspace's result or a job",
                   [{"path": "/evidence", "message": "expected {workspace} or {job}"}])


@router.post("", status_code=202, summary="Send a config with its evidence to one destination")
async def create_handoff(
    body: dict[str, Any] = Body(...),
    idempotency_key: IdempotencyKey = None,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    if principal.is_agent:
        raise ApiError(403, "forbidden", "a person hands a config on")
    name, settings = _normalized_to(body.get("to"))
    destinations = {**_destinations(), **BUILTIN}
    if name not in destinations:
        known = sorted(destinations)
        raise ApiError(422, "not_supported" if name in ("catalog", "pull_request") else
                       "invalid", f"no destination {name!r}; this install hands on to: "
                       f"{', '.join(known) or 'nothing yet'}",
                       [{"path": f"/to/{name}", "message": "unknown destination"}])
    ref = str(body.get("config") or "")
    if idempotency_key:
        # Serialize an actor's lookup and creation, including the plugin writes.
        await db.scalar(select(User.id).where(User.id == principal.user.id).with_for_update())
        again = (await db.execute(_visible_handoffs(principal).where(
            Handoff.idempotency_key == idempotency_key, Handoff.actor == principal.actor,
        ))).scalars().first()
        if again is not None:
            sent = body.get("evidence")
            if isinstance(sent, dict) and isinstance(sent.get("workspace"), dict):
                sent = {"workspace": {k: str(sent["workspace"].get(k)) for k in ("id", "result")}}
            elif isinstance(sent, dict) and "job" in sent:
                sent = {"job": str(sent["job"])}
            if (str(again.config_id) != ref or sent != again.evidence
                    or again.to != {name: settings}):
                raise ApiError(409, "conflict", "this key was used for another hand-off")
            return _out(again)
    config = await db.get(ConfigRecord, int(ref)) if ref.isdigit() else None
    if config is None:
        raise ApiError(404, "not_found", f"no config {ref}",
                       [{"path": "/config", "message": "unknown"}])
    evidence = await db.run_sync(lambda s: _evidence(s, config, body.get("evidence"),
                                                     principal))
    row = Handoff(status="preparing", config_id=config.id, evidence=evidence,
                  to={name: settings}, actor=principal.actor, idempotency_key=idempotency_key)
    db.add(row)
    await db.flush()
    try:
        # Keep a refused hand-off for troubleshooting, without any partial
        # entries or jobs the destination may have flushed along the way.
        async with db.begin_nested():
            outcome = await destinations[name](db, principal, config, evidence, settings)
    except ValueError as exc:
        row.status, row.problems = "failed", [{"path": f"/to/{name}", "message": str(exc)}]
    else:
        outcome = dict(outcome or {})
        # A destination that shows a preview first waits for publish.
        row.status = "preview" if "preview" in outcome else "done"
        row.outcome = outcome
        row.problems = list(outcome.pop("problems", []) or [])
    await db.commit()
    await db.refresh(row)
    return _out(row)


@router.get("", summary="Hand-offs, newest first")
async def list_handoffs(config: str | None = None, workspace: int | None = None,
                        cursor: int | None = Query(None, ge=0, le=2**31 - 1),
                        limit: int = Query(50, ge=1, le=500),
                        db: AsyncSession = Depends(get_async_session),
                        principal: Principal = Depends(get_principal)):
    query = _visible_handoffs(principal).order_by(Handoff.id.desc()).limit(limit + 1)
    if workspace is not None:
        ws = await db.get(Workspace, workspace)
        if ws is None or principal.is_agent or (
            ws.owner_id != principal.user.id and principal.user.role != "admin"
        ):
            raise ApiError(404, "not_found", f"no workspace {workspace}")
        query = query.where(Handoff.evidence["workspace"]["id"].as_string() == str(workspace))
    if cursor is not None:
        query = query.where(Handoff.id < cursor)
    if config and config.isdigit():
        query = query.where(Handoff.config_id == int(config))
    rows = list((await db.execute(query)).scalars())
    return {"items": [_out(r) for r in rows[:limit]],
            "next_cursor": str(rows[limit - 1].id) if len(rows) > limit else None}


@router.get("/{handoff_id}", summary="Status, and what was made")
async def get_handoff(handoff_id: int, db: AsyncSession = Depends(get_async_session),
                      principal: Principal = Depends(get_principal)):
    return _out(await _receipt(db, principal, handoff_id))


# -- the platform's own destinations ------------------------------------------------


async def _benchmark_hash(db: AsyncSession, evidence: dict[str, Any]) -> str:
    def _read(session: Session) -> str:
        if "workspace" in evidence:
            from app.workspaces import core

            ws = session.get(Workspace, int(evidence["workspace"]["id"]))
            row = session.get(WorkspaceResult, int(evidence["workspace"].get("result") or 0))
            if row is not None and row.final_check_start_job_id and row.final_check_job_id:
                # Searched on other datasets: the final check measured this
                # config and the start on the validation dataset, the only
                # benchmark both ran and the gain the result claims.
                return session.get(Job, row.final_check_job_id).benchmark_hash or ""
            return str((core.target_document(session, ws).get("benchmark") or {})
                       .get("benchmark_hash") or "")
        job = session.get(Job, int(evidence["job"]))
        return job.benchmark_hash or ""

    return await db.run_sync(_read)


async def _start_of(db: AsyncSession, evidence: dict[str, Any]) -> int | None:
    if "workspace" not in evidence:
        return None
    ws = await db.get(Workspace, int(evidence["workspace"]["id"]))
    start = (ws.search or {}).get("start") if ws is not None else None
    return int(start) if str(start or "").isdigit() else None


# What a catalog hand-off may export: the workspace's start, as the baseline,
# and the handed-off config, as the optimized variant.
ROLES = ("baseline", "optimized")


async def _catalog_request(db: AsyncSession, config: ConfigRecord, evidence: dict[str, Any],
                           settings: dict[str, Any]):
    from app.schemas.catalog_export import CatalogExportRequest, CatalogVariantIn

    published = str(settings.get("published_baseline") or "").strip()
    include = settings.get("include", ["optimized"] if published else list(ROLES))
    if (not isinstance(include, list) or not include
            or any(r not in ROLES for r in include) or len(set(include)) != len(include)):
        raise ValueError(f"include: a list of {' and '.join(ROLES)}, at least one")
    if published and "baseline" in include:
        raise ValueError("published_baseline: the start is that published variant, so the "
                         "baseline is not exported again; leave baseline out of include")
    bench = await _benchmark_hash(db, evidence)
    start = await _start_of(db, evidence)
    variants = []
    if "baseline" in include or published:
        if not start:
            raise ValueError("a baseline is the workspace's start config: this evidence has none")
        if start != config.id or "optimized" not in include:
            variants.append(CatalogVariantIn(
                config_id=start, benchmark_hash=bench, role="baseline",
                id=str(settings.get("baseline_variant") or ""), published_as=published))
    if "optimized" in include:
        variants.append(CatalogVariantIn(config_id=config.id, benchmark_hash=bench,
                                         role="optimized", id=str(settings.get("variant") or "")))
    return CatalogExportRequest(variants=variants, name=str(settings.get("model") or ""),
                                hf=str(settings.get("hf") or ""), include_env=True)


async def _to_catalog(db: AsyncSession, principal: Principal, config: ConfigRecord,
                      evidence: dict[str, Any], settings: dict[str, Any], *,
                      index_url: str | None = None) -> dict[str, Any]:
    from fastapi import HTTPException

    from app.api.catalog_export import _export

    request = await _catalog_request(db, config, evidence, settings)
    try:
        export = await _export(request, db, with_report=False, index_url=index_url)
    except HTTPException as exc:
        raise ValueError(str(exc.detail)) from exc
    preview = {"name": export.name, "valid": export.valid, "errors": list(export.errors),
               "details": list(export.details),
               "variants": export.payload()["variants"],
               "files": [{"path": f.path, "kind": f.kind, "text": f.text} for f in export.files]}
    problems = [{"path": "/preview", "message": e} for e in export.errors]
    return {"preview": preview, "request": request.model_dump(mode="json"),
            "problems": problems}


async def _to_pull_request(db: AsyncSession, principal: Principal, config: ConfigRecord,
                           evidence: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    from app.workspaces import catalog_pr

    # Versions and twins against the repository the pull request goes to,
    # not the catalog this install reads.
    repo, _ = await catalog_pr._repo(db)
    catalog = await _to_catalog(db, principal, config, evidence, settings,
                                index_url=catalog_pr.index_of(repo))
    return await catalog_pr.prepare(db, catalog, evidence, settings)


BUILTIN = {"catalog": _to_catalog, "pull_request": _to_pull_request}


@router.post("/{handoff_id}/publish", status_code=202,
             summary="Publish a previewed hand-off")
async def publish_handoff(handoff_id: int, db: AsyncSession = Depends(get_async_session),
                          principal: Principal = Depends(get_principal)):
    if principal.is_agent:
        raise ApiError(403, "forbidden", "a person publishes a hand-off")
    # Only one request may take this preview through its publishing side effect.
    row = await _receipt(db, principal, handoff_id, for_update=True)
    if row.status != "preview":
        raise ApiError(409, "state_conflict", f"hand-off {handoff_id} is {row.status}; "
                       "only a preview is published")
    if row.problems:
        raise ApiError(409, "conflict", "the preview has problems; fix them and hand off again",
                       list(row.problems))
    # Legacy previews may refer to a search job or an obsolete final result.
    config = await db.get(ConfigRecord, row.config_id)
    await db.run_sync(lambda s: _evidence(s, config, row.evidence, principal))
    (name, settings), = row.to.items()
    outcome = dict(row.outcome or {})
    try:
        if name == "catalog":
            published = await _publish_catalog(db, principal, outcome)
        else:
            from app.workspaces import catalog_pr

            published = await catalog_pr.publish(db, outcome)
    except ValueError as exc:
        row.status, row.problems = "failed", [{"path": "", "message": str(exc)}]
    else:
        row.status = "done"
        row.outcome = {**outcome, "published": published}
    await db.commit()
    await db.refresh(row)
    return _out(row)


async def _publish_catalog(db: AsyncSession, principal: Principal,
                           outcome: dict[str, Any]) -> dict[str, Any]:
    from app.api.catalog_export import _export, _publish_transport
    from app.control.catalog_export.publish import publish
    from app.core import platform_settings
    from app.schemas.catalog_export import CatalogExportRequest

    resolved = await platform_settings.resolve(db)
    if not resolved.catalog_writable:
        raise ValueError("no catalog server to publish to: set its address and write key "
                         "in Settings")
    request = CatalogExportRequest.model_validate(outcome["request"])
    export = await _export(request, db, with_report=False)
    if not export.valid:
        raise ValueError("; ".join(export.errors))
    result = await publish(export, resolved.catalog_url, resolved.catalog_token,
                           dry_run=False, message=f"hand-off by {principal.actor}",
                           transport=_publish_transport())
    if not result.ok:
        raise ValueError(result.message or "the catalog refused the write")
    return result.payload()
