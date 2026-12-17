"""Allocations: cards held on named machines until a deadline.

A workspace holds its cards this way: one allocation, granted by the machine
queue in arrival order alongside jobs and Hub entries, kept until its
deadline or until it is released. While held, its cards count as taken
wherever the scheduler counts cards (`held_on`, `taken_on`), so nothing else
is placed on them; what runs inside it is its holder's business.

    waiting ─▶ held ─▶ released     (released while waiting, too)

The deadline is the safety net: whatever the holder does or fails to do, the
cards come back then (`expire`).
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control.orchestrator.lifecycle import as_utc, now
from app.db.models import Allocation, AllocationStatus, Event, Machine

logger = logging.getLogger(__name__)


class AllocationRefused(ValueError):
    """The allocation cannot be made as asked; the message says why."""


def request_allocation(
    session: Session,
    *,
    machine_names: list[str] | None = None,
    machine_pool_id: int | None = None,
    selection_mode: str = "all",
    cards: int,
    minutes: int,
    share_machine: bool = False,
    origin_kind: str = "",
    origin_ref: str = "",
    actor: str = "",
    annotations: dict[str, Any] | None = None,
) -> Allocation:
    """A waiting allocation, flushed, committing with the caller."""
    names = list(machine_names or [])
    if not names and machine_pool_id is None:
        raise AllocationRefused(
            "an allocation names the machines or machine pool it holds cards on"
        )
    if selection_mode not in ("all", "any"):
        raise AllocationRefused("selection_mode must be 'all' or 'any'")
    if cards < 0:
        raise AllocationRefused("an allocation cannot hold negative cards")
    if minutes <= 0:
        raise AllocationRefused("an allocation needs a deadline")
    row = Allocation(
        machine_names=names,
        machine_pool_id=machine_pool_id,
        selection_mode=selection_mode,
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
        "allocation": row.id, "machines": names, "machine_pool_id": machine_pool_id,
        "selection_mode": selection_mode, "cards": cards, "minutes": minutes,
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
        "allocation": row.id, "cards": row.held_cards,
        "deadline": row.deadline.isoformat(),
    }))


def waiting(session: Session) -> list[Allocation]:
    return list(session.scalars(
        select(Allocation).where(Allocation.status == AllocationStatus.WAITING.value)
        .order_by(Allocation.id)
    ).all())


def held_on(session: Session, machine: Machine) -> list[Allocation]:
    """Allocations holding cards on this machine now."""
    return [
        row for row in session.scalars(
            select(Allocation).where(Allocation.status == AllocationStatus.HELD.value)
        ).all()
        if machine.name in (row.held_cards or {})
    ]


def taken_on(session: Session, machine: Machine) -> set[int]:
    """The card indices allocations hold on this machine."""
    return {
        index
        for row in held_on(session, machine)
        for index in (row.held_cards or {}).get(machine.name, [])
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
