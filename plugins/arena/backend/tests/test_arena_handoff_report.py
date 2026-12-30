"""Follow one approved config through independent Hub verification and report exports."""

import io
import json
import zipfile

from app.agent import export
from app.api import agent
from app.core.config import get_settings
from autotune_hub.public import find_track

from .test_arena_e2e import stack as stack
from .test_arena_revision_replay import SPRING, TRACK, _finish, _start_shared_track

HUB = f"/api/v1/hub/tracks/{TRACK}"
REPORTS = "/api/agent/v1/reports"


async def _measure(stack, entry, value):
    stack["eval"].next_val = value
    for _ in range(9):
        stack["sup"].tick()
    url = f"{HUB}/entries/{entry}"
    result = (await stack["client"].get(url, headers=stack["alice"])).json()
    assert result["status"] == "measured" and result["objective"]["mean"] == value, result
    return result


async def test_report_exports_the_independent_verification_of_an_approved_config(
    stack, monkeypatch,
):
    c, admin, alice = stack["client"], stack["admin"], stack["alice"]
    monkeypatch.setattr(get_settings(), "agent_api_enabled", True)
    stack["app"].include_router(agent.router, prefix="/api")

    async def board():
        return (await c.get(HUB + "/board", headers=alice)).json()["rows"]

    # Changing the weights path starts batch 1. The batch 0 reference has no Run.
    with stack["factory"].begin() as s:
        find_track(s, TRACK).model_path = "/models/moved"
    submitted = await c.post(HUB + "/entries", headers=admin, json={"config": stack["cfg_base"]})
    assert submitted.status_code == 202, submitted.text
    stack["eval"].gpqa = 0.91
    base = await _measure(stack, submitted.json()["id"], 100)
    reference = next(r for r in await board() if r["entry"] == base["id"])
    assert reference["comparison"]["gain"] is None
    ref_id = int(reference["measurement"])
    confirmed = await c.post(HUB + "/reference", headers=admin, json={
        "measurement_id": ref_id, "quality_metrics": [],
    })
    assert confirmed.is_success, confirmed.text

    # Search, independent Arena final and Hub verification deliberately disagree.
    stack["eval"].gpqa = 0.65
    _, running = await _start_shared_track(stack)
    final = await _finish(stack, running, 120, 200)
    assert final.normalized_score == 1.2 and str(final.final_config_id) == stack["cfg_tuned"]
    approve = SPRING + f"/runs/{final.id}/approve-handoff"
    receipt = await c.post(approve, headers=admin)
    assert receipt.is_success, receipt.text
    assert (await c.post(approve, headers=admin)).status_code == 409
    entry = await _measure(stack, receipt.json()["outcome"]["entry"], 110)
    assert entry["config"]["id"] == stack["cfg_tuned"]
    assert int(entry["job"]) != final.final_job_id
    (row,) = [r for r in await board() if r["config"] == stack["cfg_tuned"]]
    assert row["entry"] == entry["id"] and row["workspace"]["id"] == str(final.workspace_id)
    assert row["comparison"]["measurement_id"] == ref_id and row["comparison"]["reference"] == 100

    result = await c.post(REPORTS, headers=admin, json={
        "title": "Hub verification", "markdown": "# Verification\n\n```table\ntype: summary\n```\n",
        "baseline_run_id": int(base["run"]), "attempt_run_ids": [int(entry["run"])],
    })
    assert result.status_code == 201, result.text
    doc = result.json()["comparison"]
    assert doc["comparable"] and doc["baseline"]["run_id"] == int(base["run"])
    (attempt,) = doc["attempts"]
    origin = attempt["launch"]["origin"]["extensions"]["track_evaluation"]
    assert origin["config_id"] == final.final_config_id
    assert row["measurement_batch"] == origin["measurement_batch"] == 1
    assert reference["measurement_batch"] == 1
    assert origin["measurement_id"] == int(row["measurement"])
    assert origin["tuning_revision"] == final.pinned_revision_id
    assert origin["scoring_revision"] == row["scoring_revision"] == final.scoring_revision_id
    assert origin["reference_measurement_id"] == ref_id
    assert attempt["results"]["headline"]["ranking_value"] == row["objective"] == 110
    assert attempt["deltas"]["comparison"]["gain"] == row["comparison"]["gain"] == 0.1

    # Current evidence no longer qualifies. Readers must still get the saved comparison.
    with stack["factory"].begin() as s:
        find_track(s, TRACK).quality_floors = {"gpqa": 0.8}
    updated = next(r for r in await board() if r["entry"] == entry["id"])
    assert updated["judgement"]["status"] == "unqualified"
    live = await c.get("/api/agent/v1/comparison", headers=alice, params={
        "baseline": base["run"], "attempts": entry["run"],
    })
    assert updated["comparison"]["gain"] is None
    assert live.json()["attempts"][0]["deltas"]["comparison"]["gain"] is None
    url = f"{REPORTS}/{result.json()['id']}"
    assert (await c.get(url, headers=alice)).json()["comparison"] == doc
    source = await c.get(url + "/bundle.zip", headers=alice)
    assert source.status_code == 200
    html = await c.get(url + "/export.html", headers=alice)
    with zipfile.ZipFile(io.BytesIO(source.content)) as bundle:
        root = bundle.namelist()[0].split("/")[0]
        assert json.loads(bundle.read(root + "/comparison.json")) == doc
        if not export.RENDERER.is_file():
            assert html.status_code == 503 and root + "/report.html" not in bundle.namelist()
            return
        assert html.status_code == 200 and bundle.read(root + "/report.html") == html.content
        payload = html.text.split('id="autotune-report-data">', 1)[1].split("</script>", 1)[0]
        assert json.loads(payload)["reports"][0]["comparison"] == doc
