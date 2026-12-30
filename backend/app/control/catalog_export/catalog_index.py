"""What the model catalog already publishes, read from its index.

model-catalog's site publishes `index-v2.json`: every model with its metadata
and each variant's id, version and path at a commit. The export looks a model
up there, by Hugging Face repo id first (a different id is a different model),
then by name, and reads the files it needs raw at that commit: metadata.yaml,
and the variant files, to tell a re-export of a published variant from a
change to it.

Read once per export, never stored: the catalog changes when pull requests
merge, and an export reflects it as it is now. An index that cannot be read is
not an error; the export says so and treats the model as new.

A campaign can also start from a published variant (`models`, `variant`): its
file, exactly as the catalog serves it, becomes the campaign's recipe.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import httpx
import yaml

from app.control.catalog_export import CatalogModel

TIMEOUT = httpx.Timeout(20.0, connect=10.0)


ATTEMPTS = 3


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    """A read that rides out a dropped connection or a 5xx: a file that could
    not be read makes a re-exported variant look changed, which would publish
    a version for nothing."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            res = await client.get(url, follow_redirects=True)
            if res.status_code < 500 or attempt == ATTEMPTS:
                res.raise_for_status()
                return res
        except httpx.TransportError:
            if attempt == ATTEMPTS:
                raise
        await asyncio.sleep(0.5 * attempt)
    raise AssertionError("unreachable")


def find(index: dict[str, Any], name: str, hf: str) -> dict[str, Any] | None:
    models = index.get("models") or []
    if hf:
        for m in models:
            if ((m.get("source") or {}).get("hf") or "").lower() == hf.lower():
                return m
    return next((m for m in models if m.get("name") == name), None)


async def _same_report(client: httpx.AsyncClient, url: str, html: str) -> bool:
    """A best-effort byte comparison. Never follow a redirect or buffer the remote file."""
    expected = html.encode("utf-8")
    if len(expected) > 10_000_000:
        return False
    try:
        async with asyncio.timeout(5), client.stream(
            "GET", url, headers={"Accept-Encoding": "identity"}, follow_redirects=False
        ) as response:
            encoding = response.headers.get("content-encoding", "identity")
            if response.status_code != 200 or encoding != "identity":
                return False
            offset = 0
            async for chunk in response.aiter_bytes():
                if chunk != expected[offset:offset + len(chunk)]:
                    return False
                offset += len(chunk)
            return offset == len(expected)
    except (httpx.HTTPError, TimeoutError):
        return False


async def lookup(
    url: str, name: str, hf: str, transport: httpx.AsyncBaseTransport | None = None,
    *, report_html: str = "", gpu_type: str = "",
) -> tuple[CatalogModel | None, str]:
    """The model as the catalog publishes it, or None, and a note for the
    export's warnings when the index could not be read."""
    if not url:
        return None, ""
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as client:
            index = (await _get(client, url)).json()
            model = find(index, name, hf)
            if model is None:
                return None, ""
            raw = str(index.get("raw") or "").rstrip("/")
            commit = str(index.get("commit") or "master")
            name = model["name"]

            async def text(path: str) -> str:
                try:
                    return (await _get(client, f"{raw}/{commit}/{path}")).text
                except httpx.HTTPError:
                    return ""

            variants = model.get("variants") or []
            meta_text, *variant_texts = await asyncio.gather(
                text(f"models/{name}/metadata.yaml"),
                *(text(v.get("path") or f"models/{name}/{v.get('id')}.yaml") for v in variants),
            )
            metadata = _load(meta_text)
            # Restrict the read to the previous generated filename in the same pinned
            # directory. Never fetch arbitrary paths or URLs from a tuning record.
            legacy = f"{name}-{gpu_type.lower() or 'gpu'}-report.html"
            matching_report = ""
            location = f"{raw}/{commit}/models/{name}/{legacy}"
            if (
                report_html and metadata and isinstance(metadata.get("tuning"), list)
                and re.fullmatch(r"https://[\w.:-]+(?:/[\w.-]+)*", raw)
                and re.fullmatch(r"[0-9a-f]{40}", commit)
                and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,254}", legacy)
                and any(isinstance(t, dict) and t.get("report") == legacy
                        for t in metadata["tuning"])
                and await _same_report(client, location, report_html)
            ):
                matching_report = legacy
    except (httpx.HTTPError, ValueError) as exc:
        return None, f"could not read the catalog's index ({exc})"

    metadata = metadata or {
        k: v for k, v in model.items() if k not in ("variants", "reports")
    }
    metadata.setdefault("apiVersion", index.get("apiVersion") or "catalog.swiss/v2")
    found = CatalogModel(name=name, metadata=metadata, metadata_text=meta_text,
                         matching_report=matching_report)
    for v, body in zip(variants, variant_texts, strict=True):
        found.variants[str(v.get("id"))] = {
            "version": str(v.get("version") or ""),
            "document": _load(body),
        }
    return found, ""


