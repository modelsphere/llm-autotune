"""Jobs and allocations.

A job measures one config with no campaign: its run carries the job instead
of a campaign and a candidate, so those two become optional on `runs`. An
allocation holds cards on named machines until a deadline. An event may
belong to a job.

Revision ID: 037_jobs
Revises: 036_configs
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "037_jobs"
down_revision = "036_configs"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _now():
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    # 001_initial creates today's models on a fresh database.
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "jobs" not in tables:
        op.create_table(
            "jobs",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("config_id", sa.Integer(), sa.ForeignKey("configs.id"), nullable=False),
            sa.Column("benchmark_slug", sa.String(100), nullable=False),
            sa.Column("benchmark_hash", sa.String(16), nullable=False, server_default=""),
            sa.Column("method", sa.String(16), nullable=False, server_default="llmbench"),
            sa.Column("model_path", sa.String(512), nullable=False, server_default=""),
            sa.Column("machine_names", JSON, nullable=False, server_default="[]"),
            sa.Column("node_group", sa.String(64), nullable=False, server_default=""),
            sa.Column("node_names", JSON, nullable=False, server_default="[]"),
            sa.Column("share_machine", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("max_minutes", sa.Integer(), nullable=False, server_default="150"),
            sa.Column("deadline", sa.DateTime(timezone=True), nullable=True),
            sa.Column("status", sa.String(16), nullable=False, server_default="queued"),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("failure_class", sa.String(64), nullable=False, server_default=""),
            sa.Column("error", sa.Text(), nullable=False, server_default=""),
            sa.Column("steps", JSON, nullable=False, server_default="{}"),
            sa.Column("origin_kind", sa.String(32), nullable=False, server_default=""),
            sa.Column("origin_ref", sa.String(255), nullable=False, server_default=""),
            sa.Column("created_by", sa.String(128), nullable=False, server_default=""),
            sa.Column("annotations", JSON, nullable=False, server_default="{}"),
            sa.Column("idempotency_key", sa.String(128), nullable=True),
            sa.Column("cancel_requested_at", sa.DateTime(timezone=True), nullable=True),
            _now(),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_jobs_config_id", "jobs", ["config_id"])
        op.create_index("ix_jobs_status", "jobs", ["status"])
        op.create_index("ix_jobs_idempotency_key", "jobs", ["idempotency_key"])
    if "allocations" not in tables:
        op.create_table(
            "allocations",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("machine_names", JSON, nullable=False, server_default="[]"),
            sa.Column("cards", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("share_machine", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("minutes", sa.Integer(), nullable=False, server_default="60"),
            sa.Column("status", sa.String(16), nullable=False, server_default="waiting"),
            sa.Column("held_cards", JSON, nullable=False, server_default="{}"),
            sa.Column("deadline", sa.DateTime(timezone=True), nullable=True),
            sa.Column("release_reason", sa.String(64), nullable=False, server_default=""),
            sa.Column("origin_kind", sa.String(32), nullable=False, server_default=""),
            sa.Column("origin_ref", sa.String(255), nullable=False, server_default=""),
            sa.Column("created_by", sa.String(128), nullable=False, server_default=""),
            sa.Column("annotations", JSON, nullable=False, server_default="{}"),
            _now(),
            sa.Column("granted_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_allocations_status", "allocations", ["status"])
    columns = {c["name"]: c for c in inspector.get_columns("runs")}
    if "job_id" not in columns:
        op.add_column(
            "runs", sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id"), nullable=True)
        )
        op.create_index("ix_runs_job_id", "runs", ["job_id"])
    if "job_id" not in {c["name"] for c in inspector.get_columns("events")}:
        op.add_column(
            "events", sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id"), nullable=True)
        )
        op.create_index("ix_events_job_id", "events", ["job_id"])
    for name in ("campaign_id", "candidate_id"):
        if not columns[name]["nullable"]:
            op.alter_column("runs", name, existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    op.drop_index("ix_events_job_id", "events")
    op.drop_column("events", "job_id")
    op.drop_index("ix_runs_job_id", "runs")
    op.drop_column("runs", "job_id")
    op.drop_table("allocations")
    op.drop_table("jobs")
