"""Campaigns and policies switched off (Settings.legacy_campaigns, plan P6):
their routes are not served, the worker leaves an active campaign alone, and
the main flow (a workspace measuring configs as jobs) runs as before."""

from __future__ import annotations

import json
import os
import subprocess
import sys

from sqlalchemy import select

from app.db.models import Campaign, Candidate, Run
from tests.test_workspaces import _ticks, _workspace, stack  # noqa: F401

LEGACY = ("/api/campaigns", "/api/policies", "/api/policy-sessions", "/api/search-spaces",
          "/api/objectives")


def _paths(on: bool) -> list[str]:
    code = ("import json; from app.main import app; "
            "print(json.dumps(sorted(app.openapi()['paths'])))")
    env = {**os.environ, "AUTOTUNE_LEGACY_CAMPAIGNS": "true" if on else "false"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                         check=True, cwd=os.path.dirname(os.path.dirname(__file__)))
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_the_deprecated_routes_are_served_only_while_on():
    on, off = _paths(True), _paths(False)
    for prefix in LEGACY:
        assert any(p.startswith(prefix) for p in on), prefix
        assert not any(p.startswith(prefix) for p in off), prefix
    assert any(p.startswith("/api/v1/workspaces") for p in off)
    assert any(p.startswith("/api/runs") for p in off), "runs stay readable"


async def test_switched_off_the_worker_leaves_campaigns_alone(stack, monkeypatch):  # noqa: F811
    http, sup, factory, configs = stack
    monkeypatch.setattr(sup.settings, "legacy_campaigns", False)
    with factory() as s:
        s.add(Campaign(id=50, owner_id=1, name="old", engine="sglang", image="img:1",
                       model_path="/models/qwen", served_model_name="qwen", status="active",
                       search_space={"grid": {"tp": [2]}}))
        s.commit()
    ws = await _workspace(http, configs)
    wid = ws["id"]
    await http.post(f"/workspaces/{wid}/confirm")
    _ticks(sup, 1)
    token = (await http.post(f"/workspaces/{wid}/agent/token")).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    job = (await http.post(f"/workspaces/{wid}/jobs", json={"config": configs[1]},
                           headers=agent)).json()
    _ticks(sup, 8)
    assert (await http.get(f"/jobs/{job['id']}")).json()["status"] == "done"
    with factory() as s:
        assert not s.scalars(select(Candidate).where(Candidate.campaign_id == 50)).all(), \
            "not planned"
        assert not s.scalars(select(Run).where(Run.campaign_id == 50)).all(), "not scheduled"
    options = (await http.get("http://t/api/auth/options")).json()
    assert "campaigns" in options
