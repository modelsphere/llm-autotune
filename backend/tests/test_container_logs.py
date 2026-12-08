"""Saved engine logs keep what explains a failure."""

from app.control.orchestrator.container_logs import GAP_MARK, collapse_progress, tail_by_section


def test_a_progress_bar_keeps_its_last_frame():
    text = "loading\nwarmup:   0%|\rwarmup:  50%|\rwarmup: 100%|\r\nready"
    assert collapse_progress(text) == "loading\nwarmup: 100%|\nready"


def test_every_pod_keeps_the_end_of_its_section():
    """Under lws the leader's section comes first: a plain tail of the joined
    log kept only the worker's end, which says the leader went away."""
    leader = "[autotune-run-1-0/sglang]\n" + "load\n" * 2000 + "CUDA out of memory\n"
    worker = "[autotune-run-1-0-1]\n" + "capture\n" * 2000 + "Connection closed by peer\n"
    kept = tail_by_section(leader + worker, 4000)
    assert len(kept) <= 4000
    assert "CUDA out of memory" in kept and "Connection closed by peer" in kept
    assert kept.startswith("[autotune-run-1-0/sglang]\n" + GAP_MARK)
    assert "\n[autotune-run-1-0-1]\n" in kept


def test_one_section_is_a_plain_tail():
    text = "line\n" * 100
    assert tail_by_section(text, 50) == text[-50:]
    assert tail_by_section("short", 50) == "short"


def test_a_crash_names_the_exception_of_the_pod_that_failed_first():
    from app.control.launch.failures import first_exception

    log = "\n".join([
        "[autotune-run-1-0/sglang]",
        "Traceback (most recent call last):",
        '  File "scheduler.py", line 1, in run',
        "AttributeError: 'OwedOutput' object has no attribute 'shape'",
        "[autotune-run-1-0-1]",
        "RuntimeError: [pair.cc:561] Connection closed by peer [10.0.0.1]:45990.",
    ])
    assert first_exception(log) == "AttributeError: 'OwedOutput' object has no attribute 'shape'"
    # A worker's log alone still says something.
    assert first_exception(log.split("[autotune-run-1-0-1]")[1]).startswith("RuntimeError:")
    assert first_exception("all fine\n") == ""


def test_an_engine_refusing_its_arguments_says_which():
    """#127: argparse prints `<prog>: error: <message>` and exits 2, with no
    traceback; that line is the cause, and the class is bad_config."""
    from app.control.launch.failures import classify_failure, first_exception

    log = "\n".join([
        "WARNING 12-08 [argparse_utils.py:441] Found duplicate keys --max-model-len",
        "usage: vllm [-h] [-v]",
        "            {chat,complete,serve,launch,bench,collect-env,run-batch} ...",
        "vllm: error: unrecognized arguments: --tool-call-parser qwen3-coder",
    ])
    assert first_exception(log) == (
        "vllm: error: unrecognized arguments: --tool-call-parser qwen3-coder")
    assert classify_failure(log) == "bad_config"
    sglang = ("launch_server.py: error: argument --attention-backend: invalid choice: "
              "'fa9' (choose from 'triton', 'fa3')")
    assert first_exception("usage: launch_server.py [-h]\n" + sglang) == sglang
    assert classify_failure(sglang) == "bad_config"
    # A log line that merely contains the words is not one.
    assert first_exception("[2026-12-08 10:00:01] request failed: error: timeout\n") == ""
