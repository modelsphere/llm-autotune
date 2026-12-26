"""Where a machine is in its lease, and what moves it next.

The supervisor decides this on every tick in order to *act*. The Resources
page needs the same answer in order to *show* it. Computing it twice would
drift, so the predicates live here and both callers read them.

A lease is the hand-over: whoever leases a machine to the platform gives it
over free, and the platform runs campaigns on it until the lease ends. It
never stops or restarts anything it did not launch.

Nothing in this module touches ssh or changes anything: it reads rows and
returns a description.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control.orchestrator.timing import run_minutes, window_minutes
from app.control.run_nodes import run_ids_on_node
from app.db.models import (
    TERMINAL_RUN_STATES,
    Campaign,
    CampaignStatus,
    Candidate,
    CandidateStatus,
    LeaseEndMode,
    LeaseState,
    Node,
    NodeState,
    Run,
)
from app.staging import SCREEN, stage_of_run


def now() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime | None) -> datetime | None:
    """Postgres hands back tz-aware datetimes, sqlite naive ones. Comparing
    the two raises, so normalize before any time arithmetic."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


# Written onto a run the user stopped by hand. The lifecycle reads it back:
# re-scheduling one tick later would silently undo their Stop.
USER_STOP_ERROR = "stopped by user"


# -- predicates ---------------------------------------------------------------


def campaigns_using(session: Session, node: Node) -> list[Campaign]:
    campaigns = session.scalars(
        select(Campaign).where(
            Campaign.status.in_(
                [
                    CampaignStatus.ACTIVE.value,
                    CampaignStatus.SCHEDULED.value,
                    CampaignStatus.DONE.value,
                ]
            )
        )
    ).all()
    return [c for c in campaigns if not c.machine_names or node.name in c.machine_names]


# -- the lease ----------------------------------------------------------------


def accepts_new_work(node: Node) -> bool:
    if node.state == NodeState.AWAY.value:
        return False
    return node.lease_state != LeaseState.DRAINING.value


def lease_expired(node: Node) -> bool:
    if node.lease_state != LeaseState.ACTIVE.value:
        return False
    due = as_utc(node.lease_due_at)
    return due is not None and now() >= due


def lease_deadline_passed(node: Node) -> bool:
    deadline = as_utc(node.lease_deadline_at)
    return deadline is not None and now() >= deadline


def drain_kills_running(node: Node) -> bool:
    if node.lease_state != LeaseState.DRAINING.value:
        return False
    if node.lease_end_mode == LeaseEndMode.EAGER.value:
        return True
    return lease_deadline_passed(node)


DEFAULT_LEASE_HOURS = 24

BUSY = "busy"  # our runs are on it
IDLE = "idle"  # ours, nothing running
RETURNABLE = "returnable"  # not ours; take it whenever


def readiness(session: Session, node: Node) -> str:
    if live_runs_on(session, node):
        return BUSY
    if node.lease_state in (LeaseState.NONE.value, LeaseState.RELEASED.value):
        return RETURNABLE
    return IDLE


def returnable_at(session: Session, node: Node) -> datetime | None:
    live = live_runs_on(session, node)
    if not live:
        return None
    latest = None
    for run in live:
        started = as_utc(run.started_at) or as_utc(run.created_at) or now()
        cap = (run.campaign.max_run_minutes if run.campaign else 0) or 150
        learned = run_minutes(run.campaign, stage_of_run(run)) if run.campaign else None
        limit = min(cap, learned) if learned is not None else cap
        finish = started + timedelta(minutes=limit)
        latest = finish if latest is None else max(latest, finish)
    return latest


MACHINE_UNAVAILABLE = "unavailable"
MACHINE_EXPIRING = "expiring"
MACHINE_EXPIRED = "expired"


@dataclass
class MachineWarning:
    machine: str
    status: str
    detail: str

    def as_dict(self) -> dict:
        return {"machine": self.machine, "status": self.status, "detail": self.detail}


def leased_target_count(nodes: list[Node], node_names: list[str]) -> int:
    active = [n for n in nodes if n.lease_state == LeaseState.ACTIVE.value]
    wanted = {nm for nm in (node_names or []) if nm}
    if not wanted:
        return len(active)
    return sum(1 for n in active if n.name in wanted)


