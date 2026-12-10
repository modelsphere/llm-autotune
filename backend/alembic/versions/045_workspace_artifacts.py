"""Workspace artifacts: agent-published files kept on a workspace.

Revision ID: 045_workspace_artifacts
Revises: 044_recipe_outputs
"""

import sqlalchemy as sa

from alembic import op

revision = "045_workspace_artifacts"
down_revision = "044_recipe_outputs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if "workspace_artifacts" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "workspace_artifacts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "workspace_id",
            sa.Integer(),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(256), nullable=False),
        sa.Column(
            "content_type",
            sa.String(128),
            nullable=False,
            server_default="application/octet-stream",
        ),
        sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sha256", sa.String(64), nullable=False, server_default=""),
        sa.Column("blob", sa.LargeBinary(), nullable=False, server_default=b""),
        sa.Column("compressed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("workspace_id", "name", name="uq_workspace_artifacts_name"),
    )
    op.create_index("ix_workspace_artifacts_workspace_id", "workspace_artifacts", ["workspace_id"])


def downgrade() -> None:
    op.drop_table("workspace_artifacts")
