"""Searching on named datasets, the validation one held out (decisions 38, 47).

`jobs.dataset`: which of the workspace's search datasets a job replayed ("" or
"validation": the validation dataset). `workspace_results.dataset`: a result
is one config on one dataset, so the unique key gains it.
`workspace_results.final_check_start_job_id`: when the agent searched on other
datasets, the final check measures the start on the validation dataset too.

Revision ID: 043_search_datasets
Revises: 042_setup
"""

import sqlalchemy as sa

from alembic import op

revision = "043_search_datasets"
down_revision = "042_setup"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _unique(table: str, columns: list[str]) -> str | None:
    for u in sa.inspect(op.get_bind()).get_unique_constraints(table):
        if sorted(u["column_names"]) == sorted(columns):
            return u["name"]
    return None


def upgrade() -> None:
    if "dataset" not in _columns("jobs"):
        op.add_column("jobs", sa.Column("dataset", sa.String(32), nullable=False,
                                        server_default=""))
    if "dataset" not in _columns("workspace_results"):
        op.add_column("workspace_results", sa.Column("dataset", sa.String(32), nullable=False,
                                                     server_default="validation"))
    if "final_check_start_job_id" not in _columns("workspace_results"):
        op.add_column("workspace_results", sa.Column(
            "final_check_start_job_id", sa.Integer(), sa.ForeignKey("jobs.id"), nullable=True))
    old = _unique("workspace_results", ["workspace_id", "config_id"])
    new = _unique("workspace_results", ["workspace_id", "config_id", "dataset"])
    if old or not new:
        # Batch mode: SQLite changes a constraint by rebuilding the table.
        with op.batch_alter_table("workspace_results") as batch:
            if old:
                batch.drop_constraint(old, type_="unique")
            if not new:
                batch.create_unique_constraint("uq_workspace_results_config_dataset",
                                               ["workspace_id", "config_id", "dataset"])


def downgrade() -> None:
    if _unique("workspace_results", ["workspace_id", "config_id", "dataset"]):
        with op.batch_alter_table("workspace_results") as batch:
            batch.drop_constraint("uq_workspace_results_config_dataset", type_="unique")
    for table, column in (("workspace_results", "final_check_start_job_id"),
                          ("workspace_results", "dataset"), ("jobs", "dataset")):
        if column in _columns(table):
            op.drop_column(table, column)
