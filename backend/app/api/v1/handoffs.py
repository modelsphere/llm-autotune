"""Hand-off: a config, with its evidence, sent to one destination.

The evidence is a workspace's final result (its final check held) or a job
that measured the config. Destinations come from plugins
(`Plugin.handoff_destinations`): the Hub's `track` makes an entry, which the
Hub measures on the track's benchmark. The catalog and merge requests come
with P5.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Header, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app import plugins
from app.api.v1 import ApiError
from app.core.auth import Principal, get_principal
from app.db.base import get_async_session
from app.db.models import (
    ConfigRecord,
    Handoff,
    Job,
    JobStatus,
    Workspace,
    WorkspaceResult,
)

router = APIRouter(prefix="/handoffs", tags=["Hand-off"])


def _out(row: Handoff) -> dict[str, Any]:
    return {"id": str(row.id), "status": row.status, "config": str(row.config_id),
            "evidence": dict(row.evidence or {}), "to": dict(row.to or {}), "preview": None,
            "outcome": dict(row.outcome or {}) or None, "problems": list(row.problems or []),
            "actor": row.actor,
            "created_at": row.created_at.isoformat() if row.created_at else None}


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
        if ws is None or (ws.owner_id != principal.user.id
                          and principal.user.role != "admin"):
            raise ApiError(404, "not_found", f"no workspace {ref.get('id')}",
                           [{"path": "/evidence/workspace/id", "message": "unknown"}])
        row = (session.get(WorkspaceResult, int(ref["result"]))
               if str(ref.get("result", "")).isdigit() else None)
        if row is None or row.workspace_id != ws.id:
            raise ApiError(404, "not_found", f"workspace {ws.id} has no result {ref.get('result')}",
                           [{"path": "/evidence/workspace/result", "message": "unknown"}])
        if row.config_id != config.id:
            raise ApiError(422, "invalid", "the result measured another config",
                           [{"path": "/config", "message": "not the result's config"}])
        if row.declared != "final":
            raise ApiError(409, "conflict", "only a final result is handed on: declare it "
                           "final and let its final check hold",
                           [{"path": "/evidence/workspace/result", "message": "not final"}])
        return {"workspace": {"id": str(ws.id), "result": str(row.id)}}
    if isinstance(raw, dict) and "job" in raw:
        job = session.get(Job, int(raw["job"])) if str(raw["job"]).isdigit() else None
        if job is None:
            raise ApiError(404, "not_found", f"no job {raw['job']}",
                           [{"path": "/evidence/job", "message": "unknown"}])
        if job.config_id != config.id or job.status != JobStatus.DONE.value:
            raise ApiError(409, "conflict", "the job must have measured this config",
                           [{"path": "/evidence/job", "message": "not a measurement of it"}])
        return {"job": str(job.id)}
    raise ApiError(422, "invalid", "evidence is a workspace's result or a job",
                   [{"path": "/evidence", "message": "expected {workspace} or {job}"}])


@router.post("", status_code=202, summary="Send a config with its evidence to one destination")
async def create_handoff(
    body: dict[str, Any] = Body(...),
    idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
):
    if principal.is_agent:
        raise ApiError(403, "forbidden", "a person hands a config on")
    name, settings = _normalized_to(body.get("to"))
    destinations = _destinations()
    if name not in destinations:
        known = sorted(destinations)
        raise ApiError(422, "not_supported" if name in ("catalog", "merge_request") else
                       "invalid", f"no destination {name!r}; this install hands on to: "
                       f"{', '.join(known) or 'nothing yet'}",
                       [{"path": f"/to/{name}", "message": "unknown destination"}])
    if idempotency_key:
        again = (await db.execute(select(Handoff).where(
            Handoff.idempotency_key == idempotency_key, Handoff.actor == principal.actor,
        ))).scalars().first()
        if again is not None:
            return _out(again)
    ref = str(body.get("config") or "")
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
        outcome = await destinations[name](db, principal, config, evidence, settings)
    except ValueError as exc:
        row.status, row.problems = "failed", [{"path": f"/to/{name}", "message": str(exc)}]
    else:
        row.status, row.outcome = "done", dict(outcome or {})
    await db.commit()
    await db.refresh(row)
    return _out(row)


@router.get("", summary="Hand-offs, newest first")
async def list_handoffs(config: str | None = None, limit: int = Query(50, ge=1, le=500),
                        db: AsyncSession = Depends(get_async_session),
                        principal: Principal = Depends(get_principal)):
    query = select(Handoff).order_by(Handoff.id.desc()).limit(limit)
    if config and config.isdigit():
        query = query.where(Handoff.config_id == int(config))
    return {"items": [_out(r) for r in (await db.execute(query)).scalars()],
            "next_cursor": None}


@router.get("/{handoff_id}", summary="Status, and what was made")
async def get_handoff(handoff_id: int, db: AsyncSession = Depends(get_async_session),
                      _: Principal = Depends(get_principal)):
    row = await db.get(Handoff, handoff_id)
    if row is None:
        raise ApiError(404, "not_found", f"no hand-off {handoff_id}")
    return _out(row)
