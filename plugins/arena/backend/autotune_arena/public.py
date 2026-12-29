"""What another plugin may import from Arena, and nothing else."""

from autotune_arena.models import (
    AgentCheckStatus,
    ArenaAgentCheck,
    ArenaBase,
    ArenaEnrollment,
    ArenaRun,
    ArenaRunStatus,
    ArenaTournament,
    ArenaTrackSlot,
    EnrollmentStatus,
    TournamentStatus,
    TrackSlotStatus,
)


def create_tables(bind) -> None:
    ArenaBase.metadata.create_all(bind)


__all__ = [
    "AgentCheckStatus",
    "ArenaAgentCheck",
    "ArenaBase",
    "ArenaEnrollment",
    "ArenaRun",
    "ArenaRunStatus",
    "ArenaTournament",
    "ArenaTrackSlot",
    "EnrollmentStatus",
    "TournamentStatus",
    "TrackSlotStatus",
    "create_tables",
]
