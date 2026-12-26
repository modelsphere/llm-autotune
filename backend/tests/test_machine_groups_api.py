"""Node groups: the multi-node resource, and the contract that it is a topology
rather than a reservation.

The behaviour worth protecting is as much about what these endpoints do NOT do:
forming a group leaves every member an ordinary machine in the single-node
fleet, an unleased member is a blocker rather than a refusal, and dissolving a
group never touches the machines.
"""

from itertools import count

import httpx
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.auth import create_token
from app.db.base import Base, get_async_session
from app.db.models import (
    Campaign,
    Cluster,
    Pool,
    User,
)
from app.main import app

_counter = count()


@pytest_asyncio.fixture
async def client(monkeypatch):
    name = f"mg_{next(_counter)}"
    db = f"sqlite+aiosqlite:///file:{name}?mode=memory&cache=shared&uri=true"
    engine = create_async_engine(db)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _session():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_async_session] = _session
    async with factory() as session:
        session.add(Cluster(id=1, name="lab", driver="ssh_docker"))
        session.add(Pool(id=1, cluster_id=1, name="lab", gpu_type="H100"))
        session.add(Pool(id=2, cluster_id=1, name="other", gpu_type="A100"))
        session.add(User(id=1, username="admin", password_hash="x", role="admin"))
        await session.commit()
        token = create_token(await session.get(User, 1))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        http.headers["Authorization"] = f"Bearer {token}"
        http.factory = factory
        yield http

    app.dependency_overrides.clear()
    await engine.dispose()


async def _node(client, name="node-1", *, pool_id=1, lease=True, **over):
    response = await client.post("/api/v1/nodes", json={
        "pool_id": pool_id, "name": name, "host": "10.0.0.1", "gpu_count": 8,
        "lease": lease, **over,
    })
    assert response.status_code == 201, response.text
    return response.json()


async def _group(client, members=("node-1", "node-2"), **settings):
    groups = [{"name": "pair", "nodes": list(members)}] if members else []
    return await client.patch("/api/v1/pools/lab", json={"gang_groups": groups, **settings})


async def _pair(client, *, lease=True):
    await _node(client)
    await _node(client, "node-2", lease=lease)
    response = await _group(client)
    assert response.status_code == 200, response.text
    return response.json()["gangs"][0]


async def test_members_keep_the_given_rank_order_and_index_zero_is_master(client):
    await _node(client, "node-2")
    await _node(client)
    group = (await _group(client)).json()["gangs"][0]
    assert group["node_ids"] == [2, 1]
    assert [m["rank"] for m in group["members"]] == [0, 1]
    assert [m["is_master"] for m in group["members"]] == [True, False]
    assert group["size"] == 2


async def test_an_unregistered_member_is_refused(client):
    await _node(client)
    resp = await _group(client, ("node-1", "ghost"))
    assert resp.status_code == 422 and "ghost" in resp.text


async def test_a_node_has_one_rank_so_duplicates_are_refused(client):
    await _node(client)
    resp = await _group(client, ("node-1", "node-1"))
    assert resp.status_code == 422 and "duplicate" in resp.text


async def test_a_pin_cannot_override_explicit_topology(client):
    await _pair(client)
    await _node(client, "node-3")
    await _group(client, gang_mode="explicit")
    response = await client.post("/api/v1/pools/lab/preflight", json={
        "nodes": ["node-1", "node-3"], "nodes_count": 2,
    })
    assert response.status_code == 200 and not response.json()["ok"]


async def test_a_group_must_be_one_card_type_and_count(client):
    await _node(client)
    await _node(client, "node-2", pool_id=2)
    resp = await _group(client)
    assert resp.status_code == 422 and "not in this pool" in resp.text
    await _node(client, "node-3", gpu_count=4)
    resp = await _group(client, ("node-1", "node-3"))
    assert resp.status_code == 422 and "equal per-node" in resp.text


async def test_an_unleased_member_is_a_blocker_not_a_refusal(client):
    group = await _pair(client, lease=False)
    assert not group["deployable"] and "node-2 is not leased" in group["blockers"]


async def test_a_leased_handed_over_pair_is_deployable(client):
    group = await _pair(client)
    assert group["deployable"] and not group["blockers"]


async def test_forming_a_group_leaves_the_nodes_schedulable(client):
    await _pair(client)
    check = await client.post("/api/v1/pools/lab/preflight", json={
        "nodes": ["node-1", "node-2"], "cards_per_node": 2,
    })
    assert [item["node_ids"] for item in check.json()["choices"]] == [[1], [2]]
    assert check.json()["total_cards"] == 2
    assert all(
        n["state"] == "available" for n in (await client.get("/api/v1/nodes")).json()["items"]
    )


async def test_deleting_a_group_never_touches_the_nodes(client):
    before = await _pair(client)
    body = (await _group(client, ())).json()
    assert body["gangs"] == []
    assert [n["id"] for n in body["nodes"]] == before["node_ids"]
    assert all(n["ready"] for n in body["nodes"])


