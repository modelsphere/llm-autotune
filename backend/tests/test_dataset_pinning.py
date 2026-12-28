"""One campaign, one dataset build, for its whole life.

The expensive stage replays real production traffic, and that traffic is
resampled on a schedule. Two candidates measured against two different samples
are not a comparison, and nothing about the numbers says so — which is why the
build a campaign pins is decided once, held against rebuilds, and checked
against what every result reports it actually replayed.
"""

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.control.orchestrator.supervisor import Supervisor
from app.control.search import CandidateConfig
from app.datasets import pinning
from app.datasets.profiles import BuildInFlight, DatasetBuild, same_dataset
from app.db.base import Base
from app.db.models import (
    Campaign,
    CampaignStatus,
    Candidate,
    CandidateKind,
    CandidateStatus,
    Event,
    Node,
    NodeState,
    Result,
    Run,
    RunStatus,
    User,
)
from tests.fakes import NullDriver
from tests.resources import resource_pool

PROFILE = "prod-traffic-sample"

# The real thing, from the profile the platform manages for us. The full hash
# is 64 characters; a submission reports the first 16.
BUILD_A = {
    "build_id": "20260805T091004Z",
    "sha256": "db33e780d801471cdf5919570f21d692c57dd2f0485baac353b5330a7fa4be9f",
    "records": 779,
    "built_at": "2026-08-05T09:10:45Z",
    "window_start": "2026-08-04T09:00:00Z",
    "window_end": "2026-08-05T09:00:00Z",
}
BUILD_B = {**BUILD_A, "build_id": "20260806T091004Z", "sha256": "aa11" * 16, "records": 812}

SCREEN_OBJECTIVE = {"target_metric": "perf_guidellm_sweep.output_tpm_card_norm"}
REPLAY_OBJECTIVE = {"target_metric": "replay.score_card_norm"}


class FakeProfiles:
    """The dataset-profile half of LLMBench, with a build that takes a tick."""

    def __init__(self, current=None, ticks_to_build=1, build_status="ready", build=None):
        self._current = current
        self.ticks_to_build = ticks_to_build
        self.build_status = build_status
        self._build = build or BUILD_A
        self.triggered = 0
        self.in_flight = False   # make trigger_build answer 409
        self.rows_seen: list[int] = []

    def find(self, name):
        return {"id": 2, "name": name, "current": self._current} if name == PROFILE else None

    def current(self, profile):
        return DatasetBuild.from_api((profile or {}).get("current") or {})

    def trigger_build(self, profile_id):
        if self.in_flight:
            raise BuildInFlight("already building")
        self.triggered += 1
        return 42

    def latest_build_row(self, profile_id):
        return 99

    def build(self, row):
        self.rows_seen.append(row)
        self.ticks_to_build -= 1
        if self.ticks_to_build > 0:
            return {"status": "running", "progress": "slice 3/24"}
        if self.build_status != "ready":
            return {"status": self.build_status, "error": "too few records collected"}
        # A published build also flips what the profile now serves.
        self._current = self._build
        return {"status": "ready", **self._build}


def _stack(*, profile=PROFILE, policy=pinning.REBUILD_AT_START, profiles=None, **kw):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        session.add(User(id=1, username="u", password_hash="x"))
        session.add(
            Node(pool=resource_pool(), id=1, name="node-24", host="10.0.0.1", gpu_count=8,
                    state=NodeState.AVAILABLE.value)
        )
        session.add(
            Campaign(id=1, owner_id=1, name="c", engine="sglang", image="img",
                     model_path="/m", served_model_name="m",
                     search_space={"grid": {"tp": [2]}},
                     objective=SCREEN_OBJECTIVE,
                     benchmark_slug="autotune-test-v0",
                     status=CampaignStatus.ACTIVE.value,
                     run_baseline_canary=False,
                     verify_benchmark_slug="replay-autotune-v0",
                     verify_top_k=1,
                     verify_objective=REPLAY_OBJECTIVE,
                     dataset_profile=profile,
                     dataset_policy=policy,
                     **kw)
        )
        session.commit()
    supervisor = Supervisor(
        session_factory=factory, dataset_profiles=profiles or FakeProfiles()
    )
    supervisor.driver = NullDriver()
    return supervisor, factory


def _campaign(factory, campaign_id=1):
    with factory() as session:
        return session.get(Campaign, campaign_id)


