"""The example plugin's routes, mounted under /api/example."""

from app.plugin_api import (
    ConfigRecord,
    Job,
    JobRefused,
    Principal,
    User,
    cancel_job,
    create_job,
    get_async_session,
    get_current_user,
    get_principal,
    job_out,
)
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from example_plugin.models import Setting, TickNote

router = APIRouter(prefix="/example", tags=["example plugin"])


@router.get("/ticks")
async def ticks(
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(get_current_user),
) -> dict:
    count = await session.scalar(select(func.count()).select_from(TickNote))
    last = await session.scalar(select(TickNote).order_by(TickNote.id.desc()).limit(1))
    return {"ticks": count, "active_jobs": last.active_jobs if last else None}


@router.get("/settings/{key}")
async def setting(
    key: str,
    session: AsyncSession = Depends(get_async_session),
    user: User = Depends(get_current_user),
) -> dict:
    row = await session.get(Setting, key)
    if row is None:
        raise HTTPException(404, f"no setting {key!r}")
    return {"key": row.key, "value": row.value}


class MeasureIn(BaseModel):
    config_id: int
    benchmark: str = Field(max_length=100)
    node_ids: list[int] = Field(min_length=1)


@router.post("/measurements")
async def measure(
    body: MeasureIn,
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
) -> dict:
    def submit(sync: Session) -> dict:
        config = sync.get(ConfigRecord, body.config_id)
        if config is None:
            raise HTTPException(404, "unknown config")
        job = create_job(
            sync, config=config, benchmark_slug=body.benchmark, node_ids=body.node_ids,
            origin_kind="example", origin_ref=str(principal.user.id), actor=principal.actor,
        )
        return job_out(sync, job)

    try:
        result = await session.run_sync(submit)
    except JobRefused as exc:
        await session.rollback()
        raise HTTPException(422, str(exc)) from exc
    await session.commit()
    return result


@router.post("/measurements/{job_id}/stop")
async def stop_measurement(
    job_id: int,
    session: AsyncSession = Depends(get_async_session),
    principal: Principal = Depends(get_principal),
) -> dict:
    def stop(sync: Session) -> dict:
        job = sync.get(Job, job_id)
        if not job or job.origin_kind != "example" or job.origin_ref != str(principal.user.id):
            raise HTTPException(404, "unknown measurement")
        cancel_job(sync, job, actor=principal.actor, reason="stopped by user")
        return job_out(sync, job)

    result = await session.run_sync(stop)
    await session.commit()
    return result
