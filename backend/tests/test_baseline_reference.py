"""The baseline as a measured reference (Stage 2).

A baseline is the production config, resolved by (served model, engine, card
type). It is measured on the same dataset as the candidates it anchors, by
launching it like any config, and it spans BOTH stages, so the verify stage
has a drift-robust reference to rank against.
"""

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.control.baseline import resolve_baseline, same_config
from app.control.orchestrator.supervisor import Supervisor
from app.control.search import CandidateConfig
from app.db.base import Base
from app.db.models import (
    Baseline,
    Campaign,
    CampaignStatus,
    Candidate,
    CandidateKind,
    CandidateStatus,
    Node,
    NodeState,
    Result,
    Run,
    RunStatus,
    User,
    is_baseline_candidate,
    is_in_place_baseline,
)
from app.staging import VERIFY, stage_of
from tests.fakes import NullDriver
from tests.resources import resource_pool


def _platform(*, baseline_args=None, card_type="A100", staged=True, canary=True):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as session:
        session.add(User(id=1, username="u", password_hash="x"))
        session.add(Node(pool=resource_pool(card_type),
            id=1, name="node-24", host="10.0.0.1", gpu_count=8,
            state=NodeState.AVAILABLE.value,
        ))
        session.add(Campaign(
            id=1, owner_id=1, name="c", engine="sglang", image="img",
            model_path="/m", served_model_name="glm-5",
            search_space={"grid": {"tp": [2]}},
            objective={"target_metric": "perf_guidellm_sweep.output_tpm_card_norm"},
            benchmark_slug="autotune-test-v0",
            status=CampaignStatus.ACTIVE.value, run_baseline_canary=canary,
            verify_benchmark_slug="rolling-replay-test-mf-v0" if staged else "",
            verify_top_k=1 if staged else 0,
            verify_objective={"target_metric": "replay.score_card_norm"},
        ))
        if baseline_args is not None:
            session.add(Baseline(
                served_model_name="glm-5", engine="sglang", card_type=card_type,
                engine_args=baseline_args, source="manual",
            ))
        session.commit()
    supervisor = Supervisor(session_factory=factory)
    supervisor.driver = NullDriver()
    return supervisor, factory


def _screened(session, run_id, candidate_id, config, value, is_baseline=False,
              kind=CandidateKind.SEARCH.value):
    session.add(Candidate(id=candidate_id, campaign_id=1, config=config,
                          config_hash=CandidateConfig(engine_args=config).hash,
                          kind=kind, is_baseline=is_baseline,
                          status=CandidateStatus.EXHAUSTED.value))
    session.add(Run(id=run_id, campaign_id=1, candidate_id=candidate_id,
                    node_id=1, status=RunStatus.SUCCEEDED.value))
    session.add(Result(
        run_id=run_id, source="llmbench", passed=True,
        metrics={"perf_guidellm_sweep.output_tpm_card_norm": value,
                 "functional_acceptance.pass_rate": 1.0},
        objective_value=value, feasible=True, breaches=[],
    ))


# -- the model: baseline-ness is orthogonal to stage --------------------------


def test_a_baseline_can_live_in_the_verify_stage():
    """The bug Stage 2 fixes: baseline used to BE a kind, so it was mutually
    exclusive with VERIFICATION and could never reach the verify stage."""
    verify_baseline = Candidate(
        campaign_id=1, config={"tp": 2}, config_hash="x",
        kind=CandidateKind.VERIFICATION.value, is_baseline=True,
    )
    assert is_baseline_candidate(verify_baseline)
    assert stage_of(verify_baseline) == VERIFY
    # It is launched like any candidate, so it is not an in-place baseline.
    assert not is_in_place_baseline(verify_baseline)


def test_resolve_and_compare():
    _, factory = _platform(baseline_args={"tp": "2"}, card_type="A100")
    with factory() as session:
        assert resolve_baseline(session, "glm-5", "sglang", "A100") is not None
        # A different card type is not this campaign's reference.
        assert resolve_baseline(session, "glm-5", "sglang", "L40S") is None
    # str/int are the same launch; placement already stripped upstream.
    assert same_config({"tp": "2"}, {"tp": 2})
    assert not same_config({"tp": "2"}, {"tp": "4"})


# -- the verify gap is closed -------------------------------------------------


# -- measured by launching it ------------------------------------------------


