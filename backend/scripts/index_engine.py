"""Build offline indexes from reviewed, versioned trees. Run outside the API."""

from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from app.control.engines.references import ROOTS, SUFFIXES, valid_path


def build(
    database: Path, tree: Path, component: str, version: str, revision: str, digest: str = ""
) -> dict:
    if not re.fullmatch(r"[a-f0-9]{40,64}", revision):
        raise ValueError("supply the full source commit or artifact SHA256")
    if digest and not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise ValueError("invalid image digest")
    source, docs = ROOTS[component]
    counts = {"docs": 0, "source": 0}
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS packs (
                component TEXT, revision TEXT, digest TEXT, version TEXT,
                source INTEGER, docs INTEGER, PRIMARY KEY(component,revision,digest)
            );
            CREATE TABLE IF NOT EXISTS files (
                component TEXT, revision TEXT, digest TEXT, kind TEXT,
                path TEXT, content_hash TEXT, body TEXT,
                PRIMARY KEY(component,revision,digest,kind,path)
            );
        """)
        for kind, folder in (("source", source), ("docs", docs)):
            root = tree / folder
            if not root.is_dir() or root.resolve() != tree.resolve() / folder:
                continue
            for path in sorted(root.rglob("*")):
                name = path.relative_to(tree).as_posix()
                if (
                    path.suffix not in SUFFIXES[kind]
                    or not valid_path(name)
                    or path.is_symlink()
                    or not path.is_file()
                    or path.resolve() != tree.resolve() / name
                    or path.stat().st_size > 2_000_000
                ):
                    continue
                data = path.read_bytes()
                if b"\x00" in data:
                    continue
                try:
                    text = data.decode()
                except UnicodeDecodeError:
                    continue
                db.execute(
                    "INSERT INTO files VALUES (?,?,?,?,?,?,?)",
                    (
                        component,
                        revision,
                        digest,
                        kind,
                        name,
                        "sha256:" + hashlib.sha256(data).hexdigest(),
                        text,
                    ),
                )
                counts[kind] += 1
        if not any(counts.values()):
            raise ValueError("no eligible files")
        db.execute(
            "INSERT INTO packs VALUES (?,?,?,?,?,?)",
            (component, revision, digest, version, counts["source"], counts["docs"]),
        )
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("tree", type=Path)
    parser.add_argument("component", choices=ROOTS)
    parser.add_argument("--version", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--digest", default="", help="only for a reviewed image extraction")
    print(build(**vars(parser.parse_args())))
