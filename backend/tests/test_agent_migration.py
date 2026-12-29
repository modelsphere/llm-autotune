"""The Core deployment entrypoint supports fresh and previously stamped databases."""

from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from alembic import command
from app.core.config import get_settings
from app.db.bootstrap import _platform_schema


def test_hosted_agent_upgrade_preserves_existing_rows(monkeypatch, tmp_path):
    backend = Path(__file__).resolve().parents[1]
    config = Config(str(backend / "alembic.ini"))
    config.set_main_option("script_location", str(backend / "alembic"))
    url = f"sqlite:///{tmp_path / 'upgrade.sqlite'}"
    monkeypatch.setattr(get_settings(), "sync_database_url", url)
    engine = create_engine(url)
    _platform_schema(engine, config)
    command.downgrade(config, "049_cluster_pool_node")
    tables = {"agent_kinds": "manifest_extensions", "workspaces": "llm_proxy_until"}
    for table, col in tables.items():
        assert col not in {c["name"] for c in inspect(engine).get_columns(table)}
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO agent_kinds (kind, version, image, contract, hosting, capabilities, "
                "params_schema, pod, digest_map, status, owner, description, actor, registered_at) "
                "VALUES ('existing','1','example','1','hosted','[]','{}','{}','{}','active',"
                "'alice','','alice',CURRENT_TIMESTAMP)"
            )
        )
    _platform_schema(engine, config)
    for table, col in tables.items():
        assert col in {c["name"] for c in inspect(engine).get_columns(table)}
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT kind, version, manifest_extensions, exclude_from_auto FROM agent_kinds"
        )).one()
        assert tuple(row) == ("existing", "1", "{}", False)
    engine.dispose()
