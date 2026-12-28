"""Setup (plan P4): datasets built and frozen, and a workspace's setup steps and brief.

`workload_datasets`: what the platform knows of a dataset Setup built (its
origin, load reading, summary, retention); the requests are an LLMBench
frozen dataset. `workspaces.setup`: the draft's input and each step's state.
`workspaces.brief`: the agent's plan and its state.

Revision ID: 042_setup
Revises: 041_hosting
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "042_setup"
down_revision = "041_hosting"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table("workload_datasets"):
        op.create_table(
            "workload_datasets",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("name", sa.String(128), nullable=False, server_default=""),
            sa.Column("status", sa.String(24), nullable=False, server_default="building"),
            sa.Column("layout", sa.String(16), nullable=False, server_default="closed"),
            sa.Column("origin", JSON, nullable=False, server_default="{}"),
            sa.Column("model", sa.String(255), nullable=False, server_default=""),
            sa.Column("requests", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("sha256", sa.String(128), nullable=False, server_default=""),
            sa.Column("load", JSON, nullable=False, server_default="{}"),
            sa.Column("summary", JSON, nullable=False, server_default="{}"),
            sa.Column("timing", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("retention_days", sa.Integer(), nullable=True),
            sa.Column("profile_name", sa.String(128), nullable=False, server_default=""),
            sa.Column("profile_id", sa.Integer(), nullable=True),
            sa.Column("build_row_id", sa.Integer(), nullable=True),
            sa.Column("frozen_name", sa.String(128), nullable=False, server_default=""),
            sa.Column("error", sa.Text(), nullable=False, server_default=""),
            sa.Column("actor", sa.String(128), nullable=False, server_default=""),
            sa.Column("idempotency_key", sa.String(128), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("content_deleted_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_workload_datasets_status", "workload_datasets", ["status"])
        op.create_index("ix_workload_datasets_model", "workload_datasets", ["model"])
        op.create_index("ix_workload_datasets_idempotency_key", "workload_datasets",
                        ["idempotency_key"])
    if not next(
        c["nullable"] for c in sa.inspect(op.get_bind()).get_columns("workspaces")
        if c["name"] == "target_id"
    ):
        with op.batch_alter_table("workspaces") as batch:
            batch.alter_column("target_id", existing_type=sa.Integer(), nullable=True)
    workspaces = _columns("workspaces")
    for name in ("setup", "brief"):
        if name not in workspaces:
            op.add_column("workspaces", sa.Column(name, JSON, nullable=False, server_default="{}"))


def downgrade() -> None:
    op.alter_column("workspaces", "target_id", existing_type=sa.Integer(), nullable=False)
    op.drop_column("workspaces", "brief")
    op.drop_column("workspaces", "setup")
    op.drop_table("workload_datasets")
