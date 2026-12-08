"""The Baseline Hub controller: a queued submission becomes a platform job on a
matching cleared machine, placed in the queue's same pass, and a finished job
freezes into a self-contained measurement row. An entry admitted before jobs
finishes on its hidden 1-config campaign.

Drives BaselineHubController directly (not the whole tick) against an
in-memory platform, the same way the competition controller tests do.
"""

from datetime import UTC, datetime, timedelta

import pytest
from app.control.orchestrator.supervisor import Supervisor
from app.db.models import (
    Campaign,
    CampaignOwner,
    CampaignStatus,
    Candidate,
    CandidateKind,
    CandidateStatus,
    Job,
    JobStatus,
    LeaseState,
    Machine,
    MachineGroup,
    MachineGroupMember,
    MachineState,
    Result,
    Run,
    RunStatus,
    User,
)
from app.plugin_api import CandidateConfig
from autotune_plugin_testing.fakes import NullDriver
from autotune_plugin_testing.helpers import FakeProfiles
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from autotune_hub.models import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineSubmissionStatus,
)
from autotune_hub.orchestrator.controller import (
    BaselineHubController,
    queued_reason,
)
from tests.db import create_all

TARGET = "perf_mock.output_tps"
ARGS = {"tp": 2, "mem_fraction_static": 0.9}


def _submission(**overrides) -> BaselineSubmission:
    defaults = dict(
        id=1, name="cookbook v1", served_model_name="glm-5", model_path="/m",
        engine="sglang", image="img", engine_args=dict(ARGS), gpu_type="A100",
        gpu_count=2, benchmark_slug="bench-v1",
        objective={"target_metric": TARGET},
        status=BaselineSubmissionStatus.QUEUED.value, created_by=1,
    )
    return BaselineSubmission(**{**defaults, **overrides})


def _machine(**overrides) -> Machine:
    defaults = dict(
        id=1, name="gpu-1", host="10.0.0.1", gpu_count=8, gpu_type="A100",
        state=MachineState.AVAILABLE.value,
    )
    return Machine(**{**defaults, **overrides})


def _weights(track_id: int, present: dict[int, bool | None], path: str = "/m") -> list:
    """What the weights checks answered for a track, machine by machine."""
    from autotune_hub.models import TrackWeights
    return [
        TrackWeights(track_id=track_id, machine_id=mid, model_path=path, present=answer,
                     nodes=[{"node": f"m{mid}", "present": answer, "detail": "probe"}])
        for mid, answer in present.items()
    ]


def _track(**overrides):
    from autotune_hub.models import BaselineTrack
    defaults = dict(id=7, slug="glm-a100", name="GLM", model_name="glm-5",
                    served_model_name="glm-5", model_path="/m", gpu_type="A100",
                    images=[{"engine": "sglang", "image": "img"}], slo={}, status="open")
    return BaselineTrack(**{**defaults, **overrides})


def _stack(rows):
    engine = create_engine("sqlite://")
    create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as s:
        s.add(User(id=1, username="u", password_hash="x"))
        for row in rows:
            s.add(row)
        s.flush()
        # A submission's campaign is one the Hub runs, as the controller
        # would have made it.
        for row in rows:
            if isinstance(row, Campaign):
                s.add(CampaignOwner(campaign_id=row.id, plugin="hub"))
        s.commit()
    sup = Supervisor(session_factory=factory, dataset_profiles=FakeProfiles())
    sup.driver = NullDriver()
    ctrl = BaselineHubController(sup)
    sup._baseline_hub_controller = ctrl
    return ctrl, factory


def _advance(ctrl, factory):
    """One controller step plus the machine queue, which is where a queued
    submission is admitted."""
    with factory() as s:
        ctrl.advance_all(s)
        ctrl.sup._schedule(s)
        s.commit()


def test_a_queued_submission_starts_a_job_the_queue_places_at_once():
    ctrl, factory = _stack([_machine(), _submission()])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.RUNNING.value
        assert sub.machine_name == "gpu-1" and sub.campaign_id is None
        job = s.get(Job, sub.job_id)
        assert job.status == JobStatus.LAUNCHING.value, "placed in the same pass"
        assert job.config_id == sub.config_id, "the config the entry declares"
        assert job.machine_names == ["gpu-1"] and job.benchmark_slug == "bench-v1"
        assert (job.origin_kind, job.origin_ref) == ("hub_entry", "entry 1")
        assert job.max_minutes == sub.max_run_minutes + 30, "the run's budget plus setup"
        run = s.scalars(select(Run)).one()
        assert run.job_id == job.id and run.campaign_id is None
        assert sorted(run.gpu_indices) == [0, 1], "the entry's tp, on its own cards"
        assert s.scalars(select(Campaign)).all() == [], "no campaign underneath"


def test_only_a_matching_idle_machine_is_taken():
    wrong_type = _machine(id=1, name="gpu-h1", gpu_type="H100")
    too_small = _machine(id=3, name="gpu-3", gpu_count=1)
    quarantined = _machine(id=4, name="gpu-4", needs_attention=True)
    ctrl, factory = _stack([wrong_type, too_small, quarantined, _submission()])
    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).status == (
            BaselineSubmissionStatus.QUEUED.value
        )


def test_an_expired_lease_is_a_machine_the_next_phase_takes_away():
    # The lease-drain-at-start wedge: the machine still reads AVAILABLE and
    # CLEARED, but its lease is past due — one tick phase after a start, the
    # lease advance drains it and the fresh campaign is stranded runless.
    expired = _machine(
        lease_state=LeaseState.ACTIVE.value,
        lease_due_at=datetime.now(UTC) - timedelta(hours=1),
    )
    ctrl, factory = _stack([expired, _submission()])
    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).status == (
            BaselineSubmissionStatus.QUEUED.value
        )


def test_a_multi_machine_ask_becomes_a_gang_on_a_matching_group():
    # Two cleared A100 boxes in one group; the ask is a 2-node pp=2 world of 8
    # cards (tp=4 × pp=2), i.e. 4 per machine.
    group = MachineGroup(id=1, name="nv-a-nv-b")
    a, b = _machine(id=1, name="nv-a"), _machine(id=2, name="nv-b")
    members = [MachineGroupMember(group_id=1, machine_id=1, rank=0),
               MachineGroupMember(group_id=1, machine_id=2, rank=1)]
    sub = _submission(engine_args={"tp": 4, "pp": 2}, gpu_count=4, machine_count=2)
    ctrl, factory = _stack([group, a, b, *members, sub])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.RUNNING.value
        assert sub.machine_name == "nv-a-nv-b"
        job = s.get(Job, sub.job_id)
        assert job.node_group == "nv-a-nv-b" and job.machine_names == []
        run = s.scalars(select(Run)).one()
        assert run.node_group == "nv-a-nv-b" and run.dist_port, "a gang, with a rendezvous"


