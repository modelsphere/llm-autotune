"""Exercise the shipped stdlib agent, with no real API or credentials."""

import io
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "agents/minimal/agent.py"


@pytest.fixture
def agent(monkeypatch):
    monkeypatch.setenv("AUTOTUNE_API", "https://test.invalid/api/v1")
    monkeypatch.setenv("AUTOTUNE_WORKSPACE", "1")
    monkeypatch.setenv("AUTOTUNE_TOKEN", "fake")
    module = runpy.run_path(str(SCRIPT))["main"].__globals__
    module["time"] = SimpleNamespace(time=lambda: 500, sleep=lambda _: None, strftime=lambda _: "")
    return module


@pytest.mark.parametrize(("direction", "previous", "chosen"), [
    ("maximize", None, ["2"]),
    ("minimize", None, ["1"]),
    ("maximize", "failed", ["1"]),
    ("maximize", "passed", []),
])
def test_wait_for_running_and_verify_the_right_result(agent, direction, previous, chosen):
    states = iter(["ready", "ready", "paused", "waiting", "running"])
    rows = [
        {"id": c, "jobs": [c], "feasible": True, "objective": {"mean": mean, "gain": None}}
        for c, mean in (("1", 0), ("2", 100))
    ]
    if previous:
        rows[1]["final_check"] = {"status": previous, "job": "3", "value": 99}
        rows[1]["declared"] = "final" if previous == "passed" else "best"
    requests = []
    state = None

    def call(method, path, body=None, key=None):
        nonlocal state
        if path == "/workspaces/1":
            state = next(states, "running")
            return {"status": state, "agent": {"params": {"configs": ["2"]}},
                    "search": {"start": "1"}, "target": {"objective": {"direction": direction}}}
        if path.endswith("/heartbeat"):
            return {}
        assert state == "running"
        if path.endswith("/jobs"):
            assert key == f"measure-{body['config']}-0"
            return {"config": {"id": body["config"]}, "id": body["config"], "status": "done"}
        if path.startswith("/jobs/"):
            return {"status": "done"}
        if path.endswith("/results"):
            return {"items": rows}
        if path.endswith("/stop"):
            return {}
        row = rows[int(path.split("/")[4]) - 1]
        if method == "POST":
            row["declared"] = body["as"]
            if body["as"] == "final":
                requests.append(row["id"])
                row["final_check"] = {"status": "passed", "job": "4", "value": 10}
        return row

    agent["call"] = call
    assert agent["main"]() == 0
    assert requests == chosen


def test_lost_final_receipt_reads_the_result_before_retry(agent, monkeypatch):
    requests = []

    def respond(request, timeout):
        requests.append((request.method, request.full_url))
        if len(requests) == 1:
            raise ConnectionResetError()
        return io.BytesIO(b'{"final_check": {"status": "failed", "job": "9"}}')

    monkeypatch.setattr(agent["urllib"].request, "urlopen", respond)
    path = "/workspaces/1/results/3"
    result = agent["call"]("POST", path + "/declare", {"as": "final"})
    assert result["final_check"]["status"] == "failed"
    assert requests == [("POST", agent["API"] + path + "/declare"), ("GET", agent["API"] + path)]