def _events(factory, kind):
    with factory() as session:
        return session.scalars(select(Event).where(Event.kind == kind)).all()


def _screened(session, run_id, candidate_id, config, value):
    session.add(Candidate(id=candidate_id, campaign_id=1, config=config,
                          config_hash=CandidateConfig(engine_args=config).hash,
                          status=CandidateStatus.EXHAUSTED.value))
    session.add(Run(id=run_id, campaign_id=1, candidate_id=candidate_id,
                    node_id=1, status=RunStatus.SUCCEEDED.value))
    session.add(Result(run_id=run_id, source="llmbench", passed=True,
                       metrics={"perf_guidellm_sweep.output_tpm_card_norm": value},
                       objective_value=value, feasible=True))


# -- deciding which build to use ----------------------------------------------


def _single_stage_stack(profiles):
    """A campaign whose ONE benchmark is the replay — no separate screen. Its
    every run needs the pinned dataset, so scheduling must wait for it."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        session.add(User(id=1, username="u", password_hash="x"))
        session.add(
            Node(pool=resource_pool(), id=1, name="node-24", host="10.0.0.1", gpu_count=8,
                    state=NodeState.AVAILABLE.value)
        )
        session.add(
            Campaign(id=1, owner_id=1, name="c", engine="sglang", image="img",
                     model_path="/m", served_model_name="m",
                     search_space={"grid": {"tp": [2]}},
                     objective=REPLAY_OBJECTIVE,
                     benchmark_slug="replay-autotune-v0",
                     status=CampaignStatus.ACTIVE.value,
                     run_baseline_canary=False,
                     dataset_profile=PROFILE,
                     dataset_policy=pinning.REBUILD_AT_START)  # no verify_* == single stage
        )
        session.commit()
    supervisor = Supervisor(session_factory=factory, dataset_profiles=profiles)
    supervisor.driver = NullDriver()
    return supervisor, factory


# -- when the dataset does not arrive -----------------------------------------


def test_verification_waits_for_the_pin_rather_than_finishing_the_campaign():
    profiles = FakeProfiles(current=None, ticks_to_build=3)
    supervisor, factory = _stack(profiles=profiles)
    with factory() as session:
        _screened(session, 1, 1, {"tp": 2}, 68000.0)
        session.commit()

    supervisor.tick()

    with factory() as session:
        campaign = session.get(Campaign, 1)
        queued = session.scalars(
            select(Candidate).where(Candidate.kind == CandidateKind.VERIFICATION.value)
        ).all()
    assert campaign.status == CampaignStatus.ACTIVE.value, "not done — the pin is seconds away"
    assert queued == []


# -- checking what actually got replayed --------------------------------------


def test_the_full_hash_and_the_16_character_one_a_result_reports_are_one_dataset():
    assert same_dataset(BUILD_A["sha256"], BUILD_A["sha256"][:16])
    assert not same_dataset(BUILD_A["sha256"], BUILD_B["sha256"][:16])
    assert not same_dataset("", BUILD_A["sha256"])


def test_a_result_from_another_build_is_flagged_and_ranked_last():
    campaign = Campaign(
        dataset_profile=PROFILE,
        dataset_build_id=BUILD_A["build_id"],
        dataset_sha256=BUILD_A["sha256"],
    )
    same = {"replay.dataset_id": BUILD_A["build_id"],
            "replay.dataset_sha256": BUILD_A["sha256"][:16]}
    other = {"replay.dataset_id": BUILD_B["build_id"],
             "replay.dataset_sha256": BUILD_B["sha256"][:16]}

    assert pinning.mismatch(campaign, same) is None
    assert pinning.mismatch(campaign, other) == (BUILD_B["build_id"], BUILD_B["sha256"][:16])
    assert pinning.comparable(campaign, same)
    assert not pinning.comparable(campaign, other)


def test_a_screening_result_has_no_dataset_and_is_not_missing_one():
    campaign = Campaign(
        dataset_profile=PROFILE,
        dataset_build_id=BUILD_A["build_id"],
        dataset_sha256=BUILD_A["sha256"],
    )
    assert pinning.mismatch(campaign, {"perf_guidellm_sweep.output_tps": 285.0}) is None


def test_a_campaign_that_pins_nothing_flags_nothing():
    assert pinning.mismatch(Campaign(), {"replay.dataset_id": "whatever"}) is None


# -- the check that runs before the night is spent ----------------------------


