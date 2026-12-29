"""Keep execution pins, original measurements and scoring decisions separate."""

import sqlalchemy as sa
from alembic import op

revision = "arena_004_scoring_revision"
down_revision = "arena_003_pinned_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    names = {c["name"] for c in sa.inspect(conn).get_columns("arena_runs")}
    for column in [
        sa.Column("scoring_revision_id", sa.String(32), nullable=False, server_default=""),
        sa.Column("judged_objective", sa.Float(), nullable=True),
        sa.Column("evidence", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("judgement", sa.JSON(), nullable=False, server_default="{}"),
    ]:
        if column.name not in names:
            op.add_column("arena_runs", column)
    runs = sa.Table("arena_runs", sa.MetaData(), autoload_with=conn)
    slots = sa.Table("arena_track_slots", sa.MetaData(), autoload_with=conn)
    # Only the last recorded pin is known. Never assert that an older run
    # started with the slot's current configuration or current target.
    for slot in conn.execute(sa.select(slots)).mappings():
        conn.execute(
            runs.update()
            .where(
                runs.c.track_slot_id == slot["id"],
                runs.c.pinned_revision_id == slot["pinned_revision_id"],
                runs.c.scoring_revision_id == "",
            )
            .values(
                scoring_revision_id=runs.c.pinned_revision_id,
                judged_objective=runs.c.raw_objective,
                evidence={
                    "last_recorded_snapshot": slot["pinned_snapshot"] or {},
                    "original_execution_unknown": True,
                },
            )
        )
    conn.execute(
        runs.update()
        .where(runs.c.scoring_revision_id == "")
        .values(
            scoring_revision_id=runs.c.pinned_revision_id,
            judged_objective=runs.c.raw_objective,
            evidence={"original_execution_unknown": True},
        )
    )
    # Preserve the legacy tournament setting for rollback. The controller now
    # uses compatible rejudging for every tournament.


def downgrade() -> None:
    conn = op.get_bind()
    runs = sa.Table("arena_runs", sa.MetaData(), autoload_with=conn)
    for row in conn.execute(sa.select(runs)).mappings():
        if (
            row["judgement"]
            or row["scoring_revision_id"] != row["pinned_revision_id"]
            or (row["evidence"] and not row["evidence"].get("original_execution_unknown"))
        ):
            raise RuntimeError("Old Arena schema cannot represent the new execution evidence")
    with op.batch_alter_table("arena_runs") as batch:
        for column in ("scoring_revision_id", "judged_objective", "evidence", "judgement"):
            batch.drop_column(column)
