"""Load everything the parts of one run are built from, in one place.

A run's context is spread over five tables: the run, its candidate and
campaign, the machine it ran on, and its benchmark result — plus what an
enabled plugin knows about it (app/agent/overlay.py). `RunBundle` is those,
loaded once; the part builders are pure functions over it and never touch the
session.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app import plugins
from app.agent.overlay import RunOverlay
from app.db.models import Campaign, Candidate, Job, Node, Result, Run
from app.staging import PROBE


@dataclass
class RunBundle:
    run: Run
    candidate: Candidate | None
    campaign: Campaign | None
    machine: Node | None
    result: Result | None  # latest llmbench result, if any
    overlay: RunOverlay | None = None  # what a plugin knows about the run


async def load_run(session: AsyncSession, run_id: int) -> RunBundle | None:
    # results_part reads the job's evaluation pin synchronously. Load it even
    # if a selector has already put the Run in this session's identity map.
    run = await session.scalar(
        select(Run).where(Run.id == run_id).options(
            joinedload(Run.job).load_only(Job.benchmark_pin)
        )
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
    return RunBundle(
        run=run, candidate=candidate, campaign=campaign, machine=machine, result=result,
        overlay=overlay,
    )
