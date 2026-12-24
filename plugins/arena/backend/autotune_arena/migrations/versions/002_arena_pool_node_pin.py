"""Replace machine_pool_id + pinned_machine_names with unified pool_id + pinned_node_ids."""

import sqlalchemy as sa
from alembic import op

revision = "arena_002_pool_node_pin"
down_revision = "arena_001"
branch_labels = None
depends_on = None


def _cols(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _indexes(table: str) -> set[str]:
    return {i["name"] for i in sa.inspect(op.get_bind()).get_indexes(table)}


def upgrade() -> None:
    for table in ("arena_tournaments", "arena_track_slots"):
        cols = _cols(table)
        idxs = _indexes(table)
        with op.batch_alter_table(table) as batch:
            old_idx = f"ix_{table}_machine_pool_id"
            if old_idx in idxs:
                batch.drop_index(old_idx)
            if "pool_id" not in cols:
                batch.add_column(sa.Column("pool_id", sa.Integer(), nullable=True))
            if "pinned_node_ids" not in cols:
                batch.add_column(
                    sa.Column("pinned_node_ids", sa.JSON(), nullable=False, server_default="[]")
                )
            for old in ("machine_pool_id", "pinned_machine_names"):
                if old in cols:
                    batch.drop_column(old)
            new_idx = f"ix_{table}_pool_id"
            if new_idx not in idxs:
                batch.create_index(new_idx, ["pool_id"])


def downgrade() -> None:
    for table in ("arena_tournaments", "arena_track_slots"):
        cols = _cols(table)
        idxs = _indexes(table)
        with op.batch_alter_table(table) as batch:
            new_idx = f"ix_{table}_pool_id"
            if new_idx in idxs:
                batch.drop_index(new_idx)
            if "machine_pool_id" not in cols:
                batch.add_column(sa.Column("machine_pool_id", sa.Integer(), nullable=True))
            if "pinned_machine_names" not in cols:
                batch.add_column(
                    sa.Column(
                        "pinned_machine_names", sa.JSON(), nullable=False, server_default="[]"
                    )
                )
            for new in ("pool_id", "pinned_node_ids"):
                if new in cols:
                    batch.drop_column(new)
