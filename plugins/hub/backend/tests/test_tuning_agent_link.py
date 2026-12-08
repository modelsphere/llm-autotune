"""The track page's link to TuningAgent's console."""

from tests.test_baseline_tracks_api import stack  # noqa: F401  (the fixture)


async def test_no_console_set_means_no_link(stack, monkeypatch):  # noqa: F811
    http, _factory, user = stack
    monkeypatch.delenv("AUTOTUNE_HUB_TUNING_AGENT_URL", raising=False)
    r = await http.get("/api/baseline-hub/tuning-agent", headers=user)
    assert r.status_code == 200
    assert r.json() == {"url": "", "new_workspace": ""}


async def test_the_console_and_its_new_workspace_form(stack, monkeypatch):  # noqa: F811
    http, _factory, user = stack
    monkeypatch.setenv("AUTOTUNE_HUB_TUNING_AGENT_URL", "http://ta.example:32581/ ")
    r = await http.get("/api/baseline-hub/tuning-agent", headers=user)
    assert r.json() == {
        "url": "http://ta.example:32581",
        "new_workspace": "http://ta.example:32581/new?track={slug}",
    }


async def test_it_needs_a_signed_in_caller(stack):  # noqa: F811
    http, _factory, _user = stack
    r = await http.get("/api/baseline-hub/tuning-agent", headers={"Authorization": ""})
    assert r.status_code == 401
