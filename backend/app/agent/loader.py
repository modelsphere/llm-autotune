"""Load everything the parts of one run are built from, in one place.

The context includes a run, its job or campaign and candidate, its
machine and its benchmark result, plus what an enabled plugin knows about it.
Load this once so part builders never touch the session.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app import plugins
from app.agent.overlay import RunOverlay
from app.control.engines.flags import known_flags
from app.control.launch_config import LaunchConfig
from app.control.recipe.shape import shape
from app.db.models import Campaign, Candidate, Node, Result, Run
from app.staging import PROBE


@dataclass
class RunBundle:
    run: Run
    candidate: Candidate | None
    campaign: Campaign | None
    machine: Node | None
    result: Result | None  # latest llmbench result, if any
    overlay: RunOverlay | None = None  # what a plugin knows about the run
    job_launch: LaunchConfig | None = None
    job_cards: int = 0
    workspace_decision: dict | None = None


def _job_launch(run: Run) -> tuple[LaunchConfig, int]:
    # Resolve the served name exactly as for launch, including the workspace's
    # pinned target. Do this inside run_sync, never in the part builders.
    from app.control.orchestrator.jobs import plan_for

    job = run.job
    unknown = LaunchConfig(engine="unknown")
    if job.config is None or not job.config.recipe:
        return unknown, 0
    try:
        plan = plan_for(job)
        recipe = plan.parsed
        config = LaunchConfig.from_recipe(
            recipe, model_path=plan.model_path, served_model_name=plan.served_model_name,
            service_port=int(run.service_port or plan.service_port), gpu_type=job.config.gpu_type,
        )
        cards = shape(recipe).total_gpus
    except (ValueError, TypeError, AttributeError, KeyError, NoResultFound):
        # Historical records can predate the current chart schema. Leave their
        # evidence inspectable without inventing an engine or a comparable model.
        return unknown, 0
    # Job YAML may include credentials. Expose the catalogued engine parameters
    # only, never the raw launch manifest, arbitrary flags, files or environment.
    if config.served_model_name == "model" and not plan.model_path:
        config = config.model_copy(update={"served_model_name": ""})
    flags = known_flags(config.engine)
    args = {k: v for k, v in config.engine_args.items() if k in flags}
    return config.model_copy(update={"extra_env": {}, "engine_args": args}), cards


async def load_run(session: AsyncSession, run_id: int) -> RunBundle | None:
    # results_part reads the job's evaluation pin synchronously. Load it even
    # if a selector has already put the Run in this session's identity map.
    run = await session.scalar(
        select(Run).where(Run.id == run_id).options(joinedload(Run.job))
    )
    if run is None:
        return None
    candidate = await session.get(Candidate, run.candidate_id) if run.candidate_id else None
    campaign = await session.get(Campaign, run.campaign_id) if run.campaign_id else None
    machine = await session.get(Node, run.node_id) if run.node_id else None
    result = (
        await session.execute(
            select(Result)
            # A probe's result is its run's result too (app/staging.py).
            .where(Result.run_id == run.id, Result.source.in_(("llmbench", PROBE)))
            .order_by(Result.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    overlay = await session.run_sync(lambda sync: plugins.run_overlay(sync, run, campaign))
    launch, cards = None, 0
    if run.job is not None and campaign is None and (overlay is None or overlay.launch is None):
        launch, cards = await session.run_sync(lambda _: _job_launch(run))
    decision = None
    if (launch is not None and overlay is None and run.job.workspace_id is not None
            and result is not None):
        from app.workspaces.core import legacy_report_judgement

        decision = await session.run_sync(lambda sync: legacy_report_judgement(sync, run, result))
    return RunBundle(
        run=run, candidate=candidate, campaign=campaign, machine=machine, result=result,
        overlay=overlay, job_launch=launch, job_cards=cards, workspace_decision=decision,
    )
