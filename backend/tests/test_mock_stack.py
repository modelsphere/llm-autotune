"""Integration tests for the mock stack: real HTTP, real subprocesses.

- mock engine started via `python -m sglang.launch_server` (same command the
  driver renders) → probed with the real HealthEvaluator
- mock LLMBench served by uvicorn in a thread → driven by the real
  LLMBenchClient/LLMBenchEvaluator
"""

import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.core.config import get_settings
from app.evaluation import (
    EvalStatus,
    EvaluatorBusy,
    EvaluatorRejected,
    HealthEvaluator,
    LLMBenchClient,
    LLMBenchEvaluator,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MOCK_ENGINE_DIR = REPO_ROOT / "mock-engine"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_ready(url: str, timeout: float = 15) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(url, timeout=2).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    return False


def _settle(evaluator, ref, timeout: float = 60):
    """The health check runs in the background: poll it until it is done."""
    deadline = time.monotonic() + timeout
    while (outcome := evaluator.poll(ref)).status == EvalStatus.RUNNING:
        assert time.monotonic() < deadline, "health check never finished"
        time.sleep(0.01)
    return outcome


@pytest.fixture
def mock_engine():
    port = _free_port()
    env = {**os.environ, "PYTHONPATH": str(MOCK_ENGINE_DIR)}
    process = subprocess.Popen(
        [
            sys.executable, "-m", "sglang.launch_server",
            "--model-path", "/tmp/fake-model",
            "--served-model-name", "mock-model",
            "--host", "127.0.0.1",
            "--port", str(port),
            "--mock-startup-seconds", "0.2",
            "--mock-latency-ms", "10",
            "--tp-size", "4",  # unknown engine flag must be ignored
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    endpoint = f"http://127.0.0.1:{port}"
    assert _wait_ready(f"{endpoint}/v1/models"), "mock engine never became ready"
    yield endpoint
    process.kill()
    process.wait(timeout=10)


@pytest.fixture
def mock_llmbench(monkeypatch):
    monkeypatch.setenv("MOCK_LLMBENCH_SECONDS", "1")
    from app.mocks.llmbench_mock import app as mock_app

    port = _free_port()
    config = uvicorn.Config(mock_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{port}"
    assert _wait_ready(f"{base_url}/docs"), "mock llmbench never became ready"
    yield base_url
    server.should_exit = True
    thread.join(timeout=10)


def test_health_evaluator_against_mock_engine(mock_engine):
    evaluator = HealthEvaluator(timeout_seconds=15)
    ref = evaluator.start(mock_engine, "mock-model", {})
    outcome = _settle(evaluator, ref)
    assert outcome.status == EvalStatus.PASSED, outcome.error
    assert "OK" in outcome.raw.get("probe_output", "")


def test_health_accepts_a_reasoning_model_with_empty_content(monkeypatch):
    """Regression: a real reasoning model put its output in reasoning_content
    and the canary declared the production service unhealthy."""
    import httpx as _httpx

    from app.evaluation import health as health_module

    def fake_get(url, **kwargs):
        return _httpx.Response(200, json={"data": [{"id": "m"}]})

    def fake_post(url, **kwargs):
        return _httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": "", "reasoning_content": "thinking… OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"completion_tokens": 12},
            },
        )

    monkeypatch.setattr(health_module.httpx, "get", fake_get)
    monkeypatch.setattr(health_module.httpx, "post", fake_post)

    evaluator = HealthEvaluator()
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.PASSED, outcome.error
    assert outcome.metrics["probe_reasoning_chars"] > 0


def test_health_still_fails_when_nothing_is_generated(monkeypatch):
    import httpx as _httpx

    from app.evaluation import health as health_module

    monkeypatch.setattr(
        health_module.httpx, "get", lambda url, **kw: _httpx.Response(200, json={"data": []})
    )
    monkeypatch.setattr(
        health_module.httpx,
        "post",
        lambda url, **kw: _httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "", "reasoning_content": ""}, "finish_reason": "length"}
                ]
            },
        ),
    )
    evaluator = HealthEvaluator()
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.FAILED
    assert "finish_reason=length" in outcome.error


