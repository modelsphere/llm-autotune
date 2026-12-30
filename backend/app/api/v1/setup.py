"""Setup's routes (plan P4): what a workspace is made from, and the draft's
steps.

    GET    /models                       models the platform has records of
    GET    /endpoints?model=             production replicas serving one
    GET    /machines, /pools             where a grant's cards come from
    GET    /datasets, POST /datasets     datasets built and frozen (S2)
    GET    /datasets/{id}                its metadata, load reading, summary
    DELETE /datasets/{id}                its content (the row stays)
    GET    /datasets/{id}/content        the requests, one per line
    POST   /benchmarks/check             the checks on a measurement (S3)
    PATCH  /targets/{id}                 a new revision
    GET    /workspaces/{id}/setup        each step of a draft, and the checks
    POST   /workspaces/{id}/setup        run failed (or named) steps again
    POST|GET|PUT /workspaces/{id}/brief  Brief (S6)
"""

from __future__ import annotations

from typing import Any

import anyio
from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.v1 import ApiError, IdempotencyKey, PageCursor
from app.api.v1.benchmarks import check_target_metrics, check_target_thresholds
from app.core.auth import Principal, get_principal, owner_or_admin
from app.db.base import get_async_session
from app.db.models import DatasetRecord, Target, UserRole, Workspace
from app.evaluation.benchmark_pin import reference
from app.workspaces import brief as brief_book
from app.workspaces import core, discovery
from app.workspaces import datasets as dataset_book
from app.workspaces import measurement as measure
from app.workspaces import setup as setup_book
from app.workspaces import targets as target_book

router = APIRouter(tags=["Setup"])


def _person(principal: Principal) -> None:
    if principal.is_agent:
        raise ApiError(403, "forbidden", "a workspace token does not do Setup")


def _page(items: list[dict[str, Any]], limit: int, cursor: str | None) -> dict[str, Any]:
    start = int(cursor or 0)
    page = items[start:start + limit]
    more = start + limit < len(items)
    return {"items": page, "next_cursor": str(start + limit) if more else None}


# -- what Setup starts from ---------------------------------------------------------


@router.get("/models", summary="Models the platform knows")
async def list_models(limit: int = Query(100, ge=1, le=1000), cursor: PageCursor = None,
                      db: AsyncSession = Depends(get_async_session),
                      principal: Principal = Depends(get_principal)):
    _person(principal)
    return _page(await db.run_sync(discovery.models), limit, cursor)


