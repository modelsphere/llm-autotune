"""Hand-off as a pull request to the model catalog (plan P5).

    {"pull_request": {"model": "<catalog name>", "variant": "<id>"?, "hf": "…"?,
                      "include": ["baseline", "optimized"]?, "baseline_variant": "<id>"?,
                      "published_baseline": "<id>"?, "base": "master"?}}

The catalog (github.com/modelsphere/model-catalog, or the repository set in
Settings as `catalog_repo`) keeps one directory per model, `models/<name>/`,
with `metadata.yaml` and one `<variant id>.yaml` per variant. The files are
the catalog export's (app/control/catalog_export), the same the catalog
hand-off previews: the optimized variant, the start as its baseline, and
metadata.yaml with the tuning result and the variants' origins, versions
raised against what the catalog publishes now.

`prepare` is the dry run: it reads each file as it is on the base branch
(raw, no token: the repository is public) and shows the diff, the branch, the
title and the body. Nothing is written. `publish` makes the branch, commits
the files through GitHub's contents API and opens the pull request, with the
token set in Settings as `catalog_repo_token`.
"""

from __future__ import annotations

import base64
import difflib
import hashlib
import re
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import platform_settings

TIMEOUT = 30.0
GITHUB_API = "https://api.github.com"
RAW = "https://raw.githubusercontent.com"
# What a pull request carries: the files a reviewer merges, not the export's
# own validation notes.
_KINDS = ("variant", "metadata", "report")


def index_of(repo: str) -> str:
    """The index the repository's site publishes (GitHub Pages): what it
    holds at the base branch's head, with the commit it was built from."""
    owner, name = repo.split("/", 1)
    return f"https://{owner}.github.io/{name}/index-v2.json"


def _transport():
    """Tests swap in a fake GitHub here."""
    return None


async def _repo(db: AsyncSession) -> tuple[str, str]:
    resolved = await platform_settings.resolve(db)
    return resolved.catalog_repo, resolved.catalog_repo_token


async def _source(db: AsyncSession, client: httpx.AsyncClient, repo: str,
                  base: str) -> tuple[str, str]:
    """Where the base branch's files are read: the catalog index the export
    reads (its raw files at the commit it was built from) when it is this
    repository's on its default branch, so the diff is against what the
    export compared with; else the repository's raw files."""
    url = index_of(repo)
    if base == "master":
        try:
            index = (await client.get(url, follow_redirects=True)).json()
        except (httpx.HTTPError, ValueError):
            index = {}
        if str(index.get("repo") or "").rstrip("/").endswith(repo) and index.get("raw"):
            return str(index["raw"]).rstrip("/"), str(index.get("commit") or base)
    return f"{RAW}/{repo}", base


async def _current(client: httpx.AsyncClient, raw: str, ref: str, path: str) -> str | None:
    r = await client.get(f"{raw}/{quote(ref)}/{quote(path)}", follow_redirects=True)
    if r.status_code == 404:
        return None
    if r.status_code >= 400:
        raise ValueError(f"could not read {path} at {ref}: {r.status_code}")
    return r.text


def _title(model: str, variants: list[dict[str, Any]]) -> str:
    changed = [f"{v['id']}@{v['version']}" for v in variants if v.get("status") != "unchanged"]
    return f"autotune: {model} {', '.join(changed) or 'metadata'}"


def _body(model: str, variants: list[dict[str, Any]], evidence: dict[str, Any],
          details: list[str]) -> str:
    lines = [f"Variants of `{model}` measured by LLM AutoTune.", "",
             "| Variant | Version | Role | Status |", "| --- | --- | --- | --- |"]
    lines += [f"| {v['id']} | {v['version']} | {v.get('role', '')} | {v.get('status', '')} |"
              for v in variants]
    ws = evidence.get("workspace") or {}
    if ws:
        lines += ["", f"Evidence: workspace {ws.get('id')}, result {ws.get('result')} "
                  "(its final check held)."]
    elif evidence.get("job"):
        lines += ["", f"Evidence: job {evidence['job']}."]
    if details:
        lines += ["", "For the reviewer:", *[f"- {d}" for d in details]]
    return "\n".join(lines) + "\n"