def test_a_gang_waits_while_any_member_or_group_is_not_ready():
    group = MachineGroup(id=1, name="nv-a-nv-b")
    a, b = _machine(id=1, name="nv-a"), _machine(id=2, name="nv-b")
    members = [MachineGroupMember(group_id=1, machine_id=1, rank=0),
               MachineGroupMember(group_id=1, machine_id=2, rank=1)]
    # A live run on the worker: a gang is exclusive, so the whole ask waits.
    busy = Run(id=50, campaign_id=90, candidate_id=90, machine_id=2,
               status=RunStatus.BENCHING.value, gpu_indices=[0])
    sub = _submission(engine_args={"tp": 4, "pp": 2}, gpu_count=4, machine_count=2)
    ctrl, factory = _stack([group, a, b, *members, busy, sub])
    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).status == (
            BaselineSubmissionStatus.QUEUED.value
        )

    # A group that is too small for the ask is never a partial gang.
    solo = MachineGroup(id=2, name="nv-c")
    small = _machine(id=3, name="nv-c")
    only = MachineGroupMember(group_id=2, machine_id=3, rank=0)
    ctrl2, factory2 = _stack([solo, small, only,
                              _submission(engine_args={"tp": 4, "pp": 2},
                                          gpu_count=4, machine_count=2)])
    _advance(ctrl2, factory2)
    with factory2() as s:
        assert s.get(BaselineSubmission, 1).status == (
            BaselineSubmissionStatus.QUEUED.value
        )


def test_whole_machine_by_default_but_sharing_when_asked():
    # A live run holds cards 0-3 of an 8-card box.
    blocker = Run(id=50, campaign_id=90, candidate_id=90, machine_id=1,
                  status=RunStatus.BENCHING.value, gpu_indices=[0, 1, 2, 3])
    ctrl, factory = _stack([_machine(), blocker, _submission()])
    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).status == (
            BaselineSubmissionStatus.QUEUED.value
        ), "whole-machine default refuses a busy box"

    ctrl2, factory2 = _stack([_machine(), blocker, _submission(share_machine=True)])
    _advance(ctrl2, factory2)
    with factory2() as s:
        assert s.get(BaselineSubmission, 1).status == (
            BaselineSubmissionStatus.RUNNING.value
        ), "sharing takes the 4 free cards"

    # A blocker of unknown width holds the whole machine, sharing or not.
    unknown = Run(id=51, campaign_id=90, candidate_id=90, machine_id=1,
                  status=RunStatus.BENCHING.value, gpu_indices=[])
    ctrl3, factory3 = _stack([_machine(), unknown, _submission(share_machine=True)])
    _advance(ctrl3, factory3)
    with factory3() as s:
        assert s.get(BaselineSubmission, 1).status == (
            BaselineSubmissionStatus.QUEUED.value
        )


def _finished_campaign_rows(*, run_status=RunStatus.SUCCEEDED.value, with_result=True,
                            extra=()):
    """A RUNNING submission whose hidden campaign is DONE, plus its run."""
    sub = _submission(status=BaselineSubmissionStatus.RUNNING.value, campaign_id=10,
                      machine_name="gpu-1")
    campaign = Campaign(
        id=10, owner_id=1, name="baseline #1 v1 · cookbook v1", engine="sglang",
        image="img", model_path="/m", served_model_name="glm-5",
        search_space={"base": dict(ARGS)}, objective={"target_metric": TARGET},
        status=CampaignStatus.DONE.value,
    )
    candidate = Candidate(
        id=20, campaign_id=10, config=dict(ARGS),
        config_hash=CandidateConfig(engine_args=dict(ARGS)).hash,
        kind=CandidateKind.SEARCH.value, status=CandidateStatus.EXHAUSTED.value,
    )
    run = Run(
        id=30, campaign_id=10, candidate_id=20, machine_id=1, status=run_status,
        launch_command="docker run img ...", llmbench_submission_id="llb-7",
        env_snapshot={"engine_version": "0.4.9", "image_digest": "sha256:abc",
                      "card_type": "A100"},
        failure_class="" if run_status == RunStatus.SUCCEEDED.value else "engine_crash",
        error="" if run_status == RunStatus.SUCCEEDED.value else "OOM on rank 0",
    )
    rows = [_machine(), sub, campaign, candidate, run]
    if with_result:
        rows.append(Result(run_id=30, source="llmbench", passed=True,
                           metrics={TARGET: 123.0}, score=0.9))
    rows.extend(extra)
    return rows


def test_a_done_campaign_freezes_into_a_measurement():
    ctrl, factory = _stack(_finished_campaign_rows())
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.MEASURED.value
        m = s.scalars(select(BaselineMeasurement)).one()
        # The frozen record answers everything with zero joins.
        assert m.submission_id == 1 and m.campaign_id == 10 and m.run_id == 30
        assert m.engine_args == ARGS
        assert m.gpu_type == "A100" and m.gpu_count == 2
        assert m.machine_name == "gpu-1"
        assert m.metrics == {TARGET: 123.0}
        assert m.objective_value == 123.0
        assert m.target_metric == TARGET
        assert m.engine_version == "0.4.9", "lifted out of the snapshot as a facet"
        assert m.launch_command.startswith("docker run")
        assert m.llmbench_submission_id == "llb-7"


def test_a_verification_result_never_stands_in_for_the_measurement():
    # A verify-stage result with a juicier number must not be read as the
    # screen measurement — stage comes from the candidate's kind, not metrics.
    verify_candidate = Candidate(
        id=21, campaign_id=10, config=dict(ARGS),
        config_hash=CandidateConfig(engine_args=dict(ARGS)).hash,
        kind=CandidateKind.VERIFICATION.value, status=CandidateStatus.EXHAUSTED.value,
    )
    verify_run = Run(id=31, campaign_id=10, candidate_id=21, machine_id=1,
                     status=RunStatus.SUCCEEDED.value)
    verify_result = Result(run_id=31, source="llmbench", passed=True,
                           metrics={TARGET: 999.0})
    ctrl, factory = _stack(
        _finished_campaign_rows(extra=[verify_candidate, verify_run, verify_result])
    )
    _advance(ctrl, factory)
    with factory() as s:
        m = s.scalars(select(BaselineMeasurement)).one()
        assert m.objective_value == 123.0
        assert m.run_id == 30


