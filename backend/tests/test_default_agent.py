"""Site defaults are exact, policy-checked choices for new Workspaces only."""

from sqlalchemy import select

from app.db.models import AgentKindRow
from tests.test_arena_core_enablers import env  # noqa: F401

AGENTS = "/api/v1/agents"
DEFAULT = f"{AGENTS}/default"
WORKSPACES = "/api/v1/workspaces"
IMAGE = "registry.test/trusted/runtime@sha256:" + "a" * 64
WINNER = {"kind": "winner", "version": "1"}


async def _register(site, **fields):
    body = {**WINNER, "hosting": "hosted", "contract": "1", **fields}
    if body["hosting"] == "hosted" and "pod" not in body:
        body.setdefault("image", IMAGE)
    response = await site["client"].post(AGENTS, headers=site["admin"], json=body)
    assert response.status_code == 201, response.text


async def _draft(site):
    client = site["client"]
    hosting = await client.put(
        f"{AGENTS}/hosting",
        headers=site["admin"],
        json={"cluster": 1, "api_url": "http://product.test/api/v1"},
    )
    assert hosting.status_code == 200, hosting.text
    target = await client.post(
        "/api/v1/targets",
        headers=site["alice"],
        json={
            "model": {"hf_id": "qwen"},
            "card_type": "H100",
            "benchmark": "bench",
            "objective": "x",
            "model_path": "/models/qwen",
        },
    )
    assert target.status_code == 201, target.text
    return {
        "target": {"id": target.json()["id"]},
        "search": {"start": {"config": site["c1"]}},
        "grant": {"pool": "h100-pool", "hours": 1},
    }


async def test_default_requires_admin_and_complete_parameters(env):  # noqa: F811
    client, admin, user = env["client"], env["admin"], env["alice"]
    await _register(env, params={"depth": {"type": "integer", "required": True, "min": 1}})
    choice = {**WINNER, "params": {"depth": 3}}
    assert (await client.put(DEFAULT, headers=user, json=choice)).status_code == 403
    selected = await client.put(DEFAULT, headers=admin, json=choice)
    assert selected.status_code == 200, selected.text
    assert selected.json() == {"default_agent": choice}
    assert (await client.delete(DEFAULT, headers=user)).status_code == 403
    for invalid in (
        {"kind": "winner"},
        {"version": "1"},
        {**choice, "version": 1},
        {**choice, "image": IMAGE},
        WINNER,
        {**WINNER, "params": None},
        {**WINNER, "params": {"depth": "3"}},
        {**WINNER, "params": {"depth": 0}},
        {**WINNER, "params": {"depth": 3, "extra": True}},
    ):
        response = await client.put(DEFAULT, headers=admin, json=invalid)
        assert response.status_code == 422, (invalid, response.text)
    missing = await client.put(DEFAULT, headers=admin, json={**choice, "version": "99"})
    assert missing.status_code == 404
    catalog = await client.get(f"{AGENTS}?status=active", headers=user)
    assert catalog.json()["default_agent"] == choice
    mine = await client.get(f"{AGENTS}?mine=true", headers=user)
    assert mine.status_code == 200 and "default_agent" not in mine.json()


async def test_default_requires_active_digest_pinned_hosted_version(env):  # noqa: F811
    client, admin = env["client"], env["admin"]
    await _register(env, version="external", hosting="external")
    await _register(env, version="tag", image="registry.test/trusted/runtime:1")
    await _register(env)
    archive = await client.patch(
        f"{AGENTS}/winner/1", headers=admin, json={"status": "archived"}
    )
    assert archive.status_code == 200
    for version in ("external", "tag", "1"):
        response = await client.put(DEFAULT, headers=admin, json={**WINNER, "version": version})
        assert response.status_code == 422, (version, response.text)


async def test_export_identifies_unpinned_helper_without_exposing_its_image(env):  # noqa: F811
    client = env["client"]
    runtime = {
        "name": "runtime",
        "image": IMAGE,
        "env": {"API": "{api}", "WORKSPACE": "{workspace}", "TOKEN": "{token}"},
    }
    helper = {"name": "helper", "image": "registry.test/private/helper:legacy"}
    await _register(env, pod={"containers": [runtime, helper]})
    export = f"{AGENTS}/winner/1/export"
    assert (await client.get(export, headers=env["alice"])).status_code == 404
    response = await client.get(export, headers=env["admin"])
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_agent"
    assert "pod.containers[1].image" in error["message"]
    assert "@sha256" in error["message"]
    assert "registry.test" not in response.text


async def test_default_rechecks_sidecar_policy_at_selection_and_workspace_creation(env):  # noqa: F811
    client, admin = env["client"], env["admin"]
    draft = await _draft(env)
    runtime = {
        "name": "runtime",
        "image": IMAGE,
        "env": {"API": "{api}", "WORKSPACE": "{workspace}", "TOKEN": "{token}"},
    }
    helper = {"name": "helper", "image": "registry.test/other/helper@sha256:" + "b" * 64}
    await _register(env, pod={"containers": [runtime, helper]})
    await _register(env, kind="tuning-agent", hosting="external")
    selected = await client.put(DEFAULT, headers=admin, json=WINNER)
    assert selected.status_code == 200, selected.text
    unknown = await client.post(
        WORKSPACES, headers=env["alice"], json={**draft, "agent": {"params": {"extra": 3}}}
    )
    assert unknown.status_code == 422, unknown.text
    assert "undeclared" in unknown.text
    restricted = await client.put(
        "/api/settings/categories/agent_hosting",
        headers=admin,
        json={"allowed_image_registries": ["registry.test/trusted/"]},
    )
    assert restricted.status_code == 200, restricted.text
    # No silent fallback to tuning-agent if an existing pin becomes ineligible.
    for rejected in (
        await client.put(DEFAULT, headers=admin, json=WINNER),
        await client.post(WORKSPACES, headers=env["alice"], json=draft),
    ):
        assert rejected.status_code == 422, rejected.text
        assert "registry.test/other/helper" in rejected.text


