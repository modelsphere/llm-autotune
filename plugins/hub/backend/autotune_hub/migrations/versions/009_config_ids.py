"""Entries and measurements point at the platform's shared config record.

Revision ID: hub_009
Revises: hub_008

`config_id` on baseline_submissions (the config the entry declares) and on
baseline_measurements (the config its run ran), a loose int into the
platform's `configs` like the Hub's other provenance ids. Existing rows are
linked on the next deploy by the plugin's bootstrap (autotune_hub/configs.py):
resolving a config needs the platform's recipe code.
"""

import sqlalchemy as sa
from alembic import op

revision = "hub_009"
down_revision = "hub_008"
branch_labels = None
depends_on = None

TABLES = ("baseline_submissions", "baseline_measurements")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in TABLES:
        # hub_001 materializes today's models on a database created from empty.
        if "config_id" not in {c["name"] for c in inspector.get_columns(table)}:
            op.add_column(table, sa.Column("config_id", sa.Integer(), nullable=True))
            op.create_index(f"ix_{table}_config_id", table, ["config_id"])


def downgrade() -> None:
    for table in TABLES:
        op.drop_index(f"ix_{table}_config_id", table)
        op.drop_column(table, "config_id")
