"""Unified live-editable Machine Pools API (/api/v1/machine-pools)."""

from __future__ import annotations

from typing import Any

import anyio
from fastapi import APIRouter, Body, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.v1 import ApiError
from app.control import machine_pools as pool_book
from app.core.auth import Principal, get_principal, require_admin_principal
from app.db.base import get_async_session
from app.db.models import Event, MachinePool

router = APIRouter(prefix="/machine-pools", tags=["Machine pools"])


def _refused(exc: pool_book.PoolRefused) -> ApiError:
    return ApiError(exc.status, exc.code, str(exc), exc.problems)


def _get_or_404(session: Session, pool_ref: str) -> MachinePool:
    pool = pool_book.resolve_pool(session, pool_ref)
    if pool is None:
        raise ApiError(404, "not_found", f"no machine pool {pool_ref!r}")
    return pool


@router.get("", summary="List unified homogeneous machine pools")
async def list_pools(
    gpu_type: str | None = Query(None),
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    def _list(session: Session) -> dict[str, Any]:
        query = select(MachinePool).order_by(MachinePool.name, MachinePool.id)
        if gpu_type:
            query = query.where(MachinePool.gpu_type == gpu_type)
        rows = list(session.scalars(query).all())
        return {"items": [pool_book.pool_out(session, p) for p in rows]}

    return await db.run_sync(_list)


@router.post("", status_code=201, summary="Create a homogeneous machine pool")
async def create_pool(
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    name = str(body.get("name") or "")
    machines = [str(m) for m in (body.get("machines") or [])]
    description = str(body.get("description") or "")
    gpu_type = str(body.get("gpu_type") or "")

    def _create(session: Session) -> int:
        try:
            pool = pool_book.create_pool(
                session,
                name=name,
                machine_names=machines,
                description=description,
                actor=principal.actor,
                gpu_type=gpu_type,
            )
            return pool.id
        except pool_book.PoolRefused as exc:
            raise _refused(exc) from exc

    pool_id = await db.run_sync(_create)
    await db.commit()
    return await db.run_sync(lambda s: pool_book.pool_out(s, s.get(MachinePool, pool_id)))


@router.post("/preflight", summary="Preflight an inline list of homogeneous machines")
async def preflight_inline(
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    names = [str(m) for m in (body.get("machines") or [])]
    if not names:
        raise ApiError(
            422, "invalid", "name at least one machine", [{"path": "/machines", "message": "empty"}]
        )
    model_path = str(body.get("model_path") or "")
    images = [str(i) for i in (body.get("images") or [])]
    min_cards = int(body.get("min_cards") or 0)

    def _load(session: Session):
        try:
            return pool_book.load_machines_by_names(session, names)
        except pool_book.PoolRefused as exc:
            raise _refused(exc) from exc

    machines = await db.run_sync(_load)
    return await anyio.to_thread.run_sync(
        lambda: pool_book.preflight_pool(
            machines, model_path=model_path, images=images, min_cards=min_cards
        )
    )


@router.get("/{pool_ref}", summary="Get one machine pool and live member status")
async def get_pool(
    pool_ref: str,
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    return await db.run_sync(lambda s: pool_book.pool_out(s, _get_or_404(s, pool_ref)))


@router.patch("/{pool_ref}", summary="Edit pool metadata or replace members live")
async def update_pool(
    pool_ref: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _update(session: Session) -> int:
        pool = _get_or_404(session, pool_ref)
        if "description" in body and body["description"] is not None:
            pool.description = str(body["description"]).strip()
        if "machines" in body and body["machines"] is not None:
            try:
                pool_book.set_pool_members(
                    session,
                    pool,
                    [str(m) for m in body["machines"]],
                    actor=principal.actor,
                )
            except pool_book.PoolRefused as exc:
                raise _refused(exc) from exc
        return pool.id

    pool_id = await db.run_sync(_update)
    await db.commit()
    return await db.run_sync(lambda s: pool_book.pool_out(s, s.get(MachinePool, pool_id)))


@router.delete("/{pool_ref}", summary="Delete a machine pool (never stops running workloads)")
async def delete_pool(
    pool_ref: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _delete(session: Session) -> str:
        pool = _get_or_404(session, pool_ref)
        name = pool.name
        session.delete(pool)
        session.add(
            Event(actor=principal.actor, kind="machine_pool_deleted", payload={"pool": name})
        )
        return name

    name = await db.run_sync(_delete)
    await db.commit()
    return {"removed": name}


@router.post("/{pool_ref}/members", summary="Add machine(s) to a pool live")
async def add_members(
    pool_ref: str,
    body: dict[str, Any] = Body(...),
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    names = [str(m) for m in (body.get("machines") or [])]
    if not names and body.get("machine"):
        names = [str(body["machine"])]
    if not names:
        raise ApiError(
            422,
            "invalid",
            "specify machines to add",
            [{"path": "/machines", "message": "required"}],
        )

    def _add(session: Session) -> int:
        pool = _get_or_404(session, pool_ref)
        try:
            pool_book.add_pool_members(session, pool, names, actor=principal.actor)
        except pool_book.PoolRefused as exc:
            raise _refused(exc) from exc
        return pool.id

    pool_id = await db.run_sync(_add)
    await db.commit()
    return await db.run_sync(lambda s: pool_book.pool_out(s, s.get(MachinePool, pool_id)))


@router.delete("/{pool_ref}/members/{machine_name}", summary="Remove a machine from a pool live")
async def remove_member(
    pool_ref: str,
    machine_name: str,
    db: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(require_admin_principal),
):
    def _remove(session: Session) -> int:
        pool = _get_or_404(session, pool_ref)
        pool_book.remove_pool_member(session, pool, machine_name, actor=principal.actor)
        return pool.id

    pool_id = await db.run_sync(_remove)
    await db.commit()
    return await db.run_sync(lambda s: pool_book.pool_out(s, s.get(MachinePool, pool_id)))


@router.post("/{pool_ref}/preflight", summary="Run preconditions check across all pool members")
async def preflight_pool_route(
    pool_ref: str,
    body: dict[str, Any] = Body(default={}),
    db: AsyncSession = Depends(get_async_session),
    _: Principal = Depends(get_principal),
):
    model_path = str(body.get("model_path") or "")
    images = [str(i) for i in (body.get("images") or [])]
    min_cards = int(body.get("min_cards") or 0)

    def _load(session: Session):
        pool = _get_or_404(session, pool_ref)
        return pool.name, pool_book.pool_members(session, pool.id)

    pool_name, machines = await db.run_sync(_load)
    result = await anyio.to_thread.run_sync(
        lambda: pool_book.preflight_pool(
            machines, model_path=model_path, images=images, min_cards=min_cards
        )
    )
    return {"pool": pool_name, **result}
