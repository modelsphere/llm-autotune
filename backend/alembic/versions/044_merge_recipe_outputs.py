"""Join the published Campaign and Job recipe histories without replacing their data."""

import sqlalchemy as sa

from alembic import op

revision = "044_merge_recipe_outputs"
down_revision = ("044_recipe_outputs", "037_recipe_outputs")
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Both branches create recipe_outputs only if missing. The first one to
    # create it determines whether a job without a campaign can save a recipe.
    columns = {c["name"]: c for c in sa.inspect(op.get_bind()).get_columns("recipe_outputs")}
    with op.batch_alter_table("recipe_outputs") as batch:
        if not columns["campaign_id"]["nullable"]:
            batch.alter_column("campaign_id", existing_type=sa.Integer(), nullable=True)
        if "job_id" not in columns:
            batch.add_column(sa.Column("job_id", sa.Integer(), nullable=True))
            batch.create_foreign_key(
                "fk_recipe_outputs_job_id", "jobs", ["job_id"], ["id"], ondelete="SET NULL"
            )

    # 042_setup allowed a missing timestamp on incremental upgrades. A fresh
    # database already follows DatasetRecord's non-null creation time.
    columns = sa.inspect(op.get_bind()).get_columns("workload_datasets")
    if any(c["name"] == "created_at" and c["nullable"] for c in columns):
        op.execute(
            "UPDATE workload_datasets SET created_at = COALESCE(frozen_at, CURRENT_TIMESTAMP)"
            " WHERE created_at IS NULL"
        )
        with op.batch_alter_table("workload_datasets") as batch:
            batch.alter_column(
                "created_at", existing_type=sa.DateTime(timezone=True), nullable=False
            )


def downgrade() -> None:
    # Both parent schemas accept the additional nullable column. A job's
    # output has no campaign to backfill on the original branch.
    pass
