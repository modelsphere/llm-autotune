"""Which nodes a run occupies — the questions multi-node made non-trivial.

Before multi-node, "the nodes of a run" was `runs.node_id`, a single column.
A gang makes that answer a set, and the set lives in `run_nodes`. These helpers
exist so the queries that must be gang-correct ask one place instead of each
growing their own join and drifting.
"""

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.db.models import TERMINAL_RUN_STATES, Run, RunNode


def run_ids_on_node(node_id: int) -> Select:
    """Select of run ids that occupy this node, as master OR worker."""
    return select(RunNode.run_id).where(RunNode.node_id == node_id)


def live_run_ids_on_node(node_id: int) -> Select:
    """The same, restricted to runs that are not finished."""
    return (
        select(RunNode.run_id)
        .join(Run, Run.id == RunNode.run_id)
        .where(
            RunNode.node_id == node_id,
            Run.status.not_in([state.value for state in TERMINAL_RUN_STATES]),
        )
    )


def nodes_of(session: Session, run_id: int) -> list[RunNode]:
    """A run's nodes, master first."""
    return list(
        session.scalars(
            select(RunNode).where(RunNode.run_id == run_id).order_by(RunNode.rank)
        ).all()
    )


def node_count(session: Session, run_id: int) -> int:
    return (
        session.scalars(
            select(func.count(RunNode.id)).where(RunNode.run_id == run_id)
        ).first()
        or 0
    )


def node_hosts_live_gang(session: Session, node_id: int) -> bool:
    """Is this node part of a live MULTI-node run right now?

    A pool's gang topology is not a reservation: its nodes stay ordinary
    single-node targets whenever no gang is live on them; while a gang IS live
    on a node, nothing else may be placed there.
    """
    gang_run_ids = (
        select(RunNode.run_id)
        .group_by(RunNode.run_id)
        .having(func.count(RunNode.id) > 1)
    )
    return (
        session.scalars(
            select(RunNode.id)
            .join(Run, Run.id == RunNode.run_id)
            .where(
                RunNode.node_id == node_id,
                Run.status.not_in([state.value for state in TERMINAL_RUN_STATES]),
                RunNode.run_id.in_(gang_run_ids),
            )
            .limit(1)
        ).first()
        is not None
    )
