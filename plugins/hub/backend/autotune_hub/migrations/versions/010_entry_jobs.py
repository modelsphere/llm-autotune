"""An entry is measured by a platform job, not a hidden campaign.

Revision ID: hub_010
Revises: hub_009

`job_id` on baseline_submissions (the job measuring the entry now) and on
baseline_measurements (the job that measured it), a loose int into the
platform's `jobs` like the Hub's other provenance ids. Entries measured
before keep their campaign_id; one still running on its campaign finishes
that way.
"""

import sqlalchemy as sa
from alembic import op

revision = "hub_010"
down_revision = "hub_009"
branch_labels = None
depends_on = None

TABLES = ("baseline_submissions", "baseline_measurements")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in TABLES:
        # hub_001 materializes today's models on a database created from empty.
        if "job_id" not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column("job_id", sa.Integer(), nullable=True))
            op.create_index(f"ix_{table}_job_id", table, ["job_id"])


def downgrade() -> None:
    for table in TABLES:
        op.drop_index(f"ix_{table}_job_id", table)
        op.drop_column(table, "job_id")