async def prepare(db: AsyncSession, catalog: dict[str, Any], evidence: dict[str, Any],
                  settings: dict[str, Any]) -> dict[str, Any]:
    """The dry run, from the catalog export (`catalog`: what the catalog
    hand-off previews): each file against the base branch, and the pull
    request that would carry them."""
    repo, _ = await _repo(db)
    base = str(settings.get("base") or "master")
    preview = catalog["preview"]
    model = preview["name"]
    problems = list(catalog.get("problems") or [])
    files = [f for f in preview["files"] if f["kind"] in _KINDS]
    out_files, diffs = [], []
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=_transport()) as client:
        try:
            raw, ref = await _source(db, client, repo, base)
            current = [await _current(client, raw, ref, f["path"]) for f in files]
        except httpx.HTTPError as exc:
            raise ValueError(f"could not read {repo}@{base} to compare with "
                             f"({type(exc).__name__}: {exc}); this install may not reach "
                             "GitHub") from exc
        for f, before in zip(files, current, strict=True):
            if before == f["text"]:
                continue
            out_files.append({"path": f["path"], "kind": f["kind"],
                              "action": "update" if before is not None else "create",
                              "text": f["text"]})
            diffs.append("".join(difflib.unified_diff(
                (before or "").splitlines(keepends=True), f["text"].splitlines(keepends=True),
                fromfile=f"a/{f['path']}" if before is not None else "/dev/null",
                tofile=f"b/{f['path']}")))
    if not out_files and not problems:
        problems.append({"path": "/preview",
                         "message": f"{repo}@{base} already has these files as they are"})
    digest = hashlib.sha256("".join(f["text"] for f in out_files).encode()).hexdigest()[:8]
    branch = f"autotune/{re.sub(r'[^A-Za-z0-9._-]+', '-', model)}-{digest}"
    variants = preview.get("variants") or []
    return {
        "preview": {
            "repo": repo, "base": base, "branch": branch, "model": model,
            "title": str(settings.get("title") or _title(model, variants)),
            "body": _body(model, variants, evidence, list(preview.get("details") or [])),
            "files": [{k: f[k] for k in ("path", "kind", "action")} for f in out_files],
            "diff": "".join(diffs), "variants": variants, "valid": preview.get("valid"),
        },
        "files": out_files, "request": catalog.get("request"), "problems": problems,
    }


async def publish(db: AsyncSession, outcome: dict[str, Any]) -> dict[str, Any]:
    """The branch off the base, one commit per file, the pull request."""
    repo, token = await _repo(db)
    if not token:
        raise ValueError(f"no token to open a pull request on {repo}: set catalog_repo_token "
                         "in Settings")
    p = outcome["preview"]
    api = f"{GITHUB_API}/repos/{repo}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=_transport(),
                                 headers=headers) as client:
        r = await client.get(f"{api}/git/ref/heads/{quote(p['base'])}")
        if r.status_code >= 400:
            raise ValueError(f"could not read {repo}@{p['base']}: {r.status_code} {r.text[:200]}")
        r = await client.post(f"{api}/git/refs", json={"ref": f"refs/heads/{p['branch']}",
                                                       "sha": r.json()["object"]["sha"]})
        if r.status_code >= 400 and "already exists" not in r.text:
            raise ValueError(f"could not make branch {p['branch']}: {r.status_code} "
                             f"{r.text[:200]}")
        for f in outcome["files"]:
            path = quote(f["path"])
            body: dict[str, Any] = {
                "message": f"{p['model']}: {f['path'].rsplit('/', 1)[-1]}",
                "content": base64.b64encode(f["text"].encode()).decode(), "branch": p["branch"]}
            held = await client.get(f"{api}/contents/{path}", params={"ref": p["branch"]})
            if held.status_code == 200:
                body["sha"] = held.json()["sha"]
            r = await client.put(f"{api}/contents/{path}", json=body)
            if r.status_code >= 400:
                raise ValueError(f"could not commit {f['path']}: {r.status_code} {r.text[:200]}")
        r = await client.post(f"{api}/pulls", json={"title": p["title"], "body": p["body"],
                                                    "head": p["branch"], "base": p["base"]})
        if r.status_code >= 400:
            raise ValueError(f"could not open the pull request: {r.status_code} {r.text[:200]}")
        pr = r.json()
    return {"pull_request": pr.get("html_url"), "number": pr.get("number"),
            "branch": p["branch"]}
