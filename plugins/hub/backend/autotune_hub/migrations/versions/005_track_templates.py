"""Track templates live in the database, edited from the Hub.

Revision ID: hub_005
Revises: hub_004

`baseline_track_templates` holds every template (LLMBench export YAML), with
`listed` (offered for a new track) and `is_default`. It is seeded here from the
YAML files shipped in `autotune_hub/track_templates/`, which are deprecated:
after this revision nothing resolves a template from them.

The seed only adds names the table does not have, so it never overwrites a
template already edited in the Hub.
"""

import sqlalchemy as sa
from alembic import op

from autotune_hub.templates import seed_templates

revision = "hub_005"
down_revision = "hub_004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    # hub_001 materializes today's models, so a database created from empty
    # already has the table — but not the seed.
    if not sa.inspect(bind).has_table("baseline_track_templates"):
        op.create_table(
            "baseline_track_templates",
            sa.Column("name", sa.String(63), primary_key=True),
            sa.Column("yaml", sa.Text(), nullable=False, server_default=""),
            sa.Column("listed", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("updated_by_user_id", sa.Integer(),
                      sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
    table = sa.table(
        "baseline_track_templates",
        sa.column("name", sa.String), sa.column("yaml", sa.Text),
        sa.column("listed", sa.Boolean), sa.column("is_default", sa.Boolean),
    )
    have = {r[0] for r in bind.execute(sa.select(table.c.name))}
    has_default = bool(bind.execute(
        sa.select(table.c.name).where(table.c.is_default == sa.true())).first())
    rows = [
        {**row, "is_default": row["is_default"] and not has_default}
        for row in seed_templates() if row["name"] not in have
    ]
    if rows:
        op.bulk_insert(table, rows)


def downgrade() -> None:
    op.drop_table("baseline_track_templates")
