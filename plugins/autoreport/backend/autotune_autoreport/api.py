"""Auto reports: start a report job, follow it, and see what the model is told.

    POST /autoreport/jobs           write a report (a track, or named runs)
    GET  /autoreport/jobs           the latest jobs
    GET  /autoreport/jobs/{id}      one job, with every prompt and answer
    POST /autoreport/jobs/{id}/retry  the same inputs, as a new job
    POST /autoreport/preview        the outline and prompts, with no model call
    GET/PUT /autoreport/settings    the model (admin)
    POST /autoreport/settings/test  one short call to the model (admin)

Anyone who may save a report may start a job: the job saves through the agent
API as them. Only an admin sets the model, because its key spends money.
"""

from __future__ import annotations

import time
from typing import Any

from app.plugin_api import (
    Principal,
    encrypt_secret,
    get_async_session,
    get_principal,
    reports_llm,
    require_admin_principal,
)
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from autotune_autoreport import jobs, llm, pipeline
from autotune_autoreport.models import LLMSettings, ReportJob
from autotune_autoreport.platform import Platform, PlatformError
from autotune_autoreport.schemas import (
    JobDetail,
    JobIn,
    JobSummary,
    LLMSettingsIn,
    LLMSettingsOut,
    LLMTestOut,
    PreviewLang,
    PreviewOut,
)
from autotune_autoreport.settings import get_autoreport_settings
from autotune_autoreport.shape import shape_of

router = APIRouter(prefix="/autoreport", tags=["auto reports"])


def _auth(request: Request) -> dict[str, str]:
    """The caller's own credentials, for the job's calls to the agent API."""
    out = {}
    for h in ("authorization", "x-api-key"):
        if request.headers.get(h):
            out[h] = request.headers[h]
    return out


def _sessions(request: Request):
    """How the app opens a database session (a test's override included)."""
    return request.app.dependency_overrides.get(get_async_session, get_async_session)


