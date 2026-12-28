"""Align incremental template and recipe installs with the Hub model."""

import sqlalchemy as sa
from alembic import op

revision = "hub_019_required_timestamps"
down_revision = "hub_018_publications"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = sa.inspect(op.get_bind())
    for table in ("baseline_track_templates", "baseline_recipe_rules"):
        columns = {c["name"]: c for c in schema.get_columns(table)}
        pending = [name for name in ("created_at", "updated_at") if columns[name]["nullable"]]
        if not pending:
            continue
        # Retain both recorded times, including when they differ. If only one
        # survives, it is a better fallback for the other than migration time.
        op.execute(
            f"UPDATE {table} SET "
            "created_at = COALESCE(created_at, updated_at, CURRENT_TIMESTAMP), "
            "updated_at = COALESCE(updated_at, created_at, CURRENT_TIMESTAMP) "
            "WHERE created_at IS NULL OR updated_at IS NULL"
        )
        with op.batch_alter_table(table) as batch:
            for name in pending:
                batch.alter_column(name, existing_type=columns[name]["type"], nullable=False)


def downgrade() -> None:
    # Fresh installations at hub_018 already require these values.
    pass