def test_llmbench_adapter_against_mock(mock_engine, mock_llmbench):
    client = LLMBenchClient(base_url=mock_llmbench, api_key="llmb_testkey")
    evaluator = LLMBenchEvaluator(client=client, benchmark_slug="perf-suite-v1")

    ref = evaluator.start(
        mock_engine,
        "mock-model",
        {
            "description_summary": "autotune run 1: tp_size=4",
            "hardware": {"cards_per_machine": 8, "machine_count": 1, "card_type": "H200"},
        },
    )
    deadline = time.monotonic() + 20
    outcome = evaluator.poll(ref)
    while outcome.status == EvalStatus.RUNNING and time.monotonic() < deadline:
        time.sleep(0.3)
        outcome = evaluator.poll(ref)

    assert outcome.status == EvalStatus.PASSED, outcome.error
    assert outcome.metrics["score_total"] > 0
    assert "perf_guidellm_sweep.output_tps" in outcome.metrics


def test_api_key_needs_no_login_round_trip(mock_llmbench):
    """An llmb_ key is a bearer credential on its own — no /auth/login."""
    client = LLMBenchClient(base_url=mock_llmbench, api_key="llmb_testkey")
    assert client._token == "llmb_testkey"
    submission_id = client.submit("perf-suite-v1", "http://127.0.0.1:1", "m")
    assert submission_id  # 202 accepted, id returned


def test_preflight_rejects_a_dead_endpoint_before_submitting(mock_llmbench, monkeypatch):
    """Under a login session, a dead endpoint is caught by LLMBench's probe —
    no submission is made."""
    monkeypatch.setenv("AUTOTUNE_LLMBENCH_PREFLIGHT", "true")
    get_settings.cache_clear()
    try:
        client = LLMBenchClient(base_url=mock_llmbench, api_key="",
                                email="u@example.com", password="p")
        evaluator = LLMBenchEvaluator(client=client, benchmark_slug="perf-suite-v1")
        with pytest.raises(EvaluatorRejected, match="preflight"):
            evaluator.start("http://127.0.0.1:1", "m", {})
    finally:
        get_settings.cache_clear()


def test_a_service_key_preflights_and_a_dead_endpoint_is_rejected(mock_llmbench, monkeypatch):
    """LLMBench lets a service account's key run its endpoint probe, so a dead
    endpoint is caught before a submission is made — same as under a login."""
    monkeypatch.setenv("AUTOTUNE_LLMBENCH_PREFLIGHT", "true")
    get_settings.cache_clear()
    try:
        client = LLMBenchClient(base_url=mock_llmbench, api_key="llmb_testkey")
        evaluator = LLMBenchEvaluator(client=client, benchmark_slug="perf-suite-v1")
        with pytest.raises(EvaluatorRejected, match="preflight"):
            evaluator.start("http://127.0.0.1:1", "m", {})
    finally:
        get_settings.cache_clear()