def machine_warnings(
    nodes: list[Node],
    node_names: list[str],
    *,
    finish_by: datetime | None = None,
) -> list[dict]:
    by_name = {n.name: n for n in nodes}
    wanted = [nm for nm in (node_names or []) if nm]
    warnings: list[MachineWarning] = []

    if not wanted:
        if not any(n.lease_state == LeaseState.ACTIVE.value for n in nodes):
            warnings.append(MachineWarning(
                "", MACHINE_UNAVAILABLE,
                "no node is leased to the platform — lease one from the Resources page",
            ))
        return [w.as_dict() for w in warnings]

    for name in wanted:
        node = by_name.get(name)
        if node is None:
            warnings.append(MachineWarning(
                name, MACHINE_UNAVAILABLE,
                f"{name} is not registered — add and lease it from the Resources page",
            ))
            continue
        if node.lease_state != LeaseState.ACTIVE.value:
            warnings.append(MachineWarning(
                name, MACHINE_UNAVAILABLE,
                f"{name} is not leased (it is {node.state}); lease it before the run",
            ))
            continue
        due = as_utc(node.lease_due_at)
        if due is None:
            continue
        if now() >= due:
            warnings.append(MachineWarning(
                name, MACHINE_EXPIRED,
                f"{name}'s lease is past due and will be handed back on the next tick",
            ))
        elif finish_by is not None and due < finish_by:
            warnings.append(MachineWarning(
                name, MACHINE_EXPIRING,
                f"{name}'s lease is due {due:%Y-%m-%d %H:%M} UTC, before this run would "
                f"finish (~{finish_by:%Y-%m-%d %H:%M} UTC); it will be handed back mid-run",
            ))
    return [w.as_dict() for w in warnings]


def window_allows_run_of(campaign: Campaign, minutes: int) -> bool:
    """Is the window open, with `minutes` still to spare before it closes?

    Taken as a parameter rather than read off the campaign because the two
    stages of a staged campaign take very different amounts of time: a
    screening sweep fits where a replay does not, and starting the replay
    anyway means killing it at the cutoff having learned nothing.
    """
    moment = now()
    start, end = as_utc(campaign.window_start), as_utc(campaign.window_end)
    if start is not None and moment < start:
        return False
    if end is None:
        return True
    return moment + timedelta(minutes=minutes) <= end


def window_allows_new_run(campaign: Campaign, default_max_run_minutes: int) -> bool:
    """Is there room before the window closes to finish one more run?"""
    return window_allows_run_of(
        campaign,
        window_minutes(campaign, SCREEN, campaign.max_run_minutes, default_max_run_minutes),
    )


def has_valid_candidates(session: Session, campaign: Campaign) -> bool:
    return (
        session.scalars(
            select(Candidate)
            .where(
                Candidate.campaign_id == campaign.id,
                Candidate.status == CandidateStatus.VALID.value,
            )
            .limit(1)
        ).first()
        is not None
    )


def policy_campaign_wants_machine(session: Session, campaign: Campaign) -> bool:
    """Does this policy campaign still need a machine for its current window?

    Policy campaigns have no Candidate queue — their "work" is one container
    per window — so the has_valid_candidates gate reads them as idle and would
    never capture/clear production for them. The equivalent question is: does
    the current window lack a *terminal* session? (A live session still needs
    the machine; a terminal one is the night being over.)
    """
    if not campaign.policy_id:
        return False
    from app.db.models import TERMINAL_SESSION_STATES, PolicySession

    window = as_utc(campaign.window_start)
    rows = session.scalars(
        select(PolicySession).where(PolicySession.campaign_id == campaign.id)
    ).all()
    current = [r for r in rows if as_utc(r.window_start) == window]
    return not any(
        r.status in {s.value for s in TERMINAL_SESSION_STATES} for r in current
    )


def node_has_live_session(session: Session, node: Node) -> bool:
    """Is a policy container (or its night) currently holding this node?"""
    from app.db.models import TERMINAL_SESSION_STATES, PolicySession

    live = session.scalars(
        select(PolicySession)
        .where(
            PolicySession.node_id == node.id,
            PolicySession.status.not_in([s.value for s in TERMINAL_SESSION_STATES]),
        )
        .limit(1)
    ).first()
    return live is not None


machine_has_live_session = node_has_live_session


def campaigns_waiting_on(
    session: Session, node: Node, default_max_run_minutes: int
) -> list[Campaign]:
    return [
        campaign
        for campaign in campaigns_using(session, node)
        if campaign.status == CampaignStatus.ACTIVE.value
        and window_allows_new_run(campaign, default_max_run_minutes)
        and (
            has_valid_candidates(session, campaign)
            or policy_campaign_wants_machine(session, campaign)
        )
    ]


def frozen_by_pause(session: Session, node: Node) -> bool:
    using = [
        c
        for c in session.scalars(
            select(Campaign).where(
                Campaign.status.in_(
                    [
                        CampaignStatus.ACTIVE.value,
                        CampaignStatus.SCHEDULED.value,
                        CampaignStatus.PAUSED.value,
                    ]
                )
            )
        ).all()
        if not c.machine_names or node.name in c.machine_names
    ]
    if not any(c.status == CampaignStatus.PAUSED.value for c in using):
        return False
    return not any(
        c.status in (CampaignStatus.ACTIVE.value, CampaignStatus.SCHEDULED.value)
        for c in using
    )


