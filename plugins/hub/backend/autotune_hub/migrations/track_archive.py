"""Validate legacy Track bindings before Core commits any schema changes."""

import json
import os
from pathlib import Path

import sqlalchemy as sa


def read_archive():
    path = os.getenv("AUTOTUNE_TRACK_ARCHIVE")
    return json.loads(Path(path).read_text()) if path else {}


def archived_document(row, archive, *, binder=None):
    key = row["slug"]
    identity = [row["benchmark_slug"], row["benchmark_id"], row["benchmark_config_hash"]]
    if binder is not None and all(identity):
        doc = binder.verified_export(*identity)
        if doc:
            archive[key] = {"identity": identity, "document": doc}
    saved = archive.get(key)
    if saved is None:
        return {}
    document = saved["document"]
    if (
        not all(identity)
        or saved["identity"] != identity
        or document.get("slug") != identity[0]
        or not document.get("modules")
    ):
        raise ValueError(f"{key}: archive does not match the bound benchmark")
    return document


def check_upgrade(conn: sa.Connection, rolling: bool) -> None:
    inspector = sa.inspect(conn)
    if not inspector.has_table("baseline_tracks"):
        return
    columns = {col["name"] for col in inspector.get_columns("baseline_tracks")}
    if "current_revision_id" in columns:
        return
    if rolling:
        raise RuntimeError(
            "Hub 014 replaces legacy Track columns. Stop old pods and convert Tracks "
            "offline with AUTOTUNE_TRACK_ARCHIVE before retrying Helm. See docs/upgrading.md."
        )

    # The resource migration has not run yet. Read just the original binding
    # fields so older installations need no newer ORM columns or relationships.
    tracks = sa.table(
        "baseline_tracks",
        sa.column("slug"),
        sa.column("status"),
        sa.column("benchmark_slug"),
        sa.column("benchmark_id"),
        sa.column("benchmark_config_hash"),
    )
    archive = read_archive()
    missing = []
    for row in conn.execute(sa.select(tracks).order_by(tracks.c.slug)).mappings():
        document = archived_document(row, archive)
        if row["status"] == "open" and not document:
            missing.append(row["slug"])
    if missing:
        raise ValueError(
            f"Set AUTOTUNE_TRACK_ARCHIVE with verified benchmarks for open tracks: {missing}"
        )
