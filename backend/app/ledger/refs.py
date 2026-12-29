"""A config named in a request (ConfigRefInput), resolved to its record.

Four forms, one answer:

- `"12"` (or `12`, or `{"id": "12"}`): a config the platform has;
- `{"config_hash": "sha256:…"}`: the same, by its hash;
- `{"document": {...}}`: a whole config (engine, chart, image, values,
  inputs, files as {path: content}), stored and deduplicated by hash;
- `{"from": "12", "changes": {...}, "image": "repo:tag", "files": {...}}`:
  config 12 with changes, the way an agent thinks of a new one ("the start
  with these flags"). `changes` uses the config addresses campaigns use
  (`--flag` or `flag`, `env.NAME`, `values.a.b`; null removes); `image`
  swaps the engine image; `files` adds or replaces mounted files (null
  removes one). Stored and deduplicated by hash.

The two that make a config record where it came from (`origin`).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.control.recipe.campaign import with_image
from app.control.recipe.convert import apply
from app.control.recipe.model import Recipe
from app.db.models import ConfigRecord
from app.ledger import configs as ledger


class RefRefused(ValueError):
    """The reference names no config, or a config that cannot be."""

    def __init__(self, status: int, code: str, message: str, path: str):
        super().__init__(message)
        self.status, self.code, self.path = status, code, path


def _by_id(session: Session, ref: Any, path: str) -> ConfigRecord:
    row = session.get(ConfigRecord, int(str(ref))) if str(ref or "").isdigit() else None
    if row is None:
        raise RefRefused(404, "not_found", f"no config {ref}", path)
    return row


def _stored(row: ConfigRecord, path: str) -> tuple[Recipe, dict[str, str], ConfigRecord]:
    try:
        return Recipe.model_validate(row.recipe or {}), dict(row.files or {}), row
    except (TypeError, ValueError) as exc:
        # Keep the historical record readable. Its contents may include
        # deployment parameters that do not belong in an error response.
        raise RefRefused(422, "invalid", "saved config is incompatible with this recipe schema",
                         path) from exc


def build(session: Session, ref: Any, *, path: str = "/config") -> tuple[Recipe, dict[str, str],
                                                                       ConfigRecord | None]:
    """The recipe and files a reference names, without storing anything, and
    the record when it names one that exists."""
    if not isinstance(ref, dict):
        row = _by_id(session, ref, path)
        return _stored(row, path)
    if "id" in ref:
        row = _by_id(session, ref["id"], f"{path}/id")
        return _stored(row, path)
    if "config_hash" in ref:
        row = session.scalars(select(ConfigRecord).where(
            ConfigRecord.config_hash == str(ref["config_hash"]))).first()
        if row is None:
            raise RefRefused(404, "not_found", f"no config with hash {ref['config_hash']}",
                             f"{path}/config_hash")
        return _stored(row, path)
    if "document" in ref:
        doc = ref["document"]
        if not isinstance(doc, dict):
            raise RefRefused(422, "invalid", "a document is an object", f"{path}/document")
        files = doc.get("files") or {}
        if not isinstance(files, dict):
            raise RefRefused(422, "invalid", "a document's files are {path: content} here "
                             "(the digests a config shows cannot be launched)",
                             f"{path}/document/files")
        try:
            image = doc.get("image") or {}
            recipe = Recipe.model_validate({
                "engine": doc.get("engine") or "sglang", "chart": doc.get("chart") or {},
                "values": doc.get("values") or {}, "inputs": doc.get("inputs") or [],
                "image_digest": (image.get("digest") or "") if isinstance(image, dict) else "",
            })
        except Exception as exc:  # noqa: BLE001 - pydantic's own account
            raise RefRefused(422, "invalid", f"not a config document: {exc}",
                             f"{path}/document") from exc
        if isinstance(image, dict) and image.get("tag"):
            tagged = with_image(recipe, str(image["tag"]))
            if recipe.image_digest and tagged.image_digest not in ("", recipe.image_digest):
                raise RefRefused(422, "invalid", "conflicting image digests",
                                 f"{path}/document/image/digest")
            recipe = tagged.model_copy(
                update={"image_digest": recipe.image_digest or tagged.image_digest}
            )
        return recipe, {str(k): str(v) for k, v in files.items()}, None
    if "from" in ref:
        base = _by_id(session, ref["from"], f"{path}/from")
        recipe, files, _ = _stored(base, f"{path}/from")
        changes = ref.get("changes") or {}
        if not isinstance(changes, dict):
            raise RefRefused(422, "invalid", "changes is {address: value}", f"{path}/changes")
        try:
            recipe = apply(recipe, changes)
        except (ValueError, KeyError) as exc:
            raise RefRefused(422, "invalid", f"cannot apply the changes: {exc}",
                             f"{path}/changes") from exc
        if ref.get("image"):
            recipe = with_image(recipe, str(ref["image"]))
        if not isinstance(ref.get("files") or {}, dict):
            raise RefRefused(422, "invalid", "files must be an object", f"{path}/files")
        for name, content in (ref.get("files") or {}).items():
            if content is None:
                files.pop(name, None)
            else:
                files[str(name)] = str(content)
        return recipe, files, None
    raise RefRefused(422, "invalid", 'name a config: "<id>", {"config_hash"}, {"document"} or '
                     '{"from", "changes"}', path)


def resolve(session: Session, ref: Any, *, actor: str = "", origin_kind: str = "agent",
            origin_ref: str = "", path: str = "/config") -> ConfigRecord:
    """The record a reference names, stored if it is new."""
    recipe, files, row = build(session, ref, path=path)
    if row is not None:
        return row
    base = None
    if isinstance(ref, dict) and "from" in ref:
        base = _by_id(session, ref["from"], f"{path}/from")
    return ledger.record(session, recipe, files,
                         model=base.model if base is not None else "",
                         gpu_type=base.gpu_type if base is not None else "",
                         origin_kind=origin_kind, origin_ref=origin_ref, actor=actor)
