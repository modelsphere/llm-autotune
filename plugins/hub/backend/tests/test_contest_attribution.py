"""Who — if anyone — a finished run is forwarded to the contest platform as.

LLMBench needs a contributor name AND a contest API token before it forwards
anything; without both it records the submission SKIPPED. That makes the pair
the platform's real gate, and this is where the gate is decided.

The identity is the entrant's, never the platform's: each entry carries the
token it was submitted with. Two cases are easy to get wrong and both are
covered here — an ordinary tuning campaign pointed at a contest-bound benchmark
would otherwise post every trial it ran (hundreds a night) onto a public board,
and an entrant who later clears their saved token must not retroactively change
how an entry already in flight is forwarded.
"""

import pytest
from app.core.config import get_settings
from app.core.secrets import encrypt_secret
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from autotune_hub.contest import attribution_for
from autotune_hub.models import BaselineSubmission, BaselineTrack
from tests.db import create_all


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    create_all(engine)
    with sessionmaker(engine)() as session:
        yield session
    engine.dispose()


def _track(db, contest_benchmark_id=4913, **kw):
    track = BaselineTrack(
        slug="qwen-a100", name="Qwen · A100", model_name="Qwen", served_model_name="Qwen",
        model_path="/m", gpu_type="A100", contest_benchmark_id=contest_benchmark_id, **kw,
    )
    db.add(track)
    db.flush()
    return track


def _entry(db, campaign_id=11, track_id=None, name="jsc", token="ct_secret",
           contributor=""):
    sub = BaselineSubmission(
        name="entry", served_model_name="Qwen", model_path="/m", engine="sglang",
        image="img", campaign_id=campaign_id, track_id=track_id, created_by_name=name,
        contributor=contributor, contest_api_token_enc=encrypt_secret(token),
    )
    db.add(sub)
    db.flush()
    return sub


def test_a_hub_entry_on_a_bound_track_is_forwarded_as_its_own_submitter(db):
    track = _track(db)
    _entry(db, campaign_id=11, track_id=track.id, name="jsc", token="ct_jsc")
    assert attribution_for(db, 11) == {"contributor": "jsc", "contest_api_token": "ct_jsc"}


def test_two_entrants_are_forwarded_under_their_own_tokens(db):
    """The contest account is the person's, so one board carries several."""
    track = _track(db)
    _entry(db, campaign_id=11, track_id=track.id, name="jsc", token="ct_jsc")
    _entry(db, campaign_id=12, track_id=track.id, name="wei", token="ct_wei")
    assert attribution_for(db, 11)["contest_api_token"] == "ct_jsc"
    assert attribution_for(db, 12)["contest_api_token"] == "ct_wei"


def test_an_entry_submitted_without_a_token_is_published_but_never_forwarded(db):
    """Not an error: the entry runs, ranks on our board, and is listed on
    LLMBench under its contributor — it is only the contest board it misses."""
    track = _track(db)
    _entry(db, campaign_id=11, track_id=track.id, name="jsc", token="")
    assert attribution_for(db, 11) == {"contributor": "jsc"}


def test_a_token_that_no_longer_decrypts_is_treated_as_absent(db):
    """A rotated jwt_secret must make the platform do less, not crash a run —
    and it must not cost the entry its name either."""
    track = _track(db)
    sub = _entry(db, campaign_id=11, track_id=track.id, name="jsc")
    sub.contest_api_token_enc = "not-a-fernet-token"
    db.flush()
    assert attribution_for(db, 11) == {"contributor": "jsc"}


def test_an_ordinary_tuning_campaign_is_never_forwarded(db):
    """No hub entry points at this campaign, so nothing attributes it — even
    when it is benchmarking against the very benchmark a track bound."""
    _track(db)
    assert attribution_for(db, 999) is None


def test_a_hub_entry_on_an_unbound_track_is_named_but_not_forwarded(db):
    """The contributor is a display name LLMBench shows on its own submission
    list, so it travels with every hub entry — contest or no contest."""
    track = _track(db, contest_benchmark_id=None)
    _entry(db, campaign_id=11, track_id=track.id, name="jsc")
    assert attribution_for(db, 11) == {"contributor": "jsc"}


