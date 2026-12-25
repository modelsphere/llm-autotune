"""Share a stored kubeconfig without changing any machine or cluster IDs."""

import sqlalchemy as sa

from alembic import op

revision = "038_cluster_connections"
down_revision = "037_recipe_outputs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    # 001_initial materializes current metadata on new installs.
    if "connection_id" in {c["name"] for c in sa.inspect(db).get_columns("clusters")}:
        return
    connections = op.create_table(
        "cluster_connections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kubeconfig_enc", sa.Text(), nullable=False),
    )
    with op.batch_alter_table("clusters") as batch:
        batch.add_column(sa.Column("connection_id", sa.Integer(), nullable=True))
        batch.create_foreign_key("fk_clusters_connection", "cluster_connections",
                                 ["connection_id"], ["id"])
        batch.create_index("ix_clusters_connection_id", ["connection_id"])

    # Reserve an independent identity for each upload. Old pods continue reading
    # their original ciphertext until the first reuse or rotation after rollout.
    clusters = sa.table("clusters", sa.column("id"), sa.column("connection_id"),
                        sa.column("kubeconfig_enc"))
    for cid in db.scalars(sa.select(clusters.c.id).where(clusters.c.kubeconfig_enc != "")).all():
        key = db.execute(connections.insert().values(kubeconfig_enc="")).inserted_primary_key[0]
        db.execute(clusters.update().where(clusters.c.id == cid).values(connection_id=key))


def downgrade() -> None:
    op.execute("""
        UPDATE clusters SET kubeconfig_enc = (
            SELECT kubeconfig_enc FROM cluster_connections
            WHERE cluster_connections.id = clusters.connection_id
        ) WHERE connection_id IS NOT NULL AND kubeconfig_enc = ''
    """)
    with op.batch_alter_table("clusters") as batch:
        batch.drop_index("ix_clusters_connection_id")
        batch.drop_constraint("fk_clusters_connection", type_="foreignkey")
        batch.drop_column("connection_id")
    op.drop_table("cluster_connections")
