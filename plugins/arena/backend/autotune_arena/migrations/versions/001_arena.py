"""Initial Arena plugin schema: tournaments, track slots, enrollments, runs, agent checks."""

import sqlalchemy as sa
from alembic import op

revision = "arena_001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "arena_tournaments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(64), nullable=False, unique=True),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("status", sa.String(16), nullable=False, server_default="draft"),
        sa.Column("budget", sa.JSON(), nullable=True),
        sa.Column("rules", sa.JSON(), nullable=True),
        sa.Column("schedule", sa.JSON(), nullable=True),
        sa.Column("scoring", sa.JSON(), nullable=True),
        sa.Column("pin_sync_policy", sa.String(16), nullable=False, server_default="auto_rejudge"),
        sa.Column("machine_pool_id", sa.Integer(), nullable=True),
        sa.Column("pinned_machine_names", sa.JSON(), nullable=True),
        sa.Column("created_by", sa.String(128), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_arena_tournaments_slug", "arena_tournaments", ["slug"], unique=True)
    op.create_index("ix_arena_tournaments_status", "arena_tournaments", ["status"])
    op.create_index(
        "ix_arena_tournaments_machine_pool_id", "arena_tournaments", ["machine_pool_id"]
    )

    op.create_table(
        "arena_track_slots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tournament_id",
            sa.Integer(),
            sa.ForeignKey("arena_tournaments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("track_slug", sa.String(64), nullable=False),
        sa.Column("weight", sa.Float(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("pinned_revision_id", sa.String(32), nullable=False, server_default=""),
        sa.Column("pinned_snapshot", sa.JSON(), nullable=True),
        sa.Column("pinned_reference_value", sa.Float(), nullable=True),
        sa.Column("pinned_reference_measurement_id", sa.Integer(), nullable=True),
        sa.Column("pinned_start_config_id", sa.Integer(), nullable=True),
        sa.Column("budget_override", sa.JSON(), nullable=True),
        sa.Column("machine_pool_id", sa.Integer(), nullable=True),
        sa.Column("pinned_machine_names", sa.JSON(), nullable=True),
        sa.Column("init_submission_id", sa.Integer(), nullable=True),
        sa.Column("init_margin_points", sa.Float(), nullable=False, server_default="2"),
        sa.Column("init_error", sa.Text(), nullable=False, server_default=""),
        sa.Column("added_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("tournament_id", "track_slug", name="uq_arena_slot"),
    )
    op.create_index("ix_arena_track_slots_tournament_id", "arena_track_slots", ["tournament_id"])
    op.create_index("ix_arena_track_slots_track_slug", "arena_track_slots", ["track_slug"])
    op.create_index("ix_arena_track_slots_status", "arena_track_slots", ["status"])

    op.create_table(
        "arena_enrollments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tournament_id",
            sa.Integer(),
            sa.ForeignKey("arena_tournaments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("agent_kind", sa.String(64), nullable=False),
        sa.Column("agent_version", sa.String(64), nullable=False),
        sa.Column("owner_id", sa.Integer(), nullable=True),
        sa.Column("owner", sa.String(128), nullable=False, server_default=""),
        sa.Column("params", sa.JSON(), nullable=True),
        sa.Column("byo_llm_endpoint_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column(
            "supersedes_id",
            sa.Integer(),
            sa.ForeignKey("arena_enrollments.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("enrolled_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint(
            "tournament_id", "agent_kind", "agent_version", name="uq_arena_enrollment"
        ),
    )
    op.create_index("ix_arena_enrollments_tournament_id", "arena_enrollments", ["tournament_id"])
    op.create_index("ix_arena_enrollments_agent_kind", "arena_enrollments", ["agent_kind"])
    op.create_index("ix_arena_enrollments_owner_id", "arena_enrollments", ["owner_id"])
    op.create_index("ix_arena_enrollments_status", "arena_enrollments", ["status"])

    op.create_table(
        "arena_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tournament_id",
            sa.Integer(),
            sa.ForeignKey("arena_tournaments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "enrollment_id",
            sa.Integer(),
            sa.ForeignKey("arena_enrollments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "track_slot_id",
            sa.Integer(),
            sa.ForeignKey("arena_track_slots.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("workspace_id", sa.Integer(), nullable=True, unique=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="scheduled"),
        sa.Column("pinned_revision_id", sa.String(32), nullable=False, server_default=""),
        sa.Column("pinned_benchmark_hash", sa.String(32), nullable=False, server_default=""),
        sa.Column("trigger_reason", sa.String(32), nullable=False, server_default="enroll"),
        sa.Column("final_config_id", sa.Integer(), nullable=True),
        sa.Column("raw_objective", sa.Float(), nullable=True),
        sa.Column("reference_value", sa.Float(), nullable=True),
        sa.Column("normalized_score", sa.Float(), nullable=True),
        sa.Column("feasible", sa.Boolean(), nullable=True),
        sa.Column("metrics", sa.JSON(), nullable=True),
        sa.Column("usage", sa.JSON(), nullable=True),
        sa.Column("hub_handoff_status", sa.String(24), nullable=False, server_default="none"),
        sa.Column("hub_entry_id", sa.Integer(), nullable=True),
        sa.Column("invalidated_reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_arena_runs_tournament_id", "arena_runs", ["tournament_id"])
    op.create_index("ix_arena_runs_enrollment_id", "arena_runs", ["enrollment_id"])
    op.create_index("ix_arena_runs_track_slot_id", "arena_runs", ["track_slot_id"])
    op.create_index("ix_arena_runs_status", "arena_runs", ["status"])

    op.create_table(
        "arena_agent_checks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("agent_kind", sa.String(64), nullable=False),
        sa.Column("agent_version", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
        sa.Column("workspace_id", sa.Integer(), nullable=True),
        sa.Column("checks", sa.JSON(), nullable=True),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("triggered_by", sa.String(128), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_arena_agent_checks_agent_kind", "arena_agent_checks", ["agent_kind"])
    op.create_index("ix_arena_agent_checks_agent_version", "arena_agent_checks", ["agent_version"])
    op.create_index("ix_arena_agent_checks_status", "arena_agent_checks", ["status"])


def downgrade() -> None:
    op.drop_table("arena_agent_checks")
    op.drop_table("arena_runs")
    op.drop_table("arena_enrollments")
    op.drop_table("arena_track_slots")
    op.drop_table("arena_tournaments")
