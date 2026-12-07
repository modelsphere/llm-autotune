#!/usr/bin/env python3
"""The smallest agent that meets the agent contract.

It measures the workspace's start config and the configs it is given, keeps
the best feasible one, has it final-checked, and stops. No LLM, no search:
it is the reference for what any agent must do, and the end-to-end check of
the platform's main flow.

The contract's required part, as this agent meets it:
- heartbeat at the workspace's `heartbeat_seconds`, saying what it is doing;
- read the inbox, and on a stop notice end at once;
- measure only with jobs (`POST /workspaces/{id}/jobs`) and declare results;
- survive being killed: every write carries an Idempotency-Key, so a restart
  picks up the jobs it already asked for instead of asking again;
- accept what it does not know (fields, statuses, notices).

Run it with the workspace's token (POST /workspaces/{id}/agent/token):

    AUTOTUNE_API=http://host:port/api/v1 AUTOTUNE_WORKSPACE=12 AUTOTUNE_TOKEN=atk_… \
        python3 agent.py

`agent.params` in the workspace: `{"configs": ["<config id>", …], "repeats": 1}`.
A config may also be a reference the platform resolves, such as the start with
changes: `{"from": "<config id>", "changes": {"--flag": value}}` (`"from": "start"`
names the workspace's start).
`"final_by": "platform"` declares the best and leaves the final check to the
platform, which runs it when the time kept for it begins.
Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

API = os.environ["AUTOTUNE_API"].rstrip("/")
WS = os.environ["AUTOTUNE_WORKSPACE"]
TOKEN = os.environ["AUTOTUNE_TOKEN"]
TERMINAL = {"done", "failed", "cancelled"}


class Stop(Exception):
    """The workspace asked the agent to stop."""


def log(message: str) -> None:
    print(time.strftime("%H:%M:%S"), message, flush=True)


def call(method: str, path: str, body: dict | None = None, key: str | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(5):
        req = urllib.request.Request(API + path, data=data, method=method)
        req.add_header("authorization", f"Bearer {TOKEN}")
        req.add_header("content-type", "application/json")
        if key:
            req.add_header("idempotency-key", key)
        try:
            with urllib.request.urlopen(req, timeout=90) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")
            if exc.code < 500:
                raise RuntimeError(f"{method} {path}: {exc.code} {detail}") from None
        except (urllib.error.URLError, TimeoutError) as exc:
            detail = str(exc)
        log(f"{method} {path} failed ({detail[:200]}); again in {5 * (attempt + 1)} s")
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"{method} {path}: the platform did not answer")


class Agent:
    def __init__(self) -> None:
        self.seen = None
        self.beat_at = 0.0
        self.workspace = call("GET", f"/workspaces/{WS}")
        self.every = max(5, int(self.workspace.get("heartbeat_seconds") or 60) // 2)

    def beat(self, doing: str, *, force: bool = False) -> None:
        """Heartbeat, and read the inbox when it has something."""
        if not force and time.time() - self.beat_at < self.every:
            return
        answer = call("POST", f"/workspaces/{WS}/agent/heartbeat", {"doing": doing})
        self.beat_at = time.time()
        if answer.get("unread"):
            page = call("GET", f"/workspaces/{WS}/agent/inbox"
                        + (f"?after={self.seen}" if self.seen else ""))
            for message in page.get("items", []):
                self.seen = message["id"]
                body = message.get("body") or {}
                if "stop" in body:
                    raise Stop(json.dumps(body["stop"]))
                log(f"notice: {json.dumps(body)[:300]}")
        if answer.get("stop_requested"):
            raise Stop("stop requested")

    def wait(self, doing: str, ready) -> dict:
        while True:
            self.beat(doing)
            found = ready()
            if found is not None:
                return found
            time.sleep(10)

    def measure(self, config, n: int) -> dict:
        name = config if isinstance(config, str) else hashlib.sha256(
            json.dumps(config, sort_keys=True).encode()).hexdigest()[:12]
        job = call("POST", f"/workspaces/{WS}/jobs", {"config": config},
                   key=f"measure-{name}-{n}")
        config = job["config"]["id"]
        log(f"job {job['id']}: config {config} ({job['status']})")

        def done():
            now = call("GET", f"/jobs/{job['id']}")
            return now if now["status"] in TERMINAL else None

        finished = self.wait(f"measuring config {config} with job {job['id']}", done)
        log(f"job {job['id']}: {finished['status']} "
            f"{(finished.get('failure') or {}).get('message', '')}".rstrip())
        return finished

    def platform_final(self, result: dict) -> None:
        """Declare the best; the platform runs its final check when the time
        kept for it begins (or the agent's own declare of final would)."""
        rid = result["id"]
        log(f"declaring config {result['config']['id']} best; the platform runs its final check")
        call("POST", f"/workspaces/{WS}/results/{rid}/declare", {"as": "best"}, key=f"best-{rid}")

        def checked():
            now = call("GET", f"/workspaces/{WS}/results/{rid}")
            status = (now.get("final_check") or {}).get("status")
            return now if status in ("passed", "failed") else None

        outcome = self.wait(f"waiting for the platform's final check of result {rid}", checked)
        log(f"final check: {outcome['final_check']['status']} "
            f"{outcome['final_check'].get('problems') or ''}; declared {outcome.get('declared')}")
        call("POST", f"/workspaces/{WS}/stop", {}, key="agent-done")
        log("done; asked the workspace to stop")

    def run(self) -> None:
        self.wait("waiting for the cards",
                  lambda: (w if (w := call("GET", f"/workspaces/{WS}"))["status"] != "waiting"
                           else None))
        params = (self.workspace.get("agent") or {}).get("params") or {}
        start = self.workspace["search"]["start"]
        given = [({**c, "from": start} if c.get("from") == "start" else c)
                 if isinstance(c, dict) else str(c) for c in params.get("configs", [])]
        configs = [start, *[c for c in given if c != start]]
        for config in configs:
            for n in range(int(params.get("repeats", 1))):
                self.measure(config, n)
        results = call("GET", f"/workspaces/{WS}/results")["items"]
        ranked = sorted(
            (r for r in results if r.get("feasible") and r.get("objective")),
            key=lambda r: (r["objective"].get("gain") or 0.0), reverse=True,
        )
        if params.get("final_by") == "platform" and ranked:
            self.platform_final(ranked[0])
            return
        for result in ranked[:2]:
            log(f"declaring config {result['config']['id']} final "
                f"(gain {result['objective'].get('gain')})")
            call("POST", f"/workspaces/{WS}/results/{result['id']}/declare", {"as": "best"},
                 key=f"best-{result['id']}")
            call("POST", f"/workspaces/{WS}/results/{result['id']}/declare", {"as": "final"},
                 key=f"final-{result['id']}")

            def checked(rid=result["id"]):
                now = call("GET", f"/workspaces/{WS}/results/{rid}")
                status = (now.get("final_check") or {}).get("status")
                return now if status in ("passed", "failed") else None

            outcome = self.wait(f"final check of config {result['config']['id']}", checked)
            log(f"final check: {outcome['final_check']['status']} "
                f"{outcome['final_check'].get('problems') or ''}")
            if outcome["final_check"]["status"] == "passed":
                break
        else:
            log("no result held its final check")
        call("POST", f"/workspaces/{WS}/stop", {}, key="agent-done")
        log("done; asked the workspace to stop")


def main() -> int:
    agent = Agent()
    try:
        agent.run()
    except Stop as exc:
        log(f"stopping: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
