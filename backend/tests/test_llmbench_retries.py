"""Retries on transient LLMBench faults.

A flaky intranet answers with gateway timeouts (502/504), dropped connections
and DNS failures that have nothing to do with the config under test. Reads and keyed
submissions should ride those out with a generous backoff, and — when a fault
outlasts the retries — defer the run (EvaluatorBusy) rather than fail it. The
one thing that must NOT change: a real status the caller interprets (a 409 from
the dataset builder, backpressure from a busy platform) is not retried away.
"""

import httpx
import pytest

from app.evaluation import (
    EvalStatus,
    EvaluatorBusy,
    EvaluatorRejected,
    LLMBenchClient,
    LLMBenchEvaluator,
    SubmissionUnconfirmed,
)


def make_client(handler, attempts=4):
    """A client whose HTTP goes through `handler` and whose backoff never sleeps."""
    client = LLMBenchClient(
        base_url="http://t", api_key="llmb_k",
        transport=httpx.MockTransport(handler), sleep=lambda _seconds: None,
    )
    client._max_attempts = attempts
    return client


class Handler:
    """Fails the first `failures` calls, then serves `ok`. A negative count
    fails forever. Counts every call so a test can assert the retry budget."""

    def __init__(self, failures, fault, ok=None):
        self.failures = failures
        self.fault = fault  # (request) -> Response, or raises
        self.ok = ok or (lambda r: httpx.Response(200, json={"status": "running"}))
        self.calls = 0

    def __call__(self, request):
        self.calls += 1
        if self.failures < 0 or self.calls <= self.failures:
            return self.fault(request)
        return self.ok(request)


def gw504(request):
    return httpx.Response(504, text="gateway time-out")


def dns_fail(request):
    raise httpx.ConnectError("No address associated with hostname", request=request)


def done(request):
    return httpx.Response(200, json={"status": "done", "passed": True, "runs": []})


def submitted(request):
    return httpx.Response(202, json={"id": 777})


# -- transient faults are ridden out ------------------------------------------


def test_poll_rides_out_transient_gateway_errors():
    handler = Handler(failures=2, fault=gw504, ok=done)
    outcome = LLMBenchEvaluator(client=make_client(handler), benchmark_slug="b").poll("42")
    assert outcome.status == EvalStatus.PASSED
    assert handler.calls == 3  # two 504s ridden out, third succeeded


def test_transport_errors_are_retried_then_succeed():
    handler = Handler(failures=2, fault=dns_fail)
    assert make_client(handler).get_submission("1")["status"] == "running"
    assert handler.calls == 3


def test_submit_succeeds_after_a_blip():
    handler = Handler(failures=3, fault=gw504, ok=submitted)
    client = make_client(keyed(handler), attempts=5)
    assert client.submit("b", "http://e", "m", idempotency_key="trial") == "777"
    assert handler.calls == 4


# -- a fault that outlasts the retries defers, never fails ---------------------


def test_submit_defers_as_busy_when_gateway_stays_down():
    handler = Handler(failures=-1, fault=gw504)
    with pytest.raises(EvaluatorBusy):
        client = make_client(keyed(handler), attempts=4)
        client.submit("b", "http://e", "m", idempotency_key="trial")
    assert handler.calls == 4  # exhausted the whole budget before conceding


def test_submit_defers_as_busy_when_unreachable():
    handler = Handler(failures=-1, fault=dns_fail)
    with pytest.raises(EvaluatorBusy):
        make_client(handler, attempts=3).submit("b", "http://e", "m")
    assert handler.calls == 3


def test_poll_stays_running_when_gateway_stays_down():
    """A persistent outage keeps the run RUNNING (retried next tick), never
    marks it failed — the bug that killed two good configs on a 504."""
    handler = Handler(failures=-1, fault=gw504)
    evaluator = LLMBenchEvaluator(client=make_client(handler, attempts=3), benchmark_slug="b")
    outcome = evaluator.poll("7")
    assert outcome.status == EvalStatus.RUNNING
    assert handler.calls == 3


# -- what must NOT be retried away --------------------------------------------


def test_backpressure_is_not_hammered():
    """429/503 are deliberate backpressure: defer at once, do not spend the
    retry budget hitting a platform that already said 'not now'."""
    handler = Handler(-1, lambda r: httpx.Response(503, json={"detail": "cordon"}))
    with pytest.raises(EvaluatorBusy):
        make_client(handler, attempts=5).submit("b", "http://e", "m")
    assert handler.calls == 1


def test_non_retryable_status_is_handed_back_whole():
    """The dataset builder reads statuses itself — a 409 is not an error and
    must not be retried or flattened."""
    handler = Handler(failures=-1, fault=lambda r: httpx.Response(409, json={"detail": "exists"}))
    response = make_client(handler, attempts=5).request("POST", "/datasets/build")
    assert response.status_code == 409
    assert handler.calls == 1


def keyed(handler):
    """A server advertising support only counts benchmark attempts in the handler."""
    def responder(req):
        if req.method == "GET" and req.url.path == "/submissions/idempotency":
            return httpx.Response(200, json={"supported": True})
        assert req.method == "PUT"
        assert req.headers["Idempotency-Key"] == "trial"
        return handler(req)

    return responder