def test_failure_propagates_with_its_class():
    ctrl, factory = _stack(
        _finished_campaign_rows(run_status=RunStatus.FAILED.value, with_result=False)
    )
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.FAILED.value
        assert sub.failure_class == "engine_crash"
        assert "OOM" in sub.error
        assert not s.scalars(select(BaselineMeasurement)).all()


def test_a_finished_run_closes_the_campaign_without_waiting_for_the_window():
    # The supervisor's own finish check sits behind "could another run still
    # fit the window" — unreachable when the one run ends late in the tight
    # budget window (found live: a 42-min sweep left 116 min of a 150-min-run
    # window and the finished campaign sat ACTIVE until the window shut). The
    # controller closes exhausted-and-idle itself, window be damned.
    rows = _finished_campaign_rows()
    campaign = next(r for r in rows if isinstance(r, Campaign))
    campaign.status = CampaignStatus.ACTIVE.value
    campaign.window_start = datetime.now(UTC) - timedelta(minutes=45)
    campaign.window_end = datetime.now(UTC) + timedelta(minutes=135)  # plenty left
    ctrl, factory = _stack(rows)
    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(Campaign, 10).status == CampaignStatus.DONE.value
        assert s.get(BaselineSubmission, 1).status == (
            BaselineSubmissionStatus.MEASURED.value
        ), "closed and harvested in the same tick"


def _never_placed(machine_names=("gpu-1",), **campaign_over):
    """A RUNNING submission whose hidden campaign has not placed its run."""
    past = datetime.now(UTC) - timedelta(minutes=10)
    sub = _submission(status=BaselineSubmissionStatus.RUNNING.value, campaign_id=10,
                      machine_name=machine_names[0] if machine_names else "",
                      max_run_minutes=600)
    campaign = Campaign(**{**dict(
        id=10, owner_id=1, name="baseline #1", engine="sglang", image="img",
        model_path="/m", served_model_name="glm-5", machine_names=list(machine_names),
        search_space={"base": dict(ARGS)}, status=CampaignStatus.ACTIVE.value,
        window_start=past - timedelta(hours=1), window_end=past,
        override_until=past,
    ), **campaign_over})
    candidate = Candidate(
        id=20, campaign_id=10, config=dict(ARGS),
        config_hash=CandidateConfig(engine_args=dict(ARGS)).hash,
        kind=CandidateKind.SEARCH.value, status=CandidateStatus.VALID.value,
    )
    return sub, campaign, candidate


def test_a_run_not_yet_placed_keeps_its_whole_budget_ahead_of_it():
    # Three submissions once started on one machine in one tick; the
    # first ran two hours, and the other two — budgeted 600+30 minutes from
    # their START, placeable only while 600 were left — sat out the rest of
    # the window on an idle machine and failed never_started at 01:48.
    ctrl, factory = _stack([_machine(), *_never_placed()])
    _advance(ctrl, factory)
    with factory() as s:
        campaign = s.get(Campaign, 10)
        assert campaign.status == CampaignStatus.ACTIVE.value
        assert s.get(BaselineSubmission, 1).status == BaselineSubmissionStatus.RUNNING.value
        end = campaign.window_end.replace(tzinfo=UTC)
        assert end >= datetime.now(UTC) + timedelta(minutes=600), "the budget slides"
        assert campaign.override_until.replace(tzinfo=UTC) == end


def test_once_placed_the_window_stops_sliding_and_still_closes_out():
    sub, campaign, candidate = _never_placed()
    # The run was placed and failed; its retry no longer fits the window.
    failed = Run(id=30, campaign_id=10, candidate_id=20, machine_id=1,
                 status=RunStatus.FAILED.value, failure_class="engine_crash",
                 error="OOM on rank 0")
    ctrl, factory = _stack([_machine(), sub, campaign, candidate, failed])
    _advance(ctrl, factory)
    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(Campaign, 10).status == CampaignStatus.DONE.value
        refreshed = s.get(BaselineSubmission, 1)
        assert refreshed.status == BaselineSubmissionStatus.FAILED.value
        assert refreshed.failure_class == "engine_crash"


def test_a_pinned_machine_that_goes_away_hands_the_submission_back_to_the_queue():
    away = _machine(state=MachineState.AWAY.value)
    ctrl, factory = _stack([away, *_never_placed()])
    _advance(ctrl, factory)
    with factory() as s:
        refreshed = s.get(BaselineSubmission, 1)
        assert refreshed.status == BaselineSubmissionStatus.QUEUED.value
        assert refreshed.campaign_id is None and refreshed.machine_name == ""
        assert s.get(Campaign, 10).status == CampaignStatus.DONE.value
        assert "away" in queued_reason(s, refreshed)


def test_a_gang_is_not_handed_back_for_holding_only_its_slice():
    # gpu_count is the WORLD (16) on a 2 × 8-card gang; each member holds 8.
    sub, campaign, candidate = _never_placed(machine_names=("nv-a", "nv-b"),
                                             node_group="nv-a-nv-b")
    sub.engine_args, sub.gpu_count, sub.machine_count = {"tp": 8, "pp": 2}, 16, 2
    candidate.config = {"tp": 8, "pp": 2}
    ctrl, factory = _stack([_machine(id=1, name="nv-a"), _machine(id=2, name="nv-b"),
                            sub, campaign, candidate])
    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).status == BaselineSubmissionStatus.RUNNING.value


def test_two_queued_submissions_never_start_together_on_one_machine():
    ctrl, factory = _stack([_machine(), _submission(id=1), _submission(id=2)])
    _advance(ctrl, factory)
    with factory() as s:
        first, second = s.get(BaselineSubmission, 1), s.get(BaselineSubmission, 2)
        assert first.status == BaselineSubmissionStatus.RUNNING.value
        assert second.status == BaselineSubmissionStatus.QUEUED.value
        assert "gpu-1: a run is using it" in queued_reason(s, second)


