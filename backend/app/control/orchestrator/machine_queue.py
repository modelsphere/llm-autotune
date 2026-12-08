"""The machine queue's order: who has been waiting longest.

Supervisor._schedule hands machines out oldest waiter first. Waiters, and
when each joined:
- a queued job — when it was made, or back after its last run;
- a waiting allocation — when it was asked for;
- whatever a plugin adds (`Plugin.queue_waiters`) — when it says.

Ties at the same instant break by rank, then id: a plugin's waiter (rank 0
by default) before a job or an allocation (1).
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app.control.orchestrator.lifecycle import as_utc, now
from app.db.models import Allocation, Job

JOB = ALLOCATION = 1


def job_key(session: Session, job: Job) -> tuple:
    from app.control.orchestrator.jobs import waiting_since as job_waiting_since

    return (job_waiting_since(session, job), JOB, job.id)


def allocation_key(row: Allocation) -> tuple:
    return (as_utc(row.created_at) or now(), ALLOCATION, row.id)


def waiter_key(waiter) -> tuple:
    """A plugin's QueueWaiter, in the same order as the platform's own."""
    return (as_utc(waiter.arrival) or now(), waiter.rank, waiter.ident)
