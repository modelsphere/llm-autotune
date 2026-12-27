"""Legacy audit labels never grant stop permissions after an upgrade."""

from pathlib import Path

import sqlalchemy as sa
from alembic.config import Config

from alembic import command
from app.core.config import get_settings


def test_job_owner_round_trip(tmp_path, monkeypatch):
    backend = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend / "alembic"))
    url = f"sqlite:///{tmp_path / 'legacy.db'}"
    monkeypatch.setattr(get_settings(), "sync_database_url", url)
    engine = sa.create_engine(url)
    with engine.begin() as db:
        db.exec_driver_sql("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)")
        db.exec_driver_sql("INSERT INTO users VALUES (1, 'amy')")
        db.exec_driver_sql("CREATE TABLE jobs (id INTEGER PRIMARY KEY, created_by TEXT)")
        db.exec_driver_sql("INSERT INTO jobs VALUES (1, 'amy'), (2, 'key:nightly')")
    command.stamp(cfg, "058_required_timestamps")
    command.upgrade(cfg, "059_job_submitter")
    with engine.begin() as db:
        assert db.exec_driver_sql("SELECT submitted_by_id FROM jobs").all() == [(None,), (None,)]
        db.exec_driver_sql("PRAGMA foreign_keys=ON")
        db.exec_driver_sql("UPDATE jobs SET submitted_by_id=1 WHERE id=1")
        db.exec_driver_sql("DELETE FROM users")
        assert db.exec_driver_sql("SELECT submitted_by_id FROM jobs WHERE id=1").scalar() is None
    command.downgrade(cfg, "058_required_timestamps")
    assert "submitted_by_id" not in {c["name"] for c in sa.inspect(engine).get_columns("jobs")}
    command.upgrade(cfg, "059_job_submitter")
    with engine.connect() as db:
        assert db.exec_driver_sql("SELECT created_by FROM jobs ORDER BY id").all() == [
            ("amy",), ("key:nightly",)
        ]
    engine.dispose()
