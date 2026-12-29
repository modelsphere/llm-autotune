"""The API should report the stored decision even though measurement completed."""

import pytest

from app.api.v1.jobs import out
from app.control.orchestrator.jobs import results_of, runs_of
from app.core.config import get_settings
from app.db.models import Job, Run
from tests.test_jobs import MissedRedlines, _job, _stack, _ticks
from tests.test_measurements import managed_detail, poll


def _measured(monkeypatch, metric="replay/ttft@mean", floor=0):
    monkeypatch.setattr(get_settings(), "llmbench_preflight", False)
    raw = managed_detail()
    raw["benchmark_config_hash"] = "1234"
    for run in raw["runs"]:
        run["measurement"]["points"][0]["phase"] = "measure"
    _, evaluator = poll(raw)
    pin = {
        "id": "sample", "benchmark_id": 17, "benchmark_digest": "a" * 64,
        "benchmark_hash": "1234", "measurement_only": True, "target_id": 22,
        "target_revision": 1, "evaluation": {
            "objective": {"metric": metric},
            "redlines": [{"metric": metric, "op": ">=", "value": floor}],
        },
    }
    supervisor, factory = _stack(bench=evaluator)
    jid = _job(factory, benchmark_slug="sample", benchmark_pin=pin, submitted_by_id=1)
    _ticks(supervisor, 7)
    return factory, jid


@pytest.mark.parametrize(("metric", "floor", "expected"), [
    ("replay/ttft@mean", 0, "qualified"),
    ("replay/ttft@mean", 1, "unqualified"),
    ("replay#2/ttft@mean", 0, "undetermined"),
])
def test_job_completion_is_separate_from_stored_qualification(monkeypatch, metric, floor, expected):
    factory, jid = _measured(monkeypatch, metric, floor)
    with factory() as session:
        job = session.get(Job, jid)
        result, = results_of(session, job)
        assert result.passed is (expected == "qualified")
        assert result.raw["passed"] is None
        monkeypatch.setattr("app.evaluation.track_metrics.target_verdict",
                            lambda *_: pytest.fail("re-judged historical measurements"))
        body = out(session, job)
        assert body["status"] == "done" and body["failure"] is body["objective"] is None
        assert body["qualification"] == {
            "status": expected, "reported_concurrency": {"replay": 8},
        }


def test_no_new_verdict_for_native_results():
    supervisor, factory = _stack(bench=MissedRedlines())
    jid = _job(factory, submitted_by_id=1)
    _ticks(supervisor, 7)
    with factory() as session:
        body = out(session, session.get(Job, jid))
        assert body["status"] == "done" and "qualification" not in body


def test_do_not_infer_from_other_owners_attempts_or_missing_receipts(monkeypatch):
    factory, jid = _measured(monkeypatch)
    with factory() as session:
        job = session.get(Job, jid)
        run, = runs_of(session, job)
        # A workspace has its own scoring and reference lookups.
        monkeypatch.setattr("app.api.v1.jobs._reference", lambda *_: None)
        monkeypatch.setattr("app.api.v1.jobs._objective", lambda *_: None)
        for field, value in (("origin_kind", "hub_entry"), ("workspace_id", 33),
                             ("submitted_by_id", None), ("status", "queued")):
            with monkeypatch.context() as patch:
                patch.setattr(job, field, value)
                assert "qualification" not in out(session, job)
        result, = results_of(session, job)
        for record, field, missing in (
            (job, "benchmark_pin", "benchmark_digest"),
            (result, "raw", "measurement_manifest"),
            (result, "raw", "runs"),
        ):
            with monkeypatch.context() as patch:
                data = {k: v for k, v in getattr(record, field).items() if k != missing}
                patch.setattr(record, field, data)
                assert "qualification" not in out(session, job)
        original = run.benchmark_receipt
        for invalid in (None, {**original, "measurement_digest": "different"}):
            run.benchmark_receipt = invalid
            assert "qualification" not in out(session, job)
        run.benchmark_receipt = original
        session.add(Run(job_id=jid, status="failed"))
        assert "qualification" not in out(session, job)
