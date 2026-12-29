"""Who is winning — the one place that decides it.

The leaderboard endpoint answers it for a person, and the auto-promotion pass
answers it for a merge request. Those must not be two derivations: "the top of
the board" is what an operator reads before clicking Generate MR, and a
supervisor that ranked even slightly differently would open a merge request
for a configuration nobody saw win.

So the ordering lives here, taking plain ORM rows, and both callers bring their
own session — the API an async one, the worker a sync one. Nothing in this
module touches a session or a clock.

The ordering, outermost key first:

1. **verified before screened** — the expensive stage is the better evidence,
   and the two are not one scale (different benchmarks entirely);
2. **comparable before not** — a run measured against a different dataset build
   answers a different question, whatever it scored;
3. **on-card before off-card** — `output_tpm_card_norm` normalizes by card
   COUNT, not card TYPE, so an H100 run is not on an A100 baseline's scale;
4. **inside the redlines before outside** — a config that wins the target while
   crossing an SLO is a rejected option, not a winner;
5. **by the objective**, on the baseline-relative ratio where a same-chip
   baseline exists (drift-robust, and the same ordering when the dataset holds
   still) and on the raw score otherwise.
"""

from __future__ import annotations

from typing import Any

from app.control.search.space import prune_inactive
from app.db.models import is_baseline_candidate, is_baseline_config
from app.hardware import normalize_gpu_type
from app.schemas.core import LeaderboardEntry


def _score(result, summary) -> float | None:
    if summary.objective_value is not None:
        return summary.objective_value
    return result.score if isinstance(result.score, int | float) else None


def card_type_of(run) -> str:
    """The card this run landed on, canonicalized. The actual node type wins;
    the machine's declared type is the fallback. Normalized because an older
    run's snapshot may hold a legacy string ("A100-SXM4-80GB")."""
    snap = run.env_snapshot or {}
    return normalize_gpu_type(snap.get("card_type") or snap.get("machine_gpu_type") or "")


def _production_configs(campaign, rows: list[tuple[Any, Any, Any]]) -> list[dict]:
    """Production's config, as the campaign's candidates spell it: whatever its
    flagged baseline candidates carry. A policy campaign that has not validated
    yet has none, and its production is the campaign's base (prune_inactive
    gives it the canonical form a policy's configs take).

    A recipe campaign's production is the recipe as written: no changes, the
    base alone, which is often the empty config."""
    recipe = bool(getattr(campaign, "recipe", None))
    configs = [
        dict(candidate.config or {})
        for _run, candidate, _result in rows
        if is_baseline_candidate(candidate) and (candidate.config or recipe)
        and not is_baseline_config(candidate.config)
    ]
    if not configs and getattr(campaign, "policy_id", None) is not None:
        space = campaign.search_space or {}
        if space.get("base") or recipe:
            configs.append(prune_inactive(dict(space.get("base") or {}), space))
    return configs


def winner(entries: list[LeaderboardEntry]) -> LeaderboardEntry | None:
    """The top of the board, skipping the production baseline row: it is the
    reference the candidates are measured against, not a candidate. A top
    whose gain is within the measured noise is no winner either: nothing is
    promoted on a gain the baseline's own repeat could produce."""
    for entry in entries:
        if entry.is_baseline:
            continue
        if entry.within_noise:
            return None
        return entry
    return None
