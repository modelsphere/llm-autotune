"""Backfill stable addresses and proven Core target bindings without launching work."""

import sqlalchemy as sa
from alembic import op
from app.plugin_api import Target, TargetRevision
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session, attributes

from autotune_hub.models import BaselineTrack, TrackAddress, TrackPublication, TrackRevision
from autotune_hub.publications import persist_publication

revision = "hub_018_publications"
down_revision = "hub_017_history_v1"
branch_labels = None
depends_on = None
FIELDS = ("write_sequence", "publication_no", "measurement_batch", "display_columns")


def _historical(conn, track):
    rows = conn.execute(
        sa.select(Target.id, TargetRevision.revision, TargetRevision.document)
        .join(TargetRevision, Target.id == TargetRevision.target_id)
        .where(Target.track == track.slug)
        .order_by(Target.id, TargetRevision.revision)
    )
    number = 0
    for tid, revision_no, doc in rows:
        ref = (doc or {}).get("track_revision")
        if not ref or ref == track.current_revision_id:
            continue
        saved = conn.scalar(sa.select(TrackRevision.document).where(TrackRevision.id == ref))
        if not saved or saved.get("slug") != track.slug:
            continue
        number += 1
        conn.execute(sa.insert(TrackPublication).values(
            track_id=track.id, sequence=number, revision_id=ref, target_id=tid,
            target_revision=revision_no, measurement_batch=saved.get("measurement_batch", 0),
            actor="migration",
        ))
    return number


def upgrade():
    conn = op.get_bind()
    table = BaselineTrack.__table__
    columns = {c["name"]: c for c in sa.inspect(conn).get_columns(table.name)}
    # Early resource installs used plain JSON for these IDs.
    if conn.dialect.name == "postgresql" and not isinstance(
        columns["pinned_node_ids"]["type"], JSONB
    ):
        op.alter_column(
            table.name, "pinned_node_ids", type_=JSONB(), postgresql_using="pinned_node_ids::jsonb"
        )
    for name in FIELDS:
        if name not in columns:
            column = table.c[name]
            op.add_column(table.name, sa.Column(
                name, column.type, nullable=column.nullable, server_default=column.server_default
            ))
    for kind in (TrackAddress, TrackPublication):
        kind.__table__.create(conn, checkfirst=True)
    with Session(bind=conn, autoflush=False) as session:
        for track in session.scalars(sa.select(BaselineTrack).order_by(BaselineTrack.id)):
            if track.publication_no:
                continue
            values = {"display_columns": track.board_columns, "updated_at": table.c.updated_at}
            if track.benchmark_slug and track.benchmark_config_hash:
                sequence = _historical(conn, track) + 1
                values["publication_no"] = sequence
                attributes.set_committed_value(track, "publication_no", sequence)
            conn.execute(table.update().where(table.c.id == track.id).values(**values))
            persist_publication(conn, track, migration=True)


def downgrade():
    conn = op.get_bind()
    # Old schemas can only represent a single address and the original display columns.
    if conn.scalar(sa.select(sa.func.count()).select_from(TrackAddress)) > conn.scalar(
        sa.select(sa.func.count()).select_from(BaselineTrack.__table__)
    ):
        raise RuntimeError("Archived Track addresses require a backup restore")
    with Session(bind=conn) as session:
        for track in session.scalars(sa.select(BaselineTrack)):
            if track.publication_no > 1 or track.board_columns != track.evaluation_spec.get(
                "columns", []
            ):
                raise RuntimeError("Track publication history requires a backup restore")
    for kind in (TrackPublication, TrackAddress):
        kind.__table__.drop(conn)
    for name in FIELDS:
        op.drop_column("baseline_tracks", name)
