from datetime import UTC, datetime

import pytest

from app.db.models import Run, RunKind
from app.reporting.run_log import _why_no_log


@pytest.mark.parametrize("command", ["", "start-engine"])
def test_missing_engine_log_points_to_the_job_or_campaign(command):
    job = Run(id=12, job_id=38, launch_command=command)
    message = _why_no_log(job)
    assert "job #38" in message and "Events" in message
    assert "campaign" not in message
    historical = _why_no_log(Run(id=13, campaign_id=8, launch_command=command))
    assert "campaign" in historical and "job #" not in historical


def test_cluster_refusal_is_visible_even_if_the_engine_never_launched():
    run = Run(id=12, job_id=38, waiting_since=datetime.now(UTC), launch_command="")
    assert "insufficient GPU" in _why_no_log(run, "The cluster said: insufficient GPU")


def test_endpoint_measurement_points_to_the_actual_engine():
    run = Run(id=12, job_id=38, kind=RunKind.EXTERNAL.value, launch_run_id=7)
    assert "run #7" in _why_no_log(run)
    run.launch_run_id = None
    assert "serving deployment" in _why_no_log(run)