def test_sharing_submissions_count_each_others_unplaced_cards():
    # 8 cards; three sharing asks of 4 each — two fit, the third waits.
    asks = [_submission(id=i, share_machine=True, engine_args={"tp": 4}, gpu_count=4)
            for i in (1, 2, 3)]
    ctrl, factory = _stack([_machine(), *asks])
    _advance(ctrl, factory)
    with factory() as s:
        states = [s.get(BaselineSubmission, i).status for i in (1, 2, 3)]
        assert states == [BaselineSubmissionStatus.RUNNING.value] * 2 + [
            BaselineSubmissionStatus.QUEUED.value
        ]

    # A whole-machine ask does not join a machine a sharing one has started on.
    ctrl2, factory2 = _stack([
        _machine(),
        _submission(id=1, share_machine=True, engine_args={"tp": 4}, gpu_count=4),
        _submission(id=2),
    ])
    _advance(ctrl2, factory2)
    with factory2() as s:
        assert s.get(BaselineSubmission, 2).status == BaselineSubmissionStatus.QUEUED.value


def test_a_started_gang_holds_its_members_against_the_next_gang():
    group = MachineGroup(id=1, name="nv-a-nv-b")
    members = [MachineGroupMember(group_id=1, machine_id=1, rank=0),
               MachineGroupMember(group_id=1, machine_id=2, rank=1)]
    gangs = [_submission(id=i, engine_args={"tp": 4, "pp": 2}, gpu_count=8, machine_count=2)
             for i in (1, 2)]
    ctrl, factory = _stack([group, _machine(id=1, name="nv-a"),
                            _machine(id=2, name="nv-b"), *members, *gangs])
    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).status == BaselineSubmissionStatus.RUNNING.value
        assert s.get(BaselineSubmission, 2).status == BaselineSubmissionStatus.QUEUED.value


def test_queued_submissions_run_one_after_another_through_the_whole_tick():
    """The reported symptom, end to end: several submissions, one machine."""
    ctrl, factory = _stack([_machine(), _submission(id=1), _submission(id=2),
                            _submission(id=3)])
    sup = ctrl.sup
    sup.tick()  # the queue admits #1, and its job's run is placed at once
    with factory() as s:
        subs = [s.get(BaselineSubmission, i) for i in (1, 2, 3)]
        assert [x.status for x in subs] == [BaselineSubmissionStatus.RUNNING.value] + [
            BaselineSubmissionStatus.QUEUED.value
        ] * 2
        runs = s.scalars(select(Run)).all()
        assert len(runs) == 1 and runs[0].job_id == subs[0].job_id
        # The first run ends; its container is gone.
        runs[0].status = RunStatus.FAILED.value
        runs[0].failure_class = "engine_crash"
        runs[0].teardown_pending = False
        s.commit()
    sup.tick()  # #1 concludes, the machine frees, the queue admits #2
    sup.tick()  # #2's run is placed
    with factory() as s:
        subs = [s.get(BaselineSubmission, i) for i in (1, 2, 3)]
        assert subs[0].status == BaselineSubmissionStatus.FAILED.value
        assert subs[1].status == BaselineSubmissionStatus.RUNNING.value
        assert subs[2].status == BaselineSubmissionStatus.QUEUED.value
        live = s.scalars(select(Run).where(Run.job_id == subs[1].job_id)).all()
        assert len(live) == 1, "the second submission's run is placed, not waiting"


# -- the machine queue: one FIFO for submissions and campaigns alike ------------


def _tuning(id_, *, configs, created_ago_min, share=False, machine="gpu-1"):
    """An ACTIVE tuning campaign with ready configs, waiting since `created_ago_min`."""
    when = datetime.now(UTC) - timedelta(minutes=created_ago_min)
    campaign = Campaign(
        id=id_, owner_id=1, name=f"tuning {id_}", engine="sglang", image="img",
        model_path="/m", served_model_name="glm-5", machine_names=[machine],
        search_space={"base": {}}, status=CampaignStatus.ACTIVE.value,
        share_machine=share, run_baseline_canary=False,
    )
    candidates = [
        Candidate(id=id_ * 100 + i, campaign_id=id_, config=dict(cfg),
                  config_hash=f"h{id_}-{i}", kind=CandidateKind.SEARCH.value,
                  status=CandidateStatus.VALID.value, created_at=when)
        for i, cfg in enumerate(configs)
    ]
    return [campaign, *candidates]


def _place(ctrl, factory):
    with factory() as s:
        ctrl.sup._schedule(s)
        s.commit()


def _runs(factory):
    with factory() as s:
        return [(r.campaign_id, sorted(r.gpu_indices or [])) for r in
                s.scalars(select(Run).order_by(Run.id)).all()]


def test_an_older_submission_goes_before_a_younger_tuning_run():
    older = _submission(id=1, created_at=datetime.now(UTC) - timedelta(minutes=30))
    ctrl, factory = _stack([_machine(), older,
                            *_tuning(50, configs=[{"tp": 2}], created_ago_min=5)])
    _place(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).status == BaselineSubmissionStatus.RUNNING.value
    assert _runs(factory) == [(None, [0, 1])], (
        "only the submission's job runs; the tuning run waits behind it"
    )


def test_a_younger_submission_waits_for_an_older_tuning_run():
    younger = _submission(id=1, created_at=datetime.now(UTC) - timedelta(minutes=5))
    ctrl, factory = _stack([_machine(), younger,
                            *_tuning(50, configs=[{"tp": 2}], created_ago_min=30)])
    _place(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).status == BaselineSubmissionStatus.QUEUED.value
        assert "a run is using it" in queued_reason(s, s.get(BaselineSubmission, 1))
    assert _runs(factory) == [(50, [0, 1])]


def test_sharing_campaigns_alternate_run_by_run_in_arrival_order():
    rows = [_machine(),
            *_tuning(50, configs=[{"tp": 2}] * 3, created_ago_min=30, share=True),
            *_tuning(60, configs=[{"tp": 2}] * 3, created_ago_min=20, share=True)]
    ctrl, factory = _stack(rows)
    _place(ctrl, factory)
    assert [c for c, _ in _runs(factory)] == [50, 60, 50, 60], (
        "not 50, 50, 50, 60 — a campaign's next run queues behind the others"
    )