@pytest.mark.parametrize("fault", [
    "timeout", "disconnect", "gateway", "malformed", "no_id", 408, 429, 500, 503,
])
def test_legacy_lost_ack_does_not_repost_or_defer(fault):
    sent = []

    def handle(req):
        assert req.method == "POST"
        if isinstance(fault, int):
            sent.append(req)
            return httpx.Response(fault, text="gateway")
        sent.append(req)
        if fault == "timeout":
            raise httpx.ReadTimeout("lost reply", request=req)
        if fault == "disconnect":
            raise httpx.RemoteProtocolError("lost reply", request=req)
        if fault == "malformed":
            return httpx.Response(202, text="unexpected response")
        if fault == "no_id":
            return httpx.Response(202, json={"status": "queued"})
        return gw504(req)

    with pytest.raises(SubmissionUnconfirmed, match="Check the submission list"):
        make_client(handle).submit("b", "http://e", "m")
    assert len(sent) == 1


def test_keyed_server_recovers_lost_reply_with_identical_body_and_key():
    seen = []

    def handle(req):
        seen.append(req.content)
        if len(seen) == 1:
            raise httpx.ReadTimeout("lost after acceptance", request=req)
        return submitted(req)

    client = make_client(keyed(handle))
    ref = client.submit(
        "b", "http://e", "m", idempotency_key="trial",
        extra_params={"bfcl_concurrency_grid": [2, 4]},
    )
    assert ref == "777"
    assert len(seen) == 2 and seen[0] == seen[1]


@pytest.mark.parametrize("refusal", [404, 405, 409])
def test_keyed_request_never_falls_back_to_unprotected_write(refusal):
    handler = Handler(-1, fault=lambda r: httpx.Response(refusal))
    with pytest.raises(EvaluatorRejected):
        make_client(keyed(handler)).submit("b", "http://e", "m", idempotency_key="trial")
    assert handler.calls == 1


def test_unkeyed_gateway_failure_is_uncertain_not_replayed():
    handler = Handler(-1, gw504)
    with pytest.raises(SubmissionUnconfirmed):
        make_client(handler).submit("b", "http://e", "m")
    assert handler.calls == 1


def test_failed_capability_read_never_sends_a_submission():
    seen = []

    def handle(req):
        seen.append(req.method)
        return gw504(req)

    with pytest.raises(EvaluatorBusy):
        make_client(handle, attempts=3).submit("b", "http://e", "m", idempotency_key="trial")
    assert seen == ["GET"] * 3


def test_legacy_ack_loss_ends_one_job_without_automatic_requeue(monkeypatch):
    from app.core.config import get_settings
    from app.db.models import Job
    from tests.test_jobs import _get, _job, _stack, _ticks

    monkeypatch.setattr(get_settings(), "llmbench_preflight", False)
    monkeypatch.setattr(get_settings(), "llmbench_legacy_submit", True)
    accepted = []

    def handle(req):
        assert req.method == "POST" and "Idempotency-Key" not in req.headers
        accepted.append(req.content)
        raise httpx.ReadTimeout("after accept", request=req)

    sup, factory = _stack(bench=LLMBenchEvaluator(make_client(handle)))
    job_id = _job(
        factory, benchmark_pin={
            "id": "track-bench", "benchmark_hash": "1234", "benchmark_id": 2,
            "benchmark_digest": "a" * 64,
        },
    )
    _ticks(sup, 12)
    job = _get(factory, Job, job_id)
    assert len(accepted) == 1 and job.attempts == 1
    assert job.status == "failed" and job.failure_class == "submission_unknown"
    assert "Check the submission list" in job.error


@pytest.mark.parametrize("old_status", [404, 405, 422])
def test_restart_after_lost_keyed_ack_never_switches_to_post(old_status):
    def lost(req):
        raise httpx.ReadTimeout("lost after accept", request=req)

    with pytest.raises(EvaluatorBusy):
        make_client(keyed(lost), attempts=1).submit("b", "http://e", "m", idempotency_key="trial")

    def old(req):
        assert req.method == "GET"
        return httpx.Response(old_status)

    with pytest.raises(EvaluatorRejected, match="every replica"):
        make_client(old).submit("b", "http://e", "m", idempotency_key="trial")


@pytest.mark.parametrize("content", [b"invalid", b"[]", b'{"supported":1}', b'{"supported":false}'])
def test_unknown_capabilities_never_send_a_measurement(content):
    def broken(req):
        assert req.method == "GET"
        return httpx.Response(200, content=content)

    with pytest.raises(EvaluatorRejected, match="capability"):
        make_client(broken).submit("b", "http://e", "m", idempotency_key="trial")


@pytest.mark.parametrize("invalid", [None, 0, -1, 2.0, "0002", True, "①", "9" * 65])
def test_invalid_receipt_is_not_a_submission_id(invalid):
    handler = Handler(-1, lambda r: httpx.Response(202, json={"id": invalid}))
    with pytest.raises(SubmissionUnconfirmed):
        make_client(handler).submit("b", "http://e", "m")
    assert handler.calls == 1


@pytest.mark.parametrize("status", [429, 503])
def test_legacy_explicit_refusal_defers(status):
    handler = Handler(-1, lambda r: httpx.Response(status, json={"detail": "paused"}))
    with pytest.raises(EvaluatorBusy):
        make_client(handler).submit("b", "http://e", "m")
    assert handler.calls == 1


def test_lost_login_response_is_not_a_lost_submission():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        if len(seen) == 1:
            raise httpx.ReadTimeout("login unread", request=req)
        if req.url.path == "/auth/login":
            return httpx.Response(200, json={"access_token": "test"})
        return submitted(req)

    client = LLMBenchClient(
        base_url="http://t", api_key="", email="u", password="test", max_attempts=2,
        transport=httpx.MockTransport(handler), sleep=lambda _: None,
    )
    assert client.submit("b", "http://e", "m") == "777"
    assert seen == ["/auth/login", "/auth/login", "/submissions/benchmarks/b/submit"]
