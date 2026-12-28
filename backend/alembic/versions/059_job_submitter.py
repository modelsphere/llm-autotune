"""Remember the user behind a one-off job, independently of its audit label."""

import sqlalchemy as sa

from alembic import op

revision = "059_job_submitter"
down_revision = "058_required_timestamps"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Do not infer a user from created_by. Key names and actor labels can
    # collide or be reused. Historical rows remain administrator-controlled.
    if "submitted_by_id" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("jobs")}:
        with op.batch_alter_table("jobs") as batch:
            batch.add_column(sa.Column("submitted_by_id", sa.Integer(), nullable=True))
            batch.create_foreign_key(
                "fk_jobs_submitted_by_id_users", "users", ["submitted_by_id"], ["id"],
                ondelete="SET NULL",
            )


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.drop_constraint("fk_jobs_submitted_by_id_users", type_="foreignkey")
        batch.drop_column("submitted_by_id")