async def test_default_stays_pinned_until_cleared_and_allows_explicit_choices(env):  # noqa: F811
    client, admin, user = env["client"], env["admin"], env["alice"]
    draft = await _draft(env)
    await _register(env, params={"depth": {"default": 2, "max": 8}})
    choice = {**WINNER, "params": {"depth": 7}}
    selected = await client.put(DEFAULT, headers=admin, json=choice)
    assert selected.status_code == 200, selected.text
    await _register(env, version="2", params={"depth": 4})
    await _register(env, kind="tuning-agent", hosting="external")
    await _register(env, kind="tuning-agent", hosting="external", version="2")
    archive = {"status": "archived"}
    version = f"{AGENTS}/winner/1"
    assert (await client.patch(version, headers=admin, json=archive)).status_code == 409

    async def create(expected, **fields):
        response = await client.post(WORKSPACES, headers=user, json={**draft, **fields})
        assert response.status_code == 201, response.text
        body = response.json()
        assert {key: body["agent"][key] for key in expected} == expected
        return body["id"]

    first = await create(choice)
    await create({**WINNER, "params": {"depth": 5}}, agent={"params": {"depth": 5}})
    newer = {**WINNER, "version": "2"}
    await create({**newer, "params": {"depth": 4}}, agent=newer)
    await create(choice)
    cleared = await client.delete(DEFAULT, headers=admin)
    assert cleared.status_code == 200 and cleared.json() == {"default_agent": None}
    catalog = await client.get(AGENTS, headers=user)
    assert catalog.status_code == 200 and "default_agent" not in catalog.json()
    assert (await client.patch(version, headers=admin, json=archive)).status_code == 200
    await create({"kind": "tuning-agent", "version": "2", "params": {}})
    previous = await client.get(f"{WORKSPACES}/{first}", headers=user)
    assert {key: previous.json()["agent"][key] for key in choice} == choice


async def test_import_preserves_automatic_selection_and_fractional_values(env):  # noqa: F811
    client, admin, user = env["client"], env["admin"], env["alice"]
    draft = await _draft(env)
    kind = "tuning-agent"
    await _register(env, kind=kind, params={"ratio": {"type": "number", "default": 1.0}})
    template = (await client.get(f"{AGENTS}/{kind}/1/export", headers=admin)).json()
    assert "exclude_from_auto" not in template
    assert template["params"]["ratio"] == {"type": "number", "default": 1.0}
    # Browser JSON and YAML encoders both turn 1.0 into 1.
    template["params"]["ratio"]["default"] = 1
    template.update(version="2", values={"ratio": 0.5})
    imported = await client.post(f"{AGENTS}/import", headers=admin, json=template)
    assert imported.status_code == 201, imported.text
    assert imported.json()["registered"]["exclude_from_auto"] is True
    choice = imported.json()["agent"]

    async def automatic(version, ratio):
        response = await client.post(WORKSPACES, headers=user, json=draft)
        assert response.status_code == 201, response.text
        agent = response.json()["agent"]
        assert (agent["version"], agent["params"]) == (version, {"ratio": ratio})

    await automatic("1", 1)
    assert (await client.put(DEFAULT, headers=admin, json=choice)).is_success
    invalid = await client.patch(
        f"{AGENTS}/{kind}/2", headers=admin, json={"description": "x" * 1025}
    )
    assert invalid.status_code == 422
    await automatic("2", 0.5)
    assert (await client.delete(DEFAULT, headers=admin)).is_success
    await automatic("1", 1)
    assert (await client.patch(
        f"{AGENTS}/{kind}/1", headers=admin, json={"status": "archived"}
    )).is_success
    assert (await client.post(WORKSPACES, headers=user, json=draft)).status_code == 422
    explicit = await client.post(WORKSPACES, headers=user, json={**draft, "agent": choice})
    assert explicit.status_code == 201, explicit.text


async def test_self_service_cannot_opt_into_automatic_selection(env):  # noqa: F811
    client = env["client"]
    draft = await _draft(env)
    choice = {"kind": "tuning-agent", "version": "user-built"}
    registered = await client.post(
        AGENTS, headers=env["alice"],
        json={**choice, "image": IMAGE, "hosting": "hosted", "contract": "1",
              "exclude_from_auto": False},
    )
    assert registered.status_code == 201 and registered.json()["exclude_from_auto"]
    assert (await client.post(WORKSPACES, headers=env["bob"], json=draft)).status_code == 422
    assert (await client.put(DEFAULT, headers=env["admin"], json=choice)).status_code == 200
    # Account removal sets the FK to NULL. Keep using the scoped LLM proxy.
    with env["factory"].begin() as session:
        row = session.scalars(select(AgentKindRow).filter_by(**choice)).one()
        row.owner_id = None
    for agent in (None, choice):
        response = await client.post(
            WORKSPACES, headers=env["bob"], json={**draft, "agent": agent},
        )
        assert response.status_code == 201, response.text
        assert response.json()["agent"]["llm"]["metered"] is True
        if agent is None:
            assert (await client.delete(DEFAULT, headers=env["admin"])).is_success
