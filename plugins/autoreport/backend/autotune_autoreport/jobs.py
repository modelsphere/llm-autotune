"""Running report jobs in the API process, in the background.

A job takes minutes (two languages, each a model call or a few), so the
request that starts it returns at once and the job carries on as a task in the
same process. It calls the platform in-process as the person who started it,
with their credentials held in memory only: a job cut off by a restart is
marked failed on the next start (`interrupted`) rather than resumed with
credentials nobody stored.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

from app.plugin_api import decrypt_secret, reports_llm
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_autoreport import llm, pipeline
from autotune_autoreport.models import LLMSettings, ReportJob
from autotune_autoreport.platform import Platform
from autotune_autoreport.settings import get_autoreport_settings

log = logging.getLogger(__name__)

SessionMaker = Callable[[], AsyncIterator[AsyncSession]]

_tasks: set[asyncio.Task] = set()
_slots: asyncio.Semaphore | None = None


def _semaphore() -> asyncio.Semaphore:
    global _slots
    if _slots is None:
        _slots = asyncio.Semaphore(max(1, get_autoreport_settings().max_running))
    return _slots


async def llm_config(session: AsyncSession) -> llm.LLMConfig:
    """Where the model is: the endpoint chosen for report writing in the
    platform's Settings, else this plugin's own fields, else the environment.
    The knobs (temperature, max tokens, JSON mode, ...) are always this plugin's."""
    env = get_autoreport_settings()
    row = await session.get(LLMSettings, 1)
    endpoint = await reports_llm(session)
    key = ""
    if row is not None and row.api_key_encrypted:
        key = decrypt_secret(row.api_key_encrypted)
    if endpoint is not None:
        base_url, model, api_key = endpoint.base_url, endpoint.model, endpoint.api_key
    else:
        base_url = row.base_url if row and row.base_url else env.llm_url
        model = row.model if row and row.model else env.llm_model
        api_key = key or env.llm_api_key
    return llm.LLMConfig(
        base_url=base_url,
        model=model,
        api_key=api_key,
        temperature=row.temperature if row else None,
        max_tokens=row.max_tokens if row else 64000,
        json_mode=row.json_mode if row else True,
        timeout_seconds=row.timeout_seconds if row else 900,
        fix_rounds=row.fix_rounds if row else 3,
        extra_body=dict(row.extra_body or {}) if row else {},
    )


def _now() -> datetime:
    return datetime.now(UTC)


def start(job_id: int, app: Any, auth: dict[str, str], sessions: SessionMaker) -> None:
    task = asyncio.create_task(_run(job_id, app, auth, sessions))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _run(job_id: int, app: Any, auth: dict[str, str], sessions: SessionMaker) -> None:
    @asynccontextmanager
    async def db() -> AsyncIterator[AsyncSession]:
        gen = sessions()
        session = await gen.__anext__()
        try:
            yield session
        finally:
            await gen.aclose()

    async def progress(**fields: Any) -> None:
        async with db() as s:
            await s.execute(update(ReportJob).where(ReportJob.id == job_id).values(**fields))
            await s.commit()

    async def add_log(step: str, **entry: Any) -> None:
        async with db() as s:
            job = await s.get(ReportJob, job_id)
            job.log = [*(job.log or []),
                       {"at": _now().isoformat(timespec="seconds"), "step": step, **entry}]
            await s.commit()

    async with _semaphore():
        async with db() as s:
            job = await s.get(ReportJob, job_id)
            cfg = await llm_config(s)
            inputs = dict(source=dict(job.source or {}), baseline=job.baseline_run_id,
                          attempts=list(job.attempt_run_ids or []), labels=list(job.labels or []),
                          langs=list(job.langs or pipeline.LANGS),
                          requested_by=job.created_by_name)
        await progress(status="running", started_at=_now(), step="starting", llm=cfg.public())
        platform = Platform(app, auth)
        try:
            if not cfg.base_url:
                raise pipeline.JobFailed(
                    "no model is set: an admin sets one on the Auto reports page "
                    "(or AUTOTUNE_AUTOREPORT_LLM_URL)")
            out = await pipeline.run(platform=platform, cfg=cfg, log=add_log,
                                     progress=progress, **inputs)
            await progress(status="done", step="saved", finished_at=_now(),
                           report_ids=out["report_ids"], usage=out["usage"])
        except pipeline.JobFailed as exc:
            await progress(status="failed", step="failed", error=str(exc), finished_at=_now())
        except Exception as exc:  # a bug here must still end the job, with what happened
            log.exception("report job %s crashed", job_id)
            await progress(status="failed", step="failed", finished_at=_now(),
                           error=f"{type(exc).__name__}: {exc}")
        finally:
            await platform.close()


def interrupted(bind) -> None:
    """On start: a job left queued or running was cut off by a restart."""
    from sqlalchemy.orm import Session

    with Session(bind) as s:
        rows = s.scalars(select(ReportJob).where(ReportJob.status.in_(("queued", "running"))))
        for job in rows:
            job.status = "failed"
            job.step = "failed"
            job.error = "interrupted: the platform restarted while this job ran; start it again"
            job.finished_at = _now()
        s.commit()
