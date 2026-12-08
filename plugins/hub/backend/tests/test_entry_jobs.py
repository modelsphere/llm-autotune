"""A Hub entry measured by a platform job, through the whole worker tick: admitted
by the Hub, placed by the queue in the same pass, measured, frozen into its
measurement; aborted; sent back when its machine goes away; and published
under its contributor from its job's run."""

from __future__ import annotations

from app.db.models import Job, JobStatus, MachineState, Run
from app.evaluation.base import EvalOutcome, EvalStatus
from autotune_plugin_testing.fakes import CompletingDriver, StubEvaluator
from sqlalchemy import select

from autotune_hub.contest import attribution_for, submission_extras
from autotune_hub.models import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineSubmissionStatus,
)
from tests.test_baseline_hub_controller import TARGET, _machine, _stack, _submission


class Measured(StubEvaluator):
    def poll(self, external_ref) -> EvalOutcome:
        return EvalOutcome(
            status=EvalStatus.PASSED, metrics={TARGET: 321.0, "score_total": 0.8},
            raw={"status": "done", "benchmark_config_hash": "4bb0fdbe"},
        )


def _running(rows, bench=None):
    ctrl, factory = _stack(rows)
    sup = ctrl.sup
    sup.driver = CompletingDriver()
    sup.health = StubEvaluator()
    sup.bench = bench or Measured()
    return ctrl, sup, factory


def test_an_entry_is_measured_by_its_job_and_frozen_like_any_other():
    ctrl, sup, factory = _running([_machine(), _submission()])
    for _ in range(8):
        sup.tick()
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.MEASURED.value, (sub.status, sub.error)
        job = s.get(Job, sub.job_id)
        assert job.status == JobStatus.DONE.value
        m = s.scalars(select(BaselineMeasurement)).one()
        run = s.scalars(select(Run).where(Run.job_id == job.id)).one()
        assert (m.job_id, m.campaign_id, m.run_id) == (job.id, 0, run.id)
        assert m.config_id == job.config_id == sub.config_id, "what it declared is what ran"
        assert m.config_hash == job.config.config_hash
        assert m.benchmark_config_hash == "4bb0fdbe" and m.metrics[TARGET] == 321.0
        assert m.feasible and m.passed
        assert sup.bench.started, "the benchmark ran against the job's engine"


def test_an_aborted_entry_cancels_its_job_where_it_is():
    class Endless(StubEvaluator):
        def poll(self, external_ref):
            return EvalOutcome(status=EvalStatus.RUNNING)

        def cancel(self, external_ref):
            self.cancelled = external_ref

    ctrl, sup, factory = _running([_machine(), _submission()], bench=Endless())
    for _ in range(4):
        sup.tick()
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert s.get(Job, sub.job_id).status == JobStatus.BENCHMARKING.value
        from app.control.orchestrator.lifecycle import now
        sub.abort_requested_at = now()
        s.commit()
    for _ in range(3):
        sup.tick()
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.ABORTED.value
        assert s.get(Job, sub.job_id).status == JobStatus.CANCELLED.value
        assert getattr(sup.bench, "cancelled", None), "the benchmark was stopped on LLMBench"


def test_an_entry_whose_machine_went_away_goes_back_to_the_hub_queue():
    ctrl, sup, factory = _running([_machine(), _submission()])
    sup.tick()
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        job_id = sub.job_id
        # Its engine vanished: blameless, so the platform queues the job again...
        run = s.scalars(select(Run).where(Run.job_id == job_id)).one()
        run.status, run.failure_class, run.teardown_pending = "failed", "gone", False
        from app.control.orchestrator import jobs as job_book
        job_book.sync(s)
        # ...but the machine left the platform meanwhile.
        s.get(type(run.machine), 1).state = MachineState.AWAY.value
        s.commit()
    with factory() as s:
        ctrl.advance_all(s)
        s.commit()
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        assert sub.status == BaselineSubmissionStatus.QUEUED.value and sub.job_id is None
        assert s.get(Job, job_id).status == JobStatus.CANCELLED.value


def test_a_job_s_run_is_published_under_its_entry():
    # On a track (whose row the test leaves out: no weights to check).
    ctrl, sup, factory = _running([_machine(), _submission(contributor="jsc", track_id=7)])
    sup.tick()
    with factory() as s:
        sub = s.get(BaselineSubmission, 1)
        run = s.scalars(select(Run).where(Run.job_id == sub.job_id)).one()
        assert attribution_for(s, None, job_id=sub.job_id)["contributor"] == "jsc"
        extras = submission_extras(s, run, {"hardware": {
            "cards_per_machine": 2, "machine_count": 1, "card_type": "A100"}})
        assert extras["contributor"] == "jsc"
