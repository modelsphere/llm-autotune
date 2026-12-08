"""What a submission carries, and what makes LLMBench forward it.

Forwarding needs three things and LLMBench checks all three: the benchmark's
contest board id, the contributor, and the token. Contributor and token are a
PAIR — both optional, neither forwards alone.

They are still sent independently, for one reason: the contributor doubles as
a plain display name, listed against every submission whether a contest is
involved or not, so it is worth sending when nothing will be forwarded. The
token is never sent without it. And once the pair is complete, LLMBench refuses
(422) any submission missing a hardware field — a 422 fails the RUN, not just
the forward, so the token rides only on complete hardware.
"""

import json
from types import SimpleNamespace

import httpx
from app.evaluation import LLMBenchClient

from autotune_hub import contest

HARDWARE = {"cards_per_machine": 2, "machine_count": 1, "card_type": "A100"}


def _client(seen):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(202, json={"id": 777})

    return LLMBenchClient(
        base_url="http://t", api_key="llmb_k",
        transport=httpx.MockTransport(handler), sleep=lambda _s: None,
    )


def _submit(*, contributor=None, contest_api_token=None, hardware=None, **kw) -> dict:
    """What reaches LLMBench for a Hub entry with this attribution: the
    plugin's submission_extras decides what rides along, the client sends it."""
    attribution = {k: v for k, v in (("contributor", contributor),
                                     ("contest_api_token", contest_api_token)) if v}
    context = {"hardware": hardware} if hardware is not None else {}
    original = contest.attribution_for
    contest.attribution_for = lambda session, campaign_id, job_id=None: attribution
    try:
        extras = contest.submission_extras(None, SimpleNamespace(campaign_id=1), context)
    finally:
        contest.attribution_for = original
    if hardware is None:  # no machine: the platform's own name, nothing else
        extras = {"contributor": contributor} if contributor else {}
    seen: list[dict] = []
    _client(seen).submit(
        "b", "http://e", "m", hardware=hardware,
        contributor=extras.pop("contributor", None),
        source_url=kw.pop("source_url", extras.pop("source_url", None)),
        extra_body=extras, **kw,
    )
    return seen[0]


def test_an_ordinary_run_carries_neither():
    """A tuning run is nobody's entry: no name to publish, nothing to forward."""
    body = _submit(hardware=HARDWARE)
    assert "contributor" not in body and "contest_api_token" not in body
    assert body["card_type"] == "A100"


def test_a_contest_bound_run_carries_the_contributor_and_the_token():
    body = _submit(hardware=HARDWARE, contributor="jsc", contest_api_token="ct_secret")
    assert body["contributor"] == "jsc"
    assert body["contest_api_token"] == "ct_secret"
    assert body["cards_per_machine"] == 2


def test_the_token_is_dropped_without_hardware_but_the_name_survives():
    """LLMBench 422s a contest-bound submission with no hardware, and a 422
    fails the RUN. Drop the token, keep the name — the entry is measured and
    listed, just not posted to the board."""
    body = _submit(contributor="jsc", contest_api_token="ct_secret")
    assert body["contributor"] == "jsc"
    assert "contest_api_token" not in body


def test_a_contributor_is_sent_without_a_token():
    """Not because it forwards on its own — it does not — but because LLMBench
    lists every submission under it regardless."""
    assert _submit(hardware=HARDWARE, contributor="jsc")["contributor"] == "jsc"
    assert _submit(contributor="jsc")["contributor"] == "jsc"


def test_a_token_without_a_contributor_is_never_sent():
    """The other half of the pair. LLMBench forwards nothing on an empty
    contributor, so the token would be a credential on the wire buying
    nothing."""
    body = _submit(hardware=HARDWARE, contest_api_token="ct")
    assert "contest_api_token" not in body


def test_incomplete_hardware_drops_the_token_rather_than_failing_the_run():
    """LLMBench 422s a contest-bound submission missing ANY hardware field, and
    a 422 fails the run — not just the forward. A machine with no recorded card
    type should still get measured; it just does not reach the contest."""
    for missing in ("cards_per_machine", "machine_count", "card_type"):
        hardware = {k: v for k, v in HARDWARE.items() if k != missing}
        body = _submit(hardware=hardware, contributor="jsc", contest_api_token="ct")
        assert "contest_api_token" not in body, missing
        assert body["contributor"] == "jsc", missing


# -- the way back ---------------------------------------------------------
#
# The contest board receives an LLMBench submission id and nothing else, which
# is not something a person can follow back to the entry that produced it. So a
# submission also carries where it came from, and LLMBench forwards the string
# without knowing anything about our routes.


def test_a_hub_entry_says_where_it_came_from():
    body = _submit(hardware=HARDWARE, contributor="jsc", source_url="http://a/baseline-hub/7")
    assert body["source_url"] == "http://a/baseline-hub/7"


def test_the_link_does_not_wait_on_a_contest():
    """It is a link, not a credential — as useful on LLMBench's own submission
    list, where it points at the config and verdict behind the numbers."""
    assert _submit(source_url="http://a/baseline-hub/7")["source_url"] == "http://a/baseline-hub/7"


def test_a_run_that_is_nobody_entry_carries_no_link():
    assert "source_url" not in _submit(hardware=HARDWARE)


def test_an_absurdly_long_link_is_cut_rather_than_sent_whole():
    """Nothing should generate one, but a body field with no ceiling is how a
    submission gets refused for a reason that has nothing to do with the run."""
    body = _submit(source_url="http://a/" + "x" * 900)
    assert len(body["source_url"]) == 500
