"""Bounded read-only access to an operator-built engine reference database.

The API never opens a user-supplied path or runs code in a serving deployment.
Public references are independent of images. An image-only snapshot is eligible
only for a pinned or observed image digest, never a cached tag.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from app.core.config import get_settings

# Paths relative to the reviewed source or extracted package tree.
ROOTS = {
    "vllm": ("vllm", "docs"),
    "vllm-ascend": ("vllm_ascend", "docs"),
    "sglang": ("python/sglang/srt", "docs"),
    "torch-npu": ("torch_npu", "docs"),
}
SUFFIXES = {"docs": {".md", ".mdx", ".rst"}, "source": {".py", ".cpp", ".h", ".cc"}}


def valid_path(path: str) -> bool:
    return bool(
        path
        and len(path) <= 500
        and "\\" not in path
        and all(c.isprintable() for c in path)
        and all(p and not p.startswith(".") for p in path.split("/"))
    )


def components(engine: str, ascend: bool) -> list[str]:
    names = [engine]
    if ascend:
        if engine == "vllm":
            names.append("vllm-ascend")
        names.append("torch-npu")
    return names


def _open():
    path = Path(get_settings().engine_reference_db)
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    deadline = time.monotonic() + 3
    db.set_progress_handler(lambda: int(time.monotonic() > deadline), 10000)
    return db


def catalog(names: list[str], versions: dict, digest: str, mounted: bool) -> list[dict]:
    if not get_settings().engine_reference_db:
        return []
    with closing(_open()) as db:
        out = []
        for component in names:
            for row in db.execute(
                "SELECT * FROM packs WHERE component=? AND (digest='' OR digest=?) "
                "ORDER BY revision",
                (component, "" if mounted else digest),
            ):
                match = "reference_only"
                if row["digest"]:
                    match = "installed"
                elif row["version"] and versions.get(component) == row["version"]:
                    match = "exact_release"
                out.append({**row, "match": match})
        return out


def lookup(
    packs: list[dict],
    kind: str,
    op: str,
    *,
    component: str = "",
    revision: str = "",
    path: str = "",
    pattern: str = "",
    start: int = 1,
    lines: int = 30,
    limit: int = 20,
) -> dict[str, Any]:
    if kind not in SUFFIXES or op not in (
        ("roots", "ls", "read", "grep") if kind == "source" else ("search", "read")
    ):
        raise ValueError("unknown reference operation")
    if (path and not valid_path(path)) or (op == "read" and not path):
        raise ValueError("use a relative path returned by this index")
    if not (1 <= start <= 2_000_000 and 1 <= lines <= 100 and 1 <= limit <= 100):
        raise ValueError("invalid line or result limit")
    if op in ("grep", "search") and not (
        pattern.strip() and len(pattern) <= 200 and pattern.isprintable()
    ):
        raise ValueError("expected a literal search term of 1-200 characters")
    choices = [
        p
        for p in packs
        if p[kind]
        and (not component or p["component"] == component)
        and (not revision or p["revision"] == revision)
    ]
    if not choices:
        return {"match": "missing", "reason": "no matching indexed reference", "hits": []}
    if op == "roots":
        return {"roots": choices}
    # Never mix multiple revisions of the same component in a search.
    selected = []
    for name in dict.fromkeys(p["component"] for p in choices):
        group = [p for p in choices if p["component"] == name]
        for match in ("installed", "exact_release", "reference_only"):
            eligible = [p for p in group if p["match"] == match]
            if eligible:
                if len(eligible) != 1:
                    raise ValueError(f"select a revision for {name} with --revision")
                selected += eligible
                break

    with closing(_open()) as db:
        candidates = []
        for pack in selected:
            # Include the complete identity in case the operator replaced the index.
            key = (pack["component"], pack["revision"], pack["digest"], kind)
            where = " FROM files WHERE component=? AND revision=? AND digest=? AND kind=?"
            sql = "SELECT path,content_hash" + where
            if op == "read":
                row = db.execute(sql + " AND path=?", (*key, path)).fetchone()
                if row:
                    candidates.append((pack, key, row))
                continue
            prefix = path.rstrip("/") + "/" if path else ""
            if op == "ls":
                rows = db.execute(sql + " AND instr(path,?)=1 ORDER BY path", (*key, prefix))
                seen = set()
                for row in rows:
                    child, slash, _ = row["path"][len(prefix) :].partition("/")
                    if child in seen:
                        continue
                    seen.add(child)
                    candidates.append({**pack, "path": prefix + child, "directory": bool(slash)})
                    if len(candidates) > limit:
                        break
            else:
                rows = db.execute(
                    "SELECT path,content_hash,body"
                    + where
                    + " AND (path=? OR instr(path,?)=1) AND instr(lower(body), lower(?))>0 "
                    "ORDER BY path LIMIT ?",
                    (*key, path, prefix, pattern, limit + 1),
                )
                for row in rows:
                    for i, line in enumerate(row["body"].splitlines(), 1):
                        at = line.lower().find(pattern.lower())
                        if at >= 0:
                            lo = max(0, at - 120)
                            candidates.append(
                                {
                                    **pack,
                                    "path": row["path"],
                                    "line": i,
                                    "content_hash": row["content_hash"],
                                    "text": line[lo : lo + 480],
                                }
                            )
                            if len(candidates) > limit:
                                break
                    if len(candidates) > limit:
                        break
            if len(candidates) > limit:
                break
        if op != "read":
            return {"hits": candidates[:limit], "truncated": len(candidates) > limit}
        if len(candidates) != 1:
            raise ValueError("file absent or ambiguous, specify --component and --revision")
        pack, key, row = candidates[0]
        content = db.execute(
            "SELECT body FROM files WHERE component=? AND revision=? "
            "AND digest=? AND kind=? AND path=?",
            (*key, path),
        ).fetchone()
        source = content[0].splitlines()
        if start > len(source):
            raise ValueError("start beyond end of file")
        window = source[start - 1 : start - 1 + lines]
        text = "\n".join(window)
        return {
            **pack,
            **row,
            "start": start,
            "end": start + len(window) - 1,
            "total_lines": len(source),
            "text": text[:24000],
            "truncated": len(text) > 24000,
        }
