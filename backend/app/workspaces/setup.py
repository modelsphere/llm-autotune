"""Setup (plan P4): a workspace made from a model and a workload starts as a
draft, and the platform builds the rest in steps, each re-runnable, each
writing its output into the draft (platform.md, Setup):

    start_config   S1  the config to start from: a config id, or one imported
                       (a live replica, a recipe, a command, a Hub entry). The
                       default is the live replica of an online workload.
    workload       S2  the validation dataset: sampled from a replica and
                       frozen, an LLMBench frozen dataset, or synthetic.
    measurement    S3  the replay mode, objective and quality tasks, and the
                       checks on them.
    lock           S4  the search benchmark and the final check's, locked on
                       LLMBench; the target made from them.
    preflight      S5  the grant fits the registered topology and capacity.

The worker runs `advance` every tick. When every step is done the workspace
is `ready` (Brief comes next). A failed step stops the steps after it; its
problems say why, and `rerun` starts it again.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    ConfigRecord,
    DatasetRecord,
    Pool,
    Workspace,
    WorkspaceStatus,
)
from app.evaluation.benchmark_pin import reference, selected
from app.ledger import configs as ledger
from app.workspaces import datasets as dataset_book
from app.workspaces import measurement as measure
from app.workspaces import targets as target_book
from app.workspaces.core import WorkspaceRefused, _event, _grant, _search, now

STEPS = ("start_config", "workload", "measurement", "lock", "preflight")
PENDING, RUNNING, DONE, FAILED, SKIPPED = "pending", "running", "done", "failed", "skipped"
_SOURCES = ("live", "recipe", "command", "hub_entry")


def wants_setup(body: dict[str, Any]) -> bool:
    """A body Setup has to build: a target from a model, or a start config
    to import."""
    target = body.get("target") or {}
    start = (body.get("search") or {}).get("start") or {}
    return isinstance(target, dict) and "model" in target or (
        isinstance(start, dict) and bool(start) and "config" not in start)


def _check_input(body: dict[str, Any]) -> dict[str, Any]:
    target = dict(body.get("target") or {})
    search = dict(body.get("search") or {})
    start = search.get("start")
    problems = []
    if "model" in target:
        if not (target.get("model") or {}).get("hf_id"):
            problems.append({"path": "/target/model/hf_id", "message": "required"})
        if not target.get("workload") and not target.get("benchmark"):
            problems.append({"path": "/target/workload",
                             "message": "name a workload (or a benchmark)"})
        workload = target.get("workload") or {}
        if workload and (not isinstance(workload, dict) or len(workload) != 1 or next(
                iter(workload)) not in ("online", "dataset", "synthetic")):
            problems.append({"path": "/target/workload",
                             "message": "one of online, dataset, synthetic"})
    if start is None:
        online = ((target.get("workload") or {}).get("online") or {})
        if online.get("endpoint"):
            search["start"] = {"live": {"endpoint": online["endpoint"]}}
        else:
            problems.append({"path": "/search/start",
                             "message": "name a config, or a source to import from"})
    elif isinstance(start, dict) and "config" not in start and (
            len(start) != 1 or next(iter(start)) not in _SOURCES):
        problems.append({"path": "/search/start",
                         "message": f"a config id or one of {', '.join(_SOURCES)} "
                                    "(import a catalog variant first: POST /configs/import)"})
    start = search.get("start") or {}
    if isinstance(start, dict) and "live" in start and not (start["live"] or {}).get("endpoint"):
        problems.append({"path": "/search/start/live/endpoint", "message": "required"})
    if problems:
        raise WorkspaceRefused("the draft cannot be set up as given", problems)
    return {"target": target, "search": search}


def create_draft(session: Session, body: dict[str, Any], *, owner, actor: str,
                 agent: dict[str, Any], idempotency_key: str | None = None,
                 target_id: int | None = None, revision: int | None = None) -> Workspace:
    """A draft workspace; Setup builds the rest. `target_id` is set when the
    target already exists and only the start config needs importing."""
    given = _check_input(body)
    grant = _grant(body.get("grant"), session)
    steps = {name: {"status": PENDING} for name in STEPS}
    if target_id is not None:
        for name in ("workload", "measurement", "lock"):
            steps[name] = {"status": SKIPPED}
    elif given["target"].get("benchmark"):
        steps["workload"] = {"status": SKIPPED}
        steps["measurement"] = {"status": SKIPPED}
    ws = Workspace(
        name=str(body.get("name") or "")[:255], owner_id=owner.id, owner=owner.username,
        labels=[str(label) for label in body.get("labels") or []],
        status=WorkspaceStatus.DRAFT.value, target_id=target_id,
        target_revision=revision or 1, search={"pending": given["search"]}, grant=grant,
        agent=agent, annotations=dict(body.get("annotations") or {}),
        idempotency_key=idempotency_key, created_at=now(), updated_at=now(),
        setup={"input": given, "steps": steps},
    )
    session.add(ws)
    session.flush()
    _event(session, ws, "created", actor=actor, draft=True)
    return ws


# -- the steps ------------------------------------------------------------------------


def _steps(ws: Workspace) -> dict[str, dict[str, Any]]:
    return {k: dict(v) for k, v in ((ws.setup or {}).get("steps") or {}).items()}


def _save(ws: Workspace, steps: dict[str, dict[str, Any]], **extra: Any) -> None:
    ws.setup = {**(ws.setup or {}), "steps": steps, **extra}
    ws.updated_at = now()


def _fail(step: dict[str, Any], message: str, problems: list | None = None) -> None:
    step.update(status=FAILED, problems=problems or [{"path": "", "message": message}],
                message=message)


def _start_config(session: Session, ws: Workspace, step: dict[str, Any]) -> None:
    from app import plugins
    from app.control.recipe.campaign import with_image
    from app.control.recipe.importer import NotARecipe, parse
    from app.workspaces import live

    search = ws.setup["input"]["search"]
    start = search["start"]
    if "config" in start:
        row = session.get(ConfigRecord, int(str(start["config"]))) if str(
            start["config"]).isdigit() else None
        if row is None:
            _fail(step, f"no config {start['config']}")
            return
        step.update(status=DONE, config=str(row.id), dropped=[])
    else:
        kind, settings = next(iter(start.items()))
        try:
            if kind == "live":
                found = live.import_live(session, str(settings.get("endpoint") or ""),
                                         str(settings.get("image") or ""))
            elif kind in ("recipe", "command"):
                imported = parse(str(settings.get("text") or ""))
                recipe = imported.recipe
                notes = list(imported.notes)
                if kind == "command" and settings.get("image"):
                    recipe = with_image(recipe, str(settings["image"]))
                    notes = [n for n in notes if "no image in the command" not in n]
                # The weights are the target's (model_path), not the command's.
                notes = [n for n in notes if "weights were at" not in n]
                found = ledger.Found(recipe=recipe, notes=notes)
            else:
                sources = {name: source for plugin in plugins.enabled()
                           for name, source in (plugin.config_sources or {}).items()}
                if kind not in sources:
                    _fail(step, f"no source {kind} on this platform")
                    return
                found = sources[kind](session, settings)
        except (live.LiveImportRefused, NotARecipe, ValueError) as exc:
            _fail(step, str(exc))
            return
        model = ((ws.setup["input"]["target"].get("model") or {}).get("hf_id") or found.model)
        row = ledger.record(session, found.recipe, found.files, model=model,
                            gpu_type=found.gpu_type, origin_kind=kind,
                            origin_ref=found.origin_ref, actor=f"setup:workspace {ws.id}")
        step.update(status=DONE, config=str(row.id), dropped=list(found.notes))
    try:
        ws.search = _search(session, {**search, "start": {"config": step["config"]}},
                            setup=True)
    except WorkspaceRefused as exc:
        _fail(step, str(exc), exc.problems)


def _workload(session: Session, ws: Workspace, step: dict[str, Any]) -> None:
    workload = ws.setup["input"]["target"].get("workload") or {}
    if step["status"] == PENDING:
        kind, settings = next(iter(workload.items()))
        if kind == "dataset":
            row = session.get(DatasetRecord, int(str(settings))) if str(settings).isdigit() \
                else None
            if row is None:
                _fail(step, f"no dataset {settings}")
                return
        else:
            try:
                row = dataset_book.create(
                    session, {kind: settings, "retention_days": settings.get("retention_days")
                              if isinstance(settings, dict) else None},
                    actor=f"setup:workspace {ws.id}", submitted_by_id=ws.owner_id)
            except dataset_book.DatasetRefused as exc:
                _fail(step, str(exc), exc.problems)
                return
        step.update(status=RUNNING, dataset=str(row.id))
    row = session.get(DatasetRecord, int(step["dataset"]))
    if row.status == dataset_book.FROZEN:
        step.update(status=DONE, load=row.load or {"category": "unclear"},
                    timing=row.timing, requests=row.requests)
    elif row.status in (dataset_book.FAILED, dataset_book.CONTENT_DELETED):
        _fail(step, f"dataset {row.id}: {row.error or row.status}")


def _measurement(session: Session, ws: Workspace, step: dict[str, Any],
                 dataset: DatasetRecord | None) -> None:
    raw = ws.setup["input"]["target"].get("measurement") or {}
    try:
        mode, concurrency = measure.replay_of(raw, dataset)
        objective = measure.objective_of(raw, mode)
        quality = measure.quality_of(raw)
    except measure.MeasurementRefused as exc:
        _fail(step, str(exc), exc.problems)
        return
    step.update(status=DONE, replay=mode, concurrency=concurrency, objective=objective,
                quality=quality, checks=measure.checks(dataset, raw,
                                                         hours=(ws.grant or {}).get("hours"),
                                                         search=_search_rows(session, ws)))


def _card_type(session: Session, ws: Workspace) -> str:
    pool_id = (ws.grant or {}).get("pool_id")
    if pool_id:
        pool = session.get(Pool, pool_id)
        if pool is not None and pool.gpu_type:
            return pool.gpu_type
    return ""


def _lock(session: Session, ws: Workspace, step: dict[str, Any],
          dataset: DatasetRecord | None, chosen: dict[str, Any]) -> None:
    from app.api.v1 import ApiError
    from app.api.v1.benchmarks import lock

    target_in = ws.setup["input"]["target"]
    raw = target_in.get("measurement") or {}
    searched: dict[str, dict[str, str]] = {}
    try:
        if target_in.get("benchmark"):
            given = target_in["benchmark"]
            search_body = given if isinstance(given, dict) else None
            search = lock(search_body) if search_body else _locked(given)
            final = None
        else:
            search_spec, final_spec = measure.specs(dataset, raw)
            problem = _objective_problem(chosen, search_spec)
            if problem:
                _fail(step, f"the search benchmark can never report the objective: {problem}",
                      [{"path": "/measurement/objective", "message": problem}])
                return
            search = lock({"spec": search_spec}, workspace_measurement=True)
            dataset_book.remember_definition(dataset, search)
            final = lock({"spec": final_spec}, workspace_measurement=True) if final_spec else None
            if final:
                dataset_book.remember_definition(dataset, final)
            searched = _lock_search_on(session, ws, dataset, raw, lock)
    except measure.MeasurementRefused as exc:
        _fail(step, str(exc), exc.problems)
        return
    except ApiError as exc:
        _fail(step, exc.message, exc.problems)
        return
    except Exception as exc:  # LLMBench away
        _fail(step, f"could not lock the benchmark on LLMBench: {exc}")
        return
    objective = chosen.get("objective") or {"metric": "total_tpm_per_gpu"}
    model = target_in.get("model") or {}
    try:
        document = target_book.document_from_input({
            "model": model, "card_type": target_in.get("card_type") or _card_type(session, ws),
            "benchmark": search["id"], "objective": objective,
            "redlines": raw.get("redlines") or target_in.get("redlines") or [],
            "quality": chosen.get("quality") or [], "checkpoints": target_in.get("checkpoints"),
            "images": target_in.get("images") or [],
            "model_path": target_in.get("model_path") or "",
        }, search["benchmark_hash"])
    except target_book.TargetRefused as exc:
        _fail(step, str(exc), exc.problems)
        return
    document["benchmark"] = selected(search, dataset)
    if final is not None:
        document["final_benchmark"] = selected(final, dataset)
    if dataset is not None:
        document["validation_dataset"] = str(dataset.id)
    target = target_book.create(session, document, actor=f"setup:workspace {ws.id}")
    ws.target_id, ws.target_revision = target.id, 1
    if searched:
        ws.search = {**ws.search, "benchmarks": searched}
    step.update(status=DONE, benchmark_hash=search["benchmark_hash"], benchmark=search["id"],
                final_benchmark=final["id"] if final else None, target=str(target.id),
                **({"search_benchmarks": searched} if searched else {}))


def _search_rows(session: Session, ws: Workspace) -> list[DatasetRecord]:
    names = (ws.search or {}).get("search_datasets") or []
    return [session.get(DatasetRecord, int(d)) for d in names if str(d).isdigit()]


def _lock_search_on(session: Session, ws: Workspace, validation: DatasetRecord | None,
                raw: dict[str, Any], lock) -> dict[str, dict[str, str]]:
    """Each held-out workspace's search dataset's benchmark: the search
    measurement, on it."""
    from app.workspaces.core import VALIDATION

    out: dict[str, dict[str, str]] = {}
    for i, ref in enumerate(ws.search.get("search_datasets") or []):
        if ref == VALIDATION:
            continue
        if validation is not None and ref == str(validation.id):
            raise measure.MeasurementRefused(
                f"dataset {ref} is the validation dataset, which the final check keeps to "
                "itself; search on another", [{"path": f"/search/datasets/held_out/search_on/{i}",
                                                "message": "the validation dataset"}])
        row = session.get(DatasetRecord, int(ref))
        spec, _ = measure.specs(row, raw)
        locked = lock({"spec": spec}, workspace_measurement=True)
        dataset_book.remember_definition(row, locked)
        out[ref] = selected(locked, row)
    return out


def _objective_problem(chosen: dict[str, Any], spec: dict[str, Any]) -> str | None:
    """Why the benchmark `spec` builds can never report the objective; so a
    run is refused at setup, not left with nothing to score."""
    from app.evaluation.benchmark_spec import BenchmarkSpec, metric_problem

    metric = (chosen.get("objective") or {}).get("metric")
    if metric == "score_total":
        return "a measurement-only benchmark has no LLMBench score"
    return metric_problem(metric, BenchmarkSpec.model_validate(spec)) if metric else None


def _locked(benchmark_id: str) -> dict[str, Any]:
    from app.api.v1 import ApiError
    from app.evaluation.llmbench import LLMBenchClient

    held = LLMBenchClient().get_benchmark(str(benchmark_id)) or {}
    if not held:
        raise ApiError(404, "not_found", f"no benchmark {benchmark_id}")
    if not held.get("is_locked"):
        raise ApiError(409, "conflict", f"benchmark {benchmark_id} is not locked")
    return reference({**held, "slug": benchmark_id})


def _preflight(session: Session, ws: Workspace, step: dict[str, Any]) -> None:
    from app.control import pools as pool_book

    grant = ws.grant or {}
    cards_needed = int(grant.get("cards_per_node") or 0)
    nodes_count = max(1, int(grant.get("nodes_count") or 1))
    candidates = pool_book.grant_nodes(session, grant)
    check = pool_book.preflight_pool(
        candidates, min_cards=cards_needed, nodes_count=nodes_count,
        gang_name=grant.get("gang_name", ""), max_gpus=grant.get("max_gpus"),
        allow_busy=True,
    )
    problems = []
    if not check["ok"]:
        count = sum(1 for result in check["nodes"] if result["ok"])
        problems.append({
            "path": "/grant",
            "message": (f"only {count} ready node(s) with >= {cards_needed} cards "
                        f"(needs {nodes_count} in one eligible topology)"),
        })
    if problems:
        _fail(step, "the grant's pool/nodes are not ready", problems)
    else:
        step.update(status=DONE, notes=[
            "free cards are checked at allocation, weights and images at launch",
        ])


def advance(session: Session) -> list[Workspace]:
    """Run every draft's steps as far as they go; returns the drafts that
    became ready."""
    ready = []
    for ws in session.scalars(select(Workspace).where(
        Workspace.status == WorkspaceStatus.DRAFT.value)):
        if not (ws.setup or {}).get("steps"):
            continue
        if advance_one(session, ws):
            ready.append(ws)
    return ready


def advance_one(session: Session, ws: Workspace) -> bool:
    steps = _steps(ws)
    dataset = None
    for name in STEPS:
        step = steps[name]
        if step["status"] in (DONE, SKIPPED):
            if name == "workload" and step.get("dataset"):
                dataset = session.get(DatasetRecord, int(step["dataset"]))
            continue
        if step["status"] == FAILED:
            break
        if name == "start_config":
            _start_config(session, ws, step)
        elif name == "workload":
            _workload(session, ws, step)
            if step.get("dataset"):
                dataset = session.get(DatasetRecord, int(step["dataset"]))
        elif name == "measurement":
            _measurement(session, ws, step, dataset)
        elif name == "lock":
            _lock(session, ws, step, dataset, steps.get("measurement") or {})
        elif name == "preflight":
            _preflight(session, ws, step)
        steps[name] = step
        if step["status"] != DONE:
            break
    _save(ws, steps)
    if all(s["status"] in (DONE, SKIPPED) for s in steps.values()):
        ws.status = WorkspaceStatus.READY.value
        _event(session, ws, "setup_done")
        return True
    failed = [n for n, s in steps.items() if s["status"] == FAILED]
    if failed and not (ws.setup or {}).get("told_failed") == failed:
        _event(session, ws, "setup_failed", steps=failed)
        _save(ws, steps, told_failed=failed)
    return False


def rerun(session: Session, ws: Workspace, names: list[str] | None, *, actor: str) -> None:
    """Start failed steps (or the named ones, and every step after) again."""
    if ws.status != WorkspaceStatus.DRAFT.value:
        raise WorkspaceRefused(f"workspace is {ws.status}; setup runs while it is a draft",
                               code="state_conflict", status=409)
    steps = _steps(ws)
    unknown = [n for n in names or [] if n not in STEPS]
    if unknown:
        raise WorkspaceRefused(f"unknown steps {', '.join(unknown)}",
                               [{"path": "/steps", "message": f"one of {', '.join(STEPS)}"}])
    first = min((STEPS.index(n) for n in names), default=None) if names else min(
        (STEPS.index(n) for n, s in steps.items() if s["status"] == FAILED), default=None)
    if first is None:
        return
    for name in STEPS[first:]:
        if steps[name]["status"] != SKIPPED:
            steps[name] = {"status": PENDING}
    _save(ws, steps, told_failed=[])
    _event(session, ws, "setup_rerun", actor=actor, steps=list(STEPS[first:]))


def out(session: Session, ws: Workspace) -> dict[str, Any]:
    steps = _steps(ws)
    checks = (steps.get("measurement") or {}).get("checks") or []
    listed = []
    for name in STEPS:
        step = {"step": name, **(steps.get(name) or {"status": SKIPPED})}
        step.pop("checks", None)
        listed.append(step)
    return {"workspace": str(ws.id), "status": ws.status, "steps": listed, "checks": checks}