def test_a_free_form_entry_with_no_track_is_not_forwarded(db):
    _entry(db, campaign_id=11, track_id=None)
    assert attribution_for(db, 11) is None


def test_an_entry_with_no_submitter_name_still_gets_one(db):
    """An empty contributor makes LLMBench skip the forward outright, so the
    entry falls back to naming itself rather than silently not counting."""
    track = _track(db)
    sub = _entry(db, campaign_id=11, track_id=track.id, name="")
    assert attribution_for(db, 11)["contributor"] == f"baseline #{sub.id}"


def test_a_run_with_no_campaign_is_not_forwarded(db):
    assert attribution_for(db, None) is None


def test_the_chosen_contributor_beats_who_happened_to_submit(db):
    """created_by_name is provenance — and is "key:<name>" for an API-key
    caller, which has no business on a public board."""
    track = _track(db)
    _entry(db, campaign_id=11, track_id=track.id,
           name="key:nightly-automation", contributor="Example Inference Team")
    assert attribution_for(db, 11)["contributor"] == "Example Inference Team"


def test_an_entry_with_no_chosen_name_falls_back_to_who_submitted(db):
    track = _track(db)
    _entry(db, campaign_id=11, track_id=track.id, name="jsc", contributor="")
    assert attribution_for(db, 11)["contributor"] == "jsc"


# -- where the entry can be read ------------------------------------------
#
# The contest board is handed an LLMBench submission id and nothing else, so
# every hub entry carries the URL of its own page here. It rides with the
# contributor, not the token: a link is not a credential, and an entry that
# forwards nowhere is still worth linking from LLMBench's own list.


@pytest.fixture
def ui_base(monkeypatch):
    def _set(ui="", api=""):
        settings = get_settings()
        monkeypatch.setattr(settings, "public_ui_url", ui)
        monkeypatch.setattr(settings, "public_api_url", api)
    return _set


def test_an_entry_carries_the_link_to_its_own_page(db, ui_base):
    ui_base(ui="https://autotune.test")
    track = _track(db)
    sub = _entry(db, campaign_id=11, track_id=track.id)
    url = attribution_for(db, 11)["source_url"]
    assert url == f"https://autotune.test/baseline-hub/{sub.id}"


def test_a_trailing_slash_does_not_double_up(db, ui_base):
    ui_base(ui="https://autotune.test/")
    track = _track(db)
    sub = _entry(db, campaign_id=11, track_id=track.id)
    assert attribution_for(db, 11)["source_url"].endswith(f"test/baseline-hub/{sub.id}")


def test_the_api_address_is_never_borrowed_as_a_link(db, ui_base):
    """public_api_url is the API container as GPU machines see it, and it
    serves no page of the app. A link built from it would 404 — worse than no
    link, because it reaches the contest board looking like it works."""
    ui_base(api="http://autotune.example:28100")
    track = _track(db)
    _entry(db, campaign_id=11, track_id=track.id)
    assert "source_url" not in attribution_for(db, 11)


def test_a_platform_that_cannot_address_itself_sends_no_link(db, ui_base):
    """No UI address configured: send nothing rather than something a reader
    cannot follow. The entry still forwards — it just arrives without a link."""
    ui_base()
    track = _track(db)
    _entry(db, campaign_id=11, track_id=track.id)
    attribution = attribution_for(db, 11)
    assert "source_url" not in attribution
    assert attribution["contest_api_token"] == "ct_secret"


def test_an_entry_that_forwards_nowhere_still_carries_its_link(db, ui_base):
    """LLMBench lists every submission, contest or not, and a link back to the
    config and verdict behind one is worth having on that list too."""
    ui_base(ui="https://autotune.test")
    track = _track(db, contest_benchmark_id=None)
    sub = _entry(db, campaign_id=11, track_id=track.id)
    assert attribution_for(db, 11) == {
        "contributor": "jsc",
        "source_url": f"https://autotune.test/baseline-hub/{sub.id}",
    }
