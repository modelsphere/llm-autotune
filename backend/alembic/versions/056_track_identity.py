"""Resolve targets by stable Track identity. Preserve unknown historical versions."""

import sqlalchemy as sa

from alembic import op

revision = "056_track_identity"
down_revision = "055_dataset_cleanup"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    schema = sa.inspect(conn)
    if "track_id" not in {col["name"] for col in schema.get_columns("targets")}:
        op.add_column("targets", sa.Column("track_id", sa.Integer()))
        op.create_index("ix_targets_track_id", "targets", ["track_id"], unique=True)
    if "track_revision_id" not in {col["name"] for col in schema.get_columns("workspaces")}:
        op.add_column("workspaces", sa.Column("track_revision_id", sa.String(32)))
    # Use only the exact TargetRevision recorded when the workspace started.
    revisions = sa.table("target_revisions", sa.column("target_id"), sa.column("revision"),
                         sa.column("document", sa.JSON()))
    ws = sa.table("workspaces", sa.column("target_id"), sa.column("target_revision"),
                  sa.column("track_revision_id"))
    for tid, number, doc in conn.execute(sa.select(revisions)):
        rev = (doc or {}).get("track_revision")
        if isinstance(rev, str) and 0 < len(rev) <= 32:
            conn.execute(ws.update().where(ws.c.target_id == tid, ws.c.target_revision == number,
                                           ws.c.track_revision_id.is_(None))
                         .values(track_revision_id=rev))


def downgrade():
    op.drop_column("workspaces", "track_revision_id")
    op.drop_index("ix_targets_track_id", table_name="targets")
    op.drop_column("targets", "track_id")
