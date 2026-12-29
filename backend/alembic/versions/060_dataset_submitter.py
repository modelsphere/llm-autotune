"""Uniquely reserve a dataset request per submitting account."""

import sqlalchemy as sa

from alembic import op

revision = "060_dataset_submitter"
down_revision = "059_job_submitter"
branch_labels = None
depends_on = None

TABLE = "workload_datasets"


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columns = {c["name"] for c in inspector.get_columns(TABLE)}
    uniques = {c["name"] for c in inspector.get_unique_constraints(TABLE)}
    with op.batch_alter_table(TABLE) as batch:
        # Historical actor strings can be shared or reused. NULL ownership
        # also preserves historical duplicate keys without discarding data.
        if "submitted_by_id" not in columns:
            batch.add_column(sa.Column("submitted_by_id", sa.Integer(), nullable=True))
            batch.create_foreign_key(
                "fk_dataset_submitter", "users", ["submitted_by_id"], ["id"],
                ondelete="SET NULL",
            )
        if "uq_dataset_user_request" not in uniques:
            batch.create_unique_constraint(
                "uq_dataset_user_request", ["submitted_by_id", "idempotency_key"]
            )


def downgrade() -> None:
    with op.batch_alter_table(TABLE) as batch:
        batch.drop_constraint("uq_dataset_user_request", type_="unique")
        batch.drop_constraint("fk_dataset_submitter", type_="foreignkey")
        batch.drop_column("submitted_by_id")
