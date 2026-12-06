"""Deployments: a workspace's job may keep its engine up, or benchmark one.

`jobs.mode` is "measure" (as before), "deploy" (launch, gate, serve until
released) or "bench" (benchmark a serving deployment, named by
`jobs.deployment_id`).

Revision ID: 039_deployments
Revises: 038_workspaces
"""

import sqlalchemy as sa

from alembic import op

revision = "039_deployments"
down_revision = "038_workspaces"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("jobs")}
    if "mode" not in columns:
        op.add_column("jobs", sa.Column("mode", sa.String(16), nullable=False,
                                        server_default="measure"))
    if "deployment_id" not in columns:
        op.add_column("jobs", sa.Column("deployment_id", sa.Integer(),
                                        sa.ForeignKey("jobs.id"), nullable=True))
        op.create_index("ix_jobs_deployment_id", "jobs", ["deployment_id"])


def downgrade() -> None:
    op.drop_index("ix_jobs_deployment_id", "jobs")
    op.drop_column("jobs", "deployment_id")
    op.drop_column("jobs", "mode")
