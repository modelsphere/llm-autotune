"""Allocations: cards held on node(s) from a Pool until a deadline.

A workspace holds its cards this way: one allocation, granted by the queue in
arrival order alongside jobs and Hub entries, kept until its deadline or until
it is released. While held, its cards count as taken wherever the scheduler
counts cards (`held_on`, `taken_on`), so nothing else is placed on them.

    waiting -> held -> released     (released while waiting, too)
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control.orchestrator.lifecycle import as_utc, now
from app.db.models import Allocation, AllocationStatus, Event, Node

logger = logging.getLogger(__name__)

# Fixed descriptions safe to share with a waiting workspace, including its agent.
EXCLUSIVE = "exclusive node access required"
SHORTAGE = "insufficient unreserved cards"
EARLIER = "waiting for an earlier request"


def wait_reason(blockers: dict[str, str]) -> str:
    """Only report a common reason across candidates. Internal ticket details
    can name other allocations, users and hosts."""
    reasons = set(blockers.values())
    if len(reasons) == 1:
        reason = reasons.pop()
        if reason in (EXCLUSIVE, SHORTAGE, EARLIER, "busy"):
            return reason
    return ""


class AllocationRefused(ValueError):
    """The allocation cannot be made as asked; the message says why."""


def request_allocation(
    session: Session,
    *,
    pool_id: int | None = None,
    node_ids: list[int] | None = None,
    nodes_count: int = 1,
    gang_name: str = "",
    cards: int,
    minutes: int,
    share_machine: bool = False,
    origin_kind: str = "",
    origin_ref: str = "",
    actor: str = "",
    annotations: dict[str, Any] | None = None,
) -> Allocation:
    """A waiting allocation, flushed, committing with the caller."""
    ids = [int(i) for i in (node_ids or [])]
    if (annotations or {}).get("candidate_pool_ids"):
        if pool_id is not None or ids or gang_name:
            raise AllocationRefused("alternative pools cannot override an explicit pin")
    else:
        from app.control import pools as pool_book

        try:
            pool, resolved = pool_book.resolve_placement(
                session, pool_ref=pool_id, node_refs=ids
            )
        except pool_book.PlacementRefused as exc:
            raise AllocationRefused(str(exc)) from exc
        pool_id, ids = pool.id, [n.id for n in resolved]
        if ids and len(ids) < nodes_count:
            raise AllocationRefused("fewer candidates than requested nodes")
    if nodes_count < 1:
        raise AllocationRefused("nodes_count must be >= 1")
    if cards < 0:
        raise AllocationRefused("an allocation cannot hold negative cards")
    if minutes <= 0:
        raise AllocationRefused("an allocation needs a deadline")
    row = Allocation(
        pool_id=pool_id,
        node_ids=ids,
        nodes_count=int(nodes_count),
        gang_name=gang_name.strip(),
        cards=int(cards),
        minutes=int(minutes),
        share_machine=share_machine,
        status=AllocationStatus.WAITING.value,
        held_cards={},
        origin_kind=origin_kind,
        origin_ref=origin_ref[:255],
        created_by=actor[:128],
        annotations=dict(annotations or {}),
        created_at=now(),
    )
    session.add(row)
    session.flush()
    session.add(Event(actor=actor or "worker", kind="allocation_requested", payload={
        "allocation": row.id,
        "pool_id": pool_id,
        "node_ids": ids,
        "nodes_count": int(nodes_count),
        "gang_name": gang_name.strip(),
        "cards": cards,
        "minutes": minutes,
    }))
    return row


def release_allocation(session: Session, row: Allocation, *, reason: str = "released") -> None:
    """Give the cards back (or stop waiting for them)."""
    if row.status == AllocationStatus.RELEASED.value:
        return
    row.status = AllocationStatus.RELEASED.value
    row.release_reason = reason[:64]
    row.released_at = now()
    session.add(Event(actor="worker", kind="allocation_released", payload={
        "allocation": row.id, "reason": reason, "cards": dict(row.held_cards or {}),
    }))


def grant(session: Session, row: Allocation, cards: dict[str, list[int]]) -> None:
    """The queue's turn came and these cards were free: held from now until
    the deadline."""
    moment = now()
    row.status = AllocationStatus.HELD.value
    row.held_cards = {name: list(indices) for name, indices in cards.items()}
    row.granted_at = moment
    row.deadline = moment + timedelta(minutes=row.minutes)
    session.add(Event(actor="worker", kind="allocation_granted", payload={
        "allocation": row.id, "cards": row.held_cards, "pool_id": row.pool_id,
        "node_ids": (row.annotations or {}).get("assigned_node_ids", []),
        "deadline": row.deadline.isoformat(),
    }))


def waiting(session: Session) -> list[Allocation]:
    return list(session.scalars(
        select(Allocation).where(Allocation.status == AllocationStatus.WAITING.value)
        .order_by(Allocation.id)
    ).all())


def held_on(session: Session, node: Node) -> list[Allocation]:
    """Allocations holding cards on this node now."""
    return [
        row for row in session.scalars(
            select(Allocation).where(Allocation.status == AllocationStatus.HELD.value)
        ).all()
        if node.name in (row.held_cards or {})
    ]


def taken_on(session: Session, node: Node) -> set[int]:
    """The card indices allocations hold on this node."""
    return {
        index
        for row in held_on(session, node)
        for index in (row.held_cards or {}).get(node.name, [])
    }


def expire(session: Session) -> None:
    """Release every held allocation past its deadline."""
    moment = now()
    for row in session.scalars(
        select(Allocation).where(Allocation.status == AllocationStatus.HELD.value)
    ).all():
        deadline = as_utc(row.deadline)
        if deadline is not None and moment >= deadline:
            release_allocation(session, row, reason="deadline")
            logger.info("allocation %d reached its deadline; cards released", row.id)
