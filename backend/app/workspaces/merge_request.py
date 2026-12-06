"""Hand-off to a deploy repository (plan P5): a merge request that sets a
serving file to a config's image and arguments.

    {"merge_request": {"project": "<group/repo or id>", "branch": "release/…",
                       "path": "config/model.yaml"}}

The file is a values file with the image's `tag:` and the engine's
`extraArgs:` list ("--flag=value" items). Deploy pipelines often check such a
file line by line, so it is edited in place: the tag's value and the list's
items change, every other line (comments, order, quoting) stays as it was.
`prepare` reads the file and shows the diff (a dry run; nothing is written);
`publish` makes a branch, commits the file and opens the merge request.
The GitLab server and its token are the platform's settings
(`deploy_git_url`, `deploy_git_token`).
"""

from __future__ import annotations

import difflib
import hashlib
import re
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import platform_settings
from app.db.models import ConfigRecord

TIMEOUT = 30.0


def _transport():
    """Tests swap in a fake GitLab here."""
    return None


def _config_values(config: ConfigRecord) -> tuple[str, list[str]]:
    values = (config.recipe or {}).get("values") or {}
    image = values.get("image") or {}
    tag = str(image.get("tag") or "") if isinstance(image, dict) else ""
    if not tag and config.image and ":" in config.image.rsplit("/", 1)[-1]:
        tag = config.image.rsplit(":", 1)[1]
    args = [str(a) for a in values.get("extraArgs") or []]
    return tag, args


def edit(text: str, tag: str, args: list[str]) -> tuple[str, list[str]]:
    """The file with the image tag and the argument list set; and what could
    not be found."""
    lines = text.splitlines(keepends=True)
    missing: list[str] = []
    out: list[str] = []
    i = 0
    found_args = found_tag = False
    in_image = False
    image_indent = -1
    while i < len(lines):
        line = lines[i]
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if re.match(r"^image:\s*$", stripped):
            in_image, image_indent = True, indent
        elif in_image and stripped and indent <= image_indent:
            in_image = False
        tag_line = re.match(r"""^tag:(\s*)(["']?)([^"'#\s]*)\2(\s*#.*)?\s*$""", stripped)
        if in_image and tag and tag_line:
            gap, q, _, comment = tag_line.groups()
            newline = "\n" if line.endswith("\n") else ""
            out.append(f"{' ' * indent}tag:{gap or ' '}{q}{tag}{q}{comment or ''}{newline}")
            found_tag = True
            i += 1
            continue
        if re.match(r"^extraArgs:\s*(\[\s*\])?\s*(#.*)?$", stripped):
            found_args = True
            i += 1
            item_indent, quote_char = None, '"'
            while i < len(lines):
                s2 = lines[i].lstrip()
                ind2 = len(lines[i]) - len(s2)
                if not s2.startswith("- ") or ind2 < indent:
                    break
                if item_indent is None:
                    item_indent = ind2
                    quote_char = s2[2] if s2[2:3] in ("'", '"') else ""
                i += 1
            if not args:
                out.append(f"{' ' * indent}extraArgs: []\n")
                continue
            out.append(f"{' ' * indent}extraArgs:\n")
            pad = " " * (item_indent if item_indent is not None else indent + 2)
            q = quote_char if item_indent is not None else '"'
            out.extend(f"{pad}- {q}{a}{q}\n" for a in args)
            continue
        out.append(line)
        i += 1
    if tag and not found_tag:
        missing.append("an image `tag:` line")
    if not found_args:
        missing.append("an `extraArgs:` list")
    return "".join(out), missing


def _api(url: str, project: str) -> str:
    return f"{url.rstrip('/')}/api/v4/projects/{quote(str(project), safe='')}"


async def _settings(db: AsyncSession) -> tuple[str, str]:
    resolved = await platform_settings.resolve(db)
    if not resolved.deploy_git_url or not resolved.deploy_git_token:
        raise ValueError("no deploy repository server: set deploy_git_url and deploy_git_token "
                         "in Settings")
    return resolved.deploy_git_url, resolved.deploy_git_token


def _where(settings: dict[str, Any]) -> tuple[str, str, str]:
    missing = [k for k in ("project", "branch", "path") if not settings.get(k)]
    if missing:
        raise ValueError(f"a merge request names {', '.join(missing)}")
    return str(settings["project"]), str(settings["branch"]), str(settings["path"])


async def prepare(db: AsyncSession, config: ConfigRecord,
                  settings: dict[str, Any]) -> dict[str, Any]:
    """The dry run: the file as it is, the file as it would be, the diff."""
    project, branch, path = _where(settings)
    url, token = await _settings(db)
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=_transport(),
                                 headers={"PRIVATE-TOKEN": token}) as client:
        r = await client.get(f"{_api(url, project)}/repository/files/{quote(path, safe='')}/raw",
                             params={"ref": branch})
    if r.status_code == 404:
        raise ValueError(f"{project} has no {path} on {branch}")
    if r.status_code >= 400:
        raise ValueError(f"the repository answered {r.status_code}: {r.text[:200]}")
    before = r.text
    tag, args = _config_values(config)
    after, missing = edit(before, tag, args)
    diff = "".join(difflib.unified_diff(before.splitlines(keepends=True),
                                        after.splitlines(keepends=True),
                                        fromfile=f"a/{path}", tofile=f"b/{path}"))
    problems = [{"path": "/preview", "message": f"{path} has no {m}"} for m in missing]
    if not diff and not problems:
        problems.append({"path": "/preview", "message": f"{path} already runs this config"})
    return {"preview": {"project": project, "branch": branch, "path": path, "diff": diff,
                        "image_tag": tag, "args": args},
            "content": after, "problems": problems}


async def publish(db: AsyncSession, outcome: dict[str, Any],
                  settings: dict[str, Any]) -> dict[str, Any]:
    """A branch off the target branch, the file committed, the merge request."""
    project, branch, path = _where(settings)
    url, token = await _settings(db)
    preview = outcome.get("preview") or {}
    digest = hashlib.sha256(outcome["content"].encode()).hexdigest()[:8]
    source = str(settings.get("source_branch")
                 or f"autotune/{re.sub(r'[^A-Za-z0-9._-]+', '-', branch)}-{digest}")
    title = str(settings.get("title") or f"Serving config from LLM AutoTune: {path}")
    api = _api(url, project)
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=_transport(),
                                 headers={"PRIVATE-TOKEN": token}) as client:
        r = await client.post(f"{api}/repository/branches",
                              params={"branch": source, "ref": branch})
        if r.status_code >= 400 and "already exists" not in r.text:
            raise ValueError(f"could not make branch {source}: {r.status_code} {r.text[:200]}")
        r = await client.post(f"{api}/repository/commits", json={
            "branch": source, "commit_message": title,
            "actions": [{"action": "update", "file_path": path, "content": outcome["content"]}],
        })
        if r.status_code >= 400:
            raise ValueError(f"could not commit {path}: {r.status_code} {r.text[:200]}")
        commit = (r.json() or {}).get("id")
        r = await client.post(f"{api}/merge_requests", json={
            "source_branch": source, "target_branch": branch, "title": title,
            "description": "Image tag and engine arguments from a config measured by LLM "
                           f"AutoTune.\n\n```diff\n{preview.get('diff', '')}```\n",
            "remove_source_branch": True,
        })
        if r.status_code >= 400:
            raise ValueError(f"could not open the merge request: {r.status_code} {r.text[:200]}")
        mr = r.json() or {}
    return {"merge_request": mr.get("web_url"), "iid": mr.get("iid"), "branch": source,
            "commit": commit}
