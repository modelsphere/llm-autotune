"""Link the results measured before the ledger existed to their configs.

Run on every deploy (app/db/bootstrap.py) and only ever additive: a result
already linked is never read again, and one whose run the recipe code cannot
read is marked as measured (method `llmbench`) with no config, so it is not
tried again either.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Result, Run
from app.ledger import configs
from app.staging import PROBE

logger = logging.getLogger(__name__)

BATCH = 200


def link_results(session: Session, batch: int = BATCH) -> int:
    """Link every benchmark result not linked yet; the number linked."""
    done = 0
    while True:
        results = session.execute(
            select(Result)
            .where(Result.method == "", Result.source.in_(("llmbench", PROBE)))
            .order_by(Result.id)
            .limit(batch)
        ).scalars().all()
        if not results:
            return done
        runs = {
            r.id: r
            for r in session.execute(
                select(Run).where(Run.id.in_({res.run_id for res in results}))
            ).scalars()
        }
        for result in results:
            run = runs.get(result.run_id)
            config = configs.of_run(session, run) if run is not None else None
            result.config_id = config.id if config is not None else None
            result.benchmark_hash = str((result.raw or {}).get("benchmark_config_hash") or "")[:16]
            result.method = "llmbench"
            done += 1
        session.commit()
