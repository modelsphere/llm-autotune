"""An entry can be a recipe.

Revision ID: hub_003
Revises: hub_002

`recipe` and `recipe_source` on submissions and measurements: an entry made
from a catalog variant (or an LLMService, or recipe YAML) keeps the whole
document, so it runs and publishes with every chart value it had. Existing
entries keep their flat fields and an empty recipe.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "hub_003"
down_revision = "hub_002"
branch_labels = None
depends_on = None

JsonType = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    for table in ("baseline_submissions", "baseline_measurements"):
        # hub_001 materializes today's models, so a database created from
        # empty already has them.
        columns = {c["name"] for c in inspector.get_columns(table)}
        if "recipe" not in columns:
            op.add_column(table, sa.Column("recipe", JsonType, nullable=False,
                                           server_default="{}"))
        if "recipe_source" not in columns:
            op.add_column(table, sa.Column("recipe_source", sa.String(255), nullable=False,
                                           server_default=""))


def downgrade() -> None:
    for table in ("baseline_submissions", "baseline_measurements"):
        op.drop_column(table, "recipe_source")
        op.drop_column(table, "recipe")