def test_no_queue_jumping_past_a_wide_waiter():
    # A 4-card run holds half the box. An older tp=8 ask waits for the whole
    # machine; a younger tp=2 that would fit the free half must not take it.
    blocker = Run(id=900, campaign_id=70, candidate_id=7000, machine_id=1,
                  status=RunStatus.BENCHING.value, gpu_indices=[0, 1, 2, 3])
    rows = [_machine(),
            *_tuning(70, configs=[], created_ago_min=90, share=True),
            Candidate(id=7000, campaign_id=70, config={"tp": 4}, config_hash="x",
                      kind=CandidateKind.SEARCH.value, status=CandidateStatus.EXHAUSTED.value),
            blocker,
            *_tuning(80, configs=[{"tp": 8}], created_ago_min=60, share=True),
            *_tuning(90, configs=[{"tp": 2}], created_ago_min=10, share=True)]
    ctrl, factory = _stack(rows)
    _place(ctrl, factory)
    assert [c for c, _ in _runs(factory)] == [70], "the tp=2 did not slip in front"


def test_a_tuning_campaign_respects_a_submissions_hold():
    sub, campaign, candidate = _never_placed()
    campaign.window_end = datetime.now(UTC) + timedelta(hours=11)
    campaign.override_until = campaign.window_end
    ctrl, factory = _stack([_machine(), sub, campaign, candidate,
                            *_tuning(50, configs=[{"tp": 2}], created_ago_min=600)])
    _place(ctrl, factory)
    assert [c for c, _ in _runs(factory)] == [10], (
        "the submission's own run is placed; the older tuning campaign does not "
        "take the machine the submission was admitted to"
    )


def test_a_sharing_submission_waits_beside_a_run_that_does_not_share():
    blocker = Run(id=900, campaign_id=70, candidate_id=7000, machine_id=1,
                  status=RunStatus.BENCHING.value, gpu_indices=[0, 1, 2, 3])
    rows = [_machine(),
            *_tuning(70, configs=[], created_ago_min=90, share=False),
            Candidate(id=7000, campaign_id=70, config={"tp": 4}, config_hash="x",
                      kind=CandidateKind.SEARCH.value, status=CandidateStatus.EXHAUSTED.value),
            blocker,
            _submission(id=1, share_machine=True, engine_args={"tp": 4}, gpu_count=4)]
    ctrl, factory = _stack(rows)
    _place(ctrl, factory)
    with factory() as s:
        refreshed = s.get(BaselineSubmission, 1)
        assert refreshed.status == BaselineSubmissionStatus.QUEUED.value
        assert "does not share" in queued_reason(s, refreshed)


def test_abort_pulls_the_window_then_concludes():
    moment = datetime.now(UTC)
    sub = _submission(status=BaselineSubmissionStatus.RUNNING.value, campaign_id=10,
                      abort_requested_at=moment)
    campaign = Campaign(
        id=10, owner_id=1, name="baseline #1", engine="sglang", image="img",
        model_path="/m", served_model_name="glm-5",
        search_space={"base": dict(ARGS)}, status=CampaignStatus.ACTIVE.value,
        window_start=moment,
        window_end=moment + timedelta(hours=2),
        override_until=moment + timedelta(hours=2),
    )
    live = Run(id=30, campaign_id=10, candidate_id=20, machine_id=1,
               status=RunStatus.BENCHING.value, gpu_indices=[0, 1])
    ctrl, factory = _stack([_machine(), sub, campaign, live])

    _advance(ctrl, factory)
    with factory() as s:
        pulled = s.get(Campaign, 10)
        assert pulled.window_end <= datetime.now(UTC).replace(tzinfo=None) or (
            pulled.window_end.tzinfo and pulled.window_end <= datetime.now(UTC)
        ), "the window is pulled shut so _enforce_windows kills the run"
        assert s.get(BaselineSubmission, 1).status == (
            BaselineSubmissionStatus.RUNNING.value
        ), "still winding down while the run is live"
        # The run ends (as _enforce_windows would make it).
        s.get(Run, 30).status = RunStatus.KILLED.value
        s.commit()

    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).status == (
            BaselineSubmissionStatus.ABORTED.value
        )
        assert s.get(Campaign, 10).status == CampaignStatus.DONE.value


def test_a_queued_abort_needs_no_campaign_at_all():
    sub = _submission(abort_requested_at=datetime.now(UTC))
    ctrl, factory = _stack([_machine(), sub])
    _advance(ctrl, factory)
    with factory() as s:
        refreshed = s.get(BaselineSubmission, 1)
        assert refreshed.status == BaselineSubmissionStatus.ABORTED.value
        assert refreshed.campaign_id is None, "nothing was ever spawned"


# The benchmark's own raw payload: one module, its redline breached, a display
# threshold held, and one redline whose metric never came back.
_RAW_NOT_PASSED = {
    "status": "done", "passed": False, "score_total": 55.0,
    "runs": [{
        "module_name": "perf_mod", "status": "done", "passed": False, "score": 55.0,
        "metrics_json": {"ttft_p99_ms": 8000.0, "otps": 123.0},
        "metric_configs_json": [
            {"key": "ttft_p99_ms", "role": "redline", "max_val": 5000},
            {"key": "otps", "role": "display", "min_val": 100},
            {"key": "uptime", "role": "redline", "min_val": 0.99},
            {"key": "otps", "role": "primary"},  # not a bound; ignored
        ],
    }],
}


def test_a_completed_but_not_passed_benchmark_is_still_a_measurement():
    # LLMBench crossing its OWN redlines is a verdict, not an infra failure:
    # the submission measures (shown unranked), with the benchmark's redline
    # reports frozen on the row. Redlines live on the benchmark, never here.
    result = Result(run_id=30, source="llmbench", passed=False,
                    metrics={TARGET: 123.0}, score=55.0, raw=_RAW_NOT_PASSED)
    ctrl, factory = _stack(
        _finished_campaign_rows(run_status=RunStatus.FAILED.value, with_result=False,
                                extra=[result])
    )
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.MEASURED.value
        m = s.scalars(select(BaselineMeasurement)).one()
        assert m.passed is False and m.feasible is False, "shown, never ranked"
        report = m.module_reports[0]
        assert report["module"] == "perf_mod" and report["passed"] is False
        bounds = {(b["metric"], b["role"]): b for b in report["bounds"]}
        assert bounds[("ttft_p99_ms", "redline")]["ok"] is False
        assert bounds[("otps", "display")]["ok"] is True
        assert bounds[("uptime", "redline")]["ok"] is None, "unmeasured, not guessed"
        assert ("otps", "primary") not in bounds


def test_a_benchmark_that_never_finished_still_fails_the_submission():
    # A partial llmbench result on a failed run (its status not "done") is an
    # infrastructure story — no measurement is invented from it.
    result = Result(run_id=30, source="llmbench", passed=False,
                    metrics={}, raw={"status": "failed", "runs": []})
    ctrl, factory = _stack(
        _finished_campaign_rows(run_status=RunStatus.FAILED.value, with_result=False,
                                extra=[result])
    )
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.FAILED.value
        assert sub.failure_class == "engine_crash"
        assert not s.scalars(select(BaselineMeasurement)).all()


