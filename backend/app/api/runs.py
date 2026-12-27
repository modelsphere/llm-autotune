import shlex

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Load, selectinload

from app.control.launch import MachineInfo
from app.control.launch.base import LaunchSpec
from app.core.auth import get_current_user, job_stop_denial, owner_or_admin
from app.db.base import get_async_session
from app.db.models import (
    TERMINAL_RUN_STATES,
    Campaign,
    Candidate,
    Event,
    Job,
    RecipeOutput,
    Result,
    Run,
    RunStatus,
    User,
    Workspace,
    is_baseline_config,
)
from app.reporting.run_log import read_run_log
from app.schemas.catalog_export import RecipeOutputOut
from app.schemas.core import ResultOut, RunDetailOut, RunOut

router = APIRouter(prefix="/runs", tags=["runs"])

_TERMINAL = {s.value for s in TERMINAL_RUN_STATES}


@router.get("", response_model=list[RunOut])
async def list_runs(
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
    limit: int = 200,
    status_in: list[str] | None = Query(
        None, alias="status",
        description="Run statuses to keep; `live` stands for every state a run is still in "
        "while it runs. Repeat the parameter for several.",
    ),
    campaign_id: list[int] | None = Query(
        None, description="An old run's campaign. Repeat for several."
    ),
    job_id: list[int] | None = Query(None, description="Repeat for several jobs."),
):
    query = select(Run)
    if status_in:
        wanted = set(status_in)
        if "live" in wanted:
            wanted.discard("live")
            wanted |= {s.value for s in RunStatus} - _TERMINAL
        query = query.where(Run.status.in_(wanted))
    if campaign_id:
        query = query.where(Run.campaign_id.in_(campaign_id))
    if job_id:
        query = query.where(Run.job_id.in_(job_id))
    # The candidate comes along because RunOut reports which stage the run
    # belongs to, and that is read off it. Lazy-loading it during serialization
    # raises MissingGreenlet under the async session rather than fetching.
    runs = (
        await session.execute(
            query.options(selectinload(Run.candidate)).order_by(Run.id.desc()).limit(limit)
        )
    ).scalars().all()
    return await _rows(session, user, runs)


async def _rows(session: AsyncSession, user: User, runs: list[Run]) -> list[RunOut]:
    """Fetch ownership and pending stops in batches, also for run detail."""
    ids = {run.campaign_id for run in runs if run.campaign_id is not None}
    job_ids = {run.job_id for run in runs if run.job_id is not None}
    jobs = {}
    if job_ids:
        statement = (
            select(Job, Workspace)
            .outerjoin(Workspace, Workspace.id == Job.workspace_id)
            .where(Job.id.in_(job_ids))
            .options(
                Load(Job).load_only(Job.created_by, Job.workspace_id, Job.submitted_by_id,
                                    Job.cancel_requested_at),
                Load(Workspace).load_only(Workspace.owner_id, Workspace.isolated,
                                          Workspace.hands_off, Workspace.agent),
            )
        )
        jobs = {j.id: (j, ws) for j, ws in await session.execute(statement)}
    campaigns = {}
    if ids:
        statement = (
            select(Campaign.id, Campaign.name, Campaign.owner_id, User.username)
            .outerjoin(User, User.id == Campaign.owner_id)
            .where(Campaign.id.in_(ids))
        )
        campaigns = {c.id: c for c in await session.execute(statement)}
    live = [run.id for run in runs if run.status not in _TERMINAL]
    pending = set(await session.scalars(_pending(live))) if live else set()
    out = []
    for run in runs:
        row = RunOut.model_validate(run)
        if run.job_id in jobs:
            job, ws = jobs[run.job_id]
            row.owner_name = job.created_by
            row.can_stop = not job.cancel_requested_at and not job_stop_denial(user, job, ws)
        elif run.job_id is None and run.campaign_id in campaigns:
            campaign = campaigns[run.campaign_id]
            row.campaign_name = campaign.name
            row.owner_name = campaign.username or ""
            row.can_stop = owner_or_admin(user, campaign.owner_id)
        row.can_stop = row.can_stop and run.status not in _TERMINAL and run.id not in pending
        out.append(row)
    return out


def _pending(ids: list[int]):
    return select(Event.run_id).where(Event.kind == "stop_requested", Event.run_id.in_(ids))


