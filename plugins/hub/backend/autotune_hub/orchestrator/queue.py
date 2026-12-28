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
    Node,
    NodeState,
    Pool,
    QueueWaiter,
    as_utc,
    cards_used,
    command_recipe,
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


def runs_recipes(session: Session, node: Node, recipe: dict | None, files: dict | None) -> bool:
    """A draft without a start recipe checks whether any handoff is possible.

    Admission always supplies the actual recipe. A Deployment must be able
    to reproduce that command without losing chart settings or files.
    """
    if node.driver != "k8s" or not node.cluster_id:
        return False
    cluster = session.get(Cluster, node.cluster_id)
    return cluster is not None and (
        cluster.workload_kind == "llmservice"
        or (cluster.workload_kind == "deployment"
            and (recipe is None or command_recipe(recipe, files)))
    )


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


def ahead_of(session: Session, sub: BaselineSubmission, nodes: list[Node]) -> list[str]:
    if not nodes:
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

    node_ids = {n.id for n in nodes}
    pool_ids = {n.pool_id for n in nodes}
    for job in session.scalars(
        select(Job).where(Job.status == JobStatus.QUEUED.value,
                          Job.cancel_requested_at.is_(None))
    ).all():
        if job.node_ids:
            if not node_ids & set(job.node_ids):
                continue
        elif job.pool_id not in pool_ids:
            continue
        key = job_key(session, job)
        if key < mine:
            found.append((key, f"job #{job.id}"))

    found.sort()
    return [label for _, label in found]


def usable_for(session: Session, sub: BaselineSubmission) -> list[Node]:
    track = session.get(BaselineTrack, sub.track_id) if sub.track_id else None
    if track is not None:
        from autotune_hub.revisions import track_nodes

        nodes = track_nodes(session, track, include_away=False)
        if sub.gpu_type:
            nodes = [n for n in nodes if n.gpu_type == sub.gpu_type]
        return [n for n in nodes if n.gpu_count >= cards_on_machine(sub)]
    query = (
        select(Node)
        .join(Pool, Pool.id == Node.pool_id)
        .where(Node.state != NodeState.AWAY.value)
    )
    if sub.gpu_type:
        query = query.where(Pool.gpu_type == sub.gpu_type)
    return [n for n in session.scalars(query).all() if n.gpu_count >= cards_on_machine(sub)]
