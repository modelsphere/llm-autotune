"""Recipe rules: what a Hub recipe may not say, checked on every recipe entry
and on every variant a catalog export would write, edited by an admin."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from autotune_hub.recipe_rules import (
    SEED,
    Rule,
    RuleError,
    catalog_export_check,
    check_rule,
    evaluate,
)
from tests.db import create_all
from tests.test_baseline_tracks_api import IMAGE, _open_track, stack  # noqa: F401
from tests.test_entry_recipes import BASE, _variant

RULES = "/api/baseline-hub/recipe-rules"


def test_every_seeded_rule_could_be_saved_as_written():
    for rule in SEED:
        assert check_rule(rule) is rule


def test_a_rule_matches_the_value_as_the_chart_reads_it_and_only_on_its_shapes():
    rules = [
        Rule(name="hn", path="hostNetwork", value=True, topologies=("single-node",),
             reason="no host network"),
        Rule(name="cmd", path="commandOverride", match="present", severity="warn",
             reason="scripted"),
        Rule(name="off", path="foo", value=1, enabled=False, reason="switched off"),
    ]
    found = evaluate(rules, {"hostNetwork": "True", "foo": 1}, "single-node")
    assert found.blocked == ["hostNetwork: True — no host network (rule hn)"]
    assert found.warned == []
    # A leader/worker group keeps its host network: the rule names single-node.
    assert evaluate(rules, {"hostNetwork": True}, "lws").blocked == []
    assert evaluate(rules, {"hostNetwork": False}, "single-node").blocked == []
    warned = evaluate(rules, {"commandOverride": "vllm serve"}, "single-node").warned
    assert warned == ["commandOverride: vllm serve — scripted (rule cmd)"]
    # Nested paths, and a value that is not there or is a whole section.
    deep = [Rule(name="p", path="securityContext.privileged", value=True, reason="r")]
    assert evaluate(deep, {"securityContext": {"privileged": True}}, "pd").blocked
    assert not evaluate(deep, {"securityContext": {}}, "pd").blocked
    assert not evaluate(deep, {"securityContext": True}, "pd").blocked


@pytest.mark.parametrize("rule, says", [
    (Rule(name="Bad Name", path="x", value=1, reason="r"), "lowercase"),
    (Rule(name="r", path="values..x", value=1, reason="r"), "dotted"),
    (Rule(name="r", path="x", reason="r"), "one value"),
    (Rule(name="r", path="x", value=1, topologies=("multi",), reason="r"), "topology multi"),
    (Rule(name="r", path="x", value=1, reason="  "), "needs a reason"),
])
def test_a_rule_that_cannot_work_is_refused(rule, says):
    with pytest.raises(RuleError, match=says):
        check_rule(rule)


def test_the_export_check_names_each_variant_it_stops():
    engine = create_engine("sqlite://")
    create_all(engine)
    with Session(engine) as session:
        found = catalog_export_check(session, [
            {"id": "vllm-tp2-optimized", "requires": {"topology": "single-node"},
             "values": {"hostNetwork": True, "dnsPolicy": "ClusterFirstWithHostNet",
                        "hangWatcher": {"enabled": False}}},
            {"id": "vllm-tp8-pp2", "requires": {"topology": "lws"},
             "values": {"hostNetwork": True, "dnsPolicy": "ClusterFirstWithHostNet"}},
        ])
    assert [e.split(" — ")[0] for e in found.errors] == [
        "vllm-tp2-optimized: dnsPolicy: ClusterFirstWithHostNet",
        "vllm-tp2-optimized: hostNetwork: true",
    ]
    assert found.warnings == [
        "vllm-tp2-optimized: hangWatcher.enabled: false — the hang watcher is off, so a "
        "hung engine is only caught by its own liveness probe. Fine where its image cannot "
        "be pulled; otherwise leave it on (rule hang-watcher-off)"
    ]


async def test_a_recipe_entry_that_breaks_a_blocking_rule_is_refused(stack):  # noqa: F811
    http, _, _ = stack
    await _open_track(http)
    r = await http.post(BASE, json={
        "name": "host net", "image": IMAGE,
        "recipe_text": _variant(hostNetwork=True, dnsPolicy="ClusterFirstWithHostNet",
                                securityContext={"privileged": True}),
    })
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail.startswith("recipe: ")
    for rule in ("host-network-single-node", "host-net-dns-single-node",
                 "privileged-single-node"):
        assert f"(rule {rule})" in detail

    # Its preflight says the same, and stops there.
    pre = (await http.post("/api/baseline-hub/tracks/qwen-a100/preflight", json={
        "name": "host net", "image": IMAGE, "recipe_text": _variant(hostNetwork=True),
    })).json()
    assert pre["ok"] is False
    assert "(rule host-network-single-node)" in pre["steps"][0]["detail"]


async def test_a_warning_rule_lets_the_entry_in_and_says_why(stack):  # noqa: F811
    http, _, _ = stack
    await _open_track(http)
    r = await http.post(BASE, json={"name": "no watcher", "image": IMAGE,
                                    "recipe_text": _variant(hangWatcher={"enabled": False})})
    assert r.status_code == 201, r.text
    assert [w.split(" — ")[0] for w in r.json()["warnings"]] == ["hangWatcher.enabled: false"]

    # A new version is checked again: one that turns on the host network is
    # refused, the warning still holds for one that does not.
    url = f"/api/baseline-hub/submissions/{r.json()['id']}/resubmit"
    refused = await http.post(url, json={"image": IMAGE,
                                         "recipe_text": _variant(hostNetwork=True)})
    assert refused.status_code == 422 and "host-network-single-node" in refused.text
    again = await http.post(url, json={"name": "v2"})
    assert again.status_code == 200 and again.json()["warnings"]


async def test_an_admin_edits_the_rules_and_the_next_entry_meets_them(stack):  # noqa: F811
    http, _, as_user = stack
    await _open_track(http)
    listed = (await http.get(RULES, headers=as_user)).json()
    assert {r["name"] for r in listed} == {r.name for r in SEED}

    rule = {"path": "model.hostPathType", "value": "Directory", "severity": "block",
            "reason": "name the mount type in the site, not the recipe"}
    denied = await http.put(f"{RULES}/host-path-type", json=rule, headers=as_user)
    assert denied.status_code == 403
    saved = await http.put(f"{RULES}/host-path-type", json=rule)
    assert saved.status_code == 200, saved.text
    assert saved.json()["topologies"] == [] and saved.json()["updated_by"]

    r = await http.post(BASE, json={"name": "x", "image": IMAGE, "recipe_text": _variant()})
    assert r.status_code == 422 and "(rule host-path-type)" in r.json()["detail"]

    off = await http.put(f"{RULES}/host-path-type", json={**rule, "enabled": False})
    assert off.json()["enabled"] is False
    r = await http.post(BASE, json={"name": "x", "image": IMAGE, "recipe_text": _variant()})
    assert r.status_code == 201, r.text

    bad = await http.put(f"{RULES}/broken", json={**rule, "value": None})
    assert bad.status_code == 422 and "one value" in bad.json()["detail"]
    assert (await http.delete(f"{RULES}/host-path-type", headers=as_user)).status_code == 403
    assert (await http.delete(f"{RULES}/host-path-type")).status_code == 204
    assert (await http.delete(f"{RULES}/host-path-type")).status_code == 404
