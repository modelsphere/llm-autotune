"""Exercise old physical rows through Alembic, independent of ORM projections."""

import json

import pytest
import sqlalchemy as sa
import yaml
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session

from autotune_hub.api.tracks import _rank_rules
from autotune_hub.benchmark_binding import BenchmarkBinder
from autotune_hub.board import rank
from autotune_hub.migrations.track_conversion import FIELDS, prepare, report
from autotune_hub.models import BaselineMeasurement, BaselineTrack, TrackRevision
from autotune_hub.plugin import plugin
from autotune_hub.templates import TEMPLATE_DIR, summarize_doc


def _old_table(engine):
    columns = [
        sa.Column(
            c.name,
            c.type,
            primary_key=c.primary_key,
            default=c.default,
            nullable=c.nullable,
            server_default=c.server_default,
        )
        for c in BaselineTrack.__table__.columns
        if c.name not in {"current_revision_id", "write_sequence", "measurement_batch",
                          "publication_no", "display_columns"}
    ]
    table = sa.Table(
        "baseline_tracks",
        sa.MetaData(),
        *columns,
        *(
            sa.Column(name, sa.String(128) if name == "ranking_metric" else sa.JSON, nullable=False)
            for name in FIELDS
        ),
    )
    table.create(engine)
    BaselineMeasurement.__table__.create(engine)
    return table


def test_preflight_allows_empty_and_retired_tracks_without_an_archive(monkeypatch):
    engine = sa.create_engine("sqlite://")
    monkeypatch.delenv("AUTOTUNE_TRACK_ARCHIVE", raising=False)
    with engine.begin() as conn:
        plugin.check_upgrade(conn, True)
        conn.exec_driver_sql(
            "CREATE TABLE baseline_tracks (slug TEXT, status TEXT, benchmark_slug TEXT, "
            "benchmark_id INTEGER, benchmark_config_hash TEXT)"
        )
        conn.exec_driver_sql("INSERT INTO baseline_tracks VALUES ('old','retired','b',1,'abc')")
        plugin.check_upgrade(conn, False)
        conn.exec_driver_sql("UPDATE baseline_tracks SET status = 'open'")
        with pytest.raises(ValueError, match="AUTOTUNE_TRACK_ARCHIVE.*old"):
            plugin.check_upgrade(conn, False)