def _summary(job: ReportJob) -> dict[str, Any]:
    return {
        "id": job.id, "status": job.status, "source": job.source or {},
        "baseline_run_id": job.baseline_run_id, "attempt_run_ids": job.attempt_run_ids or [],
        "langs": job.langs or [], "step": job.step or "", "error": job.error or "",
        "report_ids": job.report_ids or {}, "llm": job.llm or {}, "usage": job.usage or {},
        "shape": job.shape or {}, "created_by_name": job.created_by_name or "",
        "created_at": job.created_at, "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


async def _create(session: AsyncSession, body: JobIn, principal: Principal) -> ReportJob:
    source = {"kind": "track", "slug": body.track} if body.track else {"kind": "runs"}
    if body.force:
        source = {**source, "force": True}
    job = ReportJob(
        status="queued",
        source=source,
        baseline_run_id=body.baseline_run_id,
        attempt_run_ids=list(body.attempt_run_ids),
        labels=list(body.labels),
        langs=list(body.langs),
        step="waiting to start",
        created_by=principal.user.id,
        created_by_name=principal.actor,
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job


@router.post("/jobs", response_model=JobSummary, status_code=status.HTTP_201_CREATED)
async def create_job(
    body: JobIn,
    request: Request,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    job = await _create(session, body, principal)
    jobs.start(job.id, request.app, _auth(request), _sessions(request))
    return _summary(job)


@router.get("/jobs", response_model=list[JobSummary])
async def list_jobs(
    limit: int = 50,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    rows = (await session.execute(
        select(ReportJob).order_by(ReportJob.id.desc()).limit(max(1, min(limit, 200)))
    )).scalars().all()
    return [_summary(j) for j in rows]


@router.get("/jobs/{job_id}", response_model=JobDetail)
async def get_job(
    job_id: int,
    _: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    job = await session.get(ReportJob, job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such job")
    return {**_summary(job), "labels": job.labels or [], "log": job.log or []}


@router.post("/jobs/{job_id}/retry", response_model=JobSummary,
             status_code=status.HTTP_201_CREATED)
async def retry_job(
    job_id: int,
    request: Request,
    principal: Principal = Depends(get_principal),
    session: AsyncSession = Depends(get_async_session),
):
    old = await session.get(ReportJob, job_id)
    if old is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such job")
    track = (old.source or {}).get("slug", "") if (old.source or {}).get("kind") == "track" else ""
    try:
        body = JobIn(track=track, baseline_run_id=None if track else old.baseline_run_id,
                     attempt_run_ids=[] if track else list(old.attempt_run_ids or []),
                     labels=list(old.labels or []), langs=list(old.langs or ["en", "zh"]),
                     force=bool((old.source or {}).get("force")))
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc
    job = await _create(session, body, principal)
    jobs.start(job.id, request.app, _auth(request), _sessions(request))
    return _summary(job)


@router.post("/preview", response_model=PreviewOut)
async def preview(
    body: JobIn,
    request: Request,
    _: Principal = Depends(get_principal),
):
    """Everything a job would send the model, for these runs, without sending it."""
    platform = Platform(request.app, _auth(request))
    try:
        why = ""
        baseline, attempts = body.baseline_run_id, list(body.attempt_run_ids)
        if body.track:
            baseline, attempts, why = pipeline.pick_from_track(await platform.track(body.track))
        doc = await platform.comparison(baseline, attempts, force=body.force)
    except pipeline.JobFailed as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    except PlatformError as exc:
        raise HTTPException(exc.status, exc.text) from exc
    finally:
        await platform.close()
    shape = shape_of(doc)
    out = PreviewOut(baseline_run_id=baseline, attempt_run_ids=attempts, why=why,
                     shape=shape.as_dict())
    if not shape.unsupported:
        for lang in body.langs:
            o, _f, messages, _mock = pipeline.request_for(doc, shape, lang, body.labels)
            out.languages.append(PreviewLang(lang=lang, title=o.title, skeleton=o.skeleton(),
                                             messages=messages))
    return out


# -- the model ------------------------------------------------------------------------


async def _settings_out(session: AsyncSession) -> LLMSettingsOut:
    env = get_autoreport_settings()
    row = await session.get(LLMSettings, 1)
    endpoint = await reports_llm(session)
    out = LLMSettingsOut(env_base_url=env.llm_url, env_model=env.llm_model,
                         env_has_api_key=bool(env.llm_api_key),
                         endpoint_name=endpoint.name if endpoint else "",
                         endpoint_base_url=endpoint.base_url if endpoint else "",
                         endpoint_model=endpoint.model if endpoint else "")
    if row is not None:
        out = out.model_copy(update={
            "base_url": row.base_url, "model": row.model,
            "has_api_key": bool(row.api_key_encrypted), "temperature": row.temperature,
            "max_tokens": row.max_tokens, "json_mode": row.json_mode,
            "timeout_seconds": row.timeout_seconds, "fix_rounds": row.fix_rounds,
            "extra_body": row.extra_body or {}, "updated_by_name": row.updated_by_name,
            "updated_at": row.updated_at,
        })
    return out


@router.get("/settings", response_model=LLMSettingsOut)
async def get_settings_(
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    return await _settings_out(session)


@router.put("/settings", response_model=LLMSettingsOut)
async def put_settings(
    body: LLMSettingsIn,
    principal: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    row = await session.get(LLMSettings, 1)
    if row is None:
        row = LLMSettings(id=1)
        session.add(row)
    for f in ("base_url", "model", "temperature", "max_tokens", "json_mode",
              "timeout_seconds", "fix_rounds", "extra_body"):
        setattr(row, f, getattr(body, f))
    if body.api_key is not None:
        row.api_key_encrypted = encrypt_secret(body.api_key) if body.api_key else ""
    row.updated_by_name = principal.actor
    await session.commit()
    await session.refresh(row)
    return await _settings_out(session)


@router.post("/settings/test", response_model=LLMTestOut)
async def test_settings(
    _: Principal = Depends(require_admin_principal),
    session: AsyncSession = Depends(get_async_session),
):
    """One short call, to see that the URL, model and key work."""
    cfg = await jobs.llm_config(session)
    if not cfg.base_url:
        return LLMTestOut(ok=False, error="no model is set")
    started = time.monotonic()
    try:
        reply = await llm.chat(cfg, [
            {"role": "system", "content": "Answer with one JSON object."},
            {"role": "user", "content": 'Reply with {"ok": true}.'},
        ], {"lang": "en"})
    except llm.LLMError as exc:
        return LLMTestOut(ok=False, model=cfg.model, error=str(exc),
                          seconds=round(time.monotonic() - started, 1))
    return LLMTestOut(ok=True, model=cfg.model, reply=reply.text[:500],
                      seconds=round(time.monotonic() - started, 1))
