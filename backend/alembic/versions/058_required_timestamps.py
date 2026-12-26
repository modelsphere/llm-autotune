"""Converge installations that ran 018 and 042 before their timestamp fixes.

Some databases have already passed the recipe merge revision. Replaying an
edited earlier migration would miss those installations.
"""

import sqlalchemy as sa

from alembic import op

revision = "058_required_timestamps"
down_revision = "057_resource_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = sa.inspect(op.get_bind())
    for table, name, fallback in (
        ("llm_endpoints", "created_at", "COALESCE(updated_at, CURRENT_TIMESTAMP)"),
        ("platform_settings", "updated_at", "CURRENT_TIMESTAMP"),
        ("workload_datasets", "created_at", "COALESCE(frozen_at, CURRENT_TIMESTAMP)"),
    ):
        column = next(c for c in schema.get_columns(table) if c["name"] == name)
        if column["nullable"]:
            op.execute(f"UPDATE {table} SET {name} = {fallback} WHERE {name} IS NULL")
            with op.batch_alter_table(table) as batch:
                batch.alter_column(name, existing_type=column["type"], nullable=False)


def downgrade() -> None:
    # Fresh installations at 057 already require these values.
    pass