def test_hub_013_lossless_conversion(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'hub.db'}"
    cfg = Config()
    cfg.set_main_option("script_location", plugin.migrations)
    cfg.set_main_option("sqlalchemy.url", url)
    engine = sa.create_engine(url)
    from app.plugin_api import Target, TargetRevision

    Target.__table__.create(engine)
    TargetRevision.__table__.create(engine)
    table = _old_table(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE baseline_submissions (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO baseline_submissions VALUES (7)")
        conn.exec_driver_sql(
            "CREATE TABLE baseline_track_weights (id INTEGER PRIMARY KEY, node_id INTEGER)"
        )
        conn.exec_driver_sql("INSERT INTO baseline_track_weights VALUES (1, 5)")
        for name in ("baseline_track_templates", "baseline_recipe_rules"):
            conn.exec_driver_sql(
                f"CREATE TABLE {name} (name TEXT PRIMARY KEY, created_at TIMESTAMP, "
                "updated_at TIMESTAMP)"
            )
            conn.exec_driver_sql(
                f"INSERT INTO {name} VALUES ('a', NULL, '2024-01-01'), ('b', '2024-01-02', NULL), "
                "('c', NULL, NULL), ('d', '2024-01-03', '2024-01-04')"
            )
    command.stamp(cfg, "hub_013_track_pool_node_pin")
    archive = {}
    with engine.begin() as conn:
        for i, path in enumerate(sorted(TEMPLATE_DIR.glob("*.yaml")), 1):
            doc = yaml.safe_load(path.read_text())
            doc["slug"] = "bh-" + path.stem
            metric = summarize_doc(path.stem, doc)["ranking_metric"]
            archive[path.stem] = {"identity": [doc["slug"], i, "abc"], "document": doc}
            conn.execute(
                table.insert().values(
                    id=i,
                    slug=path.stem,
                    status="open",
                    name="模型",
                    model_name="X/Y",
                    served_model_name="Y",
                    model_path="/m",
                    gpu_type="A100",
                    template=path.stem,
                    benchmark_id=i,
                    benchmark_slug=doc["slug"],
                    benchmark_config_hash="abc",
                    benchmark_config_hashes=["older"],
                    ranking_metric=metric,
                    reference={"measurement_id": 3 * i, "submission_id": i, "margin_points": 2.5},
                    quality_floors={"opencompass.gpqa_diamond": 0.6},
                    slo={"ttft_ms": 800, "ttft_percentile": "p99", "min_request_output_tps": 19},
                    board_columns=[{"key": metric, "label": "速度"}],
                )
            )
            for index, value in enumerate((120, 160, 190)):
                conn.execute(
                    BaselineMeasurement.__table__.insert().values(
                        id=3 * i + index,
                        submission_id=i,
                        track_id=i,
                        config_id=300 + i,
                        served_model_name="Y",
                        benchmark_config_hash="abc" if index else "older",
                        benchmark_slug=doc["slug"],
                        target_metric=metric,
                        objective_value=value,
                        metrics={
                            metric: value,
                            "opencompass.gpqa_diamond": 0.2 if index == 2 else 0.9,
                        },
                        passed=True,
                        feasible=True,
                    )
                )
    with engine.connect() as conn:
        before = conn.execute(sa.select(table)).mappings().all()
        measurements = conn.execute(sa.select(BaselineMeasurement)).all()
        partial = report(prepare(conn, table, {}))
        assert len(partial["unarchived_benchmarks"]) == len(archive) > 0
        assert not sa.inspect(conn).has_table(TrackRevision.__tablename__)
        assert report(prepare(conn, table, archive))["unarchived_benchmarks"] == []
        exports = {tuple(v["identity"]): v["document"] for v in archive.values()}
        captured = {}
        with monkeypatch.context() as capture:
            capture.setattr(BenchmarkBinder, "verified_export", lambda _, *key: exports[key])
            prepare(conn, table, captured, capture=True)
        assert captured == archive
    monkeypatch.delenv("AUTOTUNE_TRACK_ARCHIVE", raising=False)
    with engine.connect() as conn, pytest.raises(ValueError, match="AUTOTUNE_TRACK_ARCHIVE"):
        plugin.check_upgrade(conn, False)
    with pytest.raises(ValueError, match="AUTOTUNE_TRACK_ARCHIVE"):
        command.upgrade(cfg, "head")
    assert not sa.inspect(engine).has_table(TrackRevision.__tablename__)
    archive_path = tmp_path / "archive.json"
    monkeypatch.setenv("AUTOTUNE_TRACK_ARCHIVE", str(archive_path))
    archive_path.write_text(json.dumps(archive).replace('"abc"', '"mismatch"'))
    with engine.connect() as conn, pytest.raises(ValueError, match="does not match"):
        plugin.check_upgrade(conn, False)
    with pytest.raises(ValueError, match="does not match"):
        command.upgrade(cfg, "head")
    assert set(FIELDS) <= {c["name"] for c in sa.inspect(engine).get_columns(table.name)}
    archive_path.write_text(json.dumps(archive))
    with engine.connect() as conn:
        with pytest.raises(RuntimeError, match="offline"):
            plugin.check_upgrade(conn, True)
        plugin.check_upgrade(conn, False)
        assert conn.execute(sa.select(table)).mappings().all() == before
    command.upgrade(cfg, "head")
    command.upgrade(cfg, "head")
    with engine.connect() as conn:
        assert conn.exec_driver_sql(
            "SELECT id,node_id,node_selector FROM baseline_track_weights"
        ).one() == (1, 5, "")
    with engine.connect() as conn:
        for name in ("baseline_track_templates", "baseline_recipe_rules"):
            columns = {c["name"]: c for c in sa.inspect(conn).get_columns(name)}
            assert not columns["created_at"]["nullable"] and not columns["updated_at"]["nullable"]
            a, b, c, d = conn.exec_driver_sql(
                f"SELECT created_at, updated_at FROM {name} ORDER BY name"
            ).all()
            assert a == ("2024-01-01", "2024-01-01") and b == ("2024-01-02", "2024-01-02")
            assert c[0] and c[0] == c[1]
            assert d == ("2024-01-03", "2024-01-04")
        pins = conn.exec_driver_sql("SELECT benchmark_pin FROM baseline_submissions")
        assert pins.one() == (None,)
    command.downgrade(cfg, "hub_013_track_pool_node_pin")
    with engine.connect() as conn:
        assert conn.execute(sa.select(table)).mappings().all() == before
    command.upgrade(cfg, "head")
    assert not set(FIELDS) & {c["name"] for c in sa.inspect(engine).get_columns(table.name)}
    monkeypatch.delenv("AUTOTUNE_TRACK_ARCHIVE")
    with engine.connect() as conn:
        plugin.check_upgrade(conn, True)
    with Session(engine) as s:
        assert s.connection().execute(sa.select(BaselineMeasurement)).all() == measurements
        assert s.scalar(sa.select(sa.func.count()).select_from(TrackRevision)) == len(before)
        for row in before:
            track = s.get(BaselineTrack, row["id"])
            assert all(getattr(track, k) == row[k] for k in FIELDS)
            assert track.benchmark_snapshot == archive[row["slug"]]["document"]
            assert track.current_revision.document["reference_objective_value"] == 120
            results = s.scalars(sa.select(BaselineMeasurement).filter_by(track_id=track.id)).all()
            board = rank(results, **_rank_rules(track))
            assert [(r["rank"], r["value"]) for r in board] == [(1, 160), (2, 120), (None, 190)]
        old = track.current_revision
        track.slo = {**track.slo, "ttft_ms": 900}
        s.flush()
        assert track.current_revision_id != old.id
        assert old.document["slo"]["ttft_ms"] == 800
        s.rollback()
        assert track.current_revision_id == old.id and track.slo["ttft_ms"] == 800
        old.document = {}
        with pytest.raises(ValueError, match="immutable"):
            s.flush()


@pytest.mark.parametrize("scope_column", [True, False])
def test_inventory_pin_and_weight_migration(tmp_path, scope_column):
    url = f"sqlite:///{tmp_path / 'inventory.db'}"
    engine = sa.create_engine(url)
    cfg = Config()
    cfg.set_main_option("script_location", plugin.migrations)
    cfg.set_main_option("sqlalchemy.url", url)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE nodes (id INTEGER PRIMARY KEY, pool_id INTEGER)")
        conn.exec_driver_sql("INSERT INTO nodes VALUES (5,2)")
        conn.exec_driver_sql(
            "CREATE TABLE baseline_tracks (id INTEGER PRIMARY KEY, pinned_machine_id INTEGER)"
        )
        conn.exec_driver_sql("INSERT INTO baseline_tracks VALUES (1,5),(2,19),(3,NULL)")
        conn.exec_driver_sql(
            "CREATE TABLE baseline_track_weights (track_id INTEGER,"
            "machine_id INTEGER NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,"
            " UNIQUE (track_id,machine_id))"
        )
        conn.exec_driver_sql("INSERT INTO baseline_track_weights VALUES (1,5)")
        if scope_column:
            conn.exec_driver_sql(
                "ALTER TABLE baseline_track_weights ADD COLUMN node_selector TEXT DEFAULT 'a=b'"
            )
        else:
            conn.exec_driver_sql("ALTER TABLE baseline_tracks ADD COLUMN pinned_machine_ids JSON")
            conn.exec_driver_sql("ALTER TABLE baseline_tracks ADD COLUMN machine_pool_id INTEGER")
            conn.exec_driver_sql(
                "UPDATE baseline_tracks SET machine_pool_id=2,pinned_machine_ids='[5]' WHERE id=3"
            )
    command.stamp(cfg, "hub_012")
    command.upgrade(cfg, "hub_013_track_pool_node_pin")
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(
            "SELECT pool_id,pinned_node_ids FROM baseline_tracks ORDER BY id"
        ).all()
        assert rows == [(2, "[5]"), (None, "[19]"), (None, "[]") if scope_column else (2, "[5]")]
        assert conn.exec_driver_sql(
            "SELECT track_id,node_id,node_selector FROM baseline_track_weights"
        ).one() == (1, 5, "a=b" if scope_column else "")
        assert not conn.exec_driver_sql("pragma foreign_key_check").all()
        with pytest.raises(sa.exc.IntegrityError):
            conn.exec_driver_sql(
                "INSERT INTO baseline_track_weights (track_id, node_id) VALUES (1,5)"
            )
