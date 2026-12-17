"""Baseline Hub submissions in the platform's machine queue.

The platform's queue (Supervisor._schedule) serves jobs and allocations
oldest first; `queue_waiters` puts queued Hub submissions in it: a queued
submission is a waiter that arrived when it was submitted, and is admitted
by the Hub controller (`try_admit`), which places its job, when a machine it
may use is free.

`ahead_of` and `usable_for` tell the Hub page who stands before a submission.
"""

from __future__ import annotations

from app.plugin_api import (
    Cluster,
    Job,
    JobStatus,
    Machine,
    MachineState,
    QueueWaiter,
    as_utc,
    cards_used,
    job_key,
    now,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from autotune_hub.models import (
    BaselineSubmission,
    BaselineSubmissionStatus,
    BaselineTrack,
)

# At the same instant a submission goes before a job or an allocation (1).
SUBMISSION = 0


def _cards_per_node(sub: BaselineSubmission) -> int:
    world = cards_used(sub.engine_args or {})
    return max(1, world // max(1, sub.machine_count or 1)) if world else max(1, sub.gpu_count)


def is_gang(sub: BaselineSubmission) -> bool:
    """A multi-node entry of flags is a gang on a node group, one machine per
    rank. A recipe is one launch: its chart's LeaderWorkerSet spreads the pods
    over the nodes of the one machine (an LLMService pool) it runs on."""
    return max(1, sub.machine_count or 1) > 1 and not sub.recipe


def cards_on_machine(sub: BaselineSubmission) -> int:
    """What the one machine an entry is placed on must hold: a recipe's every
    pod, a gang's slice, or the whole single-node ask."""
    if sub.recipe:
        return max(1, sub.gpu_count) * max(1, sub.machine_count or 1)
    return _cards_per_node(sub) if is_gang(sub) else sub.gpu_count


def runs_recipes(session: Session, machine: Machine) -> bool:
    """Whether a machine launches a recipe as written: a k8s machine on a
    cluster whose runs are LLMServices. The older kinds take flags, env and
    volumes only, and would drop the rest of the recipe."""
    if machine.driver != "k8s" or not machine.cluster_id:
        return False
    cluster = session.get(Cluster, machine.cluster_id)
    return cluster is not None and cluster.workload_kind == "llmservice"


def submission_key(sub: BaselineSubmission) -> tuple:
    return (as_utc(sub.created_at) or now(), SUBMISSION, sub.id)


def queue_waiters(supervisor, session: Session) -> list[QueueWaiter]:
    from autotune_hub.orchestrator.controller import controller_of

    hub = controller_of(supervisor)
    return [
        QueueWaiter(
            arrival=sub.created_at,
            rank=SUBMISSION,
            ident=sub.id,
            label=f"submission #{sub.id}",
            try_admit=lambda db, blocked, busy, sub=sub: hub.try_admit(db, sub, blocked, busy),
        )
        for sub in hub.queued(session)
    ]


def ahead_of(session: Session, sub: BaselineSubmission, machines: list[Machine]) -> list[str]:
    """Who is ahead of this queued submission for the machines it could use,
    oldest first — an approximation of the worker's pass, so it may count a
    waiter the worker would skip this tick, never miss one it would serve
    first."""
    if not machines:
        return []
    mine = submission_key(sub)
    found: list[tuple[tuple, str]] = []

    for other in session.scalars(
        select(BaselineSubmission).where(
            BaselineSubmission.status == BaselineSubmissionStatus.QUEUED.value,
            BaselineSubmission.abort_requested_at.is_(None),
            BaselineSubmission.id != sub.id,
            BaselineSubmission.gpu_type == sub.gpu_type,
        )
    ).all():
        if submission_key(other) < mine:
            found.append((submission_key(other), f"submission #{other.id}"))

    names = {m.name for m in machines}
    for job in session.scalars(
        select(Job).where(Job.status == JobStatus.QUEUED.value,
                          Job.cancel_requested_at.is_(None))
    ).all():
        if not names & set(job.machine_names or []):
            continue
        key = job_key(session, job)
        if key < mine:
            found.append((key, f"job #{job.id}"))

    found.sort()
    return [label for _, label in found]


def usable_for(session: Session, sub: BaselineSubmission) -> list[Machine]:
    """The machines of the asked card type that are the platform's to use —
    honoring the track's unified machine pool or pin(s) when set."""
    track = session.get(BaselineTrack, sub.track_id) if sub.track_id else None
    if track is not None:
        from autotune_hub.revisions import track_machines

        machines = track_machines(session, track, include_away=False)
        if sub.gpu_type:
            machines = [m for m in machines if m.gpu_type == sub.gpu_type]
        return [m for m in machines if m.gpu_count >= cards_on_machine(sub)]
    query = select(Machine).where(Machine.state != MachineState.AWAY.value)
    if sub.gpu_type:
        query = query.where(Machine.gpu_type == sub.gpu_type)
    return [m for m in session.scalars(query).all() if m.gpu_count >= cards_on_machine(sub)]
