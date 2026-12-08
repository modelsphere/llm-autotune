"""The checked-in starting point for the platform's price list.

`model_prices.yaml` holds what commonly served open-weight models sell for at
list price. It is a SEED, not a source of truth: the seeder inserts only the
rows that are missing, so an admin's edit is never overwritten and a row
deleted on purpose stays deleted. Prices move; the table is where they move.

Seeding runs from `app.db.bootstrap`, which is the one schema entrypoint a
deployment calls — a migration cannot do it, because a fresh database skips
the migration chain entirely (create_all + stamp).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from autotune_pricing.models import ModelPrice

CATALOG = Path(__file__).with_name("model_prices.yaml")

logger = logging.getLogger("model-prices")


def entries() -> list[dict[str, Any]]:
    """Every seed row, as written in the YAML."""
    rows = yaml.safe_load(CATALOG.read_text(encoding="utf-8")) or []
    return [dict(row) for row in rows if row.get("model_key")]


def _row(entry: dict[str, Any]) -> ModelPrice:
    return ModelPrice(
        model_key=str(entry["model_key"]).strip().lower(),
        display_name=str(entry.get("display_name") or entry["model_key"]),
        provider=str(entry.get("provider") or ""),
        aliases=[str(a) for a in (entry.get("aliases") or [])],
        usd=dict(entry["usd"]) if entry.get("usd") else None,
        cny=dict(entry["cny"]) if entry.get("cny") else None,
        cache_hit_percent=float(entry.get("cache_hit_percent") or 0),
        display=str(entry.get("display") or "usd"),
        source=str(entry.get("source") or ""),
        notes=str(entry.get("notes") or ""),
        seeded=True,
    )


def seed(engine: Engine) -> int:
    """Insert the catalog rows this database does not have yet; touch nothing
    it does. Returns how many were added."""
    with Session(engine) as session:
        have = set(session.execute(select(ModelPrice.model_key)).scalars().all())
        added = [_row(e) for e in entries() if str(e["model_key"]).strip().lower() not in have]
        if not added:
            return 0
        # Read the keys before committing: the rows are expired by the commit,
        # and refreshing them for a log line would fail once the session closes.
        keys = ", ".join(r.model_key for r in added)
        session.add_all(added)
        session.commit()
    logger.info("seeded %d model price(s): %s", len(added), keys)
    return len(added)
