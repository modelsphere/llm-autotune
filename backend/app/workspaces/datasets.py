"""Datasets Setup builds and freezes (plan P4, S2; `/api/v1/datasets`).

Three origins:

    {"online": {endpoint, window_hours, requests, layout}}
        A sample of one production replica's traffic. The platform sets up a
        collection profile on LLMBench filtered to that replica, asks for one
        build, and freezes it when it is ready (`advance`, every tick). The
        build's load reading (idle, moderate, busy or unclear, with C_typ) and
        request summary come with it.
    {"frozen": {"name"}}
        An LLMBench frozen dataset taken as it is (an imported one, say).
    {"synthetic": {requests, input_tokens, output_tokens, prefix_share}}
        A workload described in numbers. Nothing is sampled: the benchmark
        generates it, so it has no content and no timing.

The requests stay on LLMBench; this row is what the platform knows of them.
Deleting the content keeps the row and every measurement made on it.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import platform_settings
from app.datasets import editor
from app.db.models import DatasetRecord
from app.workspaces import discovery
from app.workspaces.core import now

ORIGINS = ("online", "frozen", "synthetic")
BUILDING, FROZEN, FAILED, CONTENT_DELETED = "building", "frozen", "failed", "content_deleted"


class DatasetRefused(ValueError):
    def __init__(self, message: str, problems: list[dict[str, str]] | None = None, *,
                 code: str = "invalid", status: int = 422):
        super().__init__(message)
        self.problems = problems or []
        self.code = code
        self.status = status


def _client():
    from app.datasets.profiles import DatasetProfileClient

    return DatasetProfileClient()


def _one_origin(body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    given = [k for k in ORIGINS if k in body]
    if len(given) != 1:
        raise DatasetRefused(f"name one of {', '.join(ORIGINS)}",
                             [{"path": "", "message": "expected exactly one origin"}])
    settings = body[given[0]]
    if not isinstance(settings, dict):
        raise DatasetRefused(f"{given[0]} takes an object",
                             [{"path": f"/{given[0]}", "message": "expected an object"}])
    return given[0], settings


def _number(settings: dict, key: str, default: float, path: str, *, low: float,
            high: float) -> float:
    value = settings.get(key, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not low <= value <= high:
        raise DatasetRefused(f"{key} is a number from {low:g} to {high:g}",
                             [{"path": f"{path}/{key}", "message": "out of range"}])
    return float(value)


def create(session: Session, body: dict[str, Any], *, actor: str,
           idempotency_key: str | None = None) -> DatasetRecord:
    """A dataset row, and its build started where it needs one."""
    if idempotency_key:
        found = session.scalars(select(DatasetRecord).where(
            DatasetRecord.idempotency_key == idempotency_key)).first()
        if found is not None:
            return found
    origin, settings = _one_origin(body)
    retention = body.get("retention_days")
    if retention is not None and (not isinstance(retention, int) or retention < 1):
        raise DatasetRefused("retention_days is a whole number of days, at least 1",
                             [{"path": "/retention_days", "message": "invalid"}])
    row = DatasetRecord(name=str(body.get("name") or "")[:128], actor=actor[:128],
                        retention_days=retention, idempotency_key=idempotency_key,
                        created_at=now())
    if origin == "online":
        _online(session, row, settings)
    elif origin == "frozen":
        _frozen(row, settings)
    else:
        _synthetic(row, settings)
    session.add(row)
    session.flush()
    if origin == "online":
        _start_build(session, row)
    return row


def _online(session: Session, row: DatasetRecord, settings: dict[str, Any]) -> None:
    try:
        ref = discovery.endpoint_ref(str(settings.get("endpoint") or ""))
    except ValueError as exc:
        raise DatasetRefused(str(exc), [{"path": "/online/endpoint", "message": "unknown"}],
                             code="not_found", status=404) from exc
    layout = str(settings.get("layout") or "timed")
    if layout not in ("timed", "closed"):
        raise DatasetRefused("layout is timed or closed",
                             [{"path": "/online/layout", "message": "unknown"}])
    hours = _number(settings, "window_hours", 24, "/online", low=1, high=24 * 30)
    requests = int(_number(settings, "requests", 1500, "/online", low=1, high=1_000_000))
    if not platform_settings.resolve_sync(session).victorialogs_url:
        raise DatasetRefused("no log store is set (Settings → External platforms)",
                             code="not_configured")
    row.layout = layout
    row.model = ref.model
    row.requests = requests
    row.origin = {"online": {"endpoint": ref.id, "model": ref.model, "address": ref.address,
                             "window_hours": hours, "requests": requests}}
    row.name = row.name or f"{ref.model} @ {ref.address}"


def _start_build(session: Session, row: DatasetRecord) -> None:
    """The collection profile for the replica, and its one build."""
    from app.datasets.profiles import BuildInFlight, DatasetProfileError

    online = row.origin["online"]
    url = platform_settings.resolve_sync(session).victorialogs_url
    form = editor.DatasetForm(
        model=online["model"], forwarded_to=[online["address"]],
        sample_size=online["requests"], window_hours=max(1, int(online["window_hours"])),
        refresh_hours=0, layout="timed" if row.layout == "timed" else "sampled",
        display_name=row.name[:200], keep_builds=1,
    )
    client = _client()
    row.profile_name = f"autotune-ds-{row.id}"
    try:
        profile = client.create({"name": row.profile_name, **editor.profile_fields(form, url)})
        row.profile_id = int(profile["id"])
        try:
            row.build_row_id = client.trigger_build(row.profile_id)
        except BuildInFlight:
            row.build_row_id = client.latest_build_row(row.profile_id) or None
    except DatasetProfileError as exc:
        row.status, row.error = FAILED, f"LLMBench refused the sample: {exc}"[:2000]


def _frozen(row: DatasetRecord, settings: dict[str, Any]) -> None:
    from app.datasets.profiles import DatasetProfileError

    name = str(settings.get("name") or "")
    try:
        found = next((d for d in _client().frozen() if d.get("name") == name), None)
    except DatasetProfileError as exc:
        raise DatasetRefused(f"could not read LLMBench's frozen datasets: {exc}",
                             code="llmbench_unavailable", status=502) from exc
    if found is None:
        raise DatasetRefused(f"LLMBench has no frozen dataset {name!r}",
                             [{"path": "/frozen/name", "message": "unknown"}],
                             code="not_found", status=404)
    row.status, row.frozen_name, row.frozen_at = FROZEN, name, now()
    row.requests = int(found.get("records") or 0)
    row.sha256 = str(found.get("sha256") or "")
    row.layout = "timed" if found.get("timed") else "closed"
    row.timing = bool(found.get("timed"))
    row.origin = {"frozen": {"name": name, "source_profile": found.get("source_profile") or ""}}
    row.name = row.name or name


def _synthetic(row: DatasetRecord, settings: dict[str, Any]) -> None:
    requests = int(_number(settings, "requests", 500, "/synthetic", low=1, high=1_000_000))
    share = _number(settings, "prefix_share", 0, "/synthetic", low=0, high=1)
    shapes = {}
    for key in ("input_tokens", "output_tokens"):
        value = settings.get(key, 2048 if key == "input_tokens" else 512)
        if isinstance(value, dict):
            value = value.get("mean") or value.get("p50")
        if not isinstance(value, (int, float)) or value < 1:
            raise DatasetRefused(f"{key} is a token count",
                                 [{"path": f"/synthetic/{key}", "message": "invalid"}])
        shapes[key] = int(value)
    row.status, row.layout, row.requests, row.frozen_at = FROZEN, "closed", requests, now()
    row.origin = {"synthetic": {"requests": requests, **shapes, "prefix_share": share}}
    row.summary = {"input_tokens": {"p50": shapes["input_tokens"]},
                   "output_tokens": {"p50": shapes["output_tokens"]}, "prefix_share": share}
    row.load = {"category": "unclear"}
    row.name = row.name or f"synthetic {shapes['input_tokens']}→{shapes['output_tokens']}"


# -- every tick ---------------------------------------------------------------------


def _load(stats: dict[str, Any]) -> dict[str, Any]:
    raw = stats.get("load") or {}
    if not raw:
        return {"category": "unclear"}
    out = {"category": raw.get("category") or "unclear"}
    if raw.get("c_typ") is not None:
        out["c_typ"] = raw["c_typ"]
    if raw.get("knee_group") is not None:
        out["knee"] = raw["knee_group"]
    for key in ("fitted_category", "w_log", "c_peak", "status"):
        if raw.get(key) is not None:
            out[key] = raw[key]
    return out


def _summary(stats: dict[str, Any]) -> dict[str, Any]:
    raw = stats.get("summary") or {}
    out: dict[str, Any] = {}
    for ours, theirs in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens")):
        part = raw.get(ours) or raw.get(theirs)
        if isinstance(part, dict):
            out[ours] = {k: part[k] for k in ("p50", "p90", "p99", "mean", "max") if k in part}
    if raw.get("prefix_share") is not None:
        out["prefix_share"] = raw["prefix_share"]
    timed = stats.get("timed") if isinstance(stats.get("timed"), dict) else {}
    if isinstance(timed.get("replay_s"), (int, float)):
        # How long one timed replay of it takes: its traffic plays in real time.
        out["replay_minutes"] = round(timed["replay_s"] / 60, 1)
    return out


def advance(session: Session) -> None:
    """Freeze finished samples; drop content past its retention."""
    from app.datasets.profiles import DatasetProfileError

    for row in session.scalars(select(DatasetRecord).where(DatasetRecord.status == BUILDING)):
        if not row.profile_id:
            continue
        client = _client()
        try:
            if not row.build_row_id:
                row.build_row_id = client.latest_build_row(row.profile_id) or None
                if not row.build_row_id:
                    continue
            build = client.build(row.build_row_id)
        except DatasetProfileError:
            continue  # LLMBench away: try again next tick
        status = str(build.get("status") or "")
        if status in ("failed", "error"):
            row.status, row.error = FAILED, str(build.get("error") or "the sample failed")[:2000]
            continue
        if status != "ready":
            continue
        name = row.profile_name
        try:
            frozen = client.freeze(row.profile_id, row.build_row_id, name)
        except DatasetProfileError as exc:
            if "exists" not in str(exc).lower():
                row.status, row.error = FAILED, f"could not freeze the sample: {exc}"[:2000]
                continue
            frozen = {}
        stats = build.get("stats_json") or {}
        row.status, row.frozen_name, row.frozen_at = FROZEN, name, now()
        row.requests = int(frozen.get("records") or build.get("records") or row.requests)
        row.sha256 = str(frozen.get("sha256") or build.get("sha256") or "")
        row.load = _load(stats)
        row.summary = _summary(stats)
        row.timing = row.layout == "timed" and bool(stats.get("timed"))
        if row.layout == "timed" and not row.timing:
            row.layout = "closed"
            row.error = "LLMBench sampled without timing: timed replay is not offered"
    for row in session.scalars(select(DatasetRecord).where(
        DatasetRecord.status == FROZEN, DatasetRecord.retention_days.is_not(None),
    )):
        if row.frozen_at and now() - row.frozen_at > timedelta(days=row.retention_days or 0):
            delete_content(session, row, actor="retention")


def delete_content(session: Session, row: DatasetRecord, *, actor: str) -> None:
    """The requests go; the row and every measurement on it stay."""
    from app.datasets.profiles import DatasetProfileError

    if row.status == CONTENT_DELETED:
        return
    if row.frozen_name and "synthetic" not in row.origin and "frozen" not in row.origin:
        # Only what the platform froze itself: an LLMBench dataset taken as it
        # is belongs to whoever put it there.
        try:
            client = _client()
            client.delete_frozen(row.frozen_name)
            if row.profile_id:
                client.delete(row.profile_id)
        except DatasetProfileError as exc:
            raise DatasetRefused(f"LLMBench did not delete it: {exc}",
                                 code="llmbench_unavailable", status=502) from exc
    row.status, row.content_deleted_at = CONTENT_DELETED, now()
    row.error = f"content deleted by {actor}"[:2000]


def out(row: DatasetRecord) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "name": row.name,
        "status": row.status,
        "layout": row.layout,
        "origin": row.origin,
        "model": row.model or None,
        "requests": row.requests,
        "sha256": row.sha256 or None,
        "load": row.load or {"category": "unclear"},
        "summary": row.summary or {},
        "timing": row.timing,
        "frozen_name": row.frozen_name or None,
        "retention_days": row.retention_days,
        "error": row.error or None,
        "actor": row.actor,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "frozen_at": row.frozen_at.isoformat() if row.frozen_at else None,
        "content_deleted_at": (row.content_deleted_at.isoformat()
                               if row.content_deleted_at else None),
    }


def loads_by_endpoint(session: Session) -> dict[str, dict[str, Any]]:
    """The latest load reading of each replica something was sampled from."""
    found: dict[str, dict[str, Any]] = {}
    for row in session.scalars(select(DatasetRecord).where(
        DatasetRecord.status.in_((FROZEN, CONTENT_DELETED))).order_by(DatasetRecord.id)):
        endpoint = (row.origin.get("online") or {}).get("endpoint")
        if endpoint and row.load:
            found[endpoint] = row.load
    return found