@dataclass(frozen=True)
class HandBack:
    summary: str

    def as_dict(self) -> dict:
        return {"summary": self.summary}


def hand_back(session: Session, node: Node) -> HandBack:
    live = live_runs_on(session, node)
    if live:
        return HandBack(
            f"{len(live)} run(s) of ours stop (or finish, ending politely), then the "
            "node goes back. Nothing else on it is touched."
        )
    return HandBack("Nothing of ours is running; the node goes straight back.")


STEPS = ("Leased", "Running campaigns", "Handed back")

WAITING = "waiting"
WORKING = "working"
BLOCKED = "blocked"
DONE = "done"


@dataclass(frozen=True)
class NodeLifecycle:
    node_id: int
    step: int
    state: str
    headline: str
    detail: str
    campaigns: list[dict] = field(default_factory=list)
    readiness: str = IDLE
    returnable_at: datetime | None = None
    hand_back: HandBack = field(default_factory=lambda: HandBack(""))

    def as_dict(self) -> dict:
        return {
            "node_id": self.node_id,
            "step": self.step,
            "state": self.state,
            "headline": self.headline,
            "detail": self.detail,
            "campaigns": self.campaigns,
            "readiness": self.readiness,
            "returnable_at": (
                self.returnable_at.isoformat() if self.returnable_at else None
            ),
            "hand_back": self.hand_back.as_dict(),
        }


MachineLifecycle = NodeLifecycle


def _named(campaigns: list[Campaign]) -> list[dict]:
    return [{"id": c.id, "name": c.name} for c in campaigns]


def _clock(moment: datetime | None) -> str:
    return "" if moment is None else moment.strftime("%H:%M UTC")


def live_runs_on(session: Session, node: Node) -> list[Run]:
    return list(
        session.scalars(
            select(Run).where(
                Run.id.in_(run_ids_on_node(node.id)),
                Run.status.not_in([s.value for s in TERMINAL_RUN_STATES]),
            )
        ).all()
    )


def teardown_pending_on(session: Session, node: Node) -> list[Run]:
    return list(
        session.scalars(
            select(Run).where(
                Run.id.in_(run_ids_on_node(node.id)),
                Run.teardown_pending.is_(True),
            )
        ).all()
    )


def describe(
    session: Session, node: Node, default_max_run_minutes: int
) -> NodeLifecycle:
    waiting = campaigns_waiting_on(session, node, default_max_run_minutes)
    live = live_runs_on(session, node)

    def out(step, state, headline, detail):
        return NodeLifecycle(
            node_id=node.id,
            step=step,
            state=state,
            headline=headline,
            detail=detail,
            campaigns=_named(waiting),
            readiness=readiness(session, node),
            returnable_at=returnable_at(session, node),
            hand_back=hand_back(session, node),
        )

    if node.state == NodeState.AWAY.value:
        if node.lease_state == LeaseState.RELEASED.value:
            return out(2, DONE, "Handed back",
                       "The lease has ended. Lease it again to run work here.")
        return out(0, WAITING, "Not leased",
                   "Lease it to let work run here.")

    if node.lease_state == LeaseState.DRAINING.value:
        eager = node.lease_end_mode == LeaseEndMode.EAGER.value
        if live:
            if eager or lease_deadline_passed(node):
                return out(2, WORKING, "Stopping runs to hand the node back",
                           f"{len(live)} run(s) are being stopped.")
            until = returnable_at(session, node)
            return out(2, WORKING, "Finishing up before hand-back",
                       f"{len(live)} run(s) still going and no new ones will start."
                       + (f" Free by {_clock(until)}." if until else ""))
        return out(2, WORKING, "Handing the node back",
                   "Nothing is running; the lease closes on its own.")

    if live:
        cards = sum(len(r.gpu_indices or []) for r in live)
        return out(1, WORKING, f"{len(live)} run(s) in flight",
                   f"Runs hold {cards} of {node.gpu_count} cards.")
    if waiting:
        return out(1, WORKING, "Ready",
                   "Work wants this node; runs start on the next tick.")
    return out(1, WAITING, "Leased, idle",
               "Ready to accept runs from its pool.")


def describe_all(session: Session, default_max_run_minutes: int) -> list[NodeLifecycle]:
    nodes = session.scalars(select(Node).order_by(Node.id)).all()
    return [describe(session, n, default_max_run_minutes) for n in nodes]
