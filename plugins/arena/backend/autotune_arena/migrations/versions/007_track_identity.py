"""Bind tournament slots to stable Track identities, preserving unknown history."""

import sqlalchemy as sa
from alembic import op
from app.plugin_api import JsonType
from autotune_hub.public import BaselineTrack, publication
from sqlalchemy.orm import Session

revision = "arena_007_track_identity"
down_revision = "arena_006_history_v1"
branch_labels = None
depends_on = None

SLOTS = "arena_track_slots"


def upgrade():
    op.add_column(SLOTS, sa.Column("track_id", sa.Integer()))
    op.add_column(SLOTS, sa.Column("binding_version", sa.Integer(), nullable=False,
                                  server_default="1"))
    op.add_column(
        SLOTS, sa.Column("binding_history", JsonType, nullable=False, server_default="[]")
    )
    op.add_column("arena_runs", sa.Column("judgement_history", JsonType, nullable=False,
                                         server_default="[]"))
    op.create_index("uq_arena_track_id", SLOTS, ["tournament_id", "track_id"], unique=True)
    conn = op.get_bind()
    if not sa.inspect(conn).has_table("baseline_track_publications"):
        if sa.inspect(conn).has_table("baseline_tracks"):
            raise RuntimeError("Upgrade the Hub before Arena")
        return  # isolated plugin schema
    slots = sa.Table(SLOTS, sa.MetaData(), autoload_with=conn)
    tracks = BaselineTrack.__table__
    rows = conn.execute(sa.select(slots, tracks.c.id.label("tid")).join(
        tracks, tracks.c.slug == slots.c.track_slug
    )).mappings().all()
    with Session(bind=conn) as session:
        for slot in rows:
            values = {"track_id": slot["tid"]}
            pin = publication(session, slot["tid"], slot["pinned_revision_id"])
            if pin and not slot["target_id"]:
                values.update(target_id=pin.target_id, target_revision=pin.target_revision)
            conn.execute(slots.update().where(slots.c.id == slot["id"]).values(**values))


def downgrade():
    conn = op.get_bind()
    for table, field in [(SLOTS, "binding_history"), ("arena_runs", "judgement_history")]:
        if any(conn.scalars(sa.select(sa.column(field, JsonType)).select_from(sa.table(table)))):
            raise RuntimeError("Archived Arena judgements and bindings require a backup restore")
    op.drop_index("uq_arena_track_id", table_name=SLOTS)
    for field in ("binding_version", "binding_history", "track_id"):
        op.drop_column(SLOTS, field)
    op.drop_column("arena_runs", "judgement_history")