# -- why a submission is still queued -----------------------------------------
#
# A submission that cannot be placed is not an error, but "queued" with nothing
# to read is indistinguishable from a bug. The page has to say why.


def test_a_machine_that_cannot_take_it_says_why():
    quarantined = _machine(id=1, name="gpu-84", needs_attention=True)
    ctrl, factory = _stack([quarantined, _submission()])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.QUEUED.value
        reason = queued_reason(s, sub)
    assert "gpu-84" in reason
    assert "quarantined" in reason


def test_a_ready_machine_leaves_the_reason_empty():
    # Nothing to explain: the next tick places it, and the page keeps its
    # generic "waiting for a free machine".
    ctrl, factory = _stack([_machine(), _submission()])
    with factory() as s:
        assert queued_reason(s, s.get(BaselineSubmission, 1)) == ""


def test_the_reason_reports_only_machines_of_the_asked_card_type():
    # An H100 being away is not why an A100 ask is waiting, so it is not
    # reported; the ask itself is.
    away_h100 = _machine(id=1, name="gpu-h1", gpu_type="H100",
                         state=MachineState.AWAY.value)
    ctrl, factory = _stack([away_h100, _submission()])
    with factory() as s:
        reason = queued_reason(s, s.get(BaselineSubmission, 1))
    assert reason == "no registered machine offers 2xA100"


def test_a_busy_machine_reads_as_a_wait_not_a_fault():
    blocker = Run(id=50, campaign_id=90, candidate_id=90, machine_id=1,
                  status=RunStatus.BENCHING.value, gpu_indices=[0, 1, 2, 3])
    ctrl, factory = _stack([_machine(), blocker, _submission()])
    with factory() as s:
        reason = queued_reason(s, s.get(BaselineSubmission, 1))
    assert reason == "gpu-1: a run is using it"


def test_sharing_reports_the_cards_that_are_actually_free():
    blocker = Run(id=50, campaign_id=90, candidate_id=90, machine_id=1,
                  status=RunStatus.BENCHING.value, gpu_indices=[0, 1, 2, 3, 4, 5, 6])
    ctrl, factory = _stack([_machine(), blocker, _submission(share_machine=True)])
    with factory() as s:
        reason = queued_reason(s, s.get(BaselineSubmission, 1))
    assert reason == "gpu-1: only 1 card(s) free of 8, needs 2"


def test_a_gang_names_the_group_and_the_member_that_is_not_ready():
    group = MachineGroup(id=1, name="nv-a-nv-b")
    a, b = _machine(id=1, name="nv-a"), _machine(id=2, name="nv-b")
    members = [MachineGroupMember(group_id=1, machine_id=1, rank=0),
               MachineGroupMember(group_id=1, machine_id=2, rank=1)]
    blocker = Run(id=50, campaign_id=90, candidate_id=90, machine_id=2,
                  status=RunStatus.BENCHING.value, gpu_indices=[0])
    sub = _submission(engine_args={"tp": 4, "pp": 2}, gpu_count=4, machine_count=2)
    ctrl, factory = _stack([group, a, b, *members, blocker, sub])
    with factory() as s:
        reason = queued_reason(s, s.get(BaselineSubmission, 1))
    assert "nv-a-nv-b" in reason
    assert "nv-b" in reason, "the reason is about the member the helper named"

    # No group of the right width at all is the ask itself, with the fix.
    ctrl2, factory2 = _stack([_machine(id=1, name="nv-a"),
                              _submission(engine_args={"tp": 4, "pp": 2},
                                          gpu_count=4, machine_count=2)])
    with factory2() as s:
        reason2 = queued_reason(s, s.get(BaselineSubmission, 1))
    assert "no node group has exactly 2 members" in reason2
    assert "Resources page" in reason2


def test_a_pinned_track_waits_for_its_machine_even_when_another_is_free():
    # Weights split across boxes: the first fitting machine by id (gpu-1) does
    # not hold this model, so the track is pinned to gpu-2. gpu-2 is busy, gpu-1
    # is idle — the submission must NOT land on gpu-1.
    from autotune_hub.models import BaselineTrack
    track = BaselineTrack(id=7, slug="glm-a100", name="GLM", model_name="glm-5",
                          served_model_name="glm-5", model_path="/m", gpu_type="A100",
                          pinned_machine_id=2, images=[], slo={})
    busy = Run(id=1, campaign_id=99, candidate_id=99, machine_id=2,
               status=RunStatus.BENCHING.value, gpu_indices=[0, 1, 2, 3, 4, 5, 6, 7])
    ctrl, factory = _stack([_machine(id=1, name="gpu-1"), _machine(id=2, name="gpu-2"),
                            track, busy, _submission(track_id=7), *_weights(7, {1: True, 2: True})])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.QUEUED.value, "gpu-1 is free but not the pin"
    # The pin frees: now it starts, and only there.
    with factory() as s:
        s.get(Run, 1).status = RunStatus.SUCCEEDED.value
        s.commit()
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.RUNNING.value
        assert sub.machine_name == "gpu-2"


def test_a_pinned_track_explains_only_its_pin():
    # The other box of the card type being away is not why a pinned entry
    # waits; only the pin is.
    from autotune_hub.models import BaselineTrack
    track = BaselineTrack(id=7, slug="glm-a100", name="GLM", model_name="glm-5",
                          served_model_name="glm-5", model_path="/m", gpu_type="A100",
                          pinned_machine_id=2, images=[], slo={})
    busy = Run(id=1, campaign_id=99, candidate_id=99, machine_id=2,
               status=RunStatus.BENCHING.value, gpu_indices=[0, 1, 2, 3, 4, 5, 6, 7])
    away = _machine(id=1, name="gpu-1", state=MachineState.AWAY.value)
    _ctrl, factory = _stack([away, _machine(id=2, name="gpu-2"), track, busy,
                             _submission(track_id=7), *_weights(7, {1: True, 2: True})])
    with factory() as s:
        reason = queued_reason(s, s.get(BaselineSubmission, 1))
    assert reason == "gpu-2: a run is using it"


