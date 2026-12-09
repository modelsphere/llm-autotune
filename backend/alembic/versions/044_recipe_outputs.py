"""Recipes saved to a model catalog from a measured run (#146).

Revision ID: 044_recipe_outputs
Revises: 043_search_datasets
"""

import sqlalchemy as sa

from alembic import op

revision = "044_recipe_outputs"
down_revision = "043_search_datasets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 001_initial creates today's models on a fresh database.
    if "recipe_outputs" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "recipe_outputs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("campaign_id", sa.Integer(),
                  sa.ForeignKey("campaigns.id", ondelete="CASCADE"), nullable=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("jobs.id", ondelete="SET NULL"),
                  nullable=True),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("runs.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("candidate_id", sa.Integer(),
                  sa.ForeignKey("candidates.id", ondelete="SET NULL"), nullable=True),
        sa.Column("catalog", sa.String(128), nullable=False),
        sa.Column("catalog_url", sa.String(512), nullable=False),
        sa.Column("model", sa.String(256), nullable=False),
        sa.Column("variant", sa.String(256), nullable=False),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("digest", sa.String(80), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.UniqueConstraint("catalog_url", "run_id", "model", "variant", "version", "digest",
                            name="uq_recipe_outputs_revision"),
    )
    op.create_index("ix_recipe_outputs_campaign_id", "recipe_outputs", ["campaign_id"])
    op.create_index("ix_recipe_outputs_run_id", "recipe_outputs", ["run_id"])


def downgrade() -> None:
    op.drop_table("recipe_outputs")
