"""The Baseline Hub controller — the worker side of a submitted baseline.

A submission (models.BaselineSubmission) is a declared config plus a hardware
ask. This controller finds a machine that matches the ask and measures the
config there with a platform job (app jobs): the platform does everything
hard (launch, health gate, benchmark, confirmed teardown). When the job is
done, its result is frozen into a self-contained BaselineMeasurement row and
the submission goes terminal.

An entry admitted before jobs ran as a managed campaign of one config; one
still running that way finishes that way (`_advance_campaign`).

Runs at the start of the supervisor's tick; the job an admission makes is
placed in the queue's same pass.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from app.plugin_api import (
    JOB_TERMINAL,
    Campaign,
    CampaignStatus,
    Candidate,
    CandidateKind,
    CandidateStatus,
    Job,
    JobRefused,
    JobStatus,
    Machine,
    MachineGroup,
    MachineState,
    Result,
    Run,
    RunStatus,
    accepts_new_work,
    as_utc,
    busy_reason,
    cancel_job,
    cards_used,
    config_hash,
    create_job,
    extend_managed_campaign,
    get_settings,
    group_blockers,
    job_measurement_of,
    job_runs,
    lease_expired,
    machine_has_live_session,
    members_by_rank,
    module_reports,
    now,
    pinning,
    record_event,
    reservations_on,
    run_recipe,
    sort_key,
    stop_managed_campaign,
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
    _ever_placed,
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
    db: Session, sub: BaselineSubmission, machine: Machine, cards: int | None = None,
    *, weights_too: bool = True,
) -> str | None:
    """Why this machine cannot take this submission no matter how long it
    waits — the wrong hardware, or not ours to use right now. None when the
    only possible obstacle left is that something is running on it. `cards`
    is what this one machine must hold: the whole ask, or a gang's slice.
    `weights_too=False` leaves out where the weights are, for a caller that
    reads that answer itself."""
    cards = cards_on_machine(sub) if cards is None else cards
    if sub.gpu_type and machine.gpu_type != sub.gpu_type:
        return f"wrong GPU type ({machine.gpu_type or 'unset'}, needs {sub.gpu_type})"
    if sub.recipe and not runs_recipes(db, machine):
        return "not on an LLMService cluster, where a recipe entry runs as written"
    if machine.gpu_count < cards:
        return f"holds {machine.gpu_count} card(s), needs {cards}"
    if machine.state == MachineState.AWAY.value:
        return "not owned by the platform yet (machine is away)"
    if machine.needs_attention:
        return "quarantined for attention"
    if not accepts_new_work(machine):
        return "draining for hand-back"
    # A lease already past due is a machine the very next tick phase will drain
    # — starting on it hands the campaign a box that is gone before its first
    # run places (the lease-drain-at-start wedge competitions preflight against).
    if lease_expired(machine):
        return "leased but the hand-over is past due"
    if machine_has_live_session(db, machine):
        return "a policy session holds it"
    if sub.track_id and weights_too:
        return weights.blocker(db, db.get(BaselineTrack, sub.track_id), machine)
    return None


def machine_blocker(
    db: Session, sub: BaselineSubmission, machine: Machine
) -> str | None:
    """Why this machine cannot take this submission, or None if it can.

    The single source of truth for the placement loop and for the reason shown
    to the submitter. Computing it twice would drift, and drift here is what
    leaves a submission queued with nothing to read.
    """
    unusable = machine_unusable(db, sub, machine)
    if unusable is not None:
        return unusable
    return busy_reason(db, machine, cards=cards_on_machine(sub), share=bool(sub.share_machine))


def _group_shape(sub: BaselineSubmission) -> tuple[int, int] | str:
    """`(machines, cards each)` for a gang ask, or a reason it cannot be split."""
    wanted = max(1, sub.machine_count or 1)
    world = cards_used(sub.engine_args or {})
    if world % wanted:
        return f"{world} card(s) do not divide evenly across {wanted} machine(s)"
    per_node = world // wanted
    if per_node < 1:
        return "no cards requested — set the card count"
    return wanted, per_node


def _group_members(db: Session, group: MachineGroup) -> list[Machine]:
    return [machine for _, machine in members_by_rank(db, group)]


def group_reject_reason(
    db: Session, sub: BaselineSubmission, group: MachineGroup, wanted: int, per_node: int
) -> str | None:
    """Why this node group cannot host this gang, or None if it can."""
    members = _group_members(db, group)
    if len(members) != wanted:
        return f"has {len(members)} member(s), needs {wanted}"
    if sub.gpu_type and any(m.gpu_type != sub.gpu_type for m in members):
        return "a member is the wrong GPU type"
    # Every rank must hold the same slice; a member with fewer cards is an
    # uneven split the engine cannot express.
    if any(m.gpu_count < per_node for m in members):
        return f"a member holds fewer than {per_node} card(s)"
    track = db.get(BaselineTrack, sub.track_id) if sub.track_id else None
    for member in members:
        missing = weights.blocker(db, track, member)
        if missing:
            return f"{member.name}: {missing}"
    # A gang is exclusive. An expired lease is a member the next tick phase
    # drains; the rest (busy, quarantined, leased away, policy
    # session, live gang) are the blockers the group helpers own.
    if any(lease_expired(m) for m in members):
        return "a member's hand-over is past due"
    for member in members:
        held = reservations_on(db, member)
        if held:
            return f"{member.name}: held for {held[0].label}"
    found = group_blockers(db, group)
    return "; ".join(found) if found else None


def _plausible_groups(db: Session, sub: BaselineSubmission, wanted: int):
    for group in db.scalars(select(MachineGroup).order_by(MachineGroup.id)).all():
        members = _group_members(db, group)
        if len(members) != wanted:
            continue
        if sub.gpu_type and any(m.gpu_type != sub.gpu_type for m in members):
            continue
        yield group


def _pinned_machine_id(db: Session, sub: BaselineSubmission) -> int | None:
    track = db.get(BaselineTrack, sub.track_id) if sub.track_id else None
    return track.pinned_machine_id if track is not None and track.pinned_machine_id else None


def placement_blockers(db: Session, sub: BaselineSubmission) -> list[str]:
    """Every reason a single-machine ask has not been placed, in plain words.

    Only machines of the right card type are worth reporting: the ask is for
    B300, so an H100 being busy is not a reason. When nothing is even a
    candidate the answer is the ask itself.
    """
    query = select(Machine).order_by(Machine.id)
    # A pinned track waits for its pin and nothing else, so the other boxes of
    # the card type are not why it is waiting (placement does not look at them).
    pin = _pinned_machine_id(db, sub)
    if pin is not None:
        query = query.where(Machine.id == pin)
    candidates = [
        machine
        for machine in db.scalars(query).all()
        if (not sub.gpu_type or machine.gpu_type == sub.gpu_type)
        and machine.gpu_count >= cards_on_machine(sub)
    ]
    if not candidates:
        if pin is not None:
            return [f"the track is pinned to machine #{pin}, which cannot hold "
                    f"{cards_on_machine(sub)}x{sub.gpu_type or 'any GPU'}"]
        return [
            f"no registered machine offers {cards_on_machine(sub)}x{sub.gpu_type or 'any GPU'}"
        ]
    reasons = []
    for machine in candidates:
        reason = machine_blocker(db, sub, machine)
        if reason is not None:
            reasons.append(f"{machine.name}: {reason}")
    return reasons


def group_placement_blockers(db: Session, sub: BaselineSubmission) -> list[str]:
    """The same, for a gang ask placed as a whole node group."""
    shape = _group_shape(sub)
    if isinstance(shape, str):
        return [shape]
    wanted, per_node = shape
    groups = list(_plausible_groups(db, sub, wanted))
    if not groups:
        return [
            f"no node group has exactly {wanted} members of type {sub.gpu_type or 'any'}"
            " — create one on the Resources page"
        ]
    reasons = []
    for group in groups:
        reason = group_reject_reason(db, sub, group, wanted, per_node)
        if reason is not None:
            reasons.append(f"{group.name}: {reason}")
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


def _ran(db: Session, campaign: Campaign, run: Run) -> str:
    """The config hash of what the run ran: its campaign's recipe (or, for an
    entry of flags, the recipe its fields make) with its config and image
    applied, and the files it mounted."""
    candidate = db.get(Candidate, run.candidate_id) if run.candidate_id else None
    config = dict(candidate.config or {}) if candidate is not None else {}
    try:
        return config_hash(run_recipe(campaign, config, run.image or ""), dict(run.files or {}))
    except Exception:
        # The hash is for the record: an engine or a campaign shape the
        # recipe rendering does not know must never cost a measurement.
        logger.exception("could not hash what run %s ran; its measurement has no config hash",
                         run.id)
        return ""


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
            # try_admit in arrival order alongside every campaign's next run.
            return
        # RUNNING
        if sub.job_id:
            self._follow_job(db, sub)
            return
        self._advance_campaign(db, sub)

    def _advance_campaign(self, db: Session, sub: BaselineSubmission) -> None:
        """An entry admitted before jobs, still running on its campaign."""
        campaign = db.get(Campaign, sub.campaign_id) if sub.campaign_id else None
        if campaign is None:
            sub.failure_class = "campaign_missing"
            sub.error = f"campaign {sub.campaign_id} vanished"
            self._conclude(db, sub, BaselineSubmissionStatus.FAILED)
            return
        if sub.abort_requested_at is not None:
            self._enact_abort(db, sub, campaign)
            return
        if self._requeue_unplaceable(db, sub, campaign):
            return
        if campaign.status == CampaignStatus.ACTIVE.value and not self._ever_placed(db, campaign):
            if self._hand_back_if_stranded(db, sub, campaign):
                return
            self._hold_window_open(db, sub, campaign)
        if campaign.status != CampaignStatus.DONE.value:
            self._close_if_finished(db, campaign)
        if campaign.status == CampaignStatus.DONE.value:
            self._harvest(db, sub, campaign)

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
        if is_gang(sub):
            plan = self._find_group(db, sub, blocked, busy)
            if plan is None:
                return False
            group, members = plan
            return self._start(db, sub, members[0], group=group, members=members,
                               blocked=blocked, busy=busy)
        machine = self._find_machine(db, sub, blocked, busy)
        if machine is None:
            return False
        return self._start(db, sub, machine, blocked=blocked, busy=busy)

    # -- machine matching -----------------------------------------------------

    def _find_machine(
        self,
        db: Session,
        sub: BaselineSubmission,
        blocked: set[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> Machine | None:
        """A machine the ask fits on, or None. A machine it could use but that
        is occupied, or held for an older waiter, goes into `busy`."""
        query = (
            select(Machine)
            .where(
                Machine.state != MachineState.AWAY.value,
                Machine.needs_attention.is_(False),
            )
            .order_by(Machine.id)
        )
        # A track pinned to one machine waits for THAT machine. Unpinned, the
        # machines without the weights are ruled out by machine_unusable.
        pin = _pinned_machine_id(db, sub)
        if pin is not None:
            query = query.where(Machine.id == pin)
        track = db.get(BaselineTrack, sub.track_id) if sub.track_id else None
        for machine in db.scalars(query).all():
            if machine_unusable(db, sub, machine, weights_too=False) is not None:
                continue
            missing = weights.blocker(db, track, machine)
            checking = missing == weights.CHECKING
            if missing is not None and not checking:
                # Not here, as far as is known. Asked again once the machine
                # is free and the answer has aged (below), not before: a busy
                # machine decides nothing yet.
                free = machine.id not in blocked and busy_reason(
                    db, machine, cards=cards_on_machine(sub), share=bool(sub.share_machine)
                ) is None
                if free:
                    weights.refresh_if_stale(db, track, machine)
                continue
            if checking or machine.id in blocked or busy_reason(
                db, machine, cards=cards_on_machine(sub), share=bool(sub.share_machine)
            ) is not None:
                if busy is not None:
                    busy.add(machine.id)
                continue
            # Free, and the entry is about to start here: on an answer that is
            # fresh. An older one is asked again first, and the machine waits
            # for this entry while it is.
            if weights.refresh_if_stale(db, track, machine):
                if busy is not None:
                    busy.add(machine.id)
                continue
            return machine
        return None

    def _find_group(
        self,
        db: Session,
        sub: BaselineSubmission,
        blocked: set[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> tuple[MachineGroup, list[Machine]] | None:
        """A whole node group a multi-machine ask fits on, or None.

        The group IS the pin — its member count is the deployment width and its
        rank 0 is the master — so the ask is "a group of exactly this many
        matching, idle, handed-over members", never "N machines somewhere". The
        same gates the scheduler applies when it places the gang are checked
        here, so a submission is only started when its gang can deploy this tick.
        """
        shape = _group_shape(sub)
        if isinstance(shape, str):
            return None
        wanted, per_node = shape
        for group in _plausible_groups(db, sub, wanted):
            members = _group_members(db, group)
            if any(m.id in blocked for m in members) or group_reject_reason(
                db, sub, group, wanted, per_node
            ) is not None:
                # Every member of a group it could use waits for it: a gang
                # takes the whole group, so a single-node run slipping onto a
                # member as it frees would push the gang back forever.
                if busy is not None and not any(
                    machine_unusable(db, sub, m, per_node) for m in members
                ):
                    busy.update(m.id for m in members)
                continue
            track = db.get(BaselineTrack, sub.track_id) if sub.track_id else None
            if [m for m in members if weights.refresh_if_stale(db, track, m)]:
                # About to start on answers that have aged: asked again first.
                if busy is not None:
                    busy.update(m.id for m in members)
                continue
            return group, members
        return None

    # -- start ----------------------------------------------------------------

    def _start(
        self,
        db: Session,
        sub: BaselineSubmission,
        machine: Machine,
        *,
        group: MachineGroup | None = None,
        members: list[Machine] | None = None,
        blocked: set[int] | frozenset[int] = frozenset(),
        busy: set[int] | None = None,
    ) -> bool:
        """Measure the submission's one config with a job on this machine —
        or, for a multi-machine ask, across the whole node group — placed in
        this same turn of the queue. True when it was placed; an entry whose
        config cannot be run fails here, and one the platform would not
        place after all stays queued."""
        pin_names = [member.name for member in members] if members else [machine.name]
        node_group = group.name if group is not None else ""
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
                machine_names=[] if node_group else pin_names,
                node_group=node_group,
                model_path=sub.model_path,
                # On a k8s machine whose nodes do not all hold the weights:
                # only the ones that do.
                node_names=[] if members else weights.node_names(db, track, machine),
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
            # The machine looked free to the Hub and not to the platform: the
            # entry stays in line and tries again on the next pass.
            nested.rollback()
            return False
        nested.commit()
        moment = now()
        sub.job_id = job.id
        sub.campaign_id = None
        sub.machine_name = node_group or machine.name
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
                    sub.id, node_group or machine.name, job.id)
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
        if job.status == JobStatus.DONE.value:
            self._harvest_job(db, sub, job)
        elif sub.abort_requested_at is not None:
            self._conclude(db, sub, BaselineSubmissionStatus.ABORTED)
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
            names = list(job.machine_names or [])
            if job.node_group:
                group = db.scalars(
                    select(MachineGroup).where(MachineGroup.name == job.node_group)).first()
                machines = _group_members(db, group) if group is not None else []
            else:
                machines = list(db.scalars(select(Machine).where(Machine.name.in_(names))).all())
            cards = _cards_per_node(sub) if is_gang(sub) else cards_on_machine(sub)
            reason = next(
                (f"{m.name}: {why}" for m in machines
                 if (why := machine_unusable(db, sub, m, cards)) is not None),
                None,
            )
            if reason is None and (machines or job.node_group) and (
                job.node_group or len(machines) == len(names)
            ):
                return False
            reason = reason or "a pinned machine was removed"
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

    # -- waiting to place -----------------------------------------------------

    def _ever_placed(self, db: Session, campaign: Campaign) -> bool:
        return _ever_placed(db, campaign.id)

    def _hold_window_open(
        self, db: Session, sub: BaselineSubmission, campaign: Campaign
    ) -> None:
        """Keep the whole budget ahead of a run that has not been placed yet.

        The budget is `max_run_minutes` plus setup, and the scheduler only
        starts a run while that much of the window is left — so a window
        counted from `_start` let the run begin only in its first
        SETUP_MARGIN_MINUTES. Anything that delayed placement longer (a dataset
        pin, a tuning campaign that took the machine first, a teardown still
        in progress) stranded the submission until the window shut and it
        failed `never_started` on an idle machine. Counted from placement
        instead: until the first run exists, the window slides with the clock.
        """
        end = now() + timedelta(minutes=sub.max_run_minutes + SETUP_MARGIN_MINUTES)
        extend_managed_campaign(db, campaign, plugin=PLUGIN, until=end)

    def _hand_back_if_stranded(
        self, db: Session, sub: BaselineSubmission, campaign: Campaign
    ) -> bool:
        """Back to the queue when the pinned machine stopped being usable before
        the run was placed — drained, away, quarantined, removed.
        Waiting on it would hold the submission RUNNING with nothing to show,
        while the queue can place it elsewhere or say what it is waiting for."""
        names = campaign.machine_names or []
        machines = db.scalars(select(Machine).where(Machine.name.in_(names))).all()
        cards = _cards_per_node(sub) if is_gang(sub) else cards_on_machine(sub)
        reason = next(
            (
                f"{m.name}: {why}"
                for m in machines
                if (why := machine_unusable(db, sub, m, cards)) is not None
            ),
            None,
        )
        if reason is None and len(machines) == len(names):
            return False
        reason = reason or "a pinned machine was removed"
        stop_managed_campaign(db, campaign, plugin=PLUGIN, reason="requeued")
        record_event(
            db,
            "baseline_submission_requeued",
            plugin="hub",
            campaign_id=campaign.id,
            payload={"submission": sub.id, "machine": sub.machine_name, "reason": reason},
        )
        logger.info("baseline submission %d back to the queue: %s", sub.id, reason)
        sub.status = BaselineSubmissionStatus.QUEUED.value
        sub.campaign_id = None
        sub.machine_name = ""
        sub.started_at = None
        return True

    def _requeue_unplaceable(
        self, db: Session, sub: BaselineSubmission, campaign: Campaign
    ) -> bool:
        """Back to the queue, once, when the run could not be placed on the
        nodes the entry was limited to. Those came from where the weights were
        last seen, and weights move: the answer is dropped, so the entry
        starts again on a fresh one — elsewhere, on other nodes, or with the
        reason it cannot. The campaign would otherwise try the same nodes
        again until it gave up."""
        if (sub.placement_retries or 0) >= _PLACEMENT_RETRIES or not sub.track_id:
            return False
        run = db.scalars(
            select(Run)
            .where(Run.campaign_id == campaign.id, Run.failure_class == "unplaceable")
            .limit(1)
        ).first()
        if run is None:
            return False
        track = db.get(BaselineTrack, sub.track_id)
        if track is not None:
            weights.forget(db, track)
        stop_managed_campaign(db, campaign, plugin=PLUGIN, reason="requeued")
        record_event(
            db,
            "baseline_submission_requeued",
            plugin="hub",
            campaign_id=campaign.id,
            payload={"submission": sub.id, "machine": sub.machine_name,
                     "reason": f"run {run.id} could not be placed: {(run.error or '')[:300]}"},
        )
        logger.info("baseline submission %d back to the queue: run %d was unplaceable",
                    sub.id, run.id)
        sub.placement_retries = (sub.placement_retries or 0) + 1
        sub.status = BaselineSubmissionStatus.QUEUED.value
        sub.campaign_id = None
        sub.machine_name = ""
        sub.started_at = None
        return True

    # -- finish ---------------------------------------------------------------

    def _close_if_finished(self, db: Session, campaign: Campaign) -> None:
        """Close the submission's campaign when its work is over — decided
        HERE because the supervisor's own finish check sits behind "could
        another run still fit the window", which is unreachable exactly when
        the one run ends late in the submission's tight budget window (found
        live: a 42-minute sweep left 116 minutes of a 150-minute-run window,
        and the finished campaign sat ACTIVE until the window shut).

        Two ways to be over, both requiring nothing live:
        - nothing pending: the config ran (or was given up — a retry re-queues
          the candidate to VALID in the same transaction as the run failing,
          so exhausted-and-idle is never a transient state). The hub campaign
          stages no confirmations or verification, so this is terminal.
        - past the window: the backstop for a campaign that never got to run
          at all (machine drained away, planner produced nothing).
        """
        if self._live_runs(db, campaign):
            return
        # Not planned yet: the machine queue admits a submission after this
        # tick's planning, so its one candidate appears next tick. A campaign
        # the planner has never touched has not finished — it has not begun.
        if db.scalars(
            select(Candidate.id).where(Candidate.campaign_id == campaign.id).limit(1)
        ).first() is None:
            return
        pending = db.scalars(
            select(Candidate)
            .where(
                Candidate.campaign_id == campaign.id,
                Candidate.status.in_(
                    [CandidateStatus.PENDING.value, CandidateStatus.VALID.value]
                ),
            )
            .limit(1)
        ).first()
        if pending is not None:
            end = as_utc(campaign.window_end)
            past_window = end is not None and now() >= end + timedelta(
                minutes=_FINISHED_MARGIN_MINUTES
            )
            if not past_window:
                return
        stop_managed_campaign(db, campaign, plugin=PLUGIN)

    def _live_runs(self, db: Session, campaign: Campaign) -> list[Run]:
        return list(
            db.scalars(
                select(Run).where(
                    Run.campaign_id == campaign.id,
                    Run.status.not_in(list(_TERMINAL_RUN)),
                )
            ).all()
        )

    def _harvest(self, db: Session, sub: BaselineSubmission, campaign: Campaign) -> None:
        best = self._best_result(db, campaign, sub.objective or {})
        if best is None:
            self._fail_from_campaign(db, sub, campaign)
            return
        result, run = best
        self._measure(
            db, sub, result, run, campaign_id=campaign.id, job_id=None,
            # The campaign's pin when it has one; otherwise whatever dataset
            # the benchmark itself reported, so replay results stay comparable
            # even without a pinning profile.
            dataset_build_id=campaign.dataset_build_id
            or (pinning.dataset_of(result.metrics or {}) or ("", ""))[0],
            ran=_ran(db, campaign, run),
        )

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
            source=dict(sub.source or {}),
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
            objective_value=summary.objective_value,
            # The gate is the benchmark's own verdict: its redlines live in its
            # metric_configs, not in anything the submission declared. A
            # not-passed measurement stays a measurement — shown, never ranked.
            feasible=bool(result.passed) and summary.feasible,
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

    def _best_result(
        self, db: Session, campaign: Campaign, objective: dict
    ) -> tuple[Result, Run] | None:
        """The campaign's best llmbench result as (result, its run), or None.

        Screen-stage only, read from the candidate's kind — never from metric
        names, which screen and verify stages can share. Best = passed first
        (the benchmark's own verdict), then the objective; a result with no
        objective value still counts by the benchmark's own score, so a
        functionality-only benchmark measures.

        A run the benchmark COMPLETED and failed on its own redlines counts
        too: that verdict is a measurement (shown unranked on the board with
        the exact breaches), not an infrastructure failure. Only a benchmark
        that never finished — raw status other than "done" on a failed run —
        is excluded, and the submission fails with the run's error instead.
        """
        rows = db.execute(
            select(Result, Run)
            .join(Run, Result.run_id == Run.id)
            .join(Candidate, Run.candidate_id == Candidate.id)
            .where(
                Run.campaign_id == campaign.id,
                Run.status.in_([RunStatus.SUCCEEDED.value, RunStatus.FAILED.value]),
                Result.source == "llmbench",
                Candidate.kind != CandidateKind.VERIFICATION.value,
            )
        ).all()
        best: tuple[tuple, Result, Run] | None = None
        for result, run in rows:
            if (
                run.status == RunStatus.FAILED.value
                and (result.raw or {}).get("status") != "done"
            ):
                continue
            summary = summary_of(result, objective)
            value = summary.objective_value
            if value is None:
                value = result.score
            if value is None:
                # Nothing rankable, but a completed benchmark is still a
                # measurement — order it after every scored result.
                key = (not result.passed, not summary.feasible, 1, 0.0)
            else:
                key = (not result.passed, not summary.feasible, 0, *sort_key(value, objective))
            if best is None or key < best[0]:
                best = (key, result, run)
        if best is None:
            return None
        return best[1], best[2]

    def _fail_from_campaign(
        self, db: Session, sub: BaselineSubmission, campaign: Campaign
    ) -> None:
        last_run = db.scalars(
            select(Run)
            .where(Run.campaign_id == campaign.id)
            .order_by(Run.id.desc())
            .limit(1)
        ).first()
        if last_run is not None:
            sub.failure_class = last_run.failure_class or "no_measurement"
            sub.error = last_run.error or "the run finished without a benchmark result"
        else:
            candidate = db.scalars(
                select(Candidate).where(Candidate.campaign_id == campaign.id).limit(1)
            ).first()
            if candidate is not None and candidate.validation_error:
                sub.failure_class = "invalid_config"
                sub.error = candidate.validation_error
            else:
                sub.failure_class = "never_started"
                sub.error = "no run was ever placed inside the submission's window"
        self._conclude(db, sub, BaselineSubmissionStatus.FAILED)
        logger.warning(
            "baseline submission %d failed: %s (%s)", sub.id, sub.failure_class, sub.error
        )

    # -- abort ----------------------------------------------------------------

    def _enact_abort(self, db: Session, sub: BaselineSubmission, campaign: Campaign) -> None:
        """Stop the campaign: its window shuts now, the platform ends what is
        live (later this same tick), and once nothing is, conclude. The API
        never touches machines — the worker owns every teardown."""
        if not stop_managed_campaign(db, campaign, plugin=PLUGIN, reason="aborted"):
            return  # still winding down; next tick concludes
        self._conclude(db, sub, BaselineSubmissionStatus.ABORTED)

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
