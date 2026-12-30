"""Workspaces: a tuning run on cards held until a deadline.

    ready ─confirm─▶ waiting ─allocation held─▶ running ─stop/deadline/budget─▶ stopping ─▶ stopped
      └──────────────────────── stop ────────────────────────────────────────────────────▶ stopped

- A workspace's cards are one allocation (app/control/orchestrator/
  allocations.py), asked for at confirm and held from the queue's grant
  until the workspace's deadline.
- Its agent measures only with jobs on that allocation and declares results.
  A job measures one config from launch to release; or the agent keeps a
  config up as a deployment (a "deploy" job) and benchmarks it as often as
  it likes ("bench" jobs). Deployments draw on the allocation's cards like
  jobs do; the grant caps their cards and their number.
  A result declared `final` gets a final check (a job on the same
  benchmark); it becomes final only if that holds.
- Stop asks the agent to release what it started within a grace period;
  after it, and at the deadline, the platform cancels what is left, releases
  the allocation and the workspace is stopped, with an outcome: completed (a
  final result holds), deadline, budget, stopped, failed.

`advance` moves every live workspace one step; the worker calls it each tick.
"""

from __future__ import annotations

import logging
import math
import statistics
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import Session

from app.control.orchestrator import allocations as alloc_book
from app.control.orchestrator import jobs as job_book
from app.control.orchestrator.lifecycle import as_utc, now
from app.core import apikeys
from app.db.models import (
    JOB_TERMINAL,
    Allocation,
    AllocationStatus,
    ApiKey,
    ConfigRecord,
    Event,
    Job,
    JobMode,
    JobStatus,
    Node,
    Result,
    Run,
    RunStatus,
    Target,
    Workspace,
    WorkspaceMessage,
    WorkspaceResult,
    WorkspaceStatus,
)
from app.evaluation.base import EvaluatorRejected
from app.evaluation.benchmark_pin import verify_result, workspace_pin, workspace_rules
from app.evaluation.llmbench import module_reports
from app.evaluation.measurement_comparison import (
    MeasurementEvidence,
    compare_measurements,
    frozen_dataset,
    protocol_differences,
)
from app.evaluation.point_values import ref_key
from app.evaluation.track_metrics import comparison, only_metric_rejection, target_verdict
from app.measures import Reader
from app.objective import sort_key
from app.workspaces import metering
from app.workspaces import targets as target_book

logger = logging.getLogger(__name__)

# How long an agent has to release what it started after a stop notice.
STOP_GRACE = timedelta(minutes=5)
# Heartbeats missed before the agent reads as stalled.
STALL_BEATS = 3
LIVE = (WorkspaceStatus.WAITING.value, WorkspaceStatus.RUNNING.value,
        WorkspaceStatus.STOPPING.value)


class WorkspaceRefused(ValueError):
    def __init__(self, message: str, problems: list[dict[str, str]] | None = None,
                 code: str = "invalid", status: int = 422):
        super().__init__(message)
        self.problems = problems or []
        self.code = code
        self.status = status


def _event(session: Session, ws: Workspace, kind: str, **payload) -> None:
    actor = str(payload.get("actor") or payload.get("by") or "worker")[:64]
    session.add(Event(actor=actor, kind=f"workspace_{kind}", workspace_id=ws.id,
                      payload={"workspace": ws.id, **payload}))


def notice(session: Session, ws: Workspace, body: dict[str, Any], *, to: str = "agent") -> None:
    """A notice from the platform: in the agent's inbox, and in the
    workspace's events for whoever follows those."""
    session.add(WorkspaceMessage(workspace_id=ws.id, author="platform", to=to, kind="notice",
                                 body=body, created_at=now()))
    (kind, data), = body.items() if len(body) == 1 else (("notice", body),)
    _event(session, ws, "notice", notice=kind, **(data if isinstance(data, dict) else {}))


# A deployment that has served nothing of the agent's this long is pointed
# out to it, once; never released for it.
IDLE_DEPLOYMENT = timedelta(minutes=20)
# The share of the LLM grant at which the agent is told it is running out.
BUDGET_NEAR = 0.8


def _told(session: Session, ws: Workspace, kind: str) -> list[dict[str, Any]]:
    return [m.body[kind] for m in session.scalars(select(WorkspaceMessage).where(
        WorkspaceMessage.workspace_id == ws.id, WorkspaceMessage.kind == "notice",
    )) if kind in (m.body or {})]


def llm_budget_error(ws: Workspace) -> str | None:
    grant = (ws.grant or {}).get("llm") or {}
    tokens = grant.get("tokens")
    if tokens is not None and total_llm_tokens(ws) >= int(tokens):
        return f"LLM token budget exceeded ({total_llm_tokens(ws)} / {tokens})"
    cost = grant.get("cost_usd")
    spent = float(ws.llm_cost_usd or 0.0)
    if cost is not None and spent >= float(cost):
        return f"LLM cost budget exceeded (${spent:.4f} / ${float(cost):.4f})"
    return None


def total_llm_tokens(ws: Workspace) -> int:
    return (
        int(ws.llm_input_tokens or 0)
        + int(ws.llm_cached_input_tokens or 0)
        + int(ws.llm_output_tokens or 0)
    )


def _allocated_cards(session: Session, ws: Workspace) -> int:
    if ws.allocation_id:
        alloc = session.get(Allocation, ws.allocation_id)
        if alloc is not None:
            if alloc.held_cards:
                return sum(len(v) for v in alloc.held_cards.values())
            return int(alloc.cards or 0) * max(1, int(alloc.nodes_count or 1))
    grant = ws.grant or {}
    if grant.get("cards_per_node") is not None:
        return int(grant["cards_per_node"]) * max(1, int(grant.get("nodes_count") or 1))
    if grant.get("cards_per_run") is not None:
        return int(grant["cards_per_run"])
    return sum(int(c.get("count") or 0) for c in (grant.get("cards") or []))


def _update_gpu_hours(session: Session, ws: Workspace) -> None:
    cards = _allocated_cards(session, ws)
    ws.gpu_hours = round(run_hours(ws) * cards, 4)