@router.get("/{run_id}", response_model=RunDetailOut)
async def get_run(
    run_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    run = await session.get(Run, run_id, options=[selectinload(Run.candidate)])
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such run")
    (row,) = await _rows(session, user, [run])
    results = (
        (await session.execute(select(Result).where(Result.run_id == run_id).order_by(Result.id)))
        .scalars()
        .all()
    )
    if run.job_id is not None:
        return await session.run_sync(lambda sync: _job_run(sync, run, row, results))
    candidate = await session.get_one(Candidate, run.candidate_id)
    campaign = await session.get_one(Campaign, run.campaign_id)
    return RunDetailOut(
        **row.model_dump(),
        config=candidate.config,
        env_snapshot=run.env_snapshot or {},
        results=[_with_named(r, campaign, candidate) for r in results],
        serve_command=_serve_command(run, candidate, campaign),
        image=campaign.image,
        model_path=campaign.model_path,
    )


def _job_run(session, run: Run, row: RunOut, results) -> RunDetailOut:
    """A job's run: its config record's recipe is what it launched."""
    from app.control.orchestrator.jobs import plan_for

    plan = plan_for(session.get(Job, row.job_id))
    return RunDetailOut(
        **row.model_dump(),
        config=dict(plan.recipe),
        env_snapshot=run.env_snapshot or {},
        results=[ResultOut.model_validate(r) for r in results],
        image=plan.image,
        model_path=plan.model_path,
    )


def _objective_names(campaign: Campaign) -> list[str]:
    from app.objective import redlines, target_metric

    names: list[str] = []
    for objective in (campaign.objective or {}, campaign.verify_objective or {}):
        if not objective:
            continue
        names.append(target_metric(objective))
        names.extend(r.get("metric", "") for r in redlines(objective))
    return list(dict.fromkeys(n for n in names if n))


def _with_named(result: Result, campaign: Campaign, candidate: Candidate) -> ResultOut:
    """A result with the values its campaign's objectives name, read as the
    run was judged — a raw metrics dict has no `success_rate`."""
    from app.measures import reader_for

    out = ResultOut.model_validate(result)
    if result.source != "llmbench":
        return out
    try:
        reader = reader_for(result.metrics, result.raw, candidate.config, campaign)
        for name in _objective_names(campaign):
            value = reader.get(name)
            out.named[name] = float(value) if isinstance(value, (int, float)) else None
    except Exception:  # noqa: BLE001 — a display aid; the run detail never fails on it
        pass
    return out


def _serve_command(run: Run, candidate: Candidate, campaign: Campaign) -> str:
    """The engine command the run's config renders to, single-node, led by
    the env vars the config sets."""
    from app.control.engines import get_adapter
    from app.control.engines.env_keys import split_env

    if is_baseline_config(candidate.config):
        return ""
    try:
        spec = LaunchSpec(
            run_id=run.id,
            machine=MachineInfo(name="", host=""),
            engine=campaign.engine,
            image=campaign.image,
            model_path=campaign.model_path,
            served_model_name=campaign.served_model_name,
            engine_args=split_env(candidate.config or {})[0],
            port=run.service_port or campaign.service_port,
        )
        env = [f"{k}={v}" for k, v in sorted(split_env(candidate.config or {})[1].items())]
        return shlex.join([*env, *get_adapter(campaign.engine).build_command(spec)])
    except Exception:  # noqa: BLE001 — a display aid; the run detail never fails on it
        return ""


@router.post("/{run_id}/stop")
async def stop_run(
    run_id: int,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Request a stop. The worker honors it on its next tick (teardown +
    machine release) — the API never touches resources directly."""
    # Serialize retries so a delayed HTTP acknowledgement never queues two stops.
    run = await session.get(Run, run_id, with_for_update=True)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such run")
    job = None
    if run.job_id is not None:
        job = await session.get_one(Job, run.job_id)
        ws = await session.get(Workspace, job.workspace_id) if job.workspace_id else None
        if reason := job_stop_denial(user, job, ws):
            raise HTTPException(status.HTTP_403_FORBIDDEN, reason)
    else:
        campaign = await session.get(Campaign, run.campaign_id) if run.campaign_id else None
        if campaign is None or not owner_or_admin(user, campaign.owner_id):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "only the owner or an administrator")
    if run.status in _TERMINAL:
        raise HTTPException(status.HTTP_409_CONFLICT, f"run already {run.status}")
    if (job and job.cancel_requested_at) or await session.scalar(_pending([run.id])):
        return {"ok": True, "note": "stop already requested"}
    session.add(
        Event(actor=user.username, kind="stop_requested", run_id=run.id,
              campaign_id=run.campaign_id, payload={})
    )
    await session.commit()
    return {"ok": True, "note": "stop requested; the worker applies it within one tick"}


@router.get("/{run_id}/recipe-outputs", response_model=list[RecipeOutputOut])
async def run_recipe_outputs(
    run_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    """Recipes saved to a model catalog from this run, a campaign's or a
    job's, each at the revision confirmed when it was registered."""
    from app.api.catalog_export import recipe_output_out

    if await session.get(Run, run_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such run")
    rows = (
        await session.execute(
            select(RecipeOutput).where(RecipeOutput.run_id == run_id).order_by(RecipeOutput.id)
        )
    ).scalars()
    return [recipe_output_out(row) for row in rows]


@router.get("/{run_id}/log", response_class=PlainTextResponse)
async def get_run_log(
    run_id: int,
    _: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_async_session),
):
    run = await session.get(Run, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such run")
    return await read_run_log(session, run)