def test_a_refused_preflight_never_blocks_the_submission(monkeypatch):
    """A personal key, or an LLMBench without the service role, answers 403 to
    preflight. That means "cannot ask", not "endpoint broken": submit anyway."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/submissions/preflight":
            return httpx.Response(403, json={"detail": "website session required"})
        return httpx.Response(202, json={"id": 7, "status": "queued"})

    monkeypatch.setenv("AUTOTUNE_LLMBENCH_PREFLIGHT", "true")
    get_settings.cache_clear()
    try:
        client = LLMBenchClient(base_url="http://llmbench.test", api_key="llmb_personal",
                                transport=httpx.MockTransport(handler))
        evaluator = LLMBenchEvaluator(client=client, benchmark_slug="perf-suite-v1")
        assert evaluator.start("http://127.0.0.1:1", "m", {}) == "7"
        assert seen == ["/submissions/preflight", "/submissions/benchmarks/perf-suite-v1/submit"]
    finally:
        get_settings.cache_clear()


def test_preflight_passes_for_a_live_endpoint(mock_engine, mock_llmbench):
    client = LLMBenchClient(base_url=mock_llmbench, api_key="", email="u@example.com", password="p")
    result = client.preflight(mock_engine, "mock-model")
    assert result["ok"] is True
    assert all(check["status"] == "pass" for check in result["checks"])


def test_busy_platform_raises_evaluator_busy(mock_engine, mock_llmbench, monkeypatch):
    """429 (quota) / 503 (cordon) must not look like a failed config.
    Uses a LIVE endpoint so preflight passes and submit is what rejects."""
    monkeypatch.setenv("MOCK_LLMBENCH_BUSY", "429")
    client = LLMBenchClient(base_url=mock_llmbench, api_key="llmb_testkey")
    evaluator = LLMBenchEvaluator(client=client, benchmark_slug="perf-suite-v1")
    with pytest.raises(EvaluatorBusy, match="429"):
        evaluator.start(mock_engine, "mock-model", {})


def test_a_redline_breach_is_not_a_pass(mock_engine, mock_llmbench, monkeypatch):
    """LLMBench sets status=done whenever the modules RAN; the verdict lives in
    `passed`. Reading only status would let a service that fails its own
    acceptance criteria green-light the canary and top the leaderboard."""
    monkeypatch.setenv("MOCK_LLMBENCH_NOT_PASSED", "1")
    client = LLMBenchClient(base_url=mock_llmbench, api_key="llmb_testkey")
    evaluator = LLMBenchEvaluator(client=client, benchmark_slug="perf-suite-v1")

    ref = evaluator.start(mock_engine, "mock-model", {})
    deadline = time.time() + 20
    outcome = evaluator.poll(ref)
    while outcome.status == EvalStatus.RUNNING and time.time() < deadline:
        time.sleep(0.3)
        outcome = evaluator.poll(ref)

    assert outcome.status == EvalStatus.FAILED
    assert "did not pass" in outcome.error
    assert "perf_guidellm_sweep" in outcome.error  # names the offending module
    assert outcome.metrics, "metrics are still recorded for a failed verdict"


def test_a_failed_module_with_no_error_text_does_not_crash():
    """Live failure: a module failed a threshold with error="" — and
    `"".splitlines()[0]` raised IndexError, turning a correctly-detected
    benchmark failure into an unexplained supervisor crash."""
    from app.evaluation.llmbench import _failed_modules

    submission = {
        "runs": [
            {"module_name": "perf_guidellm_sweep", "passed": False, "error": "", "score": 0.0},
            {"module_name": "whitespace_only", "passed": False, "error": "   \n  "},
            {"module_name": "with_text", "passed": False, "error": "redline breached\ndetail"},
        ]
    }
    described = _failed_modules(submission)
    assert "perf_guidellm_sweep (score 0.0)" in described  # falls back to the score
    assert "whitespace_only" in described
    assert "with_text (redline breached)" in described


def test_llmbench_mock_fails_on_unreachable_endpoint(mock_llmbench, monkeypatch):
    """The post-submission failure path (preflight off, as if it were skipped)."""
    monkeypatch.setenv("AUTOTUNE_LLMBENCH_PREFLIGHT", "false")
    get_settings.cache_clear()
    client = LLMBenchClient(base_url=mock_llmbench, api_key="llmb_testkey")
    evaluator = LLMBenchEvaluator(client=client, benchmark_slug="perf-suite-v1")

    ref = evaluator.start("http://127.0.0.1:1", "nope", {})  # nothing listens there
    deadline = time.monotonic() + 20
    outcome = evaluator.poll(ref)
    while outcome.status == EvalStatus.RUNNING and time.monotonic() < deadline:
        time.sleep(0.3)
        outcome = evaluator.poll(ref)

    assert outcome.status == EvalStatus.FAILED
    assert "probe failed" in outcome.error
    get_settings.cache_clear()


def test_mock_engine_oom_mode_exits_with_oom_log():
    env = {**os.environ, "PYTHONPATH": str(MOCK_ENGINE_DIR)}
    process = subprocess.run(
        [
            sys.executable, "-m", "sglang.launch_server",
            "--port", str(_free_port()),
            "--mock-fail", "oom",
            "--mock-startup-seconds", "0.1",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert process.returncode == 1
    from app.control.launch.ssh_docker import classify_failure

    assert classify_failure(process.stderr) == "oom"


def test_docker_gpu_mode_none_omits_gpu_flags(monkeypatch):
    from app.control.launch import LaunchSpec, MachineInfo
    from app.control.launch.ssh_docker import render_docker_command
    from app.core.config import get_settings

    monkeypatch.setenv("AUTOTUNE_DOCKER_GPU_MODE", "none")
    get_settings.cache_clear()
    try:
        spec = LaunchSpec(
            run_id=1,
            machine=MachineInfo(name="dev", host="127.0.0.1", gpu_count=0),
            engine="sglang",
            image="autotune-mock-engine:latest",
            model_path="/tmp/fake-model",
            served_model_name="mock-model",
        )
        text = " ".join(render_docker_command(spec))
        assert "--gpus" not in text
        assert "--runtime=nvidia" not in text
    finally:
        get_settings.cache_clear()


def _models(url, **kw):
    import httpx as _httpx

    return _httpx.Response(200, json={"data": []})


def _ok(**kw):
    import httpx as _httpx

    return _httpx.Response(200, json={
        "choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}],
        "usage": {"completion_tokens": 1},
    })


def test_health_warms_every_rank_up_before_the_benchmark(monkeypatch):
    """A data-parallel engine pays its first-request cost once per rank: one
    probe warmed one, and LLMBench's preflight then timed out on the other.
    The gate sends a concurrent burst after the probe."""

    from app.evaluation import health as health_module

    posts = []
    monkeypatch.setattr(health_module.httpx, "get", _models)
    monkeypatch.setattr(
        health_module.httpx, "post", lambda url, **kw: posts.append(kw["json"]) or _ok()
    )
    evaluator = HealthEvaluator(timeout_seconds=30)
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.PASSED, outcome.error
    assert outcome.metrics["warmup_answered"] == health_module._WARMUP_REQUESTS
    assert len(posts) == 1 + health_module._WARMUP_REQUESTS


def test_health_retries_transient_faults_within_its_budget(monkeypatch):
    import httpx as _httpx

    from app.evaluation import health as health_module

    monkeypatch.setattr(health_module.time, "sleep", lambda s: None)
    monkeypatch.setattr(health_module.httpx, "get", _models)
    faults = iter([_httpx.Response(503, text="settling"), _httpx.ConnectError("reset")])

    def post(url, **kw):
        fault = next(faults, None)
        if isinstance(fault, Exception):
            raise fault
        return fault if fault is not None else _ok()

    monkeypatch.setattr(health_module.httpx, "post", post)
    evaluator = HealthEvaluator(timeout_seconds=30)
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.PASSED, outcome.error


def test_health_fails_when_the_burst_gets_no_answer(monkeypatch):
    import httpx as _httpx

    from app.evaluation import health as health_module

    monkeypatch.setattr(health_module.time, "sleep", lambda s: None)
    monkeypatch.setattr(health_module.httpx, "get", _models)
    calls = {"n": 0}

    def post(url, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return _ok()
        raise _httpx.ReadTimeout("slow")

    monkeypatch.setattr(health_module.httpx, "post", post)
    evaluator = HealthEvaluator(timeout_seconds=30)
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.FAILED
    assert "warm-up" in outcome.error


def test_health_fails_an_engine_that_answers_in_a_loop(monkeypatch):
    """Regression: a config that broke the engine's numerics answered the
    probe with 512 tokens of "_2.5.5.5…" in its reasoning and passed, and
    its benchmark, which counts tokens, scored it the campaign's best."""
    import httpx as _httpx

    from app.evaluation import health as health_module

    def answering(reasoning):
        return lambda url, **kw: _httpx.Response(200, json={
            "choices": [{"message": {"content": "", "reasoning_content": reasoning},
                         "finish_reason": "length"}],
            "usage": {"completion_tokens": 512},
        })

    monkeypatch.setattr(health_module.httpx, "get", _models)
    monkeypatch.setattr(health_module.httpx, "post", answering("_2" + ".5" * 500))
    evaluator = HealthEvaluator(timeout_seconds=30)
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.FAILED and "loop" in outcome.error

    # Reasoning cut off at the token budget is still a healthy engine.
    thinking = (
        "The user wants me to reply with exactly the word OK. There is no trick here; "
        "they asked for a single word, so I should not add punctuation, quotes or any "
        "explanation around it. Let me make sure about the casing: they wrote OK in "
        "capitals, which is the usual form, and replying in lower case could be read as "
        "not following the instruction exactly. I will answer with the two capital "
        "letters and nothing else, since anything more would break the instruction."
    )
    assert not health_module.looping(thinking)
    monkeypatch.setattr(health_module.httpx, "post", answering(thinking))
    evaluator = HealthEvaluator(timeout_seconds=30)
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.PASSED, outcome.error