@router.get("/endpoints", summary="Production replicas serving a model")
async def list_endpoints(model: str = Query(..., min_length=1), hours: float = Query(24, gt=0,
                                                                                    le=168),
                         limit: int = Query(100, ge=1, le=500), cursor: PageCursor = None,
                         db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    _person(principal)

    def _read(session: Session) -> list[dict[str, Any]]:
        try:
            return discovery.endpoints(session, model, hours=hours,
                                       loads=dataset_book.loads_by_endpoint(session))
        except discovery.DiscoveryError as exc:
            raise ApiError(502 if exc.code == "log_store_unavailable" else 422, exc.code,
                           str(exc)) from exc

    return _page(await db.run_sync(_read), limit, cursor)


# -- datasets -----------------------------------------------------------------------


def _dataset(session: Session, dataset_id: str) -> DatasetRecord:
    row = session.get(DatasetRecord, int(dataset_id)) if dataset_id.isdigit() else None
    if row is None:
        raise ApiError(404, "not_found", f"no dataset {dataset_id}")
    return row


def _dataset_refused(exc: dataset_book.DatasetRefused) -> ApiError:
    return ApiError(exc.status, exc.code, str(exc), exc.problems)


@router.get("/datasets", summary="Datasets")
async def list_datasets(model: str = "", status: str = "",
                        limit: int = Query(100, ge=1, le=1000), cursor: PageCursor = None,
                        db: AsyncSession = Depends(get_async_session),
                        _: Principal = Depends(get_principal)):
    def _list(session: Session) -> dict[str, Any]:
        query = select(DatasetRecord).order_by(DatasetRecord.id.desc())
        if model:
            query = query.where(DatasetRecord.model == model)
        if status:
            query = query.where(DatasetRecord.status == status)
        if cursor:
            query = query.where(DatasetRecord.id < int(cursor))
        rows = list(session.scalars(query.limit(limit + 1)))
        more = len(rows) > limit
        rows = rows[:limit]
        return {"items": [dataset_book.out(r) for r in rows],
                "next_cursor": str(rows[-1].id) if more and rows else None}

    return await db.run_sync(_list)


@router.post("/datasets", status_code=202, summary="S2: build a dataset and freeze it")
async def create_dataset(body: dict[str, Any] = Body(...),
                         idempotency_key: IdempotencyKey = None,
                         db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    _person(principal)

    def _create(session: Session) -> int:
        try:
            return dataset_book.create(
                session, body, actor=principal.actor, submitted_by_id=principal.user.id,
                idempotency_key=idempotency_key or None,
            ).id
        except dataset_book.DatasetRefused as exc:
            raise _dataset_refused(exc) from exc

    row_id = await db.run_sync(_create)
    await db.commit()
    return await db.run_sync(lambda s: dataset_book.out(s.get(DatasetRecord, row_id)))


@router.get("/datasets/{dataset_id}", summary="A dataset's metadata")
async def get_dataset(dataset_id: str, db: AsyncSession = Depends(get_async_session),
                      principal: Principal = Depends(get_principal)):
    if principal.is_agent:
        ws = await db.get(Workspace, principal.workspace_id)
        if not ws or (ws.isolated and dataset_id not in (ws.search.get("search_datasets") or [])):
            raise ApiError(404, "not_found", "unknown workspace dataset")
    return await db.run_sync(lambda s: dataset_book.out(_dataset(s, dataset_id)))


@router.delete("/datasets/{dataset_id}", status_code=202, summary="Delete a dataset's content")
async def delete_dataset(dataset_id: str, db: AsyncSession = Depends(get_async_session),
                         principal: Principal = Depends(get_principal)):
    _person(principal)

    def _delete(session: Session) -> dict[str, Any]:
        row = _dataset(session, dataset_id)
        if not owner_or_admin(principal.user, row.submitted_by_id):
            raise ApiError(403, "forbidden", "only the dataset submitter or an admin may delete it")
        try:
            dataset_book.delete_content(session, row, actor=principal.actor)
        except dataset_book.DatasetRefused as exc:
            raise _dataset_refused(exc) from exc
        return dataset_book.out(row)

    out = await db.run_sync(_delete)
    await db.commit()
    return out


@router.get("/datasets/{dataset_id}/content", summary="The requests themselves",
            response_class=PlainTextResponse)
async def dataset_content(dataset_id: str, db: AsyncSession = Depends(get_async_session),
                          principal: Principal = Depends(get_principal)):
    _person(principal)
    row = await db.run_sync(lambda s: _dataset(s, dataset_id))
    if row.status != dataset_book.FROZEN or not row.frozen_name:
        raise ApiError(409, "state_conflict", f"dataset {dataset_id} has no content "
                       f"({row.status})")
    try:
        body = await anyio.to_thread.run_sync(
            lambda: dataset_book._client().frozen_content(row.frozen_name))
    except Exception as exc:
        raise ApiError(502, "llmbench_unavailable", f"could not read it: {exc}") from exc
    return PlainTextResponse(body.decode("utf-8", "replace"), media_type="application/x-ndjson")


# -- measurement --------------------------------------------------------------------


@router.post("/benchmarks/check", summary="S3: try a measurement and get the checks back")
async def check_measurement(body: dict[str, Any] = Body(...),
                            db: AsyncSession = Depends(get_async_session),
                            _: Principal = Depends(get_principal)):
    dataset_id = str(body.get("dataset") or "")
    raw = body.get("measurement") or {}
    if not isinstance(raw, dict):
        raise ApiError(422, "invalid", "measurement is an object")

    def _check(session: Session) -> dict[str, Any]:
        dataset = _dataset(session, dataset_id) if dataset_id else None
        try:
            mode, concurrency = measure.replay_of(raw, dataset)
            objective = measure.objective_of(raw, mode)
            quality = measure.quality_of(raw)
        except measure.MeasurementRefused as exc:
            raise ApiError(422, exc.code, str(exc), exc.problems) from exc
        hours = body.get("hours")
        return {"checks": measure.checks(
                    dataset, raw, hours=hours if isinstance(hours, (int, float)) else None),
                "measurement": {"replay": mode, "concurrency": concurrency,
                                "objective": objective, "quality": quality}}

    return await db.run_sync(_check)


# -- targets ------------------------------------------------------------------------


@router.patch("/targets/{target_id}", summary="Change a target: a new revision")
async def revise_target(target_id: int, body: dict[str, Any] = Body(...),
                        db: AsyncSession = Depends(get_async_session),
                        principal: Principal = Depends(get_principal)):
    _person(principal)
    allowed = {"benchmark", "checkpoints", "images", "objective", "quality", "redlines"}
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise ApiError(422, "invalid", f"a target patch changes {', '.join(sorted(allowed))}",
                       [{"path": f"/{k}", "message": "not changeable"} for k in unknown])
    held = None
    held_hash = None
    if isinstance(body.get("benchmark"), str):
        from app.evaluation.llmbench import LLMBenchClient

        held = await anyio.to_thread.run_sync(
            lambda: LLMBenchClient().get_benchmark(body["benchmark"]))
        if not held or not held.get("is_locked"):
            raise ApiError(409, "conflict", f"benchmark {body['benchmark']} is not a locked "
                           "benchmark", [{"path": "/benchmark", "message": "not locked"}])
        held_hash = held.get("config_hash") or ""
    elif "benchmark" in body:
        raise ApiError(422, "invalid", "name a locked benchmark by id; POST /benchmarks makes one",
                       [{"path": "/benchmark", "message": "expected an id"}])

    def _revise(session: Session) -> tuple[int, int]:
        target = session.get(Target, target_id)
        if target is None:
            raise ApiError(404, "not_found", f"no target {target_id}")
        if target.track:
            raise ApiError(409, "conflict", "a track's target changes with the track (Hub)")
        doc = dict(target_book.revision(session, target).document or {})
        merged = {**doc, "benchmark": body.get("benchmark", doc["benchmark"]["id"]),
                  "objective": body.get("objective", doc["objective"]),
                  "redlines": body.get("redlines", doc.get("redlines")),
                  "quality": body.get("quality", doc.get("quality")),
                  "checkpoints": body.get("checkpoints", doc.get("checkpoints")),
                  "images": body.get("images", [i.get("tag") for i in doc.get("images") or []])}
        check_target_thresholds(merged)
        try:
            new = target_book.document_from_input(
                merged, held_hash if held_hash is not None else doc["benchmark"]["benchmark_hash"])
        except target_book.TargetRefused as exc:
            raise ApiError(422, "invalid", str(exc), exc.problems) from exc
        new["benchmark"] = (reference({**held, "slug": body["benchmark"]})
                            if held_hash is not None else doc["benchmark"])
        for key in ("final_benchmark", "validation_dataset"):
            if doc.get(key) is not None:
                new[key] = doc[key]
        check_target_metrics(held, new)
        accepted = list(doc.get("accepted_benchmark_hashes") or [])
        for h in new["accepted_benchmark_hashes"]:
            if h not in accepted:
                accepted.append(h)
        new["accepted_benchmark_hashes"] = accepted
        return target.id, target_book.revise(session, target, new, actor=principal.actor)

    tid, rev = await db.run_sync(_revise)
    await db.commit()

    def _out(session: Session) -> dict[str, Any]:
        target = session.get(Target, tid)
        return target_book.out(target, target_book.revision(session, target, rev))

    return await db.run_sync(_out)


# -- a draft's steps, and Brief ------------------------------------------------------


def _visible(session: Session, workspace_id: int, principal: Principal, *,
             for_update: bool = False) -> Workspace:
    ws = session.get(Workspace, workspace_id, with_for_update=for_update,
                     populate_existing=for_update)
    allowed = ws is not None and (
        principal.for_workspace(workspace_id)
        or (not principal.is_agent and (ws.owner_id == principal.user.id
                                        or principal.user.role == UserRole.ADMIN.value)))
    if not allowed:
        raise ApiError(404, "not_found", f"no workspace {workspace_id}")
    return ws


def _refused(exc: core.WorkspaceRefused) -> ApiError:
    return ApiError(exc.status, exc.code, str(exc), exc.problems)


@router.get("/workspaces/{workspace_id}/setup", tags=["Setup"],
            summary="Every setup step of a workspace, and the checks")
async def get_setup(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                    principal: Principal = Depends(get_principal)):
    def _read(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal)
        if not ws.setup:
            return {"workspace": str(ws.id), "status": ws.status, "steps": [], "checks": []}
        return setup_book.out(session, ws)

    return await db.run_sync(_read)


@router.post("/workspaces/{workspace_id}/setup", status_code=202, tags=["Setup"],
             summary="Run failed (or the named) setup steps again")
async def rerun_setup(workspace_id: int, body: dict[str, Any] = Body(default={}),
                      db: AsyncSession = Depends(get_async_session),
                      principal: Principal = Depends(get_principal)):
    _person(principal)

    def _rerun(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal)
        try:
            setup_book.rerun(session, ws, body.get("steps"), actor=principal.actor)
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc
        return setup_book.out(session, ws)

    out = await db.run_sync(_rerun)
    await db.commit()
    return out


@router.post("/workspaces/{workspace_id}/brief", status_code=202, tags=["Workspaces"],
             summary="Start the brief")
async def start_brief(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                      principal: Principal = Depends(get_principal)):
    _person(principal)

    def _start(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal, for_update=True)
        try:
            brief_book.start(session, ws, actor=principal.actor, requester_id=principal.user.id)
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc
        return brief_book.out(session, ws)

    out = await db.run_sync(_start)
    await db.commit()
    return out


@router.get("/workspaces/{workspace_id}/brief", tags=["Workspaces"],
            summary="The plan, its levers and search datasets, the checks, open questions")
async def get_brief(workspace_id: int, db: AsyncSession = Depends(get_async_session),
                    principal: Principal = Depends(get_principal)):
    return await db.run_sync(
        lambda s: brief_book.out(s, _visible(s, workspace_id, principal)))


@router.put("/workspaces/{workspace_id}/brief", tags=["Workspaces"],
            summary="Agent: hand in the plan written during Brief")
async def submit_plan(workspace_id: int, body: dict[str, Any] = Body(...),
                      db: AsyncSession = Depends(get_async_session),
                      principal: Principal = Depends(get_principal)):
    if not principal.for_workspace(workspace_id):
        raise ApiError(403, "forbidden", "the workspace's agent hands in its plan")

    def _submit(session: Session) -> dict[str, Any]:
        ws = _visible(session, workspace_id, principal, for_update=True)
        try:
            brief_book.submit(session, ws, body, actor=principal.actor)
        except core.WorkspaceRefused as exc:
            raise _refused(exc) from exc
        return brief_book.out(session, ws)

    out = await db.run_sync(_submit)
    await db.commit()
    return out
