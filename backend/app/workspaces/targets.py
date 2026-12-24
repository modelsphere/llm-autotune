"""Targets: what a workspace tunes for.

A target is a model on a card type, measured by one locked benchmark, ranked
by one objective and held to redlines. Every change is a new revision; a
result names the revision it was measured under. A Hub track's target comes
from the track (`Plugin.track_targets`) and is kept as a target with
`track` set, revised when the track changes.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import plugins
from app.db.models import Target, TargetRevision
from app.objective import direction


class TargetRefused(ValueError):
    """The target cannot be made as given: `problems` say where."""

    def __init__(self, message: str, problems: list[dict[str, str]] | None = None):
        super().__init__(message)
        self.problems = problems or []


_OPS = ("<", "<=", ">", ">=")

# Canonical keys of a stored TargetRevision document (shared by Core Targets
# and plugin `track_targets` hooks). Plugin-only track policies stay outside
# this contract unless Core Workspaces honor them.
TARGET_DOCUMENT_KEYS: frozenset[str] = frozenset({
    "model",
    "checkpoints",
    "card_type",
    "images",
    "benchmark",
    "validation_dataset",
    "objective",
    "redlines",
    "quality",
    "metric_rules",
    "accepted_benchmark_hashes",
    "track_revision",
    "model_path",
})


def _objective(raw: Any) -> dict[str, str]:
    if isinstance(raw, str):
        raw = {"metric": raw}
    if not isinstance(raw, dict) or not raw.get("metric"):
        raise TargetRefused("a target needs an objective metric",
                            [{"path": "/objective", "message": "expected a metric name"}])
    metric = str(raw["metric"])
    return {"metric": metric,
            "direction": direction({"target_metric": metric, "direction": raw.get("direction")})}


def _redlines(raw: Any) -> list[dict[str, Any]]:
    out = []
    for i, line in enumerate(raw or []):
        known = {"metric", "op", "value", "relative_to", "factor", "source"}
        if not isinstance(line, dict) or set(line) - known:
            raise TargetRefused("a redline has metric, op and value",
                                [{"path": f"/redlines/{i}", "message": "unknown fields"}])
        if not line.get("metric") or line.get("op") not in _OPS or not isinstance(
            line.get("value"), (int, float)
        ):
            raise TargetRefused("a redline has metric, op and value",
                                [{"path": f"/redlines/{i}", "message": "incomplete"}])
        out.append({"metric": str(line["metric"]), "op": line["op"],
                    "value": float(line["value"]), "source": line.get("source") or "user"})
    return out


def document_from_input(body: dict[str, Any], benchmark_hash: str) -> dict[str, Any]:
    """A TargetInput as the stored document. `benchmark` is a locked
    benchmark's id, whose LLMBench hash the caller looked up."""
    model = body.get("model") or {}
    missing = [k for k in ("model", "card_type", "benchmark", "objective") if not body.get(k)]
    if missing or not model.get("hf_id"):
        raise TargetRefused(f"a target needs {', '.join(missing or ['model.hf_id'])}",
                            [{"path": f"/{k}", "message": "required"}
                             for k in missing or ["model/hf_id"]])
    if not isinstance(body["benchmark"], str):
        raise TargetRefused("name a locked benchmark by id; POST /benchmarks makes one",
                            [{"path": "/benchmark", "message": "expected a benchmark id"}])
    return {
        "model": {"hf_id": str(model["hf_id"]), "served_name": str(model.get("served_name") or "")},
        "checkpoints": list(body.get("checkpoints") or []),
        "card_type": str(body["card_type"]),
        "images": [{"tag": str(i), "digest": ""} for i in body.get("images") or []],
        "benchmark": {"id": body["benchmark"], "benchmark_hash": benchmark_hash},
        "validation_dataset": None,
        "track_revision": None,
        "objective": _objective(body["objective"]),
        "redlines": _redlines(body.get("redlines")),
        "metric_rules": {},
        "quality": [{"task": str(q.get("task")), "floor": q.get("floor")}
                    for q in body.get("quality") or [] if isinstance(q, dict)],
        "accepted_benchmark_hashes": [benchmark_hash] if benchmark_hash else [],
        # Where the weights are, on the machines the target runs on. Not part
        # of what is measured; the drivers need it.
        "model_path": str(body.get("model_path") or ""),
    }


def create(session: Session, document: dict[str, Any], *, actor: str, track: str = "") -> Target:
    target = Target(track=track, latest_revision=1, created_by=actor[:128])
    session.add(target)
    session.flush()
    session.add(TargetRevision(target_id=target.id, revision=1, document=document,
                               created_by=actor[:128]))
    session.flush()
    return target


def revise(session: Session, target: Target, document: dict[str, Any], *, actor: str) -> int:
    target.latest_revision += 1
    session.add(TargetRevision(target_id=target.id, revision=target.latest_revision,
                               document=document, created_by=actor[:128]))
    session.flush()
    return target.latest_revision


def revision(session: Session, target: Target, number: int | None = None) -> TargetRevision:
    return session.scalars(select(TargetRevision).where(
        TargetRevision.target_id == target.id,
        TargetRevision.revision == (number or target.latest_revision),
    )).one()


def of_track(session: Session, slug: str, *, actor: str) -> Target:
    """The track's target, at a revision matching the track as it is now."""
    found = None
    for plugin in plugins.enabled():
        if plugin.track_targets is not None:
            found = plugin.track_targets(session, slug)
            if found is not None:
                break
    if found is None:
        raise TargetRefused(f"no track {slug}", [{"path": "/target/track", "message": "unknown"}])
    document = {"validation_dataset": None, "checkpoints": [], "quality": [],
                "metric_rules": {}, "model_path": "",
                **found}
    target = session.scalars(select(Target).where(Target.track == slug)).first()
    if target is None:
        return create(session, document, actor=actor, track=slug)
    if revision(session, target).document != document:
        revise(session, target, document, actor=actor)
    return target


def out(target: Target, rev: TargetRevision) -> dict[str, Any]:
    doc = dict(rev.document or {})
    doc.pop("model_path", None)
    return {
        "id": str(target.id),
        "revision": rev.revision,
        **doc,
        "track": target.track or None,
        "created_at": rev.created_at.isoformat() if rev.created_at else None,
        "actor": rev.created_by,
    }
