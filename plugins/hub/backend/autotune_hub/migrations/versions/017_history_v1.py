"""Normalize legacy metric evidence without touching published judgements or snapshots."""

from alembic import op
from app.plugin_api import backfill_history_v1

revision = "hub_017_history_v1"
down_revision = "hub_016_entry_pin"
branch_labels = None
depends_on = None


def upgrade():
    backfill_history_v1(op, "baseline_measurements")


def downgrade():
    op.drop_column("baseline_measurements", "historical_evidence")
