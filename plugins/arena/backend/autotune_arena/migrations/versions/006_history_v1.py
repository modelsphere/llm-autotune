"""Normalize legacy metric evidence without touching published judgements or snapshots."""

from alembic import op
from app.plugin_api import backfill_history_v1

revision = "arena_006_history_v1"
down_revision = "arena_005_check_tournament"
branch_labels = None
depends_on = None


def upgrade():
    backfill_history_v1(op, "arena_runs")


def downgrade():
    op.drop_column("arena_runs", "historical_evidence")
