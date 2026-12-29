#!/usr/bin/env python3
"""Verify every plugin's Alembic migration graph and upgrade/downgrade path.

Catches duplicate revision IDs, multiple heads, and broken SQLite upgrades
before a PR merges (for example two migrations claiming the same revision ID
in different files). Run from the repository root; exits 1 on any error.
"""

from __future__ import annotations

import ast
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def _check_unique_revisions(versions_dir: Path, label: str) -> list[str]:
    seen: dict[str, str] = {}
    errors: list[str] = []
    for path in sorted(versions_dir.glob("*.py")):
        if path.name == "__init__.py":
            continue
        tree = ast.parse(path.read_text())
        rev = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "revision":
                        rev = ast.literal_eval(node.value)
        if not rev:
            errors.append(f"{label}: {path.name} has no top-level revision")
            continue
        if rev in seen:
            errors.append(f"{label}: duplicate revision {rev!r} in {seen[rev]} and {path.name}")
        else:
            seen[rev] = path.name
    return errors


def _check_directory(script_location: Path, label: str, *, run_sqlite: bool) -> list[str]:
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import create_engine

    errors = _check_unique_revisions(script_location / "versions", label)
    if errors:
        return errors

    cfg = Config()
    cfg.set_main_option("script_location", str(script_location))
    scripts = ScriptDirectory.from_config(cfg)
    heads = scripts.get_heads()
    if len(heads) != 1:
        return [f"{label}: expected 1 Alembic head, found {len(heads)}: {heads}"]

    if not run_sqlite:
        print(f"{label}: graph ok (head={heads[0]})")
        return []

    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp:
        db_path = tmp.name
    try:
        url = f"sqlite:///{db_path}"
        os.environ["AUTOTUNE_DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
        os.environ["AUTOTUNE_SYNC_DATABASE_URL"] = url
        from app.db import models  # noqa: F401
        from app.db.base import Base

        engine = create_engine(url)
        Base.metadata.create_all(engine)
        engine.dispose()

        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")
        head_rev = scripts.get_revision(heads[0])
        if head_rev is not None and head_rev.down_revision:
            down = (
                head_rev.down_revision
                if isinstance(head_rev.down_revision, str)
                else head_rev.down_revision[0]
            )
            command.downgrade(cfg, down)
            command.upgrade(cfg, "head")
        print(f"{label}: upgrade/downgrade ok (head={heads[0]})")
    except Exception as exc:  # noqa: BLE001
        errors.append(f"{label}: migration check failed: {exc}")
    finally:
        if os.path.exists(db_path):
            os.unlink(db_path)
    return errors


def main() -> int:
    errors: list[str] = []
    # Core platform graph check (SQLite does not support all legacy PG DDL in 001..046).
    errors.extend(_check_directory(ROOT / "backend/alembic", "core", run_sqlite=False))
    # Every plugin migration directory: graph + live SQLite upgrade/downgrade.
    for mig_dir in sorted((ROOT / "plugins").glob("*/backend/autotune_*/migrations")):
        name = mig_dir.parent.name.removeprefix("autotune_")
        errors.extend(_check_directory(mig_dir, f"plugin:{name}", run_sqlite=True))
    for err in errors:
        print(err, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
