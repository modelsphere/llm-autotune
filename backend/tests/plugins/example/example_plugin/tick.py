"""The example plugin's tick step."""

from app.plugin_api import JOB_TERMINAL, Job, Supervisor
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from example_plugin.models import TickNote


def note_active_jobs(supervisor: Supervisor, session: Session) -> None:
    active = session.scalar(
        select(func.count())
        .select_from(Job)
        .where(Job.status.not_in(JOB_TERMINAL))
    )
    session.add(TickNote(active_jobs=active or 0))
