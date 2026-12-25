"""One-time hub_013 conversion and read-only preflight. No application read path."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.orm import Session

from autotune_hub.models import BaselineTrack
from autotune_hub.revisions import track_reference_summary, track_snapshot

FIELDS = {
    "slo": "search_gate",
    "ranking_metric": "ranking_metric",
    "quality_floors": "quality_floors",
    "reference": "reference",
    "board_columns": "columns",
}


def read_archive():
    path = os.getenv("AUTOTUNE_TRACK_ARCHIVE")
    return json.loads(Path(path).read_text()) if path else {}


def prepare(conn, table, archive, *, capture=False):
    """Read all rows and reject ambiguous sources before making any schema change."""
    prepared = []
    if not set(FIELDS) <= set(table.c.keys()):
        raise ValueError("incomplete legacy Track schema")
    if capture:
        from autotune_hub.benchmark_binding import BenchmarkBinder

        binder = BenchmarkBinder()
    with Session(bind=conn, autoflush=False) as session:
        for row in conn.execute(sa.select(table).order_by(table.c.id)).mappings():
            slug = row["benchmark_slug"]
            key = row["slug"]
            identity = [slug, row["benchmark_id"], row["benchmark_config_hash"]]
            if capture and all(identity):
                doc = binder.verified_export(*identity)
                if doc:
                    archive[key] = {"identity": identity, "document": doc}
            saved = archive.get(key)
            document = {}
            if saved is not None:
                document = saved["document"]
                if (
                    not all(identity)
                    or saved["identity"] != identity
                    or document.get("slug") != slug
                    or not document.get("modules")
                ):
                    raise ValueError(f"{key}: archive does not match the bound benchmark")
            spec = {name: row[col] for col, name in FIELDS.items()}
            if any(v is None for v in spec.values()):
                raise ValueError(f"{key}: unexpected null in evaluation fields")
            spec.update(metrics={}, benchmark=document)
            track = BaselineTrack(
                **{
                    k: v
                    for k, v in row.items()
                    if k in BaselineTrack.__table__.c and k != "current_revision_id"
                },
                evaluation_spec=spec,
            )
            ref = track_reference_summary(session, track)
            snap = track_snapshot(
                track,
                reference_objective_value=(ref or {}).get("objective_value"),
                reference_config_id=(ref or {}).get("config_id"),
            )
            # Freeze the v014 identity algorithm. In particular, older documents
            # carried per-track display columns and slug in their digest.
            raw = json.dumps(snap, sort_keys=True, separators=(",", ":"), allow_nan=False)
            prepared.append((row, hashlib.sha256(raw.encode()).hexdigest()[:16], snap))
    return prepared


def report(prepared):
    return {
        "tracks": len(prepared),
        "unarchived_benchmarks": [
            r["slug"]
            for r, _, snap in prepared
            if r["benchmark_slug"] and not snap["evaluation"]["benchmark"]
        ],
        "unresolved_references": [
            r["slug"]
            for r, _, snap in prepared
            if r["reference"].get("measurement_id") and snap["reference_objective_value"] is None
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, help="save verified LLMBench exports to a new file")
    args = parser.parse_args()
    archive = read_archive()
    with sa.create_engine(os.environ["TRACK_DATABASE_URL"]).connect() as conn:
        table = sa.Table("baseline_tracks", sa.MetaData(), autoload_with=conn)
        prepared = prepare(conn, table, archive, capture=bool(args.capture))
    if args.capture:
        fd = os.open(args.capture, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(archive, stream, allow_nan=False)
    print(json.dumps(report(prepared), indent=2))


if __name__ == "__main__":
    main()
