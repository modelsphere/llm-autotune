"""Both published schema versions must be able to reach the current head."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory


@pytest.mark.parametrize("start", ["037_recipe_outputs", "044_recipe_outputs"])
def test_a_saved_campaign_recipe_survives_the_job_upgrade(start, monkeypatch):
    scripts = ScriptDirectory(str(Path(__file__).parents[1] / "alembic"))
    head = scripts.get_current_head()
    path = {r.revision for r in scripts.iterate_revisions(head, start)}
    assert "044_merge_recipe_outputs" in path
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        for table in ("campaigns", "jobs", "runs", "candidates"):
            conn.exec_driver_sql(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql(
            "CREATE TABLE workload_datasets (id INTEGER PRIMARY KEY, "
            "created_at TIMESTAMP, frozen_at TIMESTAMP)"
        )
        conn.exec_driver_sql("INSERT INTO workload_datasets (id) VALUES (1)")
        for version in (start, "044_merge_recipe_outputs"):
            module = scripts.get_revision(version).module
            monkeypatch.setattr(module, "op", Operations(MigrationContext.configure(conn)))
            module.upgrade()
            if version == start:
                conn.exec_driver_sql(
                    "INSERT INTO recipe_outputs "
                    "(campaign_id, run_id, catalog, catalog_url, model, variant, version, digest) "
                    "VALUES (1, 2, 'c', 'url', 'm', 'v', '1', 'sha256:abc')"
                )
        assert conn.exec_driver_sql(
            "SELECT campaign_id, job_id, digest FROM recipe_outputs"
        ).one() == (1, None, "sha256:abc")
        assert conn.exec_driver_sql("SELECT created_at FROM workload_datasets").scalar_one()
        view = sa.inspect(conn)
        assert not next(
            c["nullable"]
            for c in view.get_columns("workload_datasets")
            if c["name"] == "created_at"
        )
        columns = {c["name"]: c for c in view.get_columns("recipe_outputs")}
        assert columns["campaign_id"]["nullable"] and columns["job_id"]["nullable"]
        assert any(
            fk["referred_table"] == "jobs" and fk["options"]["ondelete"] == "SET NULL"
            for fk in view.get_foreign_keys("recipe_outputs")
        )
        assert "uq_recipe_outputs_revision" in {
            c["name"] for c in view.get_unique_constraints("recipe_outputs")
        }