def test_the_mock_engine_knows_the_sanity_answers():
    """The mock keeps its own copy of the questions it must answer."""
    gate = Path(__file__).resolve().parents[1] / "app/evaluation/data/gsm8k_sanity.jsonl"
    assert (MOCK_ENGINE_DIR / "gsm8k_sanity.jsonl").read_text() == gate.read_text()


def test_the_mock_engine_passes_the_sanity_questions(mock_engine):
    evaluator = HealthEvaluator(timeout_seconds=30, sanity_questions=10)
    outcome = _settle(evaluator, evaluator.start(mock_engine, "mock-model", {}))
    assert outcome.status == EvalStatus.PASSED, outcome.error
    assert outcome.metrics["sanity_correct"] == outcome.metrics["sanity_asked"] == 10


def test_an_engine_that_cannot_count_fails_as_garbage_output(monkeypatch):
    """A config that broke the model's numerics answers the probe and the
    warm-up, and writes fluent-looking text at full speed; asked grade-school
    math, it gets it wrong. That fails the launch before any benchmark."""
    import httpx as _httpx

    from app.evaluation import health as health_module

    answers = {q: a for q, a in health_module.sanity_questions()}

    def post(url, **kw):
        text = kw["json"]["messages"][-1]["content"]
        expected = next((a for q, a in answers.items() if text.startswith(q)), None)
        if expected is None:  # the probe and the warm-up
            reply = "OK"
        elif wrong:
            reply = "Let me think step by step about the numbers.\n#### 7"
        else:
            reply = f"Working it out carefully.\n#### {int(expected):,}"
        return _httpx.Response(200, json={
            "choices": [{"message": {"content": reply}, "finish_reason": "stop"}],
            "usage": {"completion_tokens": 9},
        })

    monkeypatch.setattr(health_module.httpx, "get", _models)
    monkeypatch.setattr(health_module.httpx, "post", post)

    wrong = False
    evaluator = HealthEvaluator(timeout_seconds=30, sanity_questions=10)
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.PASSED, outcome.error
    assert outcome.metrics["sanity_correct"] == 10

    wrong = True
    evaluator = HealthEvaluator(timeout_seconds=30, sanity_questions=10)
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.FAILED
    assert outcome.raw["failure_class"] == health_module.GARBAGE_OUTPUT
    assert "grade-school math" in outcome.error and "expected" in outcome.error