def test_a_queued_submission_knows_who_is_ahead_of_it_in_line():
    from autotune_hub.orchestrator.queue import ahead_of, usable_for

    now_ = datetime.now(UTC)
    rows = [
        _machine(),
        *_tuning(50, configs=[{"tp": 2}], created_ago_min=60),          # oldest
        _submission(id=1, created_at=now_ - timedelta(minutes=30)),
        _submission(id=2, created_at=now_ - timedelta(minutes=10)),
        _submission(id=3, created_at=now_ - timedelta(minutes=5), gpu_type="H100"),
        *_tuning(60, configs=[{"tp": 2}], created_ago_min=1),           # younger
    ]
    _ctrl, factory = _stack(rows)
    with factory() as s:
        second = s.get(BaselineSubmission, 2)
        assert ahead_of(s, second, usable_for(s, second)) == [
            "campaign “tuning 50”", "submission #1",
        ], "oldest first; a younger campaign and another card type are not ahead"
        first = s.get(BaselineSubmission, 1)
        assert ahead_of(s, first, usable_for(s, first)) == ["campaign “tuning 50”"]


def test_a_config_the_platform_refuses_fails_the_entry_with_the_reason():
    ctrl, factory = _stack([_machine(), _submission(engine="trt")])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.FAILED.value
        assert sub.failure_class == "invalid_config"
        assert "engine must be sglang|vllm" in sub.error
        assert s.scalars(select(Campaign)).all() == []


# -- placed only where the weights are -----------------------------------------


def test_an_entry_lands_on_the_machine_that_holds_its_weights():
    ctrl, factory = _stack([_machine(id=1, name="gpu-1"), _machine(id=2, name="gpu-2"),
                            _track(), _submission(track_id=7),
                            *_weights(7, {1: False, 2: True})])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.RUNNING.value
        assert sub.machine_name == "gpu-2"


def test_until_the_weights_are_checked_the_entry_waits_and_says_so():
    ctrl, factory = _stack([_machine(), _track(), _submission(track_id=7)])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.QUEUED.value
        assert queued_reason(s, sub) == "gpu-1: checking whether the weights are here"


def test_an_answer_for_an_old_path_does_not_count_and_could_not_tell_does_not_block():
    ctrl, factory = _stack([_machine(id=1, name="gpu-1"), _machine(id=2, name="gpu-2"),
                            _track(model_path="/moved"), _submission(track_id=7),
                            *_weights(7, {1: True}), *_weights(7, {2: None}, "/moved")])
    _advance(ctrl, factory)
    with factory() as s:
        assert s.get(BaselineSubmission, 1).machine_name == "gpu-2"


def test_a_k8s_pool_runs_only_on_the_nodes_that_hold_the_weights():
    from autotune_hub.models import TrackWeights
    pool = _machine(driver="k8s", node_selector="nvidia.com/gpu.product=A100")
    row = TrackWeights(track_id=7, machine_id=1, model_path="/m", present=True, nodes=[
        {"node": "a", "present": True}, {"node": "b", "present": False},
        {"node": "c", "present": True}])
    ctrl, factory = _stack([pool, _track(), _submission(track_id=7), row])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert s.get(Job, sub.job_id).node_names == ["a", "c"]


def test_the_worker_checks_new_tracks_and_records_what_the_driver_says(monkeypatch):
    from autotune_hub import weights
    from autotune_hub.models import TrackWeights

    asked = []

    def fake_probe(info, driver, cluster_id, image, path):
        asked.append((info.name, image, path))
        return [{"node": info.name, "present": info.name == "gpu-2", "detail": "probe"}]

    monkeypatch.setattr(weights, "probe", fake_probe)
    ctrl, factory = _stack([_machine(id=1, name="gpu-1"), _machine(id=2, name="gpu-2"),
                            _machine(id=3, name="h100", gpu_type="H100"), _track()])
    checker = weights.WeightsChecker()
    with factory() as s:
        checker.start(s)
        for f in checker.inflight.values():
            f.result()
        checker.collect(s)
        s.commit()
        rows = {r.machine_id: r.present for r in s.scalars(select(TrackWeights)).all()}
    assert sorted(asked) == [("gpu-1", "img", "/m"), ("gpu-2", "img", "/m")]
    assert rows == {1: False, 2: True}
    with factory() as s:
        assert checker.wanted(s) == []  # answered for this path; nothing due


# -- answers that age, nodes without the cards ----------------------------------


def _pool_answer(nodes, checked_ago_min=0):
    from autotune_hub.models import TrackWeights
    return TrackWeights(track_id=7, machine_id=1, model_path="/m", present=any(
        n.get("present") for n in nodes), nodes=nodes,
        checked_at=datetime.now(UTC) - timedelta(minutes=checked_ago_min))


def _pool():
    return _machine(driver="k8s", node_selector="node.kubernetes.io/npu.chip.name=910B4-1")


def test_a_node_with_the_weights_and_none_of_the_cards_is_no_place_to_run():
    row = _pool_answer([{"node": "a", "present": True, "cards": 0},
                        {"node": "b", "present": True, "cards": 8}])
    ctrl, factory = _stack([_pool(), _track(), _submission(track_id=7), row])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert s.get(Job, sub.job_id).node_names == ["b"]

    row = _pool_answer([{"node": "a", "present": True, "cards": 0},
                        {"node": "b", "present": False, "cards": 8}])
    ctrl, factory = _stack([_pool(), _track(), _submission(track_id=7), row])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.QUEUED.value
        assert "only on a, which offers none of the cards" in queued_reason(s, sub)


def test_an_entry_does_not_start_on_an_answer_that_has_aged():
    from autotune_hub.models import TrackWeights

    row = _pool_answer([{"node": "a", "present": True}, {"node": "b", "present": False}],
                       checked_ago_min=30)
    ctrl, factory = _stack([_pool(), _track(), _submission(track_id=7), row])
    _advance(ctrl, factory)
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.QUEUED.value
        assert s.scalars(select(TrackWeights)).all() == [], "asked again"
        assert queued_reason(s, sub) == "gpu-1: checking whether the weights are here"


def test_an_old_no_is_asked_again_once_the_machine_is_free():
    from autotune_hub.models import TrackWeights

    ctrl, factory = _stack([_machine(), _track(), _submission(track_id=7),
                            *_weights(7, {1: False})])
    with factory() as s:
        s.get(TrackWeights, 1).checked_at = datetime.now(UTC) - timedelta(minutes=30)
        s.commit()
    _advance(ctrl, factory)
    with factory() as s:
        assert s.scalars(select(TrackWeights)).all() == []


