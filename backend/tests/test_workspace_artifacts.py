"""Workspace artifacts: agent upload, listing, ETag/304, compression, and guardrails."""

from __future__ import annotations

import hashlib

import pytest

from app.workspaces import artifacts
from app.workspaces.core import WorkspaceRefused
from tests.test_workspace_thread import _running
from tests.test_workspaces import stack  # noqa: F401


async def test_agent_publishes_lists_and_reads_artifacts(stack):  # noqa: F811
    http, sup, _, configs = stack
    wid, agent = await _running(http, sup, configs)
    base = f"/workspaces/{wid}/artifacts"

    # Empty initially.
    assert (await http.get(base)).json() == {"items": []}
    assert (await http.get(f"{base}/notebook.md")).status_code == 404

    # Humans cannot upload; only the workspace's agent token can.
    denied = await http.put(f"{base}/notebook.md", content=b"# hi",
                            headers={"Content-Type": "text/markdown"})
    assert denied.status_code == 403

    # Upload markdown + large HTML (triggers transparent gzip compression).
    md = b"# Notebook\n\nTried tp=2.\n"
    r1 = await http.put(f"{base}/notebook.md", content=md,
                        headers={**agent, "Content-Type": "text/markdown"})
    assert r1.status_code == 200, r1.text
    meta1 = r1.json()
    assert meta1["name"] == "notebook.md"
    assert meta1["content_type"] == "text/markdown; charset=utf-8"
    assert meta1["size"] == len(md)
    assert len(meta1["sha256"]) == 64

    big_html = (
        "<!doctype html><html><body>" + ("<p>hello turn</p>" * 600) + "</body></html>"
    ).encode()
    r2 = await http.put(f"{base}/transcript.html", content=big_html,
                        headers={**agent, "Content-Type": "text/html"})
    assert r2.status_code == 200, r2.text
    meta2 = r2.json()
    assert meta2["size"] == len(big_html)

    # Listing returns sorted metadata without blobs.
    listed = (await http.get(base)).json()["items"]
    assert [i["name"] for i in listed] == ["notebook.md", "transcript.html"]

    # Reading HTML returns exact uncompressed bytes, ETag, and sandbox CSP.
    got = await http.get(f"{base}/transcript.html")
    assert got.status_code == 200
    assert got.content == big_html
    assert got.headers["etag"] == f'"{meta2["sha256"]}"'
    assert got.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in got.headers["content-security-policy"]

    # Conditional GET returns 304 when unchanged.
    not_mod = await http.get(f"{base}/transcript.html",
                             headers={"If-None-Match": got.headers["etag"]})
    assert not_mod.status_code == 304

    # Overwriting updates content and ETag.
    md2 = b"# Notebook\n\nTried tp=4.\n"
    r3 = await http.put(f"{base}/notebook.md", content=md2,
                        headers={**agent, "Content-Type": "text/markdown"})
    assert r3.status_code == 200
    assert r3.json()["sha256"] != meta1["sha256"]
    assert (await http.get(f"{base}/notebook.md")).content == md2


async def test_artifact_guardrails_reject_bad_names_types_and_sizes(stack, monkeypatch):  # noqa: F811
    http, sup, _, configs = stack
    wid, agent = await _running(http, sup, configs)
    base = f"/workspaces/{wid}/artifacts"

    # Bad names (both direct validator check and encoded over HTTP).
    for bad in ("..secret", "a/../b", "bad name.txt", "sub//file.txt", "/abs.txt"):
        with pytest.raises(WorkspaceRefused):
            artifacts.validate_name(bad)
    for bad in ("..secret", "a/%2e%2e/b", "bad%20name.txt", "sub//file.txt"):
        r = await http.put(f"{base}/{bad}", content=b"x",
                           headers={**agent, "Content-Type": "text/plain"})
        assert r.status_code in (400, 404, 422), f"{bad} -> {r.status_code}"

    # Unsupported media type.
    r_ct = await http.put(f"{base}/x.bin", content=b"x",
                          headers={**agent, "Content-Type": "application/x-executable"})
    assert r_ct.status_code == 415

    # Per-artifact size limit.
    monkeypatch.setattr(artifacts, "MAX_ARTIFACT_BYTES", 100)
    r_big = await http.put(f"{base}/big.txt", content=b"a" * 101,
                           headers={**agent, "Content-Type": "text/plain"})
    assert r_big.status_code == 413

    # Total workspace quota.
    monkeypatch.setattr(artifacts, "MAX_ARTIFACT_BYTES", 100)
    monkeypatch.setattr(artifacts, "MAX_WORKSPACE_ARTIFACT_BYTES", 150)
    assert (await http.put(f"{base}/a.txt", content=b"a" * 100,
                           headers={**agent, "Content-Type": "text/plain"})).status_code == 200
    r_quota = await http.put(f"{base}/b.txt", content=b"b" * 60,
                             headers={**agent, "Content-Type": "text/plain"})
    assert r_quota.status_code == 413
    # Replacing a.txt with 90 bytes stays within quota.
    assert (await http.put(f"{base}/a.txt", content=b"a" * 90,
                           headers={**agent, "Content-Type": "text/plain"})).status_code == 200


async def test_chunked_upload_stops_at_the_limit_and_preserves_the_file(
    stack, monkeypatch  # noqa: F811
):
    http, sup, _, configs = stack
    wid, agent = await _running(http, sup, configs)
    path = f"/workspaces/{wid}/artifacts/plot.png"
    headers = {**agent, "Content-Type": "image/png"}
    png = b"\x89PNG\r\n\x1a\n\x00\xff"
    monkeypatch.setattr(artifacts, "MAX_ARTIFACT_BYTES", len(png))
    saved = await http.put(path, content=png, headers=headers)
    assert saved.json()["sha256"] == hashlib.sha256(png).hexdigest()

    async def chunks():
        yield png
        yield b"x"
        pytest.fail("request consumed data beyond the limit")

    rejected = await http.put(path, content=chunks(), headers=headers)
    assert rejected.status_code == 413
    assert (await http.get(path)).content == png
