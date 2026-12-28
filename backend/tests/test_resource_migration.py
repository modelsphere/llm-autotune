"""Both legacy resource heads must converge without dropping placement or plugin FKs."""

import json
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config

from alembic import command
from app.core.config import get_settings


@pytest.mark.parametrize("source", ["048_machine_capacity", "048_arena_core_enablers"])
@pytest.mark.parametrize("orphan_status", ["done", "queued"])
def test_resource_upgrade(tmp_path, monkeypatch, source, orphan_status):
    backend = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend / "alembic"))
    url = f"sqlite:///{tmp_path / 'old.db'}"
    monkeypatch.setattr(get_settings(), "sync_database_url", url)
    engine = sa.create_engine(url)
    with engine.begin() as db:
        for name in ("agent_kinds", "targets"):
            db.exec_driver_sql(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY)")
        # An incremental installation can already be stamped past 044 with
        # nullable timestamps from the original 018 and 042 migrations.
        db.exec_driver_sql(
            "CREATE TABLE llm_endpoints (id INTEGER PRIMARY KEY, created_at TIMESTAMP, "
            "updated_at TIMESTAMP)"
        )
        db.exec_driver_sql("INSERT INTO llm_endpoints VALUES (1, NULL, '2024-02-01')")
        db.exec_driver_sql(
            "CREATE TABLE platform_settings (key TEXT PRIMARY KEY, updated_at TIMESTAMP)"
        )
        db.exec_driver_sql(
            "INSERT INTO platform_settings VALUES ('old', '2024-02-02'), ('x', NULL)"
        )
        db.exec_driver_sql(
            "CREATE TABLE workspaces (id INTEGER PRIMARY KEY, target_id INTEGER, "
            "target_revision INTEGER)"
        )
        db.exec_driver_sql(
            "CREATE TABLE target_revisions (target_id INTEGER, revision INTEGER, document JSON)"
        )
        db.exec_driver_sql("INSERT INTO targets VALUES (4)")
        db.exec_driver_sql("INSERT INTO workspaces VALUES (1,4,1),(2,4,2)")
        db.exec_driver_sql("INSERT INTO target_revisions VALUES (4,1,'{}'),(4,2,?)",
                           (json.dumps({"track_revision":"proven"}),))
        db.exec_driver_sql(
            "CREATE TABLE workload_datasets (id INTEGER PRIMARY KEY, name TEXT, "
            "created_at TIMESTAMP, frozen_at TIMESTAMP)"
        )
        db.exec_driver_sql("INSERT INTO workload_datasets VALUES (13,'previous',NULL,'2024-02-03')")
        db.exec_driver_sql("CREATE TABLE clusters (id INTEGER PRIMARY KEY, name TEXT)")
        db.exec_driver_sql("INSERT INTO clusters VALUES (4, 'lab')")
        db.exec_driver_sql(
            "CREATE TABLE machines (id INTEGER PRIMARY KEY, name TEXT, driver TEXT,"
            " cluster_id INTEGER REFERENCES clusters(id), gpu_type TEXT, node_selector TEXT,"
            " gpu_count INTEGER, lease_holder TEXT)"
        )
        db.exec_driver_sql(
            "INSERT INTO machines VALUES (17,'a','k8s',4,'H100','role=lab',8,'test'),"
            "(29,'b','k8s',4,'H100','role=b',8,''),(34,'c','k8s',4,'A100','role=c',4,'')"
        )
        if source == "048_machine_capacity":
            db.exec_driver_sql("ALTER TABLE machines ADD COLUMN capacity_issue TEXT")
            db.exec_driver_sql("ALTER TABLE machines ADD COLUMN node_gpu_total INTEGER")
            db.exec_driver_sql("UPDATE machines SET capacity_issue='cordon', node_gpu_total=8")
        db.exec_driver_sql(
            "CREATE TABLE external_binding (id INTEGER PRIMARY KEY, machine_id INTEGER"
            " NOT NULL REFERENCES machines(id) ON DELETE CASCADE)"
        )
        db.exec_driver_sql("INSERT INTO external_binding VALUES (99,17)")
        db.exec_driver_sql(
            "CREATE TABLE runs (id INTEGER PRIMARY KEY, machine_id INTEGER"
            " REFERENCES machines(id), node_group TEXT)"
        )
        db.exec_driver_sql("INSERT INTO runs VALUES (1,17,'')")
        # The upgrade goes all the way to head, including the historical
        # measurements belonging to this run on both legacy branches.
        db.exec_driver_sql(
            "CREATE TABLE results (id INTEGER PRIMARY KEY, run_id INTEGER REFERENCES runs(id),"
            " source TEXT, metrics JSON, raw JSON)"
        )
        db.exec_driver_sql(
            "INSERT INTO results VALUES (1,1,'llmbench',?,'{}')",
            (json.dumps({"bfcl_v4.c4.total_tpm": 6000, "bfcl_v4.c4.valid": 1}),),
        )
        db.exec_driver_sql(
            "CREATE TABLE jobs (id INTEGER PRIMARY KEY, machine_names JSON,"
            " status TEXT, annotations JSON)"
        )
        db.exec_driver_sql(
            """INSERT INTO jobs VALUES (1,'["b","a"]','queued','{}'),"""
            """(2,'["gone"]',?,'{"keep":true}')""",
            (orphan_status,),
        )
        db.exec_driver_sql("CREATE TABLE allocations (id INTEGER PRIMARY KEY, machine_names JSON)")
        db.exec_driver_sql("""INSERT INTO allocations VALUES (1,'["b","a"]')""")
    command.stamp(cfg, source)
    if orphan_status == "queued":
        with pytest.raises(ValueError, match="unresolved legacy placement for jobs 2"):
            command.upgrade(cfg, "head")
        engine.dispose()
        return
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")
    with engine.connect() as db:
        inspector = sa.inspect(db)
        assert not inspector.has_table("machines")
        for table, field in [
            ("llm_endpoints", "created_at"),
            ("platform_settings", "updated_at"),
            ("workload_datasets", "created_at"),
        ]:
            assert not {c["name"]: c["nullable"] for c in inspector.get_columns(table)}[field]
        assert (
            db.exec_driver_sql("SELECT created_at FROM llm_endpoints").scalar_one() == "2024-02-01"
        )
        settings = dict(db.exec_driver_sql("SELECT key,updated_at FROM platform_settings").all())
        assert settings["old"] == "2024-02-02" and settings["x"]
        assert (
            db.exec_driver_sql("SELECT created_at FROM workload_datasets").scalar_one()
            == "2024-02-03"
        )
        assert db.exec_driver_sql(
            "SELECT id, name, cleanup_attempts, cleanup_retry_at, frozen_build_id, "
            "managed_benchmarks FROM workload_datasets"
        ).one() == (13, "previous", 0, None, "", "[]")
        assert db.exec_driver_sql(
            "SELECT id, track_revision_id FROM workspaces ORDER BY id"
        ).all() == [(1, None), (2, "proven")]
        result = db.exec_driver_sql(
            "SELECT run_id, metrics, historical_evidence FROM results"
        ).one()
        assert result.run_id == 1 and json.loads(result.metrics)["bfcl_v4.c4.total_tpm"] == 6000
        evidence = json.loads(result.historical_evidence)["instances"]["bfcl_v4"]
        assert evidence["points"][0]["readings"][0]["value"] == pytest.approx(100)
        for name in ("runs", "external_binding"):
            assert any(fk["referred_table"] == "nodes" for fk in inspector.get_foreign_keys(name))
        assert not db.exec_driver_sql("PRAGMA foreign_key_check").all()
        ids = dict(db.exec_driver_sql("SELECT id,pool_id FROM nodes").all())
        assert ids[17] == ids[29] != ids[34]
        assert tuple(db.exec_driver_sql("SELECT node_id,pool_id FROM runs").one()) == (17, ids[17])
        assert db.exec_driver_sql("SELECT node_ids, nodes_count FROM jobs WHERE id=1").one() == (
            "[29, 17]",
            1,
        )
        old = db.exec_driver_sql("SELECT node_ids, annotations FROM jobs WHERE id=2").one()
        assert json.loads(old.node_ids) == []
        assert json.loads(old.annotations) == {
            "keep": True,
            "autotune.migrated_placement": {"nodes": ["gone"], "gang_name": ""},
        }
        assert tuple(db.exec_driver_sql("SELECT node_ids,nodes_count FROM allocations").one()) == (
            "[29, 17]",
            2,
        )
        detail = db.exec_driver_sql(
            "SELECT node_selector, lease_holder, capacity_issue FROM nodes WHERE id=17"
        ).one()
        assert tuple(detail[:2]) == ("role=lab", "test")
        if source == "048_machine_capacity":
            assert detail.capacity_issue == "cordon"
    engine.dispose()
