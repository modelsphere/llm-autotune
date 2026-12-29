"""TuningAgent Arena tables, on the plugin's own metadata (`ArenaBase`) and
migration history (`alembic_version_arena`). References to platform or Hub rows
are loose integer IDs or slugs so Arena stays separable."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from app.plugin_api import JsonType as JsonCol
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class ArenaBase(DeclarativeBase):
    pass


class TournamentStatus(StrEnum):
    DRAFT = "draft"
    OPEN = "open"
    PAUSED = "paused"
    CLOSED = "closed"
    ARCHIVED = "archived"


class TrackSlotStatus(StrEnum):
    INITIALIZING = "initializing"
    ACTIVE = "active"
    PAUSED = "paused"
    RETIRED = "retired"


class EnrollmentStatus(StrEnum):
    ACTIVE = "active"
    WITHDRAWN = "withdrawn"
    ARCHIVED = "archived"
    SUPERSEDED = "superseded"


class ArenaRunStatus(StrEnum):
    SCHEDULED = "scheduled"
    WAITING_CLAIM = "waiting_claim"
    RUNNING = "running"
    SCORING = "scoring"
    COMPLETED = "completed"
    FAILED = "failed"
    INVALID = "invalid"
    CANCELLED = "cancelled"


TERMINAL_ARENA_RUN_STATES = frozenset(
    {
        ArenaRunStatus.COMPLETED.value,
        ArenaRunStatus.FAILED.value,
        ArenaRunStatus.INVALID.value,
        ArenaRunStatus.CANCELLED.value,
    }
)


class AgentCheckStatus(StrEnum):
    CANCELLED = "cancelled"
    QUEUED = "queued"
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"


class ArenaTournament(ArenaBase):
    """A regulated multi-track TuningAgent competition over Baseline Hub Tracks."""

    __tablename__ = "arena_tournaments"
    # arena_001 created both the slug constraint and an explicit unique index.
    __table_args__ = (UniqueConstraint("slug"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(128))
    description: Mapped[str] = mapped_column(Text, default="", server_default="")
    status: Mapped[str] = mapped_column(
        String(16), default=TournamentStatus.DRAFT.value, server_default="draft", index=True
    )
    budget: Mapped[dict | None] = mapped_column(JSON, default=dict)
    rules: Mapped[dict | None] = mapped_column(JSON, default=dict)
    schedule: Mapped[dict | None] = mapped_column(JSON, default=dict)
    scoring: Mapped[dict | None] = mapped_column(JSON, default=dict)
    scoring_version: Mapped[int] = mapped_column(Integer, default=2, server_default="2")
    scoring_history: Mapped[list] = mapped_column(JsonCol, default=list, server_default="[]")
    pin_sync_policy: Mapped[str] = mapped_column(
        String(16), default="auto_rejudge", server_default="auto_rejudge"
    )
    pool_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    pinned_node_ids: Mapped[list] = mapped_column(JSON, default=list)
    created_by: Mapped[str] = mapped_column(String(128), default="", server_default="")
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ArenaTrackSlot(ArenaBase):
    """One Baseline Hub Track pinned into an Arena Tournament."""

    __tablename__ = "arena_track_slots"
    __table_args__ = (
        UniqueConstraint("tournament_id", "track_slug", name="uq_arena_slot"),
        Index("uq_arena_track_id", "tournament_id", "track_id", unique=True),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tournament_id: Mapped[int] = mapped_column(
        ForeignKey("arena_tournaments.id", ondelete="CASCADE"), index=True
    )
    # Slug at adoption remains readable for pre-v007 slots lacking a verified identity.
    track_id: Mapped[int | None] = mapped_column(Integer)
    binding_history: Mapped[list] = mapped_column(JsonCol, default=list, server_default="[]")
    binding_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    __mapper_args__ = {"version_id_col": binding_version}

    track_slug: Mapped[str] = mapped_column(String(64), index=True)
    weight: Mapped[float] = mapped_column(Float, default=1.0, server_default="1")
    status: Mapped[str] = mapped_column(
        String(16), default=TrackSlotStatus.ACTIVE.value, server_default="active", index=True
    )
    pinned_revision_id: Mapped[str] = mapped_column(String(32), default="", server_default="")
    target_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_revision: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pinned_snapshot: Mapped[dict | None] = mapped_column(JSON, default=dict)
    pinned_reference_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    pinned_reference_measurement_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pinned_start_config_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    budget_override: Mapped[dict | None] = mapped_column(JSON, default=dict)
    pool_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    pinned_node_ids: Mapped[list] = mapped_column(JSON, default=list)
    init_submission_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    init_margin_points: Mapped[float] = mapped_column(Float, default=2.0, server_default="2")
    init_error: Mapped[str] = mapped_column(Text, default="", server_default="")
    added_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ArenaEnrollment(ArenaBase):
    """An enrolled AgentKind@version competing in a Tournament."""

    __tablename__ = "arena_enrollments"
    __table_args__ = (
        UniqueConstraint(
            "tournament_id", "agent_kind", "agent_version", name="uq_arena_enrollment"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    tournament_id: Mapped[int] = mapped_column(
        ForeignKey("arena_tournaments.id", ondelete="CASCADE"), index=True
    )
    agent_kind: Mapped[str] = mapped_column(String(64), index=True)
    agent_version: Mapped[str] = mapped_column(String(64))
    owner_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    owner: Mapped[str] = mapped_column(String(128), default="", server_default="")
    params: Mapped[dict | None] = mapped_column(JSON, default=dict)
    byo_llm_endpoint_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default=EnrollmentStatus.ACTIVE.value, server_default="active", index=True
    )
    supersedes_id: Mapped[int | None] = mapped_column(
        ForeignKey("arena_enrollments.id", ondelete="SET NULL"), nullable=True
    )
    enrolled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ArenaRun(ArenaBase):
    """One (Enrollment × TrackSlot) evaluation, executed as a standard Core Workspace."""

    __tablename__ = "arena_runs"
    historical_evidence: Mapped[dict | None] = mapped_column(JsonCol, nullable=True)

    id: Mapped[int] = mapped_column(primary_key=True)
    tournament_id: Mapped[int] = mapped_column(
        ForeignKey("arena_tournaments.id", ondelete="CASCADE"), index=True
    )
    enrollment_id: Mapped[int] = mapped_column(
        ForeignKey("arena_enrollments.id", ondelete="CASCADE"), index=True
    )
    track_slot_id: Mapped[int] = mapped_column(
        ForeignKey("arena_track_slots.id", ondelete="CASCADE"), index=True
    )
    workspace_id: Mapped[int | None] = mapped_column(Integer, nullable=True, unique=True)
    status: Mapped[str] = mapped_column(
        String(16), default=ArenaRunStatus.SCHEDULED.value, server_default="scheduled", index=True
    )
    pinned_revision_id: Mapped[str] = mapped_column(String(32), default="", server_default="")
    pinned_benchmark_hash: Mapped[str] = mapped_column(String(32), default="", server_default="")
    trigger_reason: Mapped[str] = mapped_column(
        String(32), default="enroll", server_default="enroll"
    )
    final_job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    final_result_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    final_config_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # The execution pin and original observations are never changed by rejudging.
    judgement_history: Mapped[list] = mapped_column(JsonCol, default=list, server_default="[]")
    scoring_revision_id: Mapped[str] = mapped_column(String(32), default="", server_default="")
    judged_objective: Mapped[float | None] = mapped_column(Float, nullable=True)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    judgement: Mapped[dict] = mapped_column(JSON, default=dict)
    raw_objective: Mapped[float | None] = mapped_column(Float, nullable=True)
    reference_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    normalized_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    feasible: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    metrics: Mapped[dict | None] = mapped_column(JSON, default=dict)
    usage: Mapped[dict | None] = mapped_column(JSON, default=dict)
    hub_handoff_status: Mapped[str] = mapped_column(
        String(24), default="none", server_default="none"
    )
    hub_entry_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    invalidated_reason: Mapped[str] = mapped_column(Text, default="", server_default="")
    error: Mapped[str] = mapped_column(Text, default="", server_default="")
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ArenaAgentCheck(ArenaBase):
    """A version check with a tournament supplying the mock engine placement."""

    __tablename__ = "arena_agent_checks"

    # Historical checks predate tournament-based placement.
    tournament_slug: Mapped[str | None] = mapped_column(String(64), nullable=True)

    id: Mapped[int] = mapped_column(primary_key=True)
    agent_kind: Mapped[str] = mapped_column(String(64), index=True)
    agent_version: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(
        String(16), default=AgentCheckStatus.QUEUED.value, server_default="queued", index=True
    )
    workspace_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checks: Mapped[list | None] = mapped_column(JSON, default=list)
    error: Mapped[str] = mapped_column(Text, default="", server_default="")
    triggered_by: Mapped[str] = mapped_column(String(128), default="", server_default="")
    created_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
