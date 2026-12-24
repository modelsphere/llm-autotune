"""Normalize Track evaluation rules once, preserving their HTTP projections."""

import logging

import sqlalchemy as sa
from alembic import op

from autotune_hub.migrations.track_conversion import FIELDS, prepare, read_archive, report
from autotune_hub.models import TrackRevision

revision = "hub_014_track_revisions"
down_revision = "hub_013_track_pool_node_pin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    revisions = TrackRevision.__table__
    table = sa.Table("baseline_tracks", sa.MetaData(), autoload_with=conn)
    if not set(FIELDS).intersection(table.c.keys()):
        if "current_revision_id" not in table.c:
            raise ValueError("unknown baseline_tracks schema")
        revisions.create(conn, checkfirst=True)
        return  # hub_001 creates the latest metadata on a new database
    rows = prepare(conn, table, read_archive())
    missing = [
        row["slug"] for row, _, snap in rows
        if row["status"] == "open" and not snap["evaluation"]["benchmark"]
    ]
    if missing:
        raise ValueError(
            f"Set AUTOTUNE_TRACK_ARCHIVE with verified benchmarks for open tracks: {missing}"
        )
    summary = report(rows)
    if summary["unarchived_benchmarks"] or summary["unresolved_references"]:
        logging.getLogger(__name__).warning("Track conversion has partial sources: %s", summary)
    revisions.create(conn, checkfirst=True)
    if "current_revision_id" not in table.c:
        op.add_column(table.name, sa.Column("current_revision_id", sa.String(32), nullable=True))
        table = sa.Table(table.name, sa.MetaData(), autoload_with=conn)
    for row, key, snapshot in rows:
        old = conn.scalar(sa.select(revisions.c.document).where(revisions.c.id == key))
        if old is None:
            conn.execute(revisions.insert().values(id=key, document=snapshot))
        conn.execute(table.update().where(table.c.id == row["id"]).values(current_revision_id=key))
    actual = dict(
        conn.execute(
            sa.select(table.c.id, revisions.c.document).select_from(
                table.join(revisions, table.c.current_revision_id == revisions.c.id)
            )
        ).all()
    )
    if len(actual) != len(rows):
        raise ValueError("Track count changed during conversion")
    for row, _, snapshot in rows:
        stored = actual[row["id"]]
        if stored != snapshot or any(stored["evaluation"][k] != row[c] for c, k in FIELDS.items()):
            raise ValueError(f"non-lossless Track conversion: {row['slug']}")
    with op.batch_alter_table(table.name) as batch:
        batch.alter_column("current_revision_id", existing_type=sa.String(32), nullable=False)
        for name in FIELDS:
            batch.drop_column(name)


def downgrade() -> None:
    conn = op.get_bind()
    revisions = TrackRevision.__table__
    table = sa.Table("baseline_tracks", sa.MetaData(), autoload_with=conn)
    snapshots = list(
        conn.execute(
            sa.select(table.c.id, revisions.c.document).select_from(
                table.join(revisions, table.c.current_revision_id == revisions.c.id)
            )
        )
    )
    if (
        len(snapshots) != conn.scalar(sa.select(sa.func.count()).select_from(revisions))
        or len(snapshots) != conn.scalar(sa.select(sa.func.count()).select_from(table))
        or any(doc["evaluation"].get("metrics") for _, doc in snapshots)
    ):
        raise RuntimeError("Old Track schema cannot represent these rules or revision history")
    archive = read_archive()
    for _, doc in snapshots:
        saved = doc["evaluation"].get("benchmark")
        if saved and archive.get(doc["slug"], {}).get("document") != saved:
            raise RuntimeError("Set AUTOTUNE_TRACK_ARCHIVE to the original verified export")
    for name in FIELDS:
        kind = sa.String(128) if name == "ranking_metric" else sa.JSON()
        op.add_column(table.name, sa.Column(name, kind, nullable=True))
    table = sa.Table(table.name, sa.MetaData(), autoload_with=conn)
    for track_id, doc in snapshots:
        values = {
            k: doc["evaluation"].get(
                v, "" if v == "ranking_metric" else [] if v == "columns" else {}
            )
            for k, v in FIELDS.items()
        }
        conn.execute(table.update().where(table.c.id == track_id).values(**values))
    with op.batch_alter_table(table.name) as batch:
        for name in FIELDS:
            batch.alter_column(name, existing_type=table.c[name].type, nullable=False)
        batch.drop_column("current_revision_id")
    revisions.drop(conn)
