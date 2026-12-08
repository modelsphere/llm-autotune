"""Who an entry is forwarded to the external contest platform as.

LLMBench keys contest forwarding off the BENCHMARK (its `contest_benchmark_id`,
pushed onto the track's benchmark by `benchmark_binding.set_contest`), and then
refuses to forward unless the submission also carries a contributor name and a
contest API token. This module answers the second half for one run: is this run
a Baseline Hub entry in a contest-bound track, and if so, whose entry is it.

The identity is the SUBMITTER's, never the platform's. Each entrant supplies
their own contest token (optionally saved on their user page so they do not
retype it), and it is copied onto the entry at submit time — so an entry is
forwarded as the person who entered it, under the token they entered it with,
even if they later change or clear the one on their profile.

It also answers where the entry can be READ. The contest board is handed an
LLMBench submission id and nothing else, which is not something a person can
follow back to here, so every hub entry carries the URL of its own Baseline Hub
page. The URL is opaque to LLMBench: it stores and forwards the string without
knowing anything about our routes.

Kept out of the supervisor on purpose. The supervisor asks one question of the
hub and gets back either attribution or None; it does not know what a track is.
That also makes the gate airtight in the direction that matters: an ordinary
tuning campaign pointed at a contest-bound benchmark would otherwise forward
every trial it ran to a public board, so attribution is granted ONLY to a
hidden hub campaign whose track carries a board id.
"""

from __future__ import annotations

import logging
from typing import Any

from app.plugin_api import (
    decrypt_secret,
    get_settings,
)
from sqlalchemy.orm import Session

from autotune_hub.models import BaselineTrack, entry_by, entry_of_run

logger = logging.getLogger(__name__)


def entry_url(submission_id: int) -> str:
    """This entry's page in our own UI, or "" when we cannot address ourselves.

    `public_ui_url` is the browser's address for this platform, and the only
    thing consulted: `public_api_url` is the address GPU machines use, and on
    the deployed stack it belongs to the API container, which serves no page of
    the app. Falling back to it would mint a link that 404s — worse than none,
    because it reaches the contest board looking like it works. Unset means no
    link, and the entry forwards as it always did.
    """
    base = (get_settings().public_ui_url or "").strip().rstrip("/")
    if not base:
        return ""
    return f"{base}/baseline-hub/{submission_id}"


def attribution_for(
    session: Session, campaign_id: int | None, *, job_id: int | None = None
) -> dict[str, Any] | None:
    """How the runs of this entry's job (or, before jobs, its hidden
    campaign) are published, or None when they are not.

    `{contributor, source_url}` for any Baseline Hub entry — the name LLMBench
    lists it under and the page it can be read on, contest or no contest. Plus
    `contest_api_token` when the entry's track names a contest board and the
    entrant supplied one.

    Forwarding needs all three (board id, contributor, token) — contributor and
    token are a pair and neither forwards alone. The contributor is returned on
    its own anyway because it is also a display name, useful where nothing will
    be forwarded.

    None for everything else, which is the safe answer: with no contributor and
    no token LLMBench records the submission SKIPPED and forwards nothing.
    """
    sub = entry_by(session, campaign_id=campaign_id, job_id=job_id)
    if sub is None or sub.track_id is None:
        return None

    # The name the entry is published under. LLMBench shows it on its own
    # submission list whether or not a contest is involved, so it travels with
    # every hub entry — but it is also half of what forwarding requires, which
    # is why it falls back to who submitted rather than being left empty: an
    # empty contributor makes LLMBench skip forwarding however good the token.
    contributor = (
        (sub.contributor or "").strip()
        or (sub.created_by_name or "").strip()
        or f"baseline #{sub.id}"
    )
    attribution: dict[str, Any] = {"contributor": contributor[:255]}
    # Where this entry can be read. It rides with the contributor rather than
    # with the token, because it is a public fact and not a credential: an
    # entry that forwards nowhere is still worth linking from LLMBench's own
    # submission list back to the config, the sweep and the verdict behind it.
    url = entry_url(sub.id)
    if url:
        attribution["source_url"] = url

    track = session.get(BaselineTrack, sub.track_id)
    if track is None or not track.contest_benchmark_id:
        return attribution  # published under this name, forwarded nowhere

    # An entrant who gave no token is simply not forwarded — the track still
    # measures them and they still rank on our board. Same for a token that no
    # longer decrypts: "" means absent, which makes the platform do less.
    token = decrypt_secret(sub.contest_api_token_enc)
    if not token:
        return attribution

    logger.info(
        "baseline submission %d forwards to contest board %s as %r",
        sub.id, track.contest_benchmark_id, contributor,
    )
    return attribution | {"contest_api_token": token}


_HARDWARE = ("cards_per_machine", "machine_count", "card_type")


def submission_extras(session: Session, run, context: dict[str, Any]) -> dict[str, Any]:
    """Plugin hook: a Hub entry on a contest-bound track is submitted under its
    contributor, links back to its entry page, and carries the contest token
    that makes LLMBench forward it to the board.

    Only for a run with hardware: LLMBench refuses a contest-bound submission
    without it. And the token rides only with a contributor and complete
    hardware — contributor and token are a pair, and once the pair is complete
    LLMBench refuses (422, failing the RUN, not just the forward) a submission
    missing any of the three hardware fields. A machine with no recorded card
    type is still measured; it just is not posted."""
    scan_extras = {}
    sub = entry_of_run(session, run) if session else None
    if sub is not None and sub.bfcl_sweep:
        scan_extras["extra_params"] = {
            **(context.get("extra_params") or {}),
            "bfcl_concurrency_grid": sub.bfcl_sweep["resolved_concurrencies"],
            "expected_benchmark_config_hash": sub.bfcl_sweep["benchmark_config_hash"],
        }
    hardware = context.get("hardware")
    if not hardware:
        return scan_extras
    attribution = attribution_for(session, run.campaign_id, job_id=getattr(run, "job_id", None))
    if not attribution:
        return scan_extras
    extras = {**attribution, **scan_extras}
    complete = all(hardware.get(k) is not None for k in _HARDWARE)
    if not (extras.get("contributor") and extras.get("contest_api_token") and complete):
        extras.pop("contest_api_token", None)
    return extras
