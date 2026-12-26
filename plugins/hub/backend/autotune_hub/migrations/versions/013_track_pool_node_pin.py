"""Preserve legacy placement restrictions as Core renames machines to nodes."""

import logging

import sqlalchemy as sa
from alembic import op
from app.plugin_api import JsonType

revision = "hub_013_track_pool_node_pin"
down_revision = "hub_012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    inspect = sa.inspect(conn)
    tracks = "baseline_tracks"
    weights = "baseline_track_weights"
    cols = {c["name"] for c in inspect.get_columns(tracks)}
    indexes = {i["name"] for i in inspect.get_indexes(tracks)}
    if not inspect.has_table("nodes"):
        raise RuntimeError("upgrade Core to 049_cluster_pool_node before Hub")
    if "pool_id" not in cols:
        op.add_column(tracks, sa.Column("pool_id", sa.Integer()))
    if "pinned_node_ids" not in cols:
        op.add_column(tracks, sa.Column("pinned_node_ids", JsonType, nullable=False,
                                        server_default="[]"))

    table = sa.Table(tracks, sa.MetaData(), autoload_with=conn, resolve_fks=False)
    owners = dict(conn.execute(sa.text("SELECT id, pool_id FROM nodes")).all())
    dangling = []
    for row in conn.execute(sa.select(table)).mappings():
        ids = row["pinned_node_ids"] or row.get("pinned_machine_ids") or []
        single = row.get("pinned_machine_id")
        if single is not None:
            if ids and ids != [single]:
                raise ValueError(f"conflicting machine pins on track {row['id']}")
            ids = [single]
        pool = row["pool_id"] or row.get("machine_pool_id")
        known = {owners[i] for i in ids if i in owners}
        if len(known) > 1 or pool and known and pool not in known:
            raise ValueError(f"incompatible pool and node pins on track {row['id']}")
        if any(i not in owners for i in ids):
            # Never turn a missing restricted node into an unrestricted track.
            dangling.append(row["id"])
        if ids or pool:
            conn.execute(table.update().where(table.c.id == row["id"]).values(
                pool_id=pool or next(iter(known), None), pinned_node_ids=ids
            ))
    if dangling:
        logging.getLogger(__name__).warning("Unresolved node pins retained on tracks %s", dangling)

    with op.batch_alter_table(tracks) as batch:
        if "ix_baseline_tracks_machine_pool_id" in indexes:
            batch.drop_index("ix_baseline_tracks_machine_pool_id")
        for col in ("machine_pool_id", "pinned_machine_id", "pinned_machine_ids"):
            if col in cols:
                batch.drop_column(col)
        if "ix_baseline_tracks_pool_id" not in indexes:
            batch.create_index("ix_baseline_tracks_pool_id", ["pool_id"])

    wcols = {c["name"] for c in inspect.get_columns(weights)}
    # Both the original weight-scope branch and the early Arena branch used hub_012.
    if "node_selector" not in wcols:
        op.add_column(weights, sa.Column("node_selector", sa.String(512), nullable=False,
                                         server_default=""))
    if "machine_id" in wcols:
        # Column rename preserves the FK (already targeting nodes), NOT NULL and
        # unique(track_id, machine_id), including on SQLite.
        if conn.dialect.name == "sqlite":
            op.execute("ALTER TABLE baseline_track_weights RENAME COLUMN machine_id TO node_id")
        else:
            op.alter_column(weights, "machine_id", new_column_name="node_id")
    elif "node_id" not in wcols:
        raise ValueError("unknown track weights schema")


def downgrade() -> None:
    raise RuntimeError("restore the pre-upgrade backup to recover the legacy resource layout")