def _load(text: str) -> dict[str, Any] | None:
    try:
        doc = yaml.safe_load(text) if text else None
    except yaml.YAMLError:
        return None
    return doc if isinstance(doc, dict) else None


async def models(
    url: str, transport: httpx.AsyncBaseTransport | None = None
) -> list[dict[str, Any]]:
    """Every model the catalog publishes, with its variants' ids and versions."""
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as client:
        index = (await _get(client, url)).json()
    out = []
    for m in index.get("models") or []:
        out.append({
            "name": m.get("name"),
            "display_name": m.get("displayName") or m.get("name"),
            "description": m.get("description") or "",
            "default_variant": m.get("defaultVariant") or "",
            "variants": [
                {"id": str(v.get("id")), "version": str(v.get("version") or "")}
                for v in m.get("variants") or []
            ],
        })
    return out


async def variant(
    url: str, name: str, variant_id: str, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any] | None:
    """One published variant file, as text, with where it was read from; None
    when the catalog has no such model or variant."""
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as client:
        index = (await _get(client, url)).json()
        model = next((m for m in index.get("models") or [] if m.get("name") == name), None)
        entry = next(
            (v for v in (model or {}).get("variants") or [] if str(v.get("id")) == variant_id),
            None,
        )
        if entry is None:
            return None
        raw = str(index.get("raw") or "").rstrip("/")
        commit = str(entry.get("commit") or index.get("commit") or "master")
        path = entry.get("path") or f"models/{name}/{variant_id}.yaml"
        source = f"{raw}/{commit}/{path}"
        text = (await _get(client, source)).text
    return {
        "model": name,
        "variant": variant_id,
        "version": str(entry.get("version") or ""),
        "digest": str(entry.get("digest") or ""),
        "source": source,
        # How a campaign records where its recipe came from.
        "ref": f"{name}/{variant_id}@{entry.get('version') or ''}",
        "text": text,
    }


class RevisionNotConfirmed(Exception):
    """The catalog does not have that revision of the variant; the message
    says what it has instead."""


async def confirm_revision(
    index_url: str, model: str, variant_id: str, version: str, digest: str,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """That the catalog at `index_url` has published `version` of a model's
    variant at `digest` (the sha256 of the file's bytes, as the catalog server
    computes it): the current revision, or an earlier one in the variant's
    history. Returns the catalog's address (its `site` when the index names
    one). Raises RevisionNotConfirmed when it has no such revision, and
    httpx.HTTPError or ValueError when the catalog cannot be read."""
    base = index_url.rsplit("/", 1)[0]
    async with httpx.AsyncClient(timeout=TIMEOUT, transport=transport) as client:
        index = (await _get(client, index_url)).json()
        site = str(index.get("site") or base).rstrip("/")
        entry = next((m for m in index.get("models") or [] if m.get("name") == model), None)
        if entry is None:
            raise RevisionNotConfirmed(f"the catalog has no model {model!r}")
        found = next(
            (v for v in entry.get("variants") or [] if str(v.get("id")) == variant_id), None
        )
        if found is None:
            raise RevisionNotConfirmed(f"the catalog's {model} has no variant {variant_id!r}")
        revisions = [{"version": str(found.get("version") or ""),
                      "digest": str(found.get("digest") or "")}]
        if revisions[0] != {"version": version, "digest": digest} and found.get("history"):
            history = (await _get(client, f"{base}/{found['history']}")).json()
            revisions += [
                {"version": str(r.get("version") or ""), "digest": str(r.get("digest") or "")}
                for r in history.get("revisions") or []
            ]
    same = [r for r in revisions if r["version"] == version]
    if not same:
        known = ", ".join(dict.fromkeys(r["version"] for r in revisions if r["version"]))
        raise RevisionNotConfirmed(
            f"{model}/{variant_id} has no version {version} in the catalog "
            f"(it has {known or 'none'})"
        )
    if not any(r["digest"] == digest for r in same):
        raise RevisionNotConfirmed(
            f"{model}/{variant_id} {version} is at {same[0]['digest'] or 'no digest'} "
            f"in the catalog, not {digest}"
        )
    return site