def test_an_unplaceable_run_sends_the_entry_back_once_with_the_weights_asked_again():
    from autotune_hub.models import TrackWeights

    row = _pool_answer([{"node": "a", "present": True}, {"node": "b", "present": False}])
    ctrl, factory = _stack([_pool(), _track(), _submission(track_id=7), row])
    _advance(ctrl, factory)

    def fail_unplaceable():
        from app.control.orchestrator import jobs as job_book
        with factory() as s:
            sub = s.get(BaselineSubmission, 1)
            run = s.scalars(select(Run).where(Run.job_id == sub.job_id)).one()
            run.status, run.failure_class = RunStatus.FAILED.value, "unplaceable"
            run.error = "pod asks for 2 x volcano.sh/Ascend910B4-1 but ... has 0"
            job_book.sync(s)  # the platform queues the job again: blameless
            s.commit()
            return sub.job_id

    first = fail_unplaceable()
    with factory() as s:
        assert s.get(Job, first).status == JobStatus.QUEUED.value
        ctrl.advance_all(s)
        s.commit()
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.QUEUED.value
        assert sub.placement_retries == 1 and sub.job_id is None
        assert s.scalars(select(TrackWeights)).all() == []
        assert s.get(Job, first).status == JobStatus.CANCELLED.value

    # Started again (on a fresh answer); unplaceable a second time, the job
    # keeps trying where it is, as any job does after a blameless failure.
    with factory() as s:
        s.add(_pool_answer([{"node": "a", "present": True}, {"node": "b", "present": False}]))
        s.commit()
    _advance(ctrl, factory)
    second = fail_unplaceable()
    with factory() as s:
        ctrl.advance_all(s)
        s.commit()
        sub = s.get(BaselineSubmission, 1)
        assert sub.placement_retries == 1 and sub.job_id == second != first


def test_scan_harvest_freezes_all_points_and_rejects_silent_fixed_mode_fallback():
    from app.evaluation.llmbench import _flatten_metrics

    for applied in (True, False):
        grid = [1, 3, 5, 6, 8]
        params = {"task_set": "bfcl-v4-multi-turn-long-context-v1", "concurrency": 2}
        measured = {"accuracy": 0.9, "total_tpm": 8000}
        if applied:
            params["concurrency_grid"] = grid
            measured.update(sweep_complete=1, sweep_points_planned=5,
                            sweep_points_completed=5, reported_concurrency=8)
            measured.update({f"c{c}": {"accuracy": 0.9, "total_tpm": 1000 * c,
                                       "valid": 1, "eligible": 1} for c in grid})
        raw = {"status": "done", "benchmark_config_hash": "frozenhash", "runs": [{
            "module_name": "bfcl_v4", "params_json": params, "metrics_json": measured,
            "passed": True, "status": "done", "metric_configs_json": [
                {"key": "accuracy", "role": "redline", "min_val": 0.8}],
        }]}
        result = Result(run_id=30, source="llmbench", passed=True, score=0.9,
                        metrics=_flatten_metrics(raw), raw=raw)
        rows = _finished_campaign_rows(with_result=False, extra=[result])
        rows[1].bfcl_sweep = {"resolved_concurrencies": grid,
                             "benchmark_config_hash": "frozenhash"}
        rows[1].objective = {"target_metric": "bfcl_v4.total_tpm"}
        ctrl, factory = _stack(rows)
        _advance(ctrl, factory)
        with factory() as session:
            sub = session.get(BaselineSubmission, 1)
            if applied:
                assert sub.status == "measured"
                measurement = session.scalars(select(BaselineMeasurement)).one()
                assert measurement.bfcl_sweep == rows[1].bfcl_sweep
                assert measurement.metrics["bfcl_v4.c3.total_tpm"] == 3000
                assert measurement.module_reports[0]["params"]["concurrency_grid"] == grid
                assert measurement.run_id == 30
            else:
                assert sub.status == "failed"
                assert sub.failure_class == "bfcl_scan_not_applied"
                assert not session.scalars(select(BaselineMeasurement)).all()


@pytest.mark.parametrize("cancellation", [None, "flag", "status", "hub_abort"])
def test_partial_bfcl_scan_can_rank_but_user_cancellation_cannot(cancellation):
    from app.evaluation.llmbench import _flatten_metrics

    from autotune_hub import board

    grid = [1, 3, 8]
    measured = {
        "accuracy": 0.9, "total_tpm": 1000, "reported_concurrency": 1,
        "sweep_complete": 0, "sweep_canceled": int(cancellation == "flag"),
        "sweep_points_planned": 3, "sweep_points_completed": 1,
        "c1": {"accuracy": 0.9, "total_tpm": 1000, "valid": 1, "eligible": 1},
        "c3": {"valid": 0, "eligible": 0, "error": "Point timeout"},
    }
    raw = {"status": "canceled" if cancellation == "status" else "done",
           "benchmark_config_hash": "frozenhash", "runs": [{
               "module_name": "bfcl_v4", "status": "done", "passed": True,
               "params_json": {"concurrency_grid": grid}, "metrics_json": measured,
               "metric_configs_json": [
                   {"key": "accuracy", "role": "redline", "min_val": 0.8}],
           }]}
    result = Result(run_id=30, source="llmbench", passed=True, score=0.9,
                    metrics=_flatten_metrics(raw), raw=raw)
    rows = _finished_campaign_rows(with_result=False, extra=[result])
    rows[1].bfcl_sweep = {"resolved_concurrencies": grid,
                         "benchmark_config_hash": "frozenhash"}
    rows[1].objective = {"target_metric": "bfcl_v4.total_tpm"}
    if cancellation == "hub_abort":
        rows[1].abort_requested_at = datetime.now(UTC)
    ctrl, factory = _stack(rows)
    _advance(ctrl, factory)
    with factory() as session:
        sub = session.get(BaselineSubmission, 1)
        measurements = session.scalars(select(BaselineMeasurement)).all()
        if cancellation:
            assert sub.status == "aborted"
            assert not measurements
        else:
            assert sub.status == "measured"
            selected = board.rejudge_bfcl(measurements[0])
            assert selected.passed
            assert selected.metrics["bfcl_v4.reported_concurrency"] == 1
            assert selected.metrics["bfcl_v4.sweep_points_completed"] == 1
            assert selected.metrics["bfcl_v4.c3.error"] == "Point timeout"
            assert board.unranked_reason(
                selected, [], 1000, "bfcl_v4.total_tpm") == ""
