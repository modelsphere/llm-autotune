"""The Baseline Hub controller — the worker side of a submitted baseline.

A submission (models.BaselineSubmission) is a declared config plus a hardware
ask. This controller finds a machine that matches the ask and measures the
config there with a platform job (app jobs): the platform does everything
hard (launch, health gate, benchmark, confirmed teardown). When the job is
done, its result is frozen into a self-contained BaselineMeasurement row and
the submission goes terminal.

Entries measured before jobs ran as one-config campaigns; their
measurements stay. One still running that way when campaigns were removed is
aborted (`_retire_campaign_entry`): it can be submitted again.

Runs at the start of the supervisor's tick; the job an admission makes is
placed in the queue's same pass.
"""

from __future__ import annotations

import logging

from app.plugin_api import (
    JOB_TERMINAL,
    Job,
    JobRefused,
    JobStatus,
    Node,
    NodeState,
    Pool,
    Result,
    Run,
    RunStatus,
    accepts_new_work,
    busy_reason,
    cancel_job,
    cards_used,
    create_job,
    evaluation_rules_missing,
    gang_blockers,
    get_settings,
    job_measurement_of,
    job_runs,
    lease_expired,
    module_reports,
    node_has_live_session,
    now,
    pinning,
    record_event,
    reservations_on,
    resolve_gang_candidates,
    resolve_placement_nodes,
    summary_of,
    target_metric,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from autotune_hub import weights
from autotune_hub.configs import link_entry, link_measurement
from autotune_hub.models import (
    BaselineMeasurement,
    BaselineSubmission,
    BaselineSubmissionStatus,
    BaselineTrack,
)
from autotune_hub.orchestrator.queue import (
    _cards_per_node,
    cards_on_machine,
    is_gang,
    runs_recipes,
)

logger = logging.getLogger(__name__)

# Pull + weights load + teardown on top of the benchmark itself. Bounded, like
# every override: an open-ended one is how a machine stays borrowed for a week.
SETUP_MARGIN_MINUTES = 30
# Grace past window_end before a stuck-but-idle submission campaign is closed out.
_FINISHED_MARGIN_MINUTES = 2

_TERMINAL_RUN = {RunStatus.SUCCEEDED.value, RunStatus.FAILED.value, RunStatus.KILLED.value}
# A run that could not be placed sends its entry back to the queue this many
# times, each after the weights are checked again.
_PLACEMENT_RETRIES = 1


PLUGIN = "hub"


# -- why a submission is still queued -----------------------------------------
#
# A submission that cannot be placed this tick is not an error: the machine it
# needs may simply be busy, and it will start on a later tick. But "queued" with
# nothing to read is indistinguishable from a bug, so every reason a machine
# cannot take it is put into words for the submitter.


def machine_unusable(
    db: Session, sub: BaselineSubmission, node: Node, cards: int | None = None,
    *, weights_too: bool = True,
) -> str | None:
    cards = cards_on_machine(sub) if cards is None else cards
    if sub.gpu_type and node.gpu_type != sub.gpu_type:
        return f"wrong GPU type ({node.gpu_type or 'unset'}, needs {sub.gpu_type})"
    if sub.recipe and not runs_recipes(db, node, sub.recipe, sub.files):
        return "not on an LLMService cluster, where a recipe entry runs as written"
    if node.gpu_count < cards:
        if node.capacity_issue == "cordon":
            return ("node cordoned and the cluster lacks the "
                    "node.kubernetes.io/unschedulable:NoSchedule toleration")
        if node.capacity_issue == "tls":
            return "cannot verify the Kubernetes API certificate to read card capacity"
        if node.capacity_issue in {"unreachable", "no_match"}:
            return "could not read card capacity for the selected nodes"
        return f"holds {node.gpu_count} card(s), needs {cards}"
    if node.state == NodeState.AWAY.value:
        return "not owned by the platform yet (node is away)"
    if node.needs_attention:
        return "quarantined for attention"
    if not accepts_new_work(node):
        return "draining for hand-back"
    if lease_expired(node):
        return "leased but the hand-over is past due"
    if node_has_live_session(db, node):
        return "a policy session holds it"
    if sub.track_id and weights_too:
        return weights.blocker(db, db.get(BaselineTrack, sub.track_id), node)
    return None


def machine_blocker(
    db: Session, sub: BaselineSubmission, node: Node
) -> str | None:
    unusable = machine_unusable(db, sub, node)
    if unusable is not None:
        return unusable
    return busy_reason(db, node, cards=cards_on_machine(sub), share=bool(sub.share_machine))


def _group_shape(sub: BaselineSubmission) -> tuple[int, int] | str:
    wanted = max(1, sub.machine_count or 1)
    world = cards_used(sub.engine_args or {})
    if world % wanted:
        return f"{world} card(s) do not divide evenly across {wanted} node(s)"
    per_node = world // wanted
    if per_node < 1:
        return "no cards requested — set the card count"
    return wanted, per_node


def gang_reject_reason(
    db: Session, sub: BaselineSubmission, members: list[Node], wanted: int, per_node: int
) -> str | None:
    if len(members) != wanted:
        return f"has {len(members)} member(s), needs {wanted}"
    if sub.gpu_type and any(m.gpu_type != sub.gpu_type for m in members):
        return "a member is the wrong GPU type"
    if any(m.gpu_count < per_node for m in members):
        return f"a member holds fewer than {per_node} card(s)"
    track = db.get(BaselineTrack, sub.track_id) if sub.track_id else None
    for member in members:
        missing = weights.blocker(db, track, member)
        if missing:
            return f"{member.name}: {missing}"
    if any(lease_expired(m) for m in members):
        return "a member's hand-over is past due"
    for member in members:
        held = reservations_on(db, member)
        if held:
            return f"{member.name}: held for {held[0].label}"
    found = gang_blockers(db, members)
    return "; ".join(found) if found else None


def _plausible_gangs(
    db: Session, sub: BaselineSubmission, wanted: int, *,
    blocked: set[int] | frozenset[int] = frozenset(), eligible=None,
) -> list[tuple[Pool, str, list[Node]]]:
    track = db.get(BaselineTrack, sub.track_id) if sub.track_id else None
    if track is not None and track.pool_id:
        pool = db.get(Pool, track.pool_id)
        pools = [pool] if pool is not None else []
        pinned = [int(i) for i in (track.pinned_node_ids or [])] or None
    else:
        q = select(Pool).order_by(Pool.id)
        if sub.gpu_type:
            q = q.where(Pool.gpu_type == sub.gpu_type)
        pools = list(db.scalars(q).all())
        pinned = None
    out: list[tuple[Pool, str, list[Node]]] = []
    for pool in pools:
        if sub.gpu_type and pool.gpu_type != sub.gpu_type:
            continue
        for gname, members in resolve_gang_candidates(
            db, pool, nodes_count=wanted, pinned_node_ids=pinned, blocked=blocked, eligible=eligible
        ):
            if len(members) == wanted:
                out.append((pool, gname, members))
    return out


def _track_candidate_nodes(
    db: Session, sub: BaselineSubmission, *, include_away: bool = False
) -> tuple[list[Node], bool]:
    track = db.get(BaselineTrack, sub.track_id) if sub.track_id else None
    if track is not None and (track.pool_id or (track.pinned_node_ids or [])):
        from autotune_hub.revisions import track_nodes

        return track_nodes(db, track, include_away=include_away), True
    return (
        resolve_placement_nodes(db, gpu_type=sub.gpu_type or "", include_away=include_away),
        False,
    )


def placement_blockers(db: Session, sub: BaselineSubmission) -> list[str]:
    all_nodes, is_pinned = _track_candidate_nodes(db, sub, include_away=True)
    candidates = [
        node
        for node in all_nodes
        if (not sub.gpu_type or node.gpu_type == sub.gpu_type)
        and node.gpu_count >= cards_on_machine(sub)
    ]
    if not candidates:
        if is_pinned:
            return [
                f"the track's pinned pool cannot hold "
                f"{cards_on_machine(sub)}x{sub.gpu_type or 'any GPU'}"
            ]
        return [
            f"no registered node offers {cards_on_machine(sub)}x{sub.gpu_type or 'any GPU'}"
        ]
    reasons = []
    for node in candidates:
        reason = machine_blocker(db, sub, node)
        if reason is not None:
            reasons.append(f"{node.name}: {reason}")
    return reasons


def group_placement_blockers(db: Session, sub: BaselineSubmission) -> list[str]:
    shape = _group_shape(sub)
    if isinstance(shape, str):
        return [shape]
    wanted, per_node = shape
    gangs = _plausible_gangs(db, sub, wanted)
    if not gangs:
        return [
            f"no pool can form a {wanted}-node gang of type {sub.gpu_type or 'any'}"
            " — configure a pool on the Resources page"
        ]
    reasons = []
    for pool, gname, members in gangs:
        label = f"{pool.name}/{gname}" if gname else pool.name
        reason = gang_reject_reason(db, sub, members, wanted, per_node)
        if reason is not None:
            reasons.append(f"{label}: {reason}")
    return reasons


def queued_reason(db: Session, sub: BaselineSubmission) -> str:
    """One line for the page: why this submission has not started.

    Empty when a machine (or group) is ready and the next tick will place it —
    the page then keeps its generic "waiting for a free machine", which is true
    and needs no detail.
    """
    if is_gang(sub):
        return "; ".join(group_placement_blockers(db, sub))
    return "; ".join(placement_blockers(db, sub))


class BaselineHubController:
    def __init__(self, supervisor) -> None:
        self.sup = supervisor

    def advance_all(self, db: Session) -> None:
        for submission in db.scalars(
            select(BaselineSubmission)
            .where(
                BaselineSubmission.status.in_(
                    [
                        BaselineSubmissionStatus.QUEUED.value,
                        BaselineSubmissionStatus.RUNNING.value,
                    ]
                )
            )
            .order_by(BaselineSubmission.id)
        ).all():
            try:
                self._advance_one(db, submission)
            except Exception:
                logger.exception("advancing baseline submission %d failed", submission.id)

    def _advance_one(self, db: Session, sub: BaselineSubmission) -> None:
        if sub.status == BaselineSubmissionStatus.QUEUED.value:
            if sub.abort_requested_at is not None:
                self._conclude(db, sub, BaselineSubmissionStatus.ABORTED)
                return
            # Admission is not decided here: a queued submission is one more
            # waiter in the machine queue (Supervisor._schedule), which calls
            # try_admit in arrival order alongside every other waiter.
            return
        # RUNNING
        if sub.job_id:
            self._follow_job(db, sub)
            return
        self._retire_campaign_entry(db, sub)

    def _retire_campaign_entry(self, db: Session, sub: BaselineSubmission) -> None:
        """An entry admitted before jobs, on a campaign: campaigns are gone, so
        nothing will measure it. Aborted, with why, so its owner can submit it
        again as a new version."""
        sub.failure_class = "campaigns_removed"
        sub.error = ("this entry ran as a campaign, and campaigns were removed before it was "
                     "measured; submit it again")
        self._conclude(db, sub, BaselineSubmissionStatus.ABORTED)

    # -- admission (called by the machine queue) ------------------------------

    def queued(self, db: Session) -> list[BaselineSubmission]:
        """Submissions waiting in the machine queue — not the ones a human has
        already asked to abort (advance_all concludes those)."""
        return list(
            db.scalars(
                select(BaselineSubmission)
                .where(
                    BaselineSubmission.status == BaselineSubmissionStatus.QUEUED.value,
                    BaselineSubmission.abort_requested_at.is_(None),
                )
                .order_by(BaselineSubmission.id)
            ).all()
        )

    def try_admit(
        self, db: Session, sub: BaselineSubmission, blocked: set[int], busy: set[int]
    ) -> bool:
        """Start this submission on a machine (or node group) it fits right
        now and that no older waiter holds, or report — through `busy` — the
        machines it could use once they free up, so nothing behind it in the
        queue takes them first."""
        # Legacy waiters have only a slug. Resolving it now could run a different
        # benchmark. Retire them before they can claim a node or start a job.
        pin = sub.benchmark_pin or {}
        if not pin.get("benchmark_hash") or pin.get("id") != sub.benchmark_slug:
            sub.failure_class = "benchmark_pin_missing"
            sub.error = (
                "Cannot verify the benchmark version at the time of submission. "
                "Please submit a new entry."
            )
            self._conclude(db, sub, BaselineSubmissionStatus.ABORTED)
            return False
        if evaluation_rules_missing(pin):
            # Before this guard, free-form entries could pin the benchmark but
            # no verdict rules. Do not borrow today's track rules on their behalf.
            sub.failure_class = "evaluation_rules_missing"
            sub.error = (
                "This measurement-only benchmark has no frozen evaluation rules. "
                "Submit the configuration through a track that defines those rules."
            )
            self._conclude(db, sub, BaselineSubmissionStatus.ABORTED)
            return False
        if is_gang(sub):
            plan = self._find_gang(db, sub, blocked, busy)
            if plan is None:
                return False
            pool, gang_name, members = plan
            return self._start(
                db, sub, members[0], pool=pool, gang_name=gang_name, members=members,
                blocked=blocked, busy=busy,
            )
        node = self._find_node(db, sub, blocked, busy)
        if node is None:
            return False
        return self._start(db, sub, node, blocked=blocked, busy=busy)

    def _find_node(
        self,
        db: Session,
        sub: BaselineSubmission,
        blocked: set[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> Node | None:
        candidates, _ = _track_candidate_nodes(db, sub, include_away=False)
        candidates = [n for n in candidates if not n.needs_attention]
        track = db.get(BaselineTrack, sub.track_id) if sub.track_id else None
        for node in candidates:
            if machine_unusable(db, sub, node, weights_too=False) is not None:
                continue
            missing = weights.blocker(db, track, node)
            checking = missing == weights.CHECKING
            if missing is not None and not checking:
                free = node.id not in blocked and busy_reason(
                    db, node, cards=cards_on_machine(sub), share=bool(sub.share_machine)
                ) is None
                if free:
                    weights.refresh_if_stale(db, track, node)
                continue
            if checking or node.id in blocked or busy_reason(
                db, node, cards=cards_on_machine(sub), share=bool(sub.share_machine)
            ) is not None:
                if busy is not None:
                    busy.add(node.id)
                continue
            if weights.refresh_if_stale(db, track, node):
                if busy is not None:
                    busy.add(node.id)
                continue
            return node
        return None

    def _find_gang(
        self,
        db: Session,
        sub: BaselineSubmission,
        blocked: set[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> tuple[Pool, str, list[Node]] | None:
        shape = _group_shape(sub)
        if isinstance(shape, str):
            return None
        wanted, per_node = shape
        track = db.get(BaselineTrack, sub.track_id) if sub.track_id else None

        def eligible(node: Node) -> bool:
            if machine_unusable(db, sub, node, per_node, weights_too=False) is not None:
                return False
            if weights.refresh_if_stale(db, track, node):
                if busy is not None:
                    busy.add(node.id)
                return False
            return weights.blocker(db, track, node) is None

        for pool, gname, members in _plausible_gangs(
            db, sub, wanted, blocked=blocked, eligible=eligible
        ):
            if any(m.id in blocked for m in members) or gang_reject_reason(
                db, sub, members, wanted, per_node
            ) is not None:
                if busy is not None and not any(
                    machine_unusable(db, sub, m, per_node) for m in members
                ):
                    busy.update(m.id for m in members)
                continue
            return pool, gname, members
        return None

    def _start(
        self,
        db: Session,
        sub: BaselineSubmission,
        node: Node,
        *,
        pool: Pool | None = None,
        gang_name: str = "",
        members: list[Node] | None = None,
        blocked: set[int] | frozenset[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> bool:
        pin_nodes = members if members else [node]
        pin_names = [m.name for m in pin_nodes]
        pin_ids = [m.id for m in pin_nodes]
        target_pool_id = pool.id if pool is not None else node.pool_id
        config = link_entry(db, sub)
        if config is None:
            sub.failure_class = "invalid_config"
            sub.error = "the entry's config could not be read as a recipe"
            self._conclude(db, sub, BaselineSubmissionStatus.FAILED)
            return False
        track = db.get(BaselineTrack, sub.track_id) if sub.track_id else None
        nested = db.begin_nested()
        try:
            job = create_job(
                db,
                config=config,
                benchmark_slug=sub.benchmark_slug or get_settings().llmbench_benchmark_slug,
                benchmark_pin=sub.benchmark_pin,
                pool_id=target_pool_id,
                node_ids=pin_ids,
                nodes_count=len(pin_ids),
                gang_name=gang_name,
                model_path=sub.model_path,
                node_names=[] if members else weights.node_names(db, track, node),
                share_machine=bool(sub.share_machine),
                max_minutes=sub.max_run_minutes + SETUP_MARGIN_MINUTES,
                origin_kind="hub_entry",
                origin_ref=f"entry {sub.id}",
                actor=sub.created_by_name or "",
            )
        except JobRefused as exc:
            nested.rollback()
            sub.failure_class = "invalid_config"
            sub.error = str(exc)
            self._conclude(db, sub, BaselineSubmissionStatus.FAILED)
            return False
        if not self.sup.place_job(db, job, blocked=blocked, busy=busy):
            nested.rollback()
            return False
        nested.commit()
        moment = now()
        sub.job_id = job.id
        sub.campaign_id = None
        sub.machine_name = gang_name or (",".join(pin_names) if len(pin_names) > 1 else node.name)
        sub.status = BaselineSubmissionStatus.RUNNING.value
        sub.started_at = moment
        record_event(
            db,
            "baseline_submission_started",
            plugin=PLUGIN,
            payload={"submission": sub.id, "job": job.id, "machine": sub.machine_name,
                     "nodes": pin_names, "deadline": job.deadline.isoformat()
                     if job.deadline else None},
        )
        logger.info("baseline submission %d started on %s (job %d)",
                    sub.id, sub.machine_name, job.id)
        return True

    # -- following its job ----------------------------------------------------

    def _follow_job(self, db: Session, sub: BaselineSubmission) -> None:
        job = db.get(Job, sub.job_id)
        if job is None:
            sub.failure_class = "job_missing"
            sub.error = f"job {sub.job_id} vanished"
            self._conclude(db, sub, BaselineSubmissionStatus.FAILED)
            return
        if sub.abort_requested_at is not None and job.status not in JOB_TERMINAL:
            # The worker stops the run where it is; concluded once it has.
            cancel_job(db, job, actor=sub.created_by_name or "", reason="entry aborted")
            if job.status not in JOB_TERMINAL:
                return
        if job.status == JobStatus.QUEUED.value and self._back_to_queue(db, sub, job):
            return
        if job.status not in JOB_TERMINAL:
            return
        if sub.abort_requested_at is not None:
            # Aborted by a person, even if the benchmark finished first: an
            # entry its owner withdrew is not ranked.
            self._conclude(db, sub, BaselineSubmissionStatus.ABORTED)
        elif job.status == JobStatus.DONE.value:
            self._harvest_job(db, sub, job)
        else:
            sub.failure_class = job.failure_class or "no_measurement"
            sub.error = job.error or "the job ended without a measurement"
            self._conclude(db, sub, BaselineSubmissionStatus.FAILED)
            logger.warning("baseline submission %d failed: %s (%s)",
                           sub.id, sub.failure_class, sub.error)

    def _back_to_queue(self, db: Session, sub: BaselineSubmission, job: Job) -> bool:
        """The job is waiting to be placed again after an infrastructure
        failure. The entry goes back to the Hub's own line instead when where
        it was pinned no longer works: the run could not be placed on the
        nodes the weights were last seen on (once, after the weights are
        checked again), or a pinned machine stopped being usable."""
        runs = job_runs(db, job)
        last = runs[-1] if runs else None
        reason = None
        if (
            last is not None and last.failure_class == "unplaceable"
            and (sub.placement_retries or 0) < _PLACEMENT_RETRIES and sub.track_id
        ):
            track = db.get(BaselineTrack, sub.track_id)
            if track is not None:
                weights.forget(db, track)
            sub.placement_retries = (sub.placement_retries or 0) + 1
            reason = f"run {last.id} could not be placed: {(last.error or '')[:300]}"
        else:
            node_ids = [int(i) for i in (job.node_ids or [])]
            nodes = resolve_placement_nodes(
                db, pool_id=job.pool_id, node_ids=node_ids or None, include_away=True
            )
            cards = _cards_per_node(sub) if is_gang(sub) else cards_on_machine(sub)
            reason = next(
                (f"{n.name}: {why}" for n in nodes
                 if (why := machine_unusable(db, sub, n, cards)) is not None),
                None,
            )
            if reason is None and nodes and (not node_ids or len(nodes) == len(node_ids)):
                return False
            reason = reason or "a pinned node was removed"
        cancel_job(db, job, actor="hub", reason="entry back in the Hub's queue")
        record_event(
            db, "baseline_submission_requeued", plugin="hub",
            payload={"submission": sub.id, "job": job.id, "machine": sub.machine_name,
                     "reason": reason},
        )
        logger.info("baseline submission %d back to the queue: %s", sub.id, reason)
        sub.status = BaselineSubmissionStatus.QUEUED.value
        sub.job_id = None
        sub.machine_name = ""
        sub.started_at = None
        return True

    def _harvest_job(self, db: Session, sub: BaselineSubmission, job: Job) -> None:
        for run in reversed(job_runs(db, job)):
            result = job_measurement_of(db, run)
            if result is not None:
                self._measure(
                    db, sub, result, run, campaign_id=0, job_id=job.id,
                    dataset_build_id=(pinning.dataset_of(result.metrics or {}) or ("", ""))[0],
                    ran=job.config.config_hash,
                )
                return
        sub.failure_class = "no_measurement"
        sub.error = "the job is done but has no benchmark result"
        self._conclude(db, sub, BaselineSubmissionStatus.FAILED)

    # -- finish ---------------------------------------------------------------

    def _measure(
        self,
        db: Session,
        sub: BaselineSubmission,
        result: Result,
        run: Run,
        *,
        campaign_id: int,
        job_id: int | None,
        dataset_build_id: str,
        ran: str,
    ) -> None:
        """Freeze the result into the entry's measurement and conclude it."""
        if sub.bfcl_sweep:
            expected = sub.bfcl_sweep["resolved_concurrencies"]
            reports = module_reports(result.raw or {})
            params = (reports[0].get("params") or {}) if len(reports) == 1 else {}
            metrics = result.metrics or {}
            if (metrics.get("bfcl_v4.sweep_canceled") in (1, True, "1", "true")
                    or (result.raw or {}).get("status") in ("canceled", "cancelled")):
                self._conclude(db, sub, BaselineSubmissionStatus.ABORTED)
                return
            if (result.raw or {}).get("measurement_only") and len(reports) == 1:
                points = reports[0]["measurement"]["points"]
                # A partial scan is valid. Only attempted levels have observations.
                levels = [point["axes"].get("case_concurrency") for point in points]
                if levels and levels == expected[: len(levels)]:
                    metrics = {"bfcl_v4.sweep_points_planned": len(expected)}
                else:
                    metrics = {}
            actual_hash = (result.raw or {}).get("benchmark_config_hash")
            if (len(reports) != 1 or reports[0].get("module_name") != "bfcl_v4"
                    or params.get("concurrency_grid") != expected
                    or metrics.get("bfcl_v4.sweep_points_planned") != len(expected)
                    or actual_hash != sub.bfcl_sweep["benchmark_config_hash"]
                    or (metrics.get("bfcl_v4.sweep_complete") == 1 and any(
                        f"bfcl_v4.c{c}.valid" not in metrics for c in expected))):
                sub.failure_class = "bfcl_scan_not_applied"
                sub.error = "LLMBench did not execute the frozen BFCL concurrency scan protocol"
                self._conclude(db, sub, BaselineSubmissionStatus.FAILED)
                return
        summary = summary_of(result, sub.objective or {})
        snapshot = dict(run.env_snapshot or {})
        managed = bool((result.raw or {}).get("measurement_only"))
        measurement = BaselineMeasurement(
            submission_id=sub.id,
            campaign_id=campaign_id,
            job_id=job_id,
            run_id=run.id,
            track_id=sub.track_id,
            name=sub.name,
            version=sub.version,
            is_baseline=bool(sub.is_baseline),
            served_model_name=sub.served_model_name,
            model_path=sub.model_path,
            engine=sub.engine,
            image=sub.image,
            engine_args=dict(sub.engine_args or {}),
            extra_env=dict(sub.extra_env or {}),
            extra_volumes=dict(sub.extra_volumes or {}),
            recipe=dict(sub.recipe or {}),
            recipe_source=sub.recipe_source or "",
            files=dict(sub.files or {}),
            config_hash=ran,
            source={
                **(sub.source or {}),
                "measured_result_id": result.id,
                "entry_config_id": sub.config_id,
                "track_revision": (sub.benchmark_pin or {}).get("track_revision"),
                "measurement_batch": (sub.benchmark_pin or {}).get("measurement_batch", 0),
            },
            precision=sub.precision,
            gpu_type=sub.gpu_type or snapshot.get("card_type", ""),
            gpu_count=sub.gpu_count,
            machine_count=sub.machine_count,
            machine_name=sub.machine_name,
            benchmark_slug=sub.benchmark_slug,
            # Which version of it — the board refuses to rank rows measured
            # under different versions of the same slug.
            benchmark_config_hash=str((result.raw or {}).get("benchmark_config_hash") or ""),
            stage="screen",
            dataset_build_id=dataset_build_id,
            target_metric=target_metric(sub.objective or {}),
            bfcl_sweep=dict(sub.bfcl_sweep or {}),
            metrics=dict(result.metrics or {}),
            score=result.score,
            objective_value=(result.metrics or {}).get(
                ((sub.benchmark_pin or {}).get("evaluation") or {})
                .get("objective", {})
                .get("metric")
            )
            if managed
            else summary.objective_value,
            feasible=bool(result.passed) and (managed or summary.feasible),
            passed=bool(result.passed),
            module_reports=module_reports(result.raw or {}),
            env_snapshot=snapshot,
            launch_command=run.launch_command or "",
            engine_version=str(snapshot.get("engine_version") or ""),
            llmbench_submission_id=run.llmbench_submission_id or "",
            created_by=sub.created_by,
        )
        link_measurement(db, measurement, result, run)
        db.add(measurement)
        self._conclude(db, sub, BaselineSubmissionStatus.MEASURED)
        logger.info("baseline submission %d measured (run %d)", sub.id, run.id)

    def _conclude(
        self, db: Session, sub: BaselineSubmission, status: BaselineSubmissionStatus
    ) -> None:
        sub.status = status.value
        sub.finished_at = now()
        record_event(
            db,
            f"baseline_submission_{status.value}",
            plugin="hub",
            campaign_id=sub.campaign_id,
            payload={"submission": sub.id, "job": sub.job_id, "model": sub.served_model_name},
        )


def controller_of(supervisor) -> BaselineHubController:
    """One controller per supervisor, kept on it (see competition.controller_of)."""
    controller = getattr(supervisor, "_internal_hub", None)
    if controller is None:
        controller = BaselineHubController(supervisor)
        supervisor._internal_hub = controller
    return controller


def advance_hub(supervisor, session) -> None:
    """Tick step: conclude aborts, keep a not-yet-placed run's window ahead of
    it, and freeze finished submissions into measurements. Admitting a queued
    submission to a machine is the machine queue's (orchestrator/queue.py)."""
    controller_of(supervisor).advance_all(session)
