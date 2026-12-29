"""Workspace artifacts: generic agent-published files stored on a workspace.

Any agent kind can publish human-facing files (notebooks, rendered HTML
transcripts, plots, traces) without the platform knowing the agent's internal
format. Blobs are stored in Postgres (compressed transparently when worthwhile)
so they survive pod and PVC cleanup.
"""

from __future__ import annotations

import gzip
import hashlib
import re
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.models import Workspace, WorkspaceArtifact
from app.workspaces.core import WorkspaceRefused, now

MAX_ARTIFACT_BYTES = 10 * 1024 * 1024  # 10 MiB per artifact
MAX_WORKSPACE_ARTIFACT_BYTES = 32 * 1024 * 1024  # 32 MiB total per workspace
_COMPRESS_MIN_BYTES = 4096

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,159}$")

ALLOWED_CONTENT_TYPES = frozenset({
    "text/plain",
    "text/markdown",
    "text/html",
    "text/csv",
    "application/json",
    "image/png",
    "image/svg+xml",
    "application/octet-stream",
})


def validate_name(raw: str) -> str:
    name = (raw or "").strip()
    if not _NAME_RE.match(name) or "//" in name or name.endswith("/"):
        raise WorkspaceRefused(
            "artifact name must be a safe relative path (letters, digits, '.', '_', '-', '/')",
            [{"path": "/name", "message": "invalid artifact name"}],
        )
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise WorkspaceRefused(
            "artifact name must not contain '.' or '..' segments",
            [{"path": "/name", "message": "invalid path segment"}],
        )
    return name


def normalize_content_type(raw: str | None) -> str:
    value = (raw or "application/octet-stream").strip()
    base = value.split(";", 1)[0].strip().lower() or "application/octet-stream"
    if base not in ALLOWED_CONTENT_TYPES:
        raise WorkspaceRefused(
            f"unsupported artifact content type {base!r}",
            [{"path": "/content-type", "message": f"unsupported media type: {base}"}],
            code="unsupported_media_type",
            status=415,
        )
    if base.startswith("text/") or base == "application/json":
        return f"{base}; charset=utf-8"
    return base


def _meta(row: WorkspaceArtifact) -> dict[str, Any]:
    return {
        "name": row.name,
        "content_type": row.content_type,
        "size": row.size,
        "sha256": row.sha256,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def check_size(size: int) -> None:
    if size > MAX_ARTIFACT_BYTES:
        raise WorkspaceRefused(
            f"artifact exceeds {MAX_ARTIFACT_BYTES // (1024 * 1024)} MiB limit",
            [{"path": "/body", "message": f"max {MAX_ARTIFACT_BYTES} bytes"}],
            code="payload_too_large",
            status=413,
        )


def put(
    session: Session,
    ws: Workspace,
    name: str,
    raw: bytes,
    content_type: str | None,
) -> dict[str, Any]:
    clean_name = validate_name(name)
    clean_ct = normalize_content_type(content_type)
    size = len(raw)
    check_size(size)

    # Serialize quota checks on the parent, including two first uploads with
    # different names. The transaction holds the lock through the write.
    session.execute(select(Workspace.id).where(Workspace.id == ws.id).with_for_update()).one()
    existing = session.scalars(
        select(WorkspaceArtifact).where(
            WorkspaceArtifact.workspace_id == ws.id,
            WorkspaceArtifact.name == clean_name,
        )
    ).first()

    other_total = session.scalar(
        select(func.coalesce(func.sum(WorkspaceArtifact.size), 0)).where(
            WorkspaceArtifact.workspace_id == ws.id,
            WorkspaceArtifact.name != clean_name,
        )
    ) or 0
    if other_total + size > MAX_WORKSPACE_ARTIFACT_BYTES:
        raise WorkspaceRefused(
            f"workspace artifacts exceed {MAX_WORKSPACE_ARTIFACT_BYTES // (1024 * 1024)} MiB limit",
            [{"path": "/body", "message": f"max {MAX_WORKSPACE_ARTIFACT_BYTES} bytes total"}],
            code="payload_too_large",
            status=413,
        )

    digest = hashlib.sha256(raw).hexdigest()
    blob = raw
    compressed = False
    if size >= _COMPRESS_MIN_BYTES:
        gz = gzip.compress(raw, compresslevel=6)
        if len(gz) < size:
            blob = gz
            compressed = True

    ts = now()
    if existing is None:
        existing = WorkspaceArtifact(
            workspace_id=ws.id,
            name=clean_name,
            content_type=clean_ct,
            size=size,
            sha256=digest,
            blob=blob,
            compressed=compressed,
            updated_at=ts,
        )
        session.add(existing)
    else:
        existing.content_type = clean_ct
        existing.size = size
        existing.sha256 = digest
        existing.blob = blob
        existing.compressed = compressed
        existing.updated_at = ts
    session.flush()
    return _meta(existing)


def list_for(session: Session, ws: Workspace) -> list[dict[str, Any]]:
    rows = session.execute(
        select(
            WorkspaceArtifact.name,
            WorkspaceArtifact.content_type,
            WorkspaceArtifact.size,
            WorkspaceArtifact.sha256,
            WorkspaceArtifact.updated_at,
        )
        .where(WorkspaceArtifact.workspace_id == ws.id)
        .order_by(WorkspaceArtifact.name)
    ).all()
    return [
        {
            "name": r.name,
            "content_type": r.content_type,
            "size": r.size,
            "sha256": r.sha256,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }
        for r in rows
    ]


def get(session: Session, ws: Workspace, name: str) -> tuple[dict[str, Any], bytes] | None:
    clean_name = validate_name(name)
    row = session.scalars(
        select(WorkspaceArtifact).where(
            WorkspaceArtifact.workspace_id == ws.id,
            WorkspaceArtifact.name == clean_name,
        )
    ).first()
    if row is None:
        return None
    raw = gzip.decompress(row.blob) if row.compressed else bytes(row.blob or b"")
    return _meta(row), raw