async def _campaign_across(factory, status: str) -> None:
    async with factory() as session:
        session.add(
            Campaign(
                owner_id=1,
                name="c",
                engine="sglang",
                image="i",
                model_path="/m",
                served_model_name="m",
                search_space={},
                node_group="pair",
                status=status,
            )
        )
        await session.commit()


async def test_deleting_is_refused_while_a_campaign_deploys_across_it(client):
    await _pair(client)
    await _campaign_across(client.factory, "active")
    resp = await _group(client, ())
    assert resp.status_code == 409 and "campaign" in resp.text


async def test_deleting_is_allowed_while_only_a_frozen_campaign_names_it(client):
    await _pair(client)
    await _campaign_across(client.factory, "paused")
    assert (await _group(client, ())).json()["gangs"] == []


async def test_replacing_members_re_ranks_the_set(client):
    await _pair(client)
    await _node(client, "node-3")
    new = (await _group(client, ("node-3", "node-1"))).json()
    assert new["gangs"][0]["node_ids"] == [3, 1]
    assert len(new["nodes"]) == 3


async def test_notes_and_network_settings_round_trip(client):
    await _pair(client)
    body = (await _group(client, nccl_env={"NCCL_SOCKET_IFNAME": "ib0"},
                         dist_port=29500, description="rack 4")).json()
    assert body["nccl_env"] == {"NCCL_SOCKET_IFNAME": "ib0"}
    assert body["dist_port"] == 29500 and body["description"] == "rack 4"


async def test_data_host_round_trips_and_defaults_to_host(client):
    plain = await _node(client)
    assert plain["data_host"] == "" and plain["nccl_ifname"] == ""
    rail = await _node(client, "node-2", data_host="192.168.9.1", nccl_ifname="ib0")
    assert rail["data_host"] == "192.168.9.1" and rail["nccl_ifname"] == "ib0"


async def test_a_group_reports_each_members_interior_address(client):
    await _node(client, data_host="192.168.9.1")
    await _node(client, "node-2", host="10.0.0.2")
    members = (await _group(client)).json()["gangs"][0]["members"]
    assert [n["data_host"] for n in members] == ["192.168.9.1", "10.0.0.2"]



class _ProbeResult:
    def __init__(self, stdout: str, returncode: int = 0, stderr: str = ""):
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr


async def test_group_preflight_probes_every_member_and_the_interior_link(client, monkeypatch):
    """The whole point of the group preflight: a per-machine view cannot see
    that two individually-healthy boxes cannot reach each other."""
    await _node(client, "node-1", host="10.0.0.1", data_host="192.168.9.1")
    await _node(client, "node-2", host="10.0.0.2")
    assert (await _group(client)).status_code == 200

    scripts: dict[str, str] = {}

    class _Driver:
        def _ssh(self, machine, script, timeout=45):
            scripts[machine.name] = script
            out = "ssh ok\nports 22 80\nportholder\nkube no\ngpus 8\nib 2\n"
            if "ping -c1 -W2" in script:
                out += "peer ok 192.168.9.1\n"
            return _ProbeResult(out)

    monkeypatch.setattr("app.control.pools.get_driver", lambda name, **kw: _Driver())
    resp = await client.post(
        "/api/v1/pools/lab/preflight", json={"gang_name": "pair", "nodes_count": 2}
    )
    assert resp.status_code == 200
    body = resp.json()
    assert {row["node"] for row in body["nodes"]} == {"node-1", "node-2"}
    assert body["ok"] is True
    # Every member is probed, and the worker is told to reach the MASTER's
    # interior address — the master is not asked to ping itself.
    assert "ping -c1 -W2 192.168.9.1" in scripts["node-2"]
    assert "ping -c1 -W2" not in scripts["node-1"]
    for row in body["nodes"]:
        parity = next(c for c in row["checks"] if c["key"] == "homogeneity")
        assert parity["status"] == "pass"


async def test_group_preflight_without_an_image_does_not_claim_it_is_missing(client, monkeypatch):
    """A fabric-only check must not report "image absent" on every member —
    the image was never given, so that check was never asked."""
    await _node(client, "node-1")
    await _node(client, "node-2")
    assert (await _group(client)).status_code == 200

    class _Driver:
        def _ssh(self, machine, script, timeout=45):
            assert "docker image inspect" not in script
            return _ProbeResult("ssh ok\nports 22\nportholder\nkube no\ngpus 8\nib 2\n")

    monkeypatch.setattr("app.control.pools.get_driver", lambda name, **kw: _Driver())
    resp = await client.post(
        "/api/v1/pools/lab/preflight", json={"gang_name": "pair", "nodes_count": 2}
    )
    assert resp.status_code == 200
    keys = {c["key"] for row in resp.json()["nodes"] for c in row["checks"]}
    assert "image" not in keys