def test_the_final_number_is_read_leniently():
    from app.evaluation.health import final_number

    assert final_number("so the total is\n#### 1,200") == 1200
    assert final_number("The answer is $36.") == 36
    assert final_number("", "thinking... 80% of 20 lost 4") == 4
    assert final_number("no digits here") is None


def test_a_slow_answer_is_not_a_wrong_one(monkeypatch):
    """A question that times out is not counted against the engine: a slow
    reasoning model is not a garbage one. Too few answered at all fails the
    gate as slow, not as garbage."""
    import httpx as _httpx

    from app.evaluation import health as health_module

    answers = {q: a for q, a in health_module.sanity_questions()}
    slow: set[str] = set()

    def post(url, **kw):
        text = kw["json"]["messages"][-1]["content"]
        expected = next((a for q, a in answers.items() if text.startswith(q)), None)
        if expected is None:
            reply = "OK"
        elif any(text.startswith(q) for q in slow):
            raise _httpx.ReadTimeout("thinking")
        else:
            reply = f"#### {int(expected)}"
        return _httpx.Response(200, json={
            "choices": [{"message": {"content": reply}, "finish_reason": "stop"}]})

    monkeypatch.setattr(health_module.time, "sleep", lambda s: None)
    monkeypatch.setattr(health_module.httpx, "get", _models)
    monkeypatch.setattr(health_module.httpx, "post", post)

    slow = set(list(answers)[:4])  # 6 of 10 answer, all right: passes
    evaluator = HealthEvaluator(timeout_seconds=30, sanity_questions=10)
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.PASSED, outcome.error
    assert outcome.metrics["sanity_answered"] == 6

    slow = set(list(answers)[:8])  # 2 of 10 answer: too slow to judge
    evaluator = HealthEvaluator(timeout_seconds=30, sanity_questions=10)
    outcome = _settle(evaluator, evaluator.start("http://x", "m", {}))
    assert outcome.status == EvalStatus.FAILED
    assert "failure_class" not in outcome.raw and "2 of 10 answered" in outcome.error


def test_mock_replays_keyed_submissions(mock_llmbench, monkeypatch):
    from uuid import uuid4

    from app.mocks import llmbench_mock

    monkeypatch.setattr(llmbench_mock, "_probe_endpoint", lambda submission: None)
    client = LLMBenchClient(base_url=mock_llmbench, api_key="llmb_testkey")
    key = uuid4().hex
    args = ("perf-suite-v1", "http://test.invalid", "m")
    first = client.submit(*args, idempotency_key=key)
    monkeypatch.setenv("MOCK_LLMBENCH_BUSY", "503")
    assert client.submit(*args, idempotency_key=key) == first
    with pytest.raises(EvaluatorRejected):
        client.submit(*args, idempotency_key=key, hardware={"cards_per_machine": 2})
    with pytest.raises(EvaluatorBusy):
        client.submit(*args, idempotency_key=uuid4().hex)
