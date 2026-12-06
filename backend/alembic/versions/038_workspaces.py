"""Targets, workspaces and what hangs off them.

Targets with their revisions; workspaces, their results and their message
thread; agent kinds; hand-offs. A job may belong to a workspace and run on
its allocation (and be its final check); an API key may be a workspace's
token.

Revision ID: 038_workspaces
Revises: 037_jobs
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "038_workspaces"
down_revision = "037_jobs"
branch_labels = None
depends_on = None

JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _at(name="created_at"):
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(),
                     nullable=False)


def _when(name):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def _text(name, length, default=""):
    return sa.Column(name, sa.String(length), nullable=False, server_default=default)


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    tables = set(inspector.get_table_names())
    if "targets" not in tables:
        op.create_table(
            "targets",
            sa.Column("id", sa.Integer(), primary_key=True),
            _text("track", 64),
            sa.Column("latest_revision", sa.Integer(), nullable=False, server_default="1"),
            _text("created_by", 128),
            _at(),
        )
        op.create_index("ix_targets_track", "targets", ["track"])
        op.create_table(
            "target_revisions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("target_id", sa.Integer(), sa.ForeignKey("targets.id"), nullable=False),
            sa.Column("revision", sa.Integer(), nullable=False),
            sa.Column("document", JSON, nullable=False, server_default="{}"),
            _text("created_by", 128),
            _at(),
            sa.UniqueConstraint("target_id", "revision"),
        )
        op.create_index("ix_target_revisions_target_id", "target_revisions", ["target_id"])
    if "workspaces" not in tables:
        op.create_table(
            "workspaces",
            sa.Column("id", sa.Integer(), primary_key=True),
            _text("name", 255),
            sa.Column("owner_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            _text("owner", 128),
            sa.Column("labels", JSON, nullable=False, server_default="[]"),
            _text("status", 16, "draft"),
            _text("outcome", 16),
            sa.Column("target_id", sa.Integer(), sa.ForeignKey("targets.id"), nullable=False),
            sa.Column("target_revision", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("search", JSON, nullable=False, server_default="{}"),
            sa.Column("grant", JSON, nullable=False, server_default="{}"),
            sa.Column("agent", JSON, nullable=False, server_default="{}"),
            sa.Column("allocation_id", sa.Integer(), sa.ForeignKey("allocations.id"),
                      nullable=True),
            _when("deadline"),
            sa.Column("heartbeat_seconds", sa.Integer(), nullable=False, server_default="60"),
            _when("last_heartbeat"),
            _text("doing", 512),
            sa.Column("llm_input_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("llm_output_tokens", sa.Integer(), nullable=False, server_default="0"),
            _when("stop_requested_at"),
            _text("stop_reason", 32),
            sa.Column("annotations", JSON, nullable=False, server_default="{}"),
            sa.Column("idempotency_key", sa.String(128), nullable=True),
            _at(),
            _when("updated_at"),
            _when("started_at"),
            _when("stopped_at"),
        )
        op.create_index("ix_workspaces_status", "workspaces", ["status"])
        op.create_index("ix_workspaces_target_id", "workspaces", ["target_id"])
        op.create_index("ix_workspaces_idempotency_key", "workspaces", ["idempotency_key"])
        op.create_table(
            "workspace_results",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("workspaces.id"),
                      nullable=False),
            sa.Column("config_id", sa.Integer(), sa.ForeignKey("configs.id"), nullable=False),
            _text("declared", 16),
            sa.Column("final_check_job_id", sa.Integer(), sa.ForeignKey("jobs.id"),
                      nullable=True),
            _text("final_check_status", 16),
            sa.Column("final_check_problems", JSON, nullable=False, server_default="[]"),
            sa.Column("annotations", JSON, nullable=False, server_default="{}"),
            _at(),
            sa.UniqueConstraint("workspace_id", "config_id"),
        )
        op.create_index("ix_workspace_results_workspace_id", "workspace_results",
                        ["workspace_id"])
        op.create_table(
            "workspace_messages",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("workspaces.id"),
                      nullable=False),
            sa.Column("author", sa.String(128), nullable=False),
            _text("to", 16, "agent"),
            _text("kind", 16, "notice"),
            sa.Column("body", JSON, nullable=False, server_default="{}"),
            _at(),
        )
        op.create_index("ix_workspace_messages_workspace_id", "workspace_messages",
                        ["workspace_id"])
    if "agent_kinds" not in tables:
        op.create_table(
            "agent_kinds",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("kind", sa.String(64), nullable=False),
            sa.Column("version", sa.String(64), nullable=False),
            _text("image", 512),
            _text("contract", 16, "1"),
            _text("hosting", 16, "hosted"),
            sa.Column("capabilities", JSON, nullable=False, server_default="[]"),
            sa.Column("params_schema", JSON, nullable=False, server_default="{}"),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            _text("actor", 128),
            _at("registered_at"),
            sa.UniqueConstraint("kind", "version"),
        )
        op.create_index("ix_agent_kinds_kind", "agent_kinds", ["kind"])
    if "handoffs" not in tables:
        op.create_table(
            "handoffs",
            sa.Column("id", sa.Integer(), primary_key=True),
            _text("status", 16, "preparing"),
            sa.Column("config_id", sa.Integer(), sa.ForeignKey("configs.id"), nullable=False),
            sa.Column("evidence", JSON, nullable=False, server_default="{}"),
            sa.Column("to", JSON, nullable=False, server_default="{}"),
            sa.Column("outcome", JSON, nullable=False, server_default="{}"),
            sa.Column("problems", JSON, nullable=False, server_default="[]"),
            _text("actor", 128),
            sa.Column("idempotency_key", sa.String(128), nullable=True),
            _at(),
        )
        op.create_index("ix_handoffs_idempotency_key", "handoffs", ["idempotency_key"])
    jobs = {c["name"] for c in inspector.get_columns("jobs")}
    if "workspace_id" not in jobs:
        op.add_column("jobs", sa.Column("workspace_id", sa.Integer(),
                                        sa.ForeignKey("workspaces.id"), nullable=True))
        op.create_index("ix_jobs_workspace_id", "jobs", ["workspace_id"])
    if "allocation_id" not in jobs:
        op.add_column("jobs", sa.Column("allocation_id", sa.Integer(),
                                        sa.ForeignKey("allocations.id"), nullable=True))
        op.create_index("ix_jobs_allocation_id", "jobs", ["allocation_id"])
    if "final" not in jobs:
        op.add_column("jobs", sa.Column("final", sa.Boolean(), nullable=False,
                                        server_default=sa.false()))
    if "workspace_id" not in {c["name"] for c in inspector.get_columns("api_keys")}:
        op.add_column("api_keys", sa.Column("workspace_id", sa.Integer(),
                                            sa.ForeignKey("workspaces.id"), nullable=True))
        op.create_index("ix_api_keys_workspace_id", "api_keys", ["workspace_id"])


def downgrade() -> None:
    op.drop_index("ix_api_keys_workspace_id", "api_keys")
    op.drop_column("api_keys", "workspace_id")
    for column in ("final", "allocation_id", "workspace_id"):
        if column != "final":
            op.drop_index(f"ix_jobs_{column}", "jobs")
        op.drop_column("jobs", column)
    for table in ("handoffs", "agent_kinds", "workspace_messages", "workspace_results",
                  "workspaces", "target_revisions", "targets"):
        op.drop_table(table)
