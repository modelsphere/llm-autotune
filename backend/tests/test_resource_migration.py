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
        for name in ("agent_kinds", "llm_endpoints", "workspaces"):
            db.exec_driver_sql(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY)")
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
