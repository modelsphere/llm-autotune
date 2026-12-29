"""Dataset upgrade keeps old requests, even with duplicate retry keys."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.config import Config

from alembic import command
from app.core.config import get_settings


def test_dataset_request_keys_survive_downgrade(tmp_path, monkeypatch):
    backend = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend / "alembic"))
    url = f"sqlite:///{tmp_path / 'legacy.db'}"
    monkeypatch.setattr(get_settings(), "sync_database_url", url)
    engine = sa.create_engine(url)
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        db.exec_driver_sql("INSERT INTO users VALUES (1), (2)")
        db.exec_driver_sql("CREATE TABLE workload_datasets "
                           "(id INTEGER PRIMARY KEY, idempotency_key TEXT)")
        db.exec_driver_sql("INSERT INTO workload_datasets VALUES (1, 'a'), (2, 'a')")
    command.stamp(cfg, "059_job_submitter")
    command.upgrade(cfg, "060_dataset_submitter")
    with engine.begin() as db:
        assert db.exec_driver_sql(
            "SELECT count(*) FROM workload_datasets WHERE submitted_by_id IS NULL"
        ).scalar() == 2
        db.exec_driver_sql("INSERT INTO workload_datasets VALUES (3, 'a', 1), (4, 'a', 2)")
        with pytest.raises(sa.exc.IntegrityError):
            db.exec_driver_sql("INSERT INTO workload_datasets VALUES (5, 'a', 1)")
    command.downgrade(cfg, "059_job_submitter")
    assert "submitted_by_id" not in {
        c["name"] for c in sa.inspect(engine).get_columns("workload_datasets")
    }
    command.upgrade(cfg, "060_dataset_submitter")
    with engine.connect() as db:
        assert db.exec_driver_sql(
            "SELECT count(*) FROM workload_datasets WHERE idempotency_key='a'"
        ).scalar() == 4
    engine.dispose()
