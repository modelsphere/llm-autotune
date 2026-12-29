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
- recover search jobs by Idempotency-Key and check the recorded final
  status before asking for another verification from the same budget;
- accept what it does not know (fields, statuses, notices).

Run it with the workspace's token (POST /workspaces/{id}/agent/token):

    # Supply AUTOTUNE_TOKEN via your secret store.
    AUTOTUNE_API=https://host/api/v1 AUTOTUNE_WORKSPACE=12 \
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
import http.client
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
        if attempt and body == {"as": "final"}:
            # A response may have been lost even after a failed check. A new
            # declaration then starts another job, regardless of request key.
            result = call("GET", path.removesuffix("/declare"))
            if result.get("final_check"):
                return result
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
        except (OSError, http.client.HTTPException, json.JSONDecodeError) as exc:
            detail = str(exc)
        log(f"{method} {path} failed ({detail[:200]}); again in {5 * (attempt + 1)} s")
        time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"{method} {path}: the platform did not answer")


class Agent:
    def __init__(self) -> None:
        self.seen = None
        self.interrupted: set[str] = set()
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
                if "pause" in body:
                    self.interrupted.update(body["pause"].get("cancelled_jobs", []))
                log(f"notice: {json.dumps(body)[:300]}")
        if answer.get("stop_requested"):
            raise Stop("stop requested")

    def wait(self, doing: str, ready) -> dict:
        while True:
            self.beat(doing)
            found = ready()
            if found is not None:
                return found
            time.sleep(min(10, self.every))

    def running(self) -> dict:
        def allocated():
            current = call("GET", f"/workspaces/{WS}")
            if current["status"] in ("stopping", "stopped"):
                raise Stop(current["status"])
            return current if current["status"] == "running" else None

        return self.wait("waiting for confirmation and allocation", allocated)

    def measure(self, config, n: int) -> str:
        name = config if isinstance(config, str) else hashlib.sha256(
            json.dumps(config, sort_keys=True).encode()).hexdigest()[:12]
        key = f"measure-{name}-{n}"
        while True:
            self.running()
            job = call("POST", f"/workspaces/{WS}/jobs", {"config": config}, key=key)
            jid = job["id"]
            log(f"job {jid}: config {job['config']['id']} ({job['status']})")

            def done(job_id=jid):
                now = call("GET", f"/jobs/{job_id}")
                return now if now["status"] in TERMINAL else None

            finished = self.wait(f"measuring with job {jid}", done)
            log(f"job {jid}: {finished['status']} "
                f"{(finished.get('failure') or {}).get('message', '')}".rstrip())
            if finished["status"] == "cancelled":
                self.beat("checking for a pause", force=True)
                if jid in self.interrupted:
                    key = f"resume-{jid}"
                    continue
            return jid

    def verify(self, result: dict, *, platform: bool) -> bool:
        rid = result["id"]
        path = f"/workspaces/{WS}/results/{rid}"

        def checked():
            current = call("GET", path)
            if not current.get("final_check"):
                if current.get("declared") != "best":
                    current = call("POST", path + "/declare", {"as": "best"})
                if not platform and not current.get("final_check"):
                    # A pause clears the interrupted check. Wait for a fresh allocation.
                    self.running()
                    current = call("POST", path + "/declare", {"as": "final"})
            status = (current.get("final_check") or {}).get("status")
            return current if status in ("passed", "failed") else None

        outcome = self.wait(f"final check of result {rid}", checked)
        check = outcome["final_check"]
        if check["status"] == "passed" and outcome.get("declared") == "final":
            log(f"verified result {rid}: job {check['job']}, value {check.get('value')}")
            return True
        log(f"result {rid} unverified: {check['status']} {check.get('problems') or ''}")
        return False

    def run(self) -> None:
        self.workspace = self.running()
        params = (self.workspace.get("agent") or {}).get("params") or {}
        start = self.workspace["search"]["start"]
        given = [({**c, "from": start} if c.get("from") == "start" else c)
                 if isinstance(c, dict) else str(c) for c in params.get("configs", [])]
        configs = [start, *[c for c in given if c != start]]
        jobs = {self.measure(config, n) for config in configs
                for n in range(int(params.get("repeats", 1)))}
        self.running()
        results = call("GET", f"/workspaces/{WS}/results")["items"]
        # Gain may be undefined if the start scored zero or failed its gates.
        direction = self.workspace["target"]["objective"]["direction"]
        ranked = sorted(
            (r for r in results if r.get("feasible") and r.get("objective")
             and jobs.intersection(r["jobs"])),
            key=lambda r: r["objective"]["mean"], reverse=direction == "maximize",
        )
        platform = params.get("final_by") == "platform"
        for result in ranked[:1 if platform else 2]:
            if self.verify(result, platform=platform):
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