def _notices(session: Session, ws: Workspace) -> None:
    """What the agent should hear while it runs: the LLM grant nearly spent,
    and deployments standing idle."""
    llm_grant = (ws.grant or {}).get("llm") or {}
    tokens = llm_grant.get("tokens")
    used = total_llm_tokens(ws)
    if tokens and used >= BUDGET_NEAR * tokens and not _told(session, ws, "budget_near"):
        notice(session, ws, {"budget_near": {"used": used, "limit": tokens}})
    cost_cap = llm_grant.get("cost_usd")
    if (
        cost_cap
        and float(ws.llm_cost_usd or 0.0) >= BUDGET_NEAR * float(cost_cap)
        and not _told(session, ws, "budget_near")
    ):
        notice(
            session,
            ws,
            {
                "budget_near": {
                    "cost_usd": round(float(ws.llm_cost_usd or 0.0), 6),
                    "limit_usd": cost_cap,
                }
            },
        )
    told = {str(t.get("deployment")) for t in _told(session, ws, "idle_deployment")}
    moment = now()
    for d in deployments(session, ws, live_only=True):
        if str(d.id) in told or d.status != JobStatus.SERVING.value:
            continue
        since = deployment_out(session, d).get("idle_since")
        if since and moment - as_utc(datetime.fromisoformat(since)) >= IDLE_DEPLOYMENT:
            notice(session, ws, {"idle_deployment": {
                "deployment": str(d.id), "cards": job_book.cards_of(d),
                "idle_minutes": int((moment - as_utc(datetime.fromisoformat(since)))
                                    .total_seconds() // 60)}})


# A run that reaches its deadline still ends with a final result when it has a
# declared best (decision 46): time for one fresh launch and benchmark is kept
# back, and when it comes the platform runs the final check on the declared
# best, unless the agent has declared a final result already.
FINAL_RESERVE_MIN = 30.0
# The final check's own modules (the quality tasks), on top of the search
# benchmark's, when the target splits them off.
FINAL_QUALITY_MIN = 40.0
FINAL_WARNING = timedelta(minutes=15)


def final_check_reserve(session: Session, ws: Workspace) -> timedelta:
    """How long before the deadline the final check starts: one measurement
    as long as this workspace's have taken (half again, for a cold launch),
    plus the final check's quality tasks; at most half the grant."""
    took = sorted((as_utc(j.finished_at) - as_utc(j.started_at)).total_seconds() / 60
                  for j in _jobs(session, ws)
                  if j.mode in ("measure", "bench") and j.status == JobStatus.DONE.value
                  and j.started_at and j.finished_at)
    minutes = max(FINAL_RESERVE_MIN, 1.5 * took[len(took) // 2]) if took else FINAL_RESERVE_MIN
    if target_document(session, ws).get("final_benchmark"):
        minutes += FINAL_QUALITY_MIN
    return timedelta(minutes=min(minutes, _grant_minutes(ws) / 2))


def _lock_final_choice(session: Session, ws: Workspace) -> list[WorkspaceResult]:
    """Serialize the deadline worker and the API before choosing a result."""
    session.flush()
    if session.get_bind().dialect.name == "sqlite":
        from sqlalchemy import update

        # SQLite ignores FOR UPDATE. Acquire its write lock before reading.
        session.execute(update(Workspace).where(Workspace.id == ws.id)
                        .values(status=Workspace.status).execution_options(synchronize_session=False))
    session.refresh(ws, with_for_update=True)
    # The worker may have cached results before a concurrent request committed.
    return list(session.scalars(select(WorkspaceResult).where(
        WorkspaceResult.workspace_id == ws.id).execution_options(populate_existing=True)))


def _has_final_check(rows: list[WorkspaceResult]) -> bool:
    return any(r.declared == "final" or r.final_check_status in ("running", "passed")
               for r in rows)


def _final_check_due(session: Session, ws: Workspace, moment) -> None:
    deadline = as_utc(ws.deadline)
    if deadline is None:
        return
    rows = list(session.scalars(select(WorkspaceResult).where(
        WorkspaceResult.workspace_id == ws.id)))
    if _has_final_check(rows):
        return
    starts = deadline - final_check_reserve(session, ws)
    if moment < starts:
        if moment >= starts - FINAL_WARNING and not _told(session, ws, "final_check_soon"):
            notice(session, ws, {"final_check_soon": {
                "at": starts.isoformat(),
                "text": "the platform will run the final check on your declared best then; "
                        "declare the result you want checked (or declare one final) before"}})
        return
    if moment >= deadline:
        return
    rows = _lock_final_choice(session, ws)
    if (ws.status != WorkspaceStatus.RUNNING.value or as_utc(ws.deadline) != deadline
            or _has_final_check(rows)):
        return
    best = next((r for r in rows if r.declared == "best"), None)
    told = _told(session, ws, "final_check_due")
    if best is None:
        if not told:
            notice(session, ws, {"final_check_due": {
                "result": None, "text": "no declared best: the run ends without a final result "
                                        "unless you declare one before the deadline"}})
        return
    # Retries for interrupted infrastructure run inside the same job. A
    # terminal failure is evidence the agent must see before spending more.
    if best.final_check_status == "failed":
        return
    # A best declared after the reserve began is checked at once: late, but a
    # final result the check may still finish in time for.
    notice(session, ws, {"final_check_due": {
        "result": str(best.id), "config": str(best.config_id),
        "text": "the deadline is near: the platform runs the final check on the declared best"}})
    _start_final_check(session, ws, best, actor="platform")


# -- making one -----------------------------------------------------------------


def _grant_error(key: str, message: str) -> WorkspaceRefused:
    return WorkspaceRefused(message, [{"path": "/grant/" + key, "message": message}])


def _placement_keys(raw: dict[str, Any]) -> None:
    # A legacy pin or size must never silently turn into a default allocation.
    for key in ("machine", "machines", "machine_id", "machine_ids", "pinned_machine_id",
                "pinned_machine_ids"):
        if key in raw:
            raise _grant_error(key, "use a pool and candidate nodes instead of a machine pin")
    for key in ("llm_tokens", "llm_cost_usd"):
        if key in raw:
            raise _grant_error(key, "set LLM limits in grant.llm.tokens or grant.llm.cost_usd")
    if "cards" in raw:
        raise _grant_error("cards", "use cards_per_node and nodes_count instead of cards")
    for names in (("pool", "pool_id"), ("nodes", "node_ids", "pinned_node_ids"),
                  ("cards_per_node", "min_cards", "cards_per_run")):
        supplied = [key for key in names if key in raw]
        if len(supplied) > 1:
            raise _grant_error(supplied[1], "specify only one of " + ", ".join(names))


def _finite_number(value: Any) -> bool:
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _llm_grant(llm: Any) -> dict[str, Any]:
    if llm is None:
        return {}
    if not isinstance(llm, dict):
        raise _grant_error("llm", "expected an object with tokens or cost_usd")
    out: dict[str, Any] = {}
    for key, value in llm.items():
        if key not in ("tokens", "cost_usd"):
            raise _grant_error(f"llm/{key}", "unknown LLM budget field, use tokens or cost_usd")
        if value is None:
            continue
        if key == "tokens":
            if type(value) is not int or value < 0:
                raise _grant_error("llm/tokens", "expected a nonnegative integer")
            out[key] = value
        else:
            if not _finite_number(value) or value < 0:
                raise _grant_error("llm/cost_usd", "expected a finite nonnegative number")
            out[key] = float(value)
    return out


def _constrain_grant(session, raw, binding):
    """A caller may narrow a track's live placement but never discard its pins."""
    from app.control import pools

    if not isinstance(raw, dict):
        return raw
    pin = binding.get("placement") or {}
    _placement_keys(raw)
    pool = raw.get("pool_id") or raw.get("pool")
    nodes = raw.get("node_ids") or raw.get("nodes") or raw.get("pinned_node_ids")
    if raw.get("candidate_pool_ids"):
        if pool or nodes or pin.get("pool_id") or pin.get("node_ids"):
            raise WorkspaceRefused("alternative pools would widen a placement restriction")
        ids = raw["candidate_pool_ids"]
        if not isinstance(ids, list) or any(
            (p := pools.resolve_pool(session, ref)) is None or p.gpu_type != pin["gpu_type"]
            for ref in ids
        ):
            raise WorkspaceRefused("alternative pools must match the track card type")
        return raw
    try:
        resolved, allowed = pools.resolve_placement(
            session, pool_ref=pool, node_refs=nodes, parent_pool_id=pin.get("pool_id"),
            parent_node_ids=pin.get("node_ids"), allow_empty=not pin.get("pool_id"),
        )
    except pools.PlacementRefused as exc:
        raise WorkspaceRefused(str(exc), exc.problems) from exc
    if resolved:
        if resolved.gpu_type != pin["gpu_type"]:
            raise WorkspaceRefused("pool does not match the track card type")
        aliases = ("pool_id", "node_ids", "pinned_node_ids")
        clean = {k: v for k, v in raw.items() if k not in aliases}
        return {**clean, "pool": resolved.id, "nodes": [n.id for n in allowed]}
    from app.db.models import Pool

    ids = list(session.scalars(select(Pool.id).where(Pool.gpu_type == pin["gpu_type"])
                               .order_by(Pool.id)))
    return {**raw, "candidate_pool_ids": ids}


def _grant(raw: Any, session: Session | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise WorkspaceRefused("a workspace needs a grant",
                               [{"path": "/grant", "message": "required"}])
    hours = raw.get("hours")
    if not _finite_number(hours) or hours <= 0:
        raise WorkspaceRefused("the grant needs hours",
                               [{"path": "/grant/hours", "message": "expected a positive number"}])
    # Allocation.minutes is a signed SQL integer. Fail before creating the workspace.
    if hours * 60 >= 2**31:
        raise _grant_error("hours", "duration exceeds the allocation minute limit")
    limit = raw.get("max_candidates")
    if limit is not None and (type(limit) is not int or limit < 0):
        raise WorkspaceRefused(
            "max_candidates is a nonnegative whole number",
            [{"path": "/grant/max_candidates", "message": "expected an integer >= 0"}],
        )
    llm_out = _llm_grant(raw.get("llm"))
    _placement_keys(raw)

    # Unified Cluster -> Pool -> Node grant:
    # {pool, nodes?: [...], nodes_count?: 1, cards_per_node: K, gang_name?: "", hours, llm}
    from app.control import pools as pool_book

    pool_ref = raw.get("pool") if raw.get("pool") is not None else raw.get("pool_id")
    node_refs = raw.get("nodes") or raw.get("node_ids") or raw.get("pinned_node_ids") or []
    if not isinstance(node_refs, list):
        raise WorkspaceRefused("nodes must be a list")
    if session is None:
        raise WorkspaceRefused("placement validation requires a DB session")
    alternatives = raw.get("candidate_pool_ids") or []
    try:
        shape = pool_book.placement_shape(
            raw, default_cards=1 if raw.get("cards_per_node") != 0 else 0
        )
        if alternatives:
            if not isinstance(alternatives, list) or node_refs or pool_ref or shape.gang_name:
                raise WorkspaceRefused("alternative pools cannot override an explicit pin")
            pools = [pool_book.resolve_pool(session, ref) for ref in alternatives]
            if any(p is None for p in pools) or len({p.gpu_type for p in pools}) != 1:
                raise WorkspaceRefused("alternative pools must have the same GPU type")
            pool, pinned_nodes = None, []
        else:
            pool, pinned_nodes = pool_book.resolve_placement(
                session, pool_ref=pool_ref, node_refs=node_refs
            )
    except pool_book.PlacementRefused as exc:
        problems = [{**p, "path": "/grant" + p["path"]} for p in exc.problems]
        raise WorkspaceRefused(str(exc), problems, code=exc.code, status=exc.status) from exc
    if pinned_nodes and shape.nodes_count > len(pinned_nodes):
        raise WorkspaceRefused(
            f"nodes_count ({shape.nodes_count}) exceeds pinned nodes ({len(pinned_nodes)})",
            [{"path": "/grant/nodes_count", "message": "exceeds pinned nodes"}],
        )
    return {
        "pool_id": pool.id if pool else None,
        "pool": pool.name if pool else None,
        **({"candidate_pool_ids": list(dict.fromkeys(p.id for p in pools)),
            "gpu_type": pools[0].gpu_type} if alternatives else {}),
        "node_ids": [n.id for n in pinned_nodes],
        "nodes": [n.name for n in pinned_nodes],
        "nodes_count": shape.nodes_count,
        "cards_per_node": shape.cards_per_node,
        "gang_name": shape.gang_name,
        **({"max_gpus": shape.max_gpus} if shape.max_gpus is not None else {}),
        "hours": float(hours),
        "llm": llm_out,
        "max_deployments": _max_deployments(raw.get("max_deployments")),
        **({"max_candidates": limit} if limit is not None else {}),
    }


def _max_deployments(raw: Any) -> int | None:
    if raw is None:
        return None
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 1:
        raise WorkspaceRefused("max_deployments is a positive whole number",
                               [{"path": "/grant/max_deployments", "message": "expected >= 1"}])
    return raw


VALIDATION = "validation"


def _held_out_search(session: Session, raw: Any) -> list[str]:
    """The ids of `{"held_out": {"search_on": [...]}}`: frozen datasets, each once."""
    from app.db.models import DatasetRecord

    given = (raw.get("held_out") or {}).get("search_on") if isinstance(raw, dict) else None
    if not isinstance(given, list) or not given:
        raise WorkspaceRefused("held_out names at least one dataset to search on",
                               [{"path": "/search/datasets/held_out/search_on",
                                 "message": "expected a list of dataset ids"}])
    out: list[str] = []
    for i, ref in enumerate(given):
        row = session.get(DatasetRecord, int(str(ref))) if str(ref).isdigit() else None
        path = f"/search/datasets/held_out/search_on/{i}"
        if row is None:
            raise WorkspaceRefused(f"no dataset {ref}", [{"path": path, "message": "unknown"}],
                                   code="not_found", status=404)
        if row.status != "frozen":
            raise WorkspaceRefused(f"dataset {ref} is {row.status}; a search dataset is frozen",
                                   [{"path": path, "message": row.status}],
                                   code="state_conflict", status=409)
        if str(row.id) not in out:
            out.append(str(row.id))
    return out


def _search(session: Session, raw: Any, *, setup: bool = False) -> dict[str, Any]:
    raw = raw or {}
    start = raw.get("start") or {}
    if not isinstance(start, dict) or "config" not in start:
        raise WorkspaceRefused(
            "v1 starts from a config id; starting from a live replica comes with Setup",
            [{"path": "/search/start", "message": "expected {\"config\": \"<id>\"}"}],
            code="not_supported" if start else "invalid",
        )
    ids = [start["config"], *(raw.get("bases") or [])]
    for i, ref in enumerate(ids):
        if not str(ref).isdigit() or session.get(ConfigRecord, int(str(ref))) is None:
            path = "/search/start/config" if i == 0 else f"/search/bases/{i - 1}"
            raise WorkspaceRefused(f"no config {ref}", [{"path": path, "message": "unknown"}],
                                   code="not_found", status=404)
    datasets = raw.get("datasets") or VALIDATION
    if datasets in (VALIDATION, {VALIDATION: {}}):
        mode, names = {VALIDATION: {}}, [VALIDATION]
    elif isinstance(datasets, dict) and "held_out" in datasets:
        if not setup:
            raise WorkspaceRefused(
                "held-out search datasets are locked by Setup: create the workspace with "
                "target.workload and target.measurement",
                [{"path": "/search/datasets", "message": "needs Setup"}], code="not_supported")
        names = _held_out_search(session, datasets)
        mode = {"held_out": {"search_on": names}}
    else:
        raise WorkspaceRefused("search datasets are \"validation\" or "
                               "{\"held_out\": {\"search_on\": [...]}}; "
                               "sampled ones come later",
                               [{"path": "/search/datasets", "message": "not supported yet"}],
                               code="not_supported")
    out = {
        "start": str(start["config"]),
        "start_source": {"config_id": str(start["config"]), "kind": "explicit"},
        "bases": [str(b) for b in raw.get("bases") or []],
        "levers": {k: (v if isinstance(v, dict) else {"allowed": bool(v)})
                   for k, v in (raw.get("levers") or {}).items()},
        "stop": {"plateau_hours": (raw.get("stop") or {}).get("plateau_hours")},
        "notes": str(raw.get("notes") or ""),
        "datasets": mode,
        "search_datasets": names,
        "submit": raw.get("submit") or "off",
    }
    if raw.get("benchmarks"):
        out["benchmarks"] = dict(raw["benchmarks"])
    return out


def search_datasets(ws: Workspace) -> list[str]:
    return list((ws.search or {}).get("search_datasets") or [VALIDATION])


def held_out(ws: Workspace) -> bool:
    """The agent searches on other datasets; the validation one is the final check's."""
    return search_datasets(ws) != [VALIDATION]


def search_dataset_label(ws: Workspace, dataset: Any) -> str:
    return str(dataset) if dataset not in (None, "") else search_datasets(ws)[0]


def search_benchmark(session: Session, ws: Workspace, dataset: Any) -> tuple[str, dict]:
    """(dataset label, benchmark {id, benchmark_hash}) a search job replays."""
    names = search_datasets(ws)
    label = search_dataset_label(ws, dataset)
    if label == VALIDATION and held_out(ws):
        raise WorkspaceRefused(
            "the validation dataset is held out for the final check; search on "
            f"{', '.join(names)}", [{"path": "/dataset", "message": "held out"}],
            code="held_out", status=409)
    if label not in names:
        raise WorkspaceRefused(f"dataset {label} is not one of this workspace's search datasets "
                               f"({', '.join(names)})",
                               [{"path": "/dataset", "message": "not a search dataset"}])
    if label == VALIDATION:
        return label, target_document(session, ws)["benchmark"]
    return label, (ws.search.get("benchmarks") or {})[label]


def create(
    session: Session, body: dict[str, Any], *, owner, actor: str, agent: dict[str, Any],
    idempotency_key: str | None = None,
    track_revision_id: str | None = None,
) -> Workspace:
    """A workspace ready to run, or a draft Setup builds (app/workspaces/setup.py).
    `agent` is the resolved agent kind."""
    from app.core.auth import managed_evaluation
    from app.workspaces import setup

    target_in = body.get("target")
    if not isinstance(target_in, dict):
        raise WorkspaceRefused("a workspace needs a target",
                               [{"path": "/target", "message": "required"}])
    if "model" in target_in:
        return setup.create_draft(session, body, owner=owner, actor=actor, agent=agent,
                                  idempotency_key=idempotency_key)
    binding = None
    if "track" in target_in:
        try:
            binding = target_book.track_binding(session, str(target_in["track"]))
            target = (
                session.get(Target, binding["target_id"]) if binding
                else target_book.of_track(session, str(target_in["track"]), actor=actor)
            )
        except target_book.TargetRefused as exc:
            raise WorkspaceRefused(str(exc), exc.problems, code="not_found", status=404) from exc
        revision = binding["target_revision"] if binding else target.latest_revision
        if binding:
            track_revision_id = binding["revision_id"]
            body = {**body, "grant": _constrain_grant(session, body.get("grant"), binding)}
    elif "id" in target_in:
        target = (session.get(Target, int(str(target_in["id"])))
                  if str(target_in["id"]).isdigit() else None)
        if target is None:
            raise WorkspaceRefused(f"no target {target_in['id']}",
                                   [{"path": "/target/id", "message": "unknown"}],
                                   code="not_found", status=404)
        revision = int(target_in.get("revision") or target.latest_revision)
        if target.track_id and not track_revision_id:
            binding = target_book.track_binding(session, target.track)
            if (not binding or binding["target_id"] != target.id
                    or binding["target_revision"] != revision):
                raise WorkspaceRefused("use a published track to select a tuning revision")
            track_revision_id = binding["revision_id"]
            body = {**body, "grant": _constrain_grant(session, body.get("grant"), binding)}
    else:
        raise WorkspaceRefused(
            "v1 takes a target by id or a track; building one from a model comes with Setup",
            [{"path": "/target", "message": "expected {id} or {track}"}], code="not_supported")
    if (target_in.get("track_revision") is not None
            and target_in["track_revision"] != track_revision_id):
        raise WorkspaceRefused(
            "the track changed after this workspace was drafted; refresh the draft",
            [{"path": "/target/track_revision", "message": "stale revision"}],
            code="state_conflict", status=409,
        )
    if setup.wants_setup(body):
        ws = setup.create_draft(session, body, owner=owner, actor=actor, agent=agent,
                                idempotency_key=idempotency_key, target_id=target.id,
                                revision=revision)
        ws.track_revision_id = track_revision_id
        return ws
    search = _search(session, body.get("search"))
    reference = (binding or {}).get("reference")
    if reference and reference["config_id"] == search["start"]:
        search["start_source"] = {
            "kind": "track_reference", "track_id": binding["track_id"],
            "revision": track_revision_id, **reference,
        }
    hands_off = bool(body.get("hands_off", False))
    isolated = bool(body.get("isolated", False))
    ws = Workspace(
        name=str(body.get("name") or "")[:255],
        owner_id=owner.id,
        owner=owner.username,
        labels=[str(label) for label in body.get("labels") or []],
        status=WorkspaceStatus.READY.value,
        target_id=target.id,
        target_revision=revision,
        track_revision_id=track_revision_id,
        search=search,
        grant=_grant(body.get("grant"), session),
        agent=agent,
        isolated=isolated,
        hands_off=hands_off,
        brief={"status": "skipped"} if hands_off else {},
        annotations=dict(body.get("annotations") or {}),
        idempotency_key=idempotency_key,
        created_at=now(),
        updated_at=now(),
    )
    if managed_evaluation(ws):
        llm = metering.managed_llm_snapshot(session, (agent.get("llm") or {}).get("endpoint"))
        if llm["endpoint"] is not None and llm["model"] is None:
            raise WorkspaceRefused("managed endpoint is unavailable", code="llm_unavailable")
        if (ws.grant.get("llm") or {}).get("cost_usd") is not None and llm["rates_usd"] is None:
            raise WorkspaceRefused(
                "a USD limit requires USD input and output rates", code="llm_unavailable"
            )
        ws.agent = {**agent, "llm": llm}
        ws.annotations = metering.public_annotations(ws)
    session.add(ws)
    session.flush()
    _event(session, ws, "created", actor=actor)
    return ws


def issue_token(session: Session, ws: Workspace) -> str:
    """A new workspace token (the old ones are revoked), shown once."""
    from app.core.auth import managed_evaluation

    expires_at = None
    if managed_evaluation(ws):
        expires_at = as_utc(ws.deadline)
        if ws.status != WorkspaceStatus.RUNNING.value or not expires_at or expires_at <= now():
            raise WorkspaceRefused("a managed token needs a live allocation")
    _revoke_tokens(session, ws)
    plaintext, prefix, digest = apikeys.mint()
    session.add(ApiKey(name=f"workspace-{ws.id}", prefix=prefix, key_hash=digest,
                       owner_id=ws.owner_id, workspace_id=ws.id, expires_at=expires_at))
    return plaintext


def _revoke_tokens(session: Session, ws: Workspace) -> None:
    for key in session.scalars(select(ApiKey).where(
        ApiKey.workspace_id == ws.id, ApiKey.revoked_at.is_(None)
    )):
        key.revoked_at = now()


# -- its life -----------------------------------------------------------------------


def _target_images(doc: dict[str, Any]) -> list[str]:
    # Target revisions store tags. Old documents may still use the Track field.
    return [tag for image in doc.get("images") or [] if isinstance(image, dict)
            if (tag := str(image.get("tag") or image.get("image") or "").strip())]


def _placement_context(session: Session, ws: Workspace) -> dict[str, Any]:
    doc = target_document(session, ws)
    return {
        "candidate_pool_ids": list(ws.grant.get("candidate_pool_ids") or []),
        "gpu_type": ws.grant.get("gpu_type") or "",
        "model_path": doc.get("model_path") or "",
        "image": next(iter(_target_images(doc)), ""),
    }


def confirm(session: Session, ws: Workspace, *, actor: str,
            body: dict[str, Any] | None = None, cpu_only: bool = False) -> None:
    """Ready → waiting: the allocation joins the queue. Refused while the
    agent's Brief has a blocking question open; keeps the plan as edited."""
    from app.workspaces import brief as brief_book

    if ws.status != WorkspaceStatus.READY.value:
        raise WorkspaceRefused(f"workspace is {ws.status}, not ready", code="state_conflict",
                               status=409)
    for key, value in (body or {}).items():
        if key != "plan" or not isinstance(value, str) or ws.hands_off:
            message = ("omit the confirmation body for a hands-off workspace" if ws.hands_off
                       else "confirmation only accepts a plan string, not workspace changes")
            raise WorkspaceRefused(message, [{"path": f"/{key}", "message": message}])
    from app.control import pools as pool_book

    grant = ws.grant
    pool_id = grant.get("pool_id")
    node_ids = [int(i) for i in (grant.get("node_ids") or [])]
    nodes_count = max(1, int(grant.get("nodes_count") or 1))
    cards_needed = int(
        grant.get("cards_per_node")
        if grant.get("cards_per_node") is not None
        else grant.get("cards_per_run", 1)
    )
    gang_name = str(grant.get("gang_name") or "").strip()
    candidates = pool_book.grant_nodes(session, grant)
    if not candidates:
        raise WorkspaceRefused(
            "the workspace's pool has no registered nodes",
            [{"path": "/grant", "message": "no nodes"}],
            code="invalid",
            status=422,
        )
    if len(candidates) < nodes_count:
        raise WorkspaceRefused(
            f"pool has {len(candidates)} node(s), needs {nodes_count}",
            [{"path": "/grant/nodes_count", "message": "insufficient nodes"}],
            code="invalid",
            status=422,
        )
    if not cpu_only and cards_needed <= 0:
        raise WorkspaceRefused("a GPU workspace needs at least one card per node")
    fitting = [n for n in candidates if not pool_book.capacity_problem(n, cards_needed, live=False)]
    if not pool_book.placement_groups(fitting, nodes_count=nodes_count, gang_name=gang_name):
        raise WorkspaceRefused(
            f"no node group fits {nodes_count} node(s) with {cards_needed} cards each",
            [{"path": "/grant/cards_per_node", "message": "exceeds pool capacity"}],
            code="invalid",
            status=422,
        )
    if cpu_only and (cards_needed or nodes_count != 1 or not ws.isolated or not ws.hands_off):
        raise WorkspaceRefused("CPU checks require a single isolated, hands-off zero-card grant")
    if not ws.hands_off:
        brief_book.confirm(session, ws, body or {}, actor=actor)
    row = alloc_book.request_allocation(
        session,
        pool_id=pool_id,
        node_ids=node_ids,
        nodes_count=nodes_count,
        gang_name=gang_name,
        cards=cards_needed,
        minutes=max(1, int(grant["hours"] * 60)),
        # Internal placement flag, never copied from a user-supplied grant or annotations.
        annotations={**_placement_context(session, ws), "cpu_only": True}
        if cpu_only else _placement_context(session, ws),
        origin_kind="workspace",
        origin_ref=f"workspace {ws.id}",
        actor=actor,
    )
    ws.allocation_id = row.id
    ws.status = WorkspaceStatus.WAITING.value
    ws.updated_at = now()
    _event(session, ws, "confirmed", actor=actor, allocation=row.id)


def _stop_grace(ws: Workspace) -> timedelta:
    from app.core.auth import managed_evaluation

    # A managed task loses its token and pod on stop. Only the worker can
    # release its deployments, even if it was a user who cancelled the check.
    if ws.stop_reason in ("agent", "deadline") or managed_evaluation(ws):
        return timedelta(0)
    return STOP_GRACE


def request_stop(session: Session, ws: Workspace, *, by: str, reason: str) -> None:
    """Stop the run, allowing an active external agent time to release its jobs."""
    if ws.status in (WorkspaceStatus.STOPPED.value,):
        return
    if ws.status in (WorkspaceStatus.READY.value, WorkspaceStatus.WAITING.value,
                     WorkspaceStatus.DRAFT.value, WorkspaceStatus.PAUSED.value):
        ws.stop_reason = reason
        _finish(session, ws)
        return
    if ws.stop_requested_at is None:
        ws.stop_requested_at = now()
        ws.stop_reason = reason
        grace = int(_stop_grace(ws).total_seconds())
        notice(session, ws, {"stop": {"reason": reason, "grace_seconds": grace, "by": by}})
        _event(session, ws, "stop_requested", by=by, reason=reason)
    from app.core.auth import managed_evaluation

    if managed_evaluation(ws):
        _revoke_tokens(session, ws)
    ws.status = WorkspaceStatus.STOPPING.value
    ws.updated_at = now()


def _grant_minutes(ws: Workspace) -> float:
    return float(ws.grant.get("hours") or 0) * 60


def pause(session: Session, ws: Workspace, *, actor: str) -> None:
    """Give the cards back and stop the clock. What is measuring is cancelled
    and the deployments released (the agent asks again after resume, with
    its idempotency keys); the agent is told, and stays reachable."""
    if ws.status == WorkspaceStatus.PAUSED.value:
        return
    if ws.status != WorkspaceStatus.RUNNING.value:
        raise WorkspaceRefused(f"workspace is {ws.status}; only a running one pauses",
                               code="state_conflict", status=409)
    moment = now()
    left = max(0.0, ((as_utc(ws.deadline) or moment) - moment).total_seconds() / 60)
    ws.run_minutes = max(0.0, _grant_minutes(ws) - left)
    live = [j for j in _jobs(session, ws) if j.status not in JOB_TERMINAL]
    for job in live:
        job_book.cancel_job(session, job, actor=actor, reason="workspace paused")
    for row in session.scalars(select(WorkspaceResult).where(
        WorkspaceResult.workspace_id == ws.id, WorkspaceResult.final_check_status == "running",
    )):
        row.final_check_status = ""
        row.final_check_problems = [{"path": "", "message": "paused before it ended; "
                                     "declare it final again"}]
    allocation = session.get(Allocation, ws.allocation_id) if ws.allocation_id else None
    if allocation is not None:
        alloc_book.release_allocation(session, allocation, reason="workspace paused")
    ws.status = WorkspaceStatus.PAUSED.value
    ws.paused_at = moment
    ws.updated_at = moment
    _update_gpu_hours(session, ws)
    notice(session, ws, {"pause": {"by": actor, "minutes_left": round(left, 1),
                                   "cancelled_jobs": [str(j.id) for j in live]}})
    _event(session, ws, "paused", actor=actor, jobs=[j.id for j in live],
           minutes_used=round(ws.run_minutes, 1))


def resume(session: Session, ws: Workspace, *, actor: str) -> None:
    """Queue the cards again for the time left; the agent is told when they
    are held, and picks up where it was."""
    if ws.status != WorkspaceStatus.PAUSED.value:
        raise WorkspaceRefused(f"workspace is {ws.status}, not paused", code="state_conflict",
                               status=409)
    left = int(_grant_minutes(ws) - (ws.run_minutes or 0))
    if left < 1:
        request_stop(session, ws, by=actor, reason="deadline")
        return
    grant = ws.grant
    pool_id = grant.get("pool_id")
    node_ids = [int(i) for i in (grant.get("node_ids") or [])]
    nodes_count = max(1, int(grant.get("nodes_count") or 1))
    cards_needed = int(
        grant.get("cards_per_node")
        if grant.get("cards_per_node") is not None
        else grant.get("cards_per_run", 1)
    )
    row = alloc_book.request_allocation(
        session,
        pool_id=pool_id,
        node_ids=node_ids,
        nodes_count=nodes_count,
        gang_name=str(grant.get("gang_name") or ""),
        cards=cards_needed,
        minutes=left,
        annotations=_placement_context(session, ws),
        origin_kind="workspace",
        origin_ref=f"workspace {ws.id}",
        actor=actor,
    )
    ws.allocation_id = row.id
    ws.status = WorkspaceStatus.WAITING.value
    ws.updated_at = now()
    _event(session, ws, "resumed", actor=actor, allocation=row.id, minutes=left)


# -- the message thread -------------------------------------------------------------------

# Who may write what. A person: steer, query, review, answer. The agent: ask,
# answer. Kinds an agent kind does not declare are refused.
PERSON_KINDS = ("steer", "query", "review", "answer")
AGENT_KINDS = ("ask", "answer")
# The capability a kind needs from the agent kind (an answer needs none).
NEEDS = {"steer": "steer", "query": "query", "review": "review", "ask": "ask"}


def _message_fields(body: dict[str, Any]) -> dict[str, Any]:
    annotations = body.get("annotations")
    if annotations is not None and not isinstance(annotations, dict):
        raise WorkspaceRefused("annotations must be an object",
                               [{"path": "/annotations", "message": "expected an object"}])
    if "blocking" in (annotations or {}):
        raise WorkspaceRefused("set blocking on the question",
                               [{"path": "/annotations/blocking", "message": "reserved"}])
    return {
        "kind": str(body.get("kind") or ""),
        "text": str(body.get("text") or "").strip(),
        "body": {"default": str(body["default"])} if body.get("default") else {},
        "annotations": {
            **(annotations or {}), **({"blocking": True} if body.get("blocking") else {}),
        },
    }


def same_message(message: WorkspaceMessage, body: dict[str, Any]) -> bool:
    """Compare an idempotent retry against the original, independent of read state."""
    try:
        fields = _message_fields(body)
    except WorkspaceRefused:
        return False
    return str(message.in_reply_to) == str(body.get("in_reply_to")) and all(
        getattr(message, name) == value for name, value in fields.items()
    )


def post_message(session: Session, ws: Workspace, *, author: str, from_agent: bool,
                 body: dict[str, Any]) -> WorkspaceMessage:
    fields = _message_fields(body)
    kind = fields["kind"]
    if ws.hands_off and not from_agent and kind in ("steer", "review", "answer"):
        raise WorkspaceRefused(
            "this workspace runs hands-off; human steering messages are disabled",
            [{"path": "/kind", "message": "hands_off"}],
            code="hands_off",
            status=403,
        )
    allowed = AGENT_KINDS if from_agent else PERSON_KINDS
    if kind not in allowed:
        raise WorkspaceRefused(
            f"{'the agent' if from_agent else 'a person'} writes {', '.join(allowed)}",
            [{"path": "/kind", "message": f"expected one of {', '.join(allowed)}"}])
    need = NEEDS.get(kind)
    if need and need not in (ws.agent.get("capabilities") or []):
        raise WorkspaceRefused(
            f"agent kind {ws.agent.get('kind')} does not take {kind!r} messages",
            [{"path": "/kind", "message": "not declared by the agent kind"}],
            code="not_supported_by_agent")
    text = fields["text"]
    if not text:
        raise WorkspaceRefused("a message has text", [{"path": "/text", "message": "required"}])
    from app.workspaces import brief as brief_book

    blocking = bool(body.get("blocking"))
    if blocking and ws.hands_off:
        raise WorkspaceRefused(
            "this workspace runs hands-off; blocking asks are not allowed",
            [{"path": "/blocking", "message": "hands_off"}],
            code="hands_off",
            status=403,
        )
    if blocking and not (from_agent and kind == "ask" and brief_book.in_brief(ws)):
        raise WorkspaceRefused(
            "an ask blocks only during Brief; during the run it carries a default",
            [{"path": "/blocking", "message": "not allowed while running"}],
            code="blocking_not_allowed")
    if kind == "ask" and not blocking and not str(body.get("default") or "").strip():
        raise WorkspaceRefused(
            "an ask during the run says what the agent does without an answer",
            [{"path": "/default", "message": "required"}])
    if ws.status in (WorkspaceStatus.STOPPED.value,):
        raise WorkspaceRefused("the workspace has stopped", code="state_conflict", status=409)
    asked = None
    reply = body.get("in_reply_to")
    if reply is not None:
        asked = session.get(WorkspaceMessage, int(reply)) if str(reply).isdigit() else None
        if asked is None or asked.workspace_id != ws.id:
            raise WorkspaceRefused(f"no message {reply} in this workspace",
                                   [{"path": "/in_reply_to", "message": "unknown"}],
                                   code="not_found", status=404)
    if kind == "answer":
        if asked is None or asked.kind not in ("ask", "query"):
            raise WorkspaceRefused("an answer replies to an ask or a query",
                                   [{"path": "/in_reply_to", "message": "required"}])
        if (asked.kind == "ask") == from_agent:
            raise WorkspaceRefused("answer the other side's question",
                                   [{"path": "/in_reply_to", "message": "your own question"}])
        if asked.status != "open":
            raise WorkspaceRefused("this question has already been answered",
                                   [{"path": "/in_reply_to", "message": "already answered"}],
                                   code="state_conflict", status=409)
        asked.status = "answered"
    row = WorkspaceMessage(
        workspace_id=ws.id, author=author, to="user" if from_agent else "agent",
        in_reply_to=asked.id if asked is not None else None,
        status="open" if kind in ("ask", "query") else "",
        created_at=now(), **fields,
    )
    session.add(row)
    session.flush()
    _event(session, ws, "message", actor=author, message=row.id, message_kind=kind,
           text=text[:4000], in_reply_to=row.in_reply_to)
    return row


def message_out(m: WorkspaceMessage) -> dict[str, Any]:
    """A message as the contract has it; `body` keeps a notice's subject as
    it was sent (agents written against the first cut read it)."""
    notice_ = None
    if m.kind == "notice" and len(m.body or {}) == 1:
        (kind, data), = m.body.items()
        notice_ = {"type": kind, **(data if isinstance(data, dict) else {"value": data})}
    return {
        "id": str(m.id), "at": m.created_at.isoformat() if m.created_at else None,
        "from": m.author, "to": m.to, "kind": m.kind, "text": m.text or "",
        "in_reply_to": str(m.in_reply_to) if m.in_reply_to else None,
        "blocking": bool((m.annotations or {}).get("blocking")),
        "default": (m.body or {}).get("default") if m.kind == "ask" else None,
        "status": m.status or None, "notice": notice_, "body": dict(m.body or {}),
        "annotations": dict(m.annotations or {}),
    }


def advance(session: Session) -> list[Workspace]:
    """Every live workspace one step; the ones that started running (or ran
    again after a pause) this tick."""
    started = []
    for ws in session.scalars(
        select(Workspace).where(Workspace.status.in_(LIVE)).order_by(Workspace.id)
    ).all():
        was = ws.status
        try:
            with session.begin_nested():
                _advance_one(session, ws)
        except Exception:
            logger.exception("advancing workspace %d failed", ws.id)
            continue
        if was == WorkspaceStatus.WAITING.value and ws.status == WorkspaceStatus.RUNNING.value:
            started.append(ws)
    return started


def engine_images(session: Session, ws: Workspace) -> list[tuple[str, str]]:
    """Keep the base's engine with each image. Target-only tags use the start engine."""
    from app.workspaces import insights

    bases = [session.get(ConfigRecord, int(key))
             for key in [ws.search["start"], *ws.search.get("bases", [])]]
    pairs = [(row.engine, insights.image_of(row)) for row in bases]
    tags = {tag for _, tag in pairs}
    pairs.extend((bases[0].engine, tag) for tag in _target_images(target_document(session, ws))
                 if tag not in tags)
    return list(dict.fromkeys(pair for pair in pairs if pair[1]))


def _advance_one(session: Session, ws: Workspace) -> None:
    moment = now()
    allocation = session.get(Allocation, ws.allocation_id) if ws.allocation_id else None
    if ws.status == WorkspaceStatus.WAITING.value:
        if allocation is not None and allocation.status == AllocationStatus.HELD.value:
            resumed = ws.started_at is not None
            ws.status = WorkspaceStatus.RUNNING.value
            ws.started_at = ws.started_at or moment
            ws.paused_at = None
            ws.deadline = allocation.deadline
            ws.updated_at = moment
            notice(session, ws, {"resumed" if resumed else "started": {
                "deadline": ws.deadline.isoformat(), "cards": allocation.held_cards}})
            _event(session, ws, "running", cards=allocation.held_cards, resumed=resumed)
        elif allocation is not None and allocation.status == AllocationStatus.RELEASED.value:
            # The queue gave up on it (a machine too small for the grant).
            ws.stop_reason = "unplaceable"
            _event(session, ws, "unplaceable", reason=allocation.release_reason)
            _finish(session, ws)
        return
    _follow_final_checks(session, ws)
    _ensure_results(session, ws)
    if ws.status == WorkspaceStatus.RUNNING.value:
        _update_gpu_hours(session, ws)
        deadline = as_utc(ws.deadline)
        if allocation is None or allocation.status != AllocationStatus.HELD.value or (
            deadline is not None and moment >= deadline
        ):
            request_stop(session, ws, by="platform", reason="deadline")
        elif metering.usage_lost(ws):
            request_stop(session, ws, by="platform", reason="missing_llm_usage")
        elif llm_budget_error(ws):
            request_stop(session, ws, by="platform", reason="budget")
        else:
            _notices(session, ws)
            _final_check_due(session, ws, moment)
        return
    # stopping: past the grace (or the deadline), what is left is cancelled.
    asked = as_utc(ws.stop_requested_at) or moment
    grace = _stop_grace(ws)
    live = [j for j in _jobs(session, ws) if j.status not in JOB_TERMINAL]
    if live and moment >= asked + grace:
        for job in live:
            job_book.cancel_job(session, job, actor="platform", reason="workspace stopping")
        if ws.stop_reason not in ("agent", "deadline"):
            _event(session, ws, "released_for_agent", jobs=[j.id for j in live])
        return
    if not live:
        _finish(session, ws)


def outcome(ws: Workspace) -> str | None:
    # The database stores 16 characters, but clients use the full stop reason.
    if ws.outcome == "missing_usage":
        return "missing_llm_usage"
    return ws.outcome or None


def _finish(session: Session, ws: Workspace) -> None:
    allocation = session.get(Allocation, ws.allocation_id) if ws.allocation_id else None
    if allocation is not None:
        alloc_book.release_allocation(session, allocation, reason=f"workspace {ws.stop_reason}")
    final = session.scalars(select(WorkspaceResult.id).where(
        WorkspaceResult.workspace_id == ws.id, WorkspaceResult.declared == "final",
    )).first()
    reason = ws.stop_reason or "stopped"
    if final is not None and reason in ("agent", "user", "stopped"):
        ws.outcome = "completed"
    elif reason == "missing_llm_usage":
        ws.outcome = "missing_usage"
    else:
        ws.outcome = {"agent": "stopped", "user": "stopped", "platform": "stopped"}.get(
            reason, reason)
    ws.status = WorkspaceStatus.STOPPED.value
    ws.stopped_at = now()
    ws.updated_at = now()
    _update_gpu_hours(session, ws)
    _revoke_tokens(session, ws)
    _event(session, ws, "stopped", outcome=outcome(ws))


# -- jobs on its allocation -----------------------------------------------------------


def _jobs(session: Session, ws: Workspace) -> list[Job]:
    return list(session.scalars(select(Job).where(Job.workspace_id == ws.id).order_by(Job.id)))


def target_document(session: Session, ws: Workspace) -> dict[str, Any]:
    target = session.get(Target, ws.target_id)
    doc = dict(target_book.revision(session, target, ws.target_revision).document or {})
    if ws.track_revision_id:
        doc["track_revision"] = ws.track_revision_id
    return doc


def _lever(ws: Workspace, name: str) -> bool:
    return bool(((ws.search or {}).get("levers") or {}).get(name, {}).get("allowed"))


def _candidate_ids(session: Session, ws: Workspace) -> set[int]:
    """Count a config once on acceptance, across retries, deployments and datasets."""
    start = (ws.search or {}).get("start")
    if not str(start or "").isdigit():  # Setup has no resolved start yet.
        return set()
    return set(session.scalars(select(Job.config_id).where(
        Job.workspace_id == ws.id, Job.final.is_(False), Job.config_id != int(start),
    ).distinct()))


def check_candidate_limit(session: Session, ws: Workspace, config: ConfigRecord) -> None:
    """Read-only in preflight. Admission holds the workspace lock through job creation."""
    limit = (ws.grant or {}).get("max_candidates")
    if limit is None:
        return
    candidate = config.id
    if candidate is None:
        # A preview of an inline edit may resolve to an already measured config.
        from app.control.recipe import Recipe
        from app.ledger import configs as ledger

        _, existing = ledger.identify(session, Recipe.model_validate(config.recipe), config.files)
        candidate = existing.id if existing is not None else None
    if candidate == int(ws.search["start"]):
        return
    used = _candidate_ids(session, ws)
    if candidate not in used and len(used) >= limit:
        raise WorkspaceRefused(
            f"the workspace has used {len(used)}/{limit} new configs. Reuse a previous "
            "config or declare a qualified result for final verification",
            [{"path": "/grant/max_candidates", "message": "no new configurations remaining"}],
            code="grant_exceeded", status=409,
        )


def one_pod(config: ConfigRecord) -> None:
    """v1 launches a workspace's config as one pod on one of its machines: a
    multi-node or disaggregated one would wait for cards no machine has."""
    from app.control.recipe import Recipe
    from app.control.recipe.shape import shape

    pods = shape(Recipe.model_validate(config.recipe or {})).pods
    if pods > 1:
        raise WorkspaceRefused(
            f"config {config.id} launches {pods} pods; a workspace runs one-pod configs for now",
            [{"path": "/config", "message": "multi-node"}], code="not_supported")


def check_levers(session: Session, ws: Workspace, config: ConfigRecord) -> None:
    """What the search allows a config to change from the start: another
    image only one the target or a base names; mounted files only with the
    `files` lever; precision (quantization, the KV cache's dtype, the
    weights' dtype) only with the `precision` lever."""
    from app.workspaces import insights

    start = session.get(ConfigRecord, int(ws.search["start"]))
    if config.id == start.id:
        return
    doc = target_document(session, ws)
    images = {insights.image_of(start), *_target_images(doc)}
    for base in (ws.search or {}).get("bases") or []:
        row = session.get(ConfigRecord, int(base)) if str(base).isdigit() else None
        if row is not None:
            images.add(insights.image_of(row))
    image = insights.image_of(config)
    if image not in images:
        raise WorkspaceRefused(
            f"image {image} is not one this workspace may run; it may run: "
            f"{', '.join(sorted(i for i in images if i))}",
            [{"path": "/config/image", "message": "not allowed"}], code="lever_not_allowed")
    if (config.files or {}) != (start.files or {}) and not _lever(ws, "files"):
        raise WorkspaceRefused(
            "this search does not let a config mount files of its own (the files lever)",
            [{"path": "/config/files", "message": "not allowed"}], code="lever_not_allowed")
    if not _lever(ws, "precision"):
        before, after = insights.config_levers(start), insights.config_levers(config)
        changed = [f for f in {*before, *after}
                   if insights.canonical(before.get(f)) != insights.canonical(after.get(f))
                   and insights.rule_direction(f) == "precision"]
        if changed:
            raise WorkspaceRefused(
                f"this search keeps precision as the start has it (the precision lever): "
                f"{', '.join(sorted(changed))}",
                [{"path": f"/config/{f}", "message": "precision is not a lever here"}
                 for f in sorted(changed)], code="lever_not_allowed")


def add_job(session: Session, ws: Workspace, config: ConfigRecord, *, actor: str,
            final: bool = False, annotations: dict | None = None,
            dataset: Any = None) -> Job:
    """Measure `config` on the workspace's allocation, on the target's benchmark."""
    if ws.status != WorkspaceStatus.RUNNING.value:
        raise WorkspaceRefused(f"workspace is {ws.status}; jobs run while it is running",
                               code="state_conflict", status=409)
    from app.workspaces import preflight

    preflight.validate(session, ws, config, final=final)
    allocation = session.get(Allocation, ws.allocation_id)
    doc = target_document(session, ws)
    left = max(1, int(((as_utc(ws.deadline) or now()) - now()).total_seconds() // 60))
    # The final check runs the whole benchmark (quality included) where the
    # target splits it; every other job runs the part measured every run.
    if final:
        label, bench = VALIDATION, (doc.get("final_benchmark") or doc["benchmark"])
    else:
        label, bench = search_benchmark(session, ws, dataset)
    held_node_ids = [
        n.id
        for n in session.scalars(
            select(Node).where(Node.name.in_(list(allocation.held_cards or {}) or [""]))
        ).all()
    ]
    job = job_book.create_job(
        session, config=config, benchmark_slug=bench["id"],
        benchmark_pin=workspace_pin(ws, doc, bench, label, final=final),
        pool_id=allocation.pool_id,
        node_ids=held_node_ids or list(allocation.node_ids or []),
        node_names=(allocation.annotations or {}).get("weight_hosts") or [],
        nodes_count=max(1, int(allocation.nodes_count or 1)),
        gang_name=allocation.gang_name or "",
        model_path=doc.get("model_path") or "",
        max_minutes=min(left, 240), origin_kind="workspace", origin_ref=f"workspace {ws.id}",
        actor=actor, annotations=annotations,
    )
    job.workspace_id, job.allocation_id, job.final = ws.id, allocation.id, final
    job.dataset = "" if label == VALIDATION else label
    if not final:
        _result_row(session, ws, config, label)
    return job


# -- deployments ------------------------------------------------------------------------


def deployments(session: Session, ws: Workspace, *, live_only: bool = False) -> list[Job]:
    query = select(Job).where(Job.workspace_id == ws.id, Job.mode == JobMode.DEPLOY.value)
    if live_only:
        query = query.where(Job.status.not_in(list(JOB_TERMINAL)),
                            Job.cancel_requested_at.is_(None))
    return list(session.scalars(query.order_by(Job.id)))


def _held_cards(allocation: Allocation) -> int:
    return sum(len(cards) for cards in (allocation.held_cards or {}).values())


def add_deployment(session: Session, ws: Workspace, config: ConfigRecord, *, actor: str,
                   cards: int | None = None, annotations: dict | None = None) -> Job:
    """Launch `config` on the allocation and keep it up until released."""
    if ws.status != WorkspaceStatus.RUNNING.value:
        raise WorkspaceRefused(f"workspace is {ws.status}; deployments run while it is running",
                               code="state_conflict", status=409)
    from app.workspaces import preflight

    preflight.validate(session, ws, config)
    allocation = session.get(Allocation, ws.allocation_id)
    doc = target_document(session, ws)
    left = max(1, int(((as_utc(ws.deadline) or now()) - now()).total_seconds() // 60))
    # The job is made to read what it launches on; a refusal takes it back
    # with it, whatever the caller then commits.
    held_node_ids = [
        n.id
        for n in session.scalars(
            select(Node).where(Node.name.in_(list(allocation.held_cards or {}) or [""]))
        ).all()
    ]
    with session.begin_nested():
        job = job_book.create_job(
            session, config=config, benchmark_slug=doc["benchmark"]["id"],
            pool_id=allocation.pool_id,
            node_ids=held_node_ids or list(allocation.node_ids or []),
            node_names=(allocation.annotations or {}).get("weight_hosts") or [],
            nodes_count=max(1, int(allocation.nodes_count or 1)),
            gang_name=allocation.gang_name or "",
            model_path=doc.get("model_path") or "",
            max_minutes=left, origin_kind="workspace", origin_ref=f"workspace {ws.id}",
            actor=actor, annotations=annotations, mode=JobMode.DEPLOY.value,
        )
        needs = job_book.cards_of(job)
        width = allocation.nodes_count or 1
        if width > 1 and (needs < width or needs % width):
            raise WorkspaceRefused(
                f"{needs} GPU(s) cannot be split evenly across {width} nodes",
                [{"path": "/config", "message": "incompatible parallelism"}],
            )
        if cards is not None and cards != needs:
            raise WorkspaceRefused(
                f"config {config.id} launches on {needs} card(s); a deployment takes what its "
                "config launches on", [{"path": "/cards", "message": f"expected {needs}"}])
        live = [d for d in deployments(session, ws, live_only=True) if d.id != job.id]
        cap = (ws.grant or {}).get("max_deployments")
        if cap is not None and len(live) >= cap:
            raise WorkspaceRefused(
                f"the grant allows {cap} deployment(s) at once; release one first",
                [{"path": "/config", "message": "over max_deployments"}],
                code="grant_exceeded", status=409)
        held = _held_cards(allocation)
        used = sum(job_book.cards_of(d) for d in live)
        if held and used + needs > held:
            raise WorkspaceRefused(
                f"the deployments would take {used + needs} of the allocation's {held} card(s); "
                "release one first",
                [{"path": "/config", "message": f"needs {needs}, {held - used} free"}],
                code="grant_exceeded", status=409)
        job.workspace_id, job.allocation_id = ws.id, allocation.id
    return job


def add_benchmark(session: Session, ws: Workspace, deployment: Job, *, actor: str,
                  annotations: dict | None = None, dataset: Any = None) -> Job:
    """Benchmark a kept deployment on the target's benchmark: a job that
    measures its config, with no launch and no release."""
    if ws.status != WorkspaceStatus.RUNNING.value:
        raise WorkspaceRefused(f"workspace is {ws.status}; jobs run while it is running",
                               code="state_conflict", status=409)
    if deployment.status in JOB_TERMINAL or deployment.cancel_requested_at is not None:
        raise WorkspaceRefused(f"deployment {deployment.id} is not up",
                               code="state_conflict", status=409)
    engine = job_book.live_run(session, deployment)
    if engine is not None and engine.tainted:
        raise WorkspaceRefused(
            f"deployment {deployment.id} is tainted (a command ran in its engine): what it "
            "serves may not be its config; deploy the config again to measure it",
            code="state_conflict", status=409)
    from app.core.auth import managed_evaluation
    from app.workspaces import preflight

    if managed_evaluation(ws):
        preflight.validate(session, ws, deployment.config)
    label, bench = search_benchmark(session, ws, dataset)
    job = job_book.create_job(
        session, config=deployment.config, benchmark_slug=bench["id"],
        benchmark_pin=workspace_pin(ws, target_document(session, ws), bench, label),
        pool_id=deployment.pool_id,
        node_ids=list(deployment.node_ids or []),
        nodes_count=max(1, int(deployment.nodes_count or 1)),
        gang_name=deployment.gang_name or "",
        model_path=deployment.model_path, max_minutes=240, origin_kind="workspace",
        origin_ref=f"workspace {ws.id}", actor=actor, annotations=annotations,
        mode=JobMode.BENCH.value, deployment=deployment,
    )
    job.workspace_id, job.allocation_id = ws.id, deployment.allocation_id
    job.dataset = "" if label == VALIDATION else label
    _result_row(session, ws, deployment.config, label)
    return job


def release_deployment(session: Session, deployment: Job, *, actor: str) -> None:
    job_book.cancel_job(session, deployment, actor=actor, reason="released")


def deployment_status(session: Session, job: Job) -> str:
    """launching, serving, releasing, released or failed."""
    if job.status == JobStatus.DONE.value or (
        job.status == JobStatus.CANCELLED.value
    ):
        return "released"
    if job.status == JobStatus.FAILED.value:
        return "failed"
    if job.status == JobStatus.RELEASING.value or (
        job.cancel_requested_at is not None
    ):
        return "releasing"
    if job.status == JobStatus.SERVING.value:
        return "serving"
    return "launching"


def deployment_out(session: Session, job: Job) -> dict[str, Any]:
    engine = job_book.live_run(session, job) or (job_book.runs_of(session, job) or [None])[-1]
    serving = deployment_status(session, job) == "serving"
    idle_since = None
    if serving:
        benches = session.scalars(select(Job).where(Job.deployment_id == job.id)).all()
        if not any(b.status not in JOB_TERMINAL for b in benches):
            ends = [as_utc(b.finished_at) for b in benches if b.finished_at is not None]
            began = ((job.steps or {}).get("serve") or {}).get("started_at")
            idle_since = max(ends).isoformat() if ends else began
    failure = None
    if job.failure_class:
        failure = {"class": job_book.failure_kind(job.failure_class),
                   "reason": job.failure_class, "message": job.error}
    return {
        "id": str(job.id),
        "config": str(job.config_id),
        "status": deployment_status(session, job),
        "cards": job_book.cards_of(job),
        "machine": engine.host_node.name if engine and engine.host_node else None,
        "gpus": list(engine.gpu_indices or []) if engine is not None else [],
        "address": engine.endpoint_url if engine is not None and serving else None,
        "tainted": bool(engine is not None and engine.tainted),
        "idle_since": idle_since,
        "failure": failure,
        "benchmarks": [str(b) for b in session.scalars(
            select(Job.id).where(Job.deployment_id == job.id).order_by(Job.id))],
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "annotations": dict(job.annotations or {}),
    }


def engine_run(session: Session, deployment: Job) -> Run | None:
    """The run serving a deployment, if it is serving."""
    run = job_book.live_run(session, deployment)
    return run if run is not None and run.status == RunStatus.SERVING.value else None


def _result_row(session: Session, ws: Workspace, config: ConfigRecord,
                dataset: str = VALIDATION) -> WorkspaceResult:
    row = session.scalars(select(WorkspaceResult).where(
        WorkspaceResult.workspace_id == ws.id, WorkspaceResult.config_id == config.id,
        WorkspaceResult.dataset == dataset,
    )).first()
    if row is None:
        row = WorkspaceResult(workspace_id=ws.id, config_id=config.id, dataset=dataset,
                              created_at=now())
        session.add(row)
        session.flush()
    return row


def _ensure_results(session: Session, ws: Workspace) -> None:
    for job in _jobs(session, ws):
        if not job.final and job.mode != JobMode.DEPLOY.value:
            _result_row(session, ws, job.config, job.dataset or VALIDATION)


# -- results -------------------------------------------------------------------------


def _measured(session: Session, job: Job) -> Result | None:
    for run in reversed(job_book.runs_of(session, job)):
        result = job_book.measurement_of(session, run)
        if result is not None:
            return result
    return None


def _reader(job: Job, result: Result) -> Reader:
    raw = result.raw or {}
    try:
        reports = module_reports(raw) if raw else None
    except Exception:
        reports = None
    try:
        cards = float(job_book.cards_of(job))
    except Exception:
        cards = None
    return Reader(result.metrics or {}, reports, cards, raw.get("benchmark_config_hash") or "")


def _judgement(doc, job, result, *, reader=None):
    if reader is None:
        reader = _reader(job, result)
    doc = workspace_rules(doc, final=job.final)
    verdict = target_verdict(doc, reader)
    raw = result.raw or {}
    if raw.get("measurement_only") and not reader._reports:
        verdict.update(value=None, status="insufficient_evidence")
        verdict["failures"]["measurement"] = "missing verified evidence"
    elif (
        not result.passed
        and not raw.get("measurement_only")
        and not only_metric_rejection(doc, reader)
    ):
        verdict.update(status="failed")
        verdict["failures"]["execution"] = "the benchmark's own verdict failed"
    return verdict


def legacy_report_judgement(session: Session, run: Run, result: Result) -> dict | None:
    """Recover a legacy job's rules from the exact revision recorded when it ran."""
    job = run.job
    pin, raw = job.benchmark_pin or {}, result.raw or {}
    if "evaluation" in pin or pin.get("measurement_only") or raw.get("measurement_only"):
        return None
    if result.source != "llmbench" or raw.get("status") != "done":
        return None
    if any(not isinstance(pin.get(k), str) or not pin[k].strip()
           for k in ("id", "benchmark_hash")):
        return None
    # target_document otherwise treats an absent/zero revision as "latest".
    if any(type(pin.get(k)) is not int or pin[k] <= 0 for k in ("target_id", "target_revision")):
        return None
    ws = session.get(Workspace, job.workspace_id)
    if not ws or ws.target_id != pin["target_id"] or ws.target_revision != pin["target_revision"]:
        return None
    if job.benchmark_slug != pin["id"] or result.config_id not in (None, job.config_id):
        return None
    if any(v and v != pin["id"] for v in (run.benchmark_slug, raw.get("benchmark_slug"))):
        return None
    if any(v and v != pin["benchmark_hash"] for v in (job.benchmark_hash, result.benchmark_hash)):
        return None
    try:
        doc = target_document(session, ws)
        label = job.dataset or VALIDATION
        if job.final:
            if label != VALIDATION:
                return None
            bench = doc.get("final_benchmark") or doc["benchmark"]
        else:
            _, bench = search_benchmark(session, ws, label)
        if pin != workspace_pin(ws, doc, bench, label, final=job.final):
            return None
        verify_result(run, raw, pin)
        objective = doc["objective"]
        if (not ref_key(objective["metric"]).strip()
                or objective.get("direction") not in ("maximize", "minimize")):
            return None
        return {**_judgement(doc, job, result), "objective": objective}
    except (NoResultFound, EvaluatorRejected, ValueError, TypeError, AttributeError, KeyError):
        # Incomplete archives stay readable. Never guess from a newer revision.
        return None


def final_measurement(session: Session, ws: Workspace) -> dict[str, Any] | None:
    """Evidence from the fresh validation job, independent of search statistics."""
    row = session.scalar(select(WorkspaceResult).where(
        WorkspaceResult.workspace_id == ws.id, WorkspaceResult.declared == "final",
        WorkspaceResult.final_check_status == "passed",
    ))
    doc = None
    if row is None and ws.isolated and ws.hands_off:
        # _follow_final_checks preserves the original accuracy[task] path for
        # legacy quality tasks. Only accept those named in the execution pin.
        doc = target_document(session, ws)
        quality_paths = {f"accuracy[{q['task']}]" for q in doc.get("quality") or []}
        # Keep the last independently measured candidate rejected solely by metric limits.
        rejected = session.scalars(select(WorkspaceResult).where(
            WorkspaceResult.workspace_id == ws.id, WorkspaceResult.final_check_status == "failed",
        ).order_by(WorkspaceResult.final_check_job_id.desc()))
        row = next((r for r in rejected if r.final_check_problems and all(
            p.get("path", "").startswith("/metrics/") or p.get("path") in quality_paths
            for p in r.final_check_problems
        )), None)
    if row is None or not row.final_check_job_id:
        return None
    job = session.get(Job, row.final_check_job_id)
    if (not job or job.workspace_id != ws.id or not job.final
            or job.config_id != row.config_id or job.status != JobStatus.DONE.value):
        return None
    result = _measured(session, job)
    if not result:
        return None
    if doc is None:
        doc = target_document(session, ws)
    reader = _reader(job, result)
    verdict = _judgement(doc, job, result)
    if verdict["status"] in ("failed","cancelled","incomparable"):
        return None
    value = verdict["value"]
    metrics = dict(result.metrics or {})
    if value is None and not (ws.isolated and ws.hands_off and verdict["rejected"]):
        return None
    return {
        "workspace_result_id": row.id,
        "job_id": job.id, "result_id": result.id, "config_id": row.config_id,
        "reports": reader._reports or [], "cards": reader._cards,
        "benchmark_hash": (result.raw or {}).get("benchmark_config_hash") or result.benchmark_hash,
        "value": value, "metrics": metrics, "selected": verdict["selected"],
    }


def _stat(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    mean = statistics.fmean(values)
    cv = statistics.pstdev(values) / abs(mean) if len(values) > 1 and mean else 0.0
    return {"mean": mean, "cv": cv, "min": min(values), "max": max(values)}


def _margin(line: dict[str, Any], value: float | None) -> float | None:
    if value is None or not line.get("value"):
        return None
    limit = float(line["value"])
    if line["op"] in (">", ">="):
        return (value - limit) / abs(limit)
    return (limit - value) / abs(limit)


def _evidence(job: Job, result: Result, reader: Reader, verdict: dict,
              metric: str) -> MeasurementEvidence:
    raw = result.raw or {}
    build, sha = frozen_dataset(raw, result.metrics or {}, job.benchmark_pin or {})
    return MeasurementEvidence(
        reports=reader._reports or [],
        slug=raw.get("benchmark_slug") or job.benchmark_slug,
        config_hash=raw.get("benchmark_config_hash") or result.benchmark_hash or "",
        dataset_build_id=build,
        dataset_sha256=sha,
        dataset_label=job.dataset or "",
        metric=metric,
        unit=verdict["unit"] or "",
        direction=verdict["direction"],
    )


def result_out(session: Session, ws: Workspace, row: WorkspaceResult,
               start_mean: float | None = None, *,
               evidence: dict[str, MeasurementEvidence] | None = None) -> dict[str, Any]:
    doc = target_document(session, ws)
    objective = doc["objective"]
    metric, better = objective["metric"], objective["direction"]
    jobs = [j for j in _jobs(session, ws) if j.config_id == row.config_id and not j.final
            and j.mode != JobMode.DEPLOY.value and (j.dataset or VALIDATION) == row.dataset]
    measured = [(j, r) for j in jobs if (r := _measured(session, j)) is not None]
    names = [metric, *[line["metric"] for line in doc.get("redlines") or []]]
    series: dict[str, list[float]] = {name: [] for name in names}
    decisions = []
    hashes = {r.benchmark_hash for _, r in measured if r.benchmark_hash}
    mismatch = ""
    for job, result in measured:
        reader = _reader(job, result)
        verdict = _judgement(doc, job, result, reader=reader)
        if evidence is not None:
            # A mean cannot represent trials measured under different protocols.
            sample = _evidence(job, result, reader, verdict, metric)
            first = evidence.setdefault(str(row.id), sample)
            if first is not sample and not mismatch:
                issues = protocol_differences(first, sample)
                if issues:
                    mismatch = issues[0]["detail"]
        decisions.append(
            {
                "result_id": result.id,
                "job_id": job.id,
                "run_id": result.run_id,
                "config_id": job.config_id,
                **{
                    k: verdict[k]
                    for k in (
                        "status",
                        "selected",
                        "missing",
                        "failures",
                        "value",
                        "unit",
                        "direction",
                        "version",
                    )
                },
            }
        )
        for name in names:
            value = verdict["value"] if name == metric else verdict["checked"].get(name)
            if value is not None:
                series[name].append(float(value))
    stats = (
        {name: s for name, values in series.items() if (s := _stat(values))}
        if len(hashes) <= 1 and not mismatch
        else {}
    )
    feasible = bool(measured) and not mismatch and len(hashes) <= 1 and all(
        d["status"] == "qualified" for d in decisions
    )
    obj = dict(stats.get(metric) or {})
    if obj:
        obj.update(direction=better, unit=decisions[0]["unit"], gain=None)
        if feasible and start_mean is not None:
            obj["gain"] = comparison(obj["mean"], start_mean, better)["gain"]
    margins = [
        {"metric": line["metric"], "margin": m}
        for line in doc.get("redlines") or []
        if (m := _margin(line, (stats.get(line["metric"]) or {}).get("mean"))) is not None
    ]
    benchmark_hashes = {r.benchmark_hash for _, r in measured if r.benchmark_hash}
    final_check = None
    if row.final_check_status:
        final_check = {"status": row.final_check_status,
                       "job": str(row.final_check_job_id) if row.final_check_job_id else None,
                       "problems": list(row.final_check_problems or [])}
        if row.final_check_start_job_id:
            on = (row.annotations or {}).get("final_check") or {}
            final_check.update(start_job=str(row.final_check_start_job_id),
                               value=on.get("value"), start_value=on.get("start_value"),
                               gain=on.get("gain"))
            for key in ("reason", "direction", "unit", "ratio"):
                if key in on:
                    final_check[key] = on[key]
        elif row.declared == "final" and row.final_check_status == "passed":
            measurement = final_measurement(session, ws)
            if measurement and measurement["job_id"] == row.final_check_job_id:
                final_check["value"] = measurement["value"]
    if row.dataset == VALIDATION:
        default_hash = doc["benchmark"].get("benchmark_hash", "")
    else:
        default_hash = ((ws.search.get("benchmarks") or {}).get(row.dataset) or {}).get(
            "benchmark_hash", "")
    at = [r.created_at for _, r in measured if r.created_at is not None]
    return {
        "id": str(row.id),
        "config": {
            "id": str(row.config_id),
            "config_hash": session.get(ConfigRecord, row.config_id).config_hash,
        },
        "benchmark_hash": sorted(benchmark_hashes)[0] if benchmark_hashes else default_hash,
        "target_revision": ws.target_revision,
        "dataset": row.dataset,
        "method": "llmbench",
        "runs": len(measured),
        "objective": obj or None,
        "metrics": stats,
        "redline_margins": margins,
        "feasible": feasible,
        **({"comparison_error": mismatch} if mismatch else {}),
        "decisions": decisions,
        "start_config_id": ws.search.get("start"),
        "start_mean": start_mean,
        "declared": row.declared or None,
        "final_check": final_check,
        "jobs": [str(j.id) for j in jobs],
        "first_at": min(at).isoformat() if at else None,
        "last_at": max(at).isoformat() if at else None,
        "annotations": dict(row.annotations or {}),
    }


def results(session: Session, ws: Workspace) -> list[dict[str, Any]]:
    _ensure_results(session, ws)
    rows = list(session.scalars(select(WorkspaceResult).where(
        WorkspaceResult.workspace_id == ws.id).order_by(WorkspaceResult.id)))
    evidence: dict[str, MeasurementEvidence] = {}
    summaries = [result_out(session, ws, r, evidence=evidence) for r in rows]
    starts = {r["dataset"]: r for r in summaries if r["config"]["id"] == ws.search.get("start")}
    for row in summaries:
        obj = row["objective"]
        if not obj:
            continue
        start = starts.get(row["dataset"])
        if not start or not start["runs"]:
            obj.update(reason="Reference measurement missing", ratio=None)
            continue
        if start.get("comparison_error"):
            obj.update(reason=start["comparison_error"], ratio=None)
            continue
        if start["feasible"] and start["objective"]:
            row["start_mean"] = start["objective"]["mean"]
            row["start_result_ids"] = [d["result_id"] for d in start["decisions"]]
        result = compare_measurements(
            evidence[start["id"]], evidence[row["id"]], direction=obj["direction"],
            value=obj["mean"] if row["feasible"] else None, reference=row["start_mean"],
            include_reasons=True,
        )
        obj.update(result)
    return summaries


def declare(session: Session, ws: Workspace, row: WorkspaceResult, as_: str, *,
            actor: str) -> None:
    """`best` marks it (and unmarks the last best); `final` starts its final
    check, and it becomes final only if that holds."""
    if as_ not in ("best", "final"):
        raise WorkspaceRefused("declare as best or final",
                               [{"path": "/as", "message": "expected best or final"}])
    if as_ == "best":
        if row.declared == "final":
            return  # final already, its check held: best is less, not news
        for other in session.scalars(select(WorkspaceResult).where(
            WorkspaceResult.workspace_id == ws.id, WorkspaceResult.declared == "best",
        )):
            other.declared = ""
        row.declared = "best"
        row.declared_at = now()
        _event(session, ws, "declared", result=row.id, declared="best", actor=actor)
        return
    rows = _lock_final_choice(session, ws)
    # The client may have lost its response even after the check finished.
    # A failed check, or a new choice after a different final, can be retried.
    if row.final_check_status == "running" or (
        row.declared == "final" and row.final_check_status == "passed"
    ):
        return
    if any(r.final_check_status == "running" for r in rows):
        raise WorkspaceRefused("Another final check is running. Wait for it to finish.",
                               code="state_conflict", status=409)
    _start_final_check(session, ws, row, actor=actor)


def _start_final_check(session: Session, ws: Workspace, row: WorkspaceResult, *,
                       actor: str) -> None:
    job = add_job(session, ws, session.get(ConfigRecord, row.config_id), actor=actor, final=True,
                  annotations={"final_check": f"result {row.id}"})
    row.final_check_job_id = job.id
    row.final_check_start_job_id = None
    start = session.get(ConfigRecord, int(ws.search["start"]))
    if held_out(ws) and start is not None and start.id != row.config_id:
        # The search never saw the validation dataset: the start is measured
        # on it beside the declared config, for the gain the run reports.
        row.final_check_start_job_id = add_job(
            session, ws, start, actor=actor, final=True,
            annotations={"final_check": f"start, for result {row.id}"}).id
    # Previous held-out comparisons belong to the old pair of jobs.
    if "final_check" in (row.annotations or {}):
        row.annotations = {k: v for k, v in row.annotations.items() if k != "final_check"}
    row.final_check_status = "running"
    row.final_check_problems = []
    _event(session, ws, "final_check_started", result=row.id, job=job.id, actor=actor)


def _follow_final_checks(session: Session, ws: Workspace) -> None:
    for row in session.scalars(select(WorkspaceResult).where(
        WorkspaceResult.workspace_id == ws.id, WorkspaceResult.final_check_status == "running",
    )):
        job = session.get(Job, row.final_check_job_id)
        if job is None or job.status not in JOB_TERMINAL:
            continue
        start_job = (session.get(Job, row.final_check_start_job_id)
                     if row.final_check_start_job_id else None)
        if start_job is not None and start_job.status not in JOB_TERMINAL:
            continue
        problems: list[dict[str, str]] = []
        result = _measured(session, job) if job.status == JobStatus.DONE.value else None
        if result is None:
            problems.append({"path": "", "message": f"the final check did not measure: "
                             f"{job.failure_class or job.status} {job.error}".strip()})
        else:
            doc = target_document(session, ws)
            verdict = _judgement(doc, job, result)
            for key, message in verdict["failures"].items():
                path = "" if key == "execution" else f"/metrics/{key}"
                if (
                    "/" not in key
                    and "." not in key
                    and any(q["task"] == key for q in doc.get("quality") or [])
                ):
                    path = f"accuracy[{key}]"
                problems.append({"path":path,"message":message})
        if start_job is not None:
            row.annotations = {**(row.annotations or {}),
                               "final_check": _validation_gain(session, ws, job, start_job)}
        row.final_check_status = "failed" if problems else "passed"
        row.final_check_problems = problems
        if not problems:
            for other in session.scalars(select(WorkspaceResult).where(
                WorkspaceResult.workspace_id == ws.id, WorkspaceResult.declared == "final",
            )):
                other.declared = ""
            row.declared, row.declared_at = "final", now()
        notice(session, ws, {"final_check": {"result": str(row.id),
                                             "status": row.final_check_status,
                                             "problems": problems}})
        _event(session, ws, "final_check_" + row.final_check_status, result=row.id)


def _validation_gain(session: Session, ws: Workspace, job: Job, start_job: Job) -> dict:
    """The declared config against the start, both on the validation dataset."""
    doc = target_document(session, ws)

    def value(j):
        r = _measured(session, j) if j.status == JobStatus.DONE.value else None
        if r is None:
            return None, None, None, {}
        reader = _reader(j, r)
        decision = _judgement(doc, j, r, reader=reader)
        return (
            decision["value"] if not decision["failures"] else None,
            r.id,
            _evidence(j, r, reader, decision, doc["objective"]["metric"]),
            decision["selected"],
        )

    v, rid, candidate, point = value(job)
    s, sid, start, start_point = value(start_job)
    result = compare_measurements(
        start, candidate, value=v, reference=s, direction=doc["objective"]["direction"],
    ) if start and candidate else {"gain": None, "reason": "Validation result missing"}
    return {
        "value": v,
        "start_value": s,
        "gain": result["gain"],
        "ratio": result.get("ratio"),
        "direction": doc["objective"]["direction"],
        "unit": start.unit if start else None,
        **({"reason": result["reason"]} if result["reason"] else {}),
        "result_id": rid,
        "selected": point,
        "start_result_id": sid,
        "start_config_id": start_job.config_id,
        "start_selected": start_point,
    }


# -- the agent's channel --------------------------------------------------------------


def heartbeat(session: Session, ws: Workspace, doing: str) -> dict[str, Any]:
    ws.last_heartbeat = now()
    ws.doing = (doing or "")[:512]
    unread = session.scalars(select(WorkspaceMessage.id).where(
        WorkspaceMessage.workspace_id == ws.id, WorkspaceMessage.to == "agent",
    )).all()
    return {"unread": len(unread), "stop_requested": ws.stop_requested_at is not None,
            "deadline": ws.deadline.isoformat() if ws.deadline else None}


def report_usage(
    session: Session,
    ws: Workspace,
    input_tokens: int,
    output_tokens: int,
    *,
    cached_input_tokens: int = 0,
    cost_usd: float | None = 0.0,
) -> int | None:
    ws.llm_input_tokens = int(ws.llm_input_tokens or 0) + max(0, int(input_tokens))
    ws.llm_cached_input_tokens = int(ws.llm_cached_input_tokens or 0) + max(
        0, int(cached_input_tokens)
    )
    ws.llm_output_tokens = int(ws.llm_output_tokens or 0) + max(0, int(output_tokens))
    if cost_usd is not None and cost_usd > 0:
        ws.llm_cost_usd = round(float(ws.llm_cost_usd or 0.0) + float(cost_usd), 8)
    llm_grant = (ws.grant or {}).get("llm") or {}
    cost_cap = llm_grant.get("cost_usd")
    if (
        cost_cap is not None
        and float(ws.llm_cost_usd or 0.0) >= float(cost_cap)
        and ws.status == WorkspaceStatus.RUNNING.value
    ):
        request_stop(session, ws, by="platform", reason="budget")
    tokens = llm_grant.get("tokens")
    if tokens is None:
        return None
    left = int(tokens) - total_llm_tokens(ws)
    if left <= 0 and ws.status == WorkspaceStatus.RUNNING.value:
        request_stop(session, ws, by="platform", reason="budget")
    return max(0, left)


def stalled(ws: Workspace) -> bool:
    if ws.status != WorkspaceStatus.RUNNING.value or ws.started_at is None:
        return False
    last = as_utc(ws.last_heartbeat) or as_utc(ws.started_at)
    return now() - last > timedelta(seconds=STALL_BEATS * ws.heartbeat_seconds)


def out(session: Session, ws: Workspace) -> dict[str, Any]:
    target = session.get(Target, ws.target_id) if ws.target_id else None
    doc = target_document(session, ws) if target is not None else {"benchmark": {}}
    allocation = session.get(Allocation, ws.allocation_id) if ws.allocation_id else None
    blockers = (allocation.annotations or {}).get("placement_blockers", {}) if allocation else {}
    queue = None
    if ws.status == WorkspaceStatus.WAITING.value and allocation is not None:
        from app.db.models import QueueTicket

        ticket = session.scalars(select(QueueTicket).where(
            QueueTicket.waiter == f"allocation:{allocation.id}")).first()
        queue = {"position": ticket.position if ticket else 0,
                 "reason": alloc_book.wait_reason(blockers) if ticket else ""}
    agent = dict(ws.agent or {})
    return {
        "id": str(ws.id),
        "name": ws.name,
        "owner": ws.owner,
        "engine_api": 1,
        "labels": list(ws.labels or []),
        "status": ws.status,
        "outcome": outcome(ws),
        "target": None
        if target is None
        else {
            "id": str(ws.target_id),
            "revision": ws.target_revision,
            "track": target.track or None,
            "track_id": target.track_id,
            "track_revision": doc.get("track_revision"),
            "objective": doc.get("objective"),
            "benchmark_hash": doc["benchmark"].get("benchmark_hash", ""),
            "validation_dataset": doc.get("validation_dataset"),
        },
        "search": dict((ws.search or {}).get("pending") or ws.search or {}),
        **(
            {"setup": {n: v.get("status") for n, v in (ws.setup.get("steps") or {}).items()}}
            if ws.setup
            else {}
        ),
        **({"brief": {"status": ws.brief.get("status")}} if ws.brief else {}),
        "grant": {
            **dict(ws.grant or {}),
            "deadline": ws.deadline.isoformat() if ws.deadline else None,
            "used": {
                **({"candidates": len(_candidate_ids(session, ws))}
                   if (ws.grant or {}).get("max_candidates") is not None else {}),
                "llm_tokens": total_llm_tokens(ws),
                "llm_input_tokens": int(ws.llm_input_tokens or 0),
                "llm_cached_input_tokens": int(ws.llm_cached_input_tokens or 0),
                "llm_output_tokens": int(ws.llm_output_tokens or 0),
                "llm_cost_usd": metering.cost_usd(ws),
                "gpu_hours": round(float(ws.gpu_hours or 0.0), 4),
            },
        },
        "isolated": bool(ws.isolated),
        "hands_off": bool(ws.hands_off),
        "agent": {
            **agent,
            "last_heartbeat": ws.last_heartbeat.isoformat() if ws.last_heartbeat else None,
            "stalled": stalled(ws),
            "doing": ws.doing or None,
            **(
                {
                    "pod": {
                        k: v
                        for k, v in (ws.hosting or {}).items()
                        if k in ("name", "pod", "applied", "error", "applied_at")
                    }
                }
                if agent.get("hosting") == "hosted"
                else {}
            ),
        },
        "heartbeat_seconds": ws.heartbeat_seconds,
        "queue": queue,
        "allocation": (
            {"id": str(allocation.id), "status": allocation.status, "cards": allocation.held_cards,
             "pool_id": allocation.pool_id,
             "node_ids": (allocation.annotations or {}).get("assigned_node_ids", []),
             "blockers": blockers}
            if allocation is not None
            else None
        ),
        "created_at": ws.created_at.isoformat() if ws.created_at else None,
        "updated_at": ws.updated_at.isoformat() if ws.updated_at else None,
        "annotations": metering.public_annotations(ws),
    }


# -- the summary ------------------------------------------------------------------------


def run_hours(ws: Workspace) -> float:
    """Run time used: what was used before the last pause, and the time on
    the cards since."""
    minutes = float(ws.run_minutes or 0)
    if ws.status in (WorkspaceStatus.RUNNING.value, WorkspaceStatus.STOPPING.value,
                     WorkspaceStatus.STOPPED.value) and ws.deadline is not None:
        end = as_utc(ws.stopped_at) if ws.stopped_at else now()
        segment = _grant_minutes(ws) - minutes - max(
            0.0, (as_utc(ws.deadline) - end).total_seconds() / 60)
        minutes += max(0.0, segment)
    return round(minutes / 60, 2)


def summary(session: Session, ws: Workspace) -> dict[str, Any]:
    """Where the run stands, or how it ended: the final result (one per
    workspace), the best so far, the start, the directions tried, usage."""
    from app.workspaces import insights

    every = results(session, ws)
    # The best and the start are read on the main search dataset; a final
    # result, on whichever it was declared from.
    main = search_datasets(ws)[0]
    rows = {r["config"]["id"]: r for r in every if r["dataset"] == main}
    start = rows.get(str(ws.search["start"]))

    def brief(r: dict[str, Any] | None) -> dict[str, Any] | None:
        if r is None:
            return None
        obj = r.get("objective") or {}
        out = {"result": r["id"], "config": r["config"]["id"], "gain": obj.get("gain"),
               "runs": r["runs"], "cv": obj.get("cv"), "mean": obj.get("mean"),
               "dataset": r["dataset"]}
        if obj.get("reason"):
            out["reason"] = obj["reason"]
        check = r.get("final_check") or {}
        if check.get("start_job") and check.get("status") in ("passed", "failed"):
            # Searched elsewhere: the gain the run reports is the final
            # check's, on the validation dataset, against the start measured
            # beside it.
            out.update(gain=check.get("gain"), search_gain=obj.get("gain"))
            out.pop("reason", None)
            if check.get("reason"):
                out["reason"] = check["reason"]
        return out

    final = next((r for r in every if r["declared"] == "final"), None)
    declared_best = next((r for r in rows.values() if r["declared"] == "best"), None)
    leader = declared_best
    if leader is None:
        # Gain is undefined for a zero, unqualified or unmeasured start. Rank
        # qualified means in the target direction within a single benchmark.
        feasible = [r for r in rows.values() if r["feasible"] and r.get("objective")
                    and not r["objective"].get("reasons")]
        if start and start["runs"]:
            feasible = [r for r in feasible if r["benchmark_hash"] == start["benchmark_hash"]]
        if len({r["benchmark_hash"] for r in feasible}) == 1:
            objective = target_document(session, ws)["objective"]
            leader = min(feasible, key=lambda r: sort_key(r["objective"]["mean"], objective))
    found = insights.directions(session, ws)
    cards = _allocated_cards(session, ws)
    hours = run_hours(ws)
    return {
        "status": ws.status,
        "outcome": outcome(ws),
        "final": {**brief(final), "final_check": final["final_check"]} if final else None,
        "best": brief(leader),
        "best_declared": declared_best is not None,
        "start": brief(start) or {"config": str(ws.search["start"]), "runs": 0, "cv": None},
        "measured_configs": len([r for r in rows.values() if r["runs"]]),
        "tried": [{"direction": g["name"], "configs": g["configs"], "best_gain": g["best_gain"]}
                  for g in found["groups"] if g["tried"]],
        "untried": found["untried"],
        "usage": {
            "hours": hours,
            "card_hours": round(hours * cards, 2),
            "gpu_hours": round(float(ws.gpu_hours or (hours * cards)), 4),
            "llm_tokens": total_llm_tokens(ws),
            "llm_input_tokens": int(ws.llm_input_tokens or 0),
            "llm_cached_input_tokens": int(ws.llm_cached_input_tokens or 0),
            "llm_output_tokens": int(ws.llm_output_tokens or 0),
            "llm_cost_usd": metering.cost_usd(ws),
        },
        "report": f"/api/v1/workspaces/{ws.id}/report",
    }


# -- the agent's own events, the model ----------------------------------------------------


def agent_event(session: Session, ws: Workspace, kind: str, text: str,
                data: dict[str, Any]) -> Event:
    """One of the agent's own events (a round's digest, a review), in the
    workspace's stream. Its kinds are namespaced agent.*."""
    if not kind.startswith("agent.") or len(kind) > 60 or len(kind) < 7:
        raise WorkspaceRefused("an agent's own event kind is agent.<name>",
                               [{"path": "/kind", "message": "expected agent.<name>"}])
    row = Event(actor="agent", kind=kind.replace(".", "_", 1), workspace_id=ws.id,
                payload={"workspace": ws.id, "text": text[:20000], **(data or {})})
    session.add(row)
    session.flush()
    return row


def model_facts(session: Session, ws: Workspace) -> dict[str, Any]:
    """The model's own config.json and the facts read from it, for the
    target's weights; read when the workspace starts."""
    from app.db.models import ModelConfig

    doc = target_document(session, ws)
    path = doc.get("model_path") or ""
    row = session.scalars(select(ModelConfig).where(ModelConfig.model_path == path)
                          .order_by(ModelConfig.id.desc()).limit(1)).first() if path else None
    return {
        "model": doc.get("model"), "model_path": path or None,
        "status": row.status if row is not None else "not read",
        "facts": dict(row.facts or {}) if row is not None else {},
        "config_json": dict(row.config or {}) if row is not None else {},
        "notes": list(row.notes or []) if row is not None else
        (["read when the workspace starts running"] if path else
         ["the target names no model_path"]),
    }
