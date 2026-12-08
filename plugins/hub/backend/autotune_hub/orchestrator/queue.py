"""Baseline Hub submissions in the platform's machine queue.

The platform's queue (Supervisor._schedule) serves campaigns and policy
sessions oldest first; these hooks put queued Hub submissions in it:

- a queued submission is a waiter that arrived when it was submitted, and is
  admitted by the Hub controller (`try_admit`) when a machine it may use is
  free (`queue_waiters`);
- an admitted submission's campaign holds its machine until its first
  run is placed (`reservations`), so nobody fills the gap;
- that campaign keeps the submission's arrival in the queue (`queue_arrival`).

`ahead_of` and `usable_for` tell the Hub page who stands before a submission.
"""

from __future__ import annotations

from datetime import datetime

from app.plugin_api import (
    Campaign,
    CampaignStatus,
    Candidate,
    CandidateStatus,
    Cluster,
    Job,
    JobStatus,
    Machine,
    MachineState,
    PolicySession,
    PolicySessionStatus,
    QueueWaiter,
    Reservation,
    Run,
    as_utc,
    campaign_key,
    cards_used,
    job_key,
    now,
    session_key,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from autotune_hub.models import (
    BaselineSubmission,
    BaselineSubmissionStatus,
    BaselineTrack,
)

# A submission was a person waiting before its campaign existed: at the same
# instant it goes before a campaign (1) or a policy session (2).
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


def _ever_placed(session: Session, campaign_id: int) -> bool:
    return (
        session.scalars(select(Run.id).where(Run.campaign_id == campaign_id).limit(1)).first()
        is not None
    )


def reservations(session: Session, machine: Machine) -> list[Reservation]:
    """Admitted submissions holding this machine for a run not yet placed."""
    out = []
    for sub in session.scalars(
        select(BaselineSubmission)
        .where(
            BaselineSubmission.status == BaselineSubmissionStatus.RUNNING.value,
            BaselineSubmission.campaign_id.is_not(None),
        )
        .order_by(BaselineSubmission.id)
    ).all():
        campaign = session.get(Campaign, sub.campaign_id)
        if campaign is None or campaign.status != CampaignStatus.ACTIVE.value:
            continue
        if machine.name not in (campaign.machine_names or []):
            continue
        if _ever_placed(session, campaign.id):
            continue
        out.append(
            Reservation(
                campaign_id=campaign.id,
                label=f"submission #{sub.id}",
                cards=cards_on_machine(sub),
                share=bool(sub.share_machine),
            )
        )
    return out


def queue_arrival(session: Session, campaign: Campaign) -> datetime | None:
    """A submission's campaign keeps the submission's place in line."""
    return session.scalars(
        select(BaselineSubmission.created_at).where(
            BaselineSubmission.campaign_id == campaign.id
        )
    ).first()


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


def _pinned(campaign: Campaign, machines: list[Machine]) -> set[str]:
    names = {m.name for m in machines}
    return names & set(campaign.machine_names) if campaign.machine_names else names


def ahead_of(session: Session, sub: BaselineSubmission, machines: list[Machine]) -> list[str]:
    """Who is ahead of this queued submission for the machines it could use,
    oldest first — an approximation of the worker's pass that leaves out its
    per-tick gates (dataset pins, canaries), so it may count a waiter the
    worker would skip this tick, never miss one it would serve first."""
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

    for campaign in session.scalars(
        select(Campaign).where(Campaign.status == CampaignStatus.ACTIVE.value)
    ).all():
        if not _pinned(campaign, machines):
            continue
        ready = session.scalars(
            select(Candidate.id).where(
                Candidate.campaign_id == campaign.id,
                Candidate.status == CandidateStatus.VALID.value,
            ).limit(1)
        ).first()
        if ready is None:
            continue
        key = campaign_key(session, campaign)
        if key < mine:
            found.append((key, f"campaign “{campaign.name}”"))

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

    for row in session.scalars(
        select(PolicySession).where(
            PolicySession.status == PolicySessionStatus.PENDING.value,
            PolicySession.machine_id.is_(None),
        )
    ).all():
        campaign = session.get(Campaign, row.campaign_id)
        if campaign is None or not _pinned(campaign, machines):
            continue
        if session_key(row) < mine:
            found.append((session_key(row), f"policy session #{row.id}"))

    found.sort()
    return [label for _, label in found]


def usable_for(session: Session, sub: BaselineSubmission) -> list[Machine]:
    """The machines of the asked card type that are the platform's to use —
    only the track's pinned machine, when it has one."""
    query = select(Machine).where(Machine.state != MachineState.AWAY.value)
    if sub.gpu_type:
        query = query.where(Machine.gpu_type == sub.gpu_type)
    track = session.get(BaselineTrack, sub.track_id) if sub.track_id else None
    if track is not None and track.pinned_machine_id:
        query = query.where(Machine.id == track.pinned_machine_id)
    return [m for m in session.scalars(query).all() if m.gpu_count >= cards_on_machine(sub)]
