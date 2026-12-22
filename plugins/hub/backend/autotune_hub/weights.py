"""Where a track's weights are, and keeping entries to those places.

Weights are copied onto machines by hand, and a machine of the right card type
is not a machine that holds the model. So every open track has its weights
path checked on each machine of its card type (the driver's
`model_presence`: `test -e` over ssh, one probe pod per node on k8s), and an
entry is placed only where the weights are — on a k8s machine, only on the
nodes that hold them (the campaign's `node_names`).

The checks run in the worker, off the tick, a few at a time, whenever a machine
has no answer for the track's current path. Until it has one it takes no entry
of the track ("checking whether the weights are here"); an answer of "could
not tell" does not keep entries off it — the launch finds out.

Weights are copied and deleted by hand, so an answer ages. It is forgotten,
and so asked again, at the moments it is about to decide something:

- when an entry is submitted, or its preflight is run, and the answer is more
  than a couple of minutes old (RECENT);
- when a queued entry is about to start on a free machine and the answer is
  older than FRESH_FOR — each entry of a queue, as its turn comes;
- when a run could not be placed on the nodes the answer limited it to;
- every few hours for a track with entries waiting.

A node also says how many of the cards a run asks for it offers (`cards`,
k8s): a node that holds the weights and none of those cards is no place to
run, and is left out like one without the weights.
"""

from __future__ import annotations

import logging
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from app.plugin_api import (
    Machine,
    MachineInfo,
    MachineState,
    as_utc,
    get_driver,
    now,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from autotune_hub.models import (
    BaselineSubmission,
    BaselineSubmissionStatus,
    BaselineTrack,
    BaselineTrackStatus,
    TrackWeights,
)

logger = logging.getLogger(__name__)

# A track with entries waiting has its answers refreshed this often: weights
# get deleted to make room. The old answer stands while the new one comes in.
RECHECK_AFTER = timedelta(hours=6)
# An answer older than this does not start an entry: it is asked again first.
FRESH_FOR = timedelta(minutes=10)
# An answer this young is not asked again by a submission or a preflight.
RECENT = timedelta(minutes=2)
_PARALLEL = 4

CHECKING = "checking whether the weights are here"


def summarize(nodes: list[dict[str, Any]]) -> bool | None:
    """On the machine at all: True when any node holds the weights, False
    when every node answered and none does, None when it could not be told."""
    answers = [n.get("present") for n in nodes]
    if any(a is True for a in answers):
        return True
    if answers and all(a is False for a in answers):
        return False
    return None


def probe(info: MachineInfo, driver: str, cluster_id: int | None, image: str,
          model_path: str) -> list[dict[str, Any]]:
    """The driver's answer for one machine. Runs in a thread; never raises."""
    try:
        return get_driver(driver or "ssh_docker", cluster_id).model_presence(
            info, image=image, model_path=model_path)
    except Exception as exc:  # noqa: BLE001 — an answer, never a crash
        return [{"node": info.name, "present": None, "detail": f"check failed: {exc}"[:300]}]


def image_of(track: BaselineTrack) -> str:
    """The image a k8s probe mounts the weights with; empty lets Core's
    K8sDriver fall back to the cluster's `weights_probe_image`."""
    for entry in track.images or []:
        image = str(entry.get("image") or "").strip()
        if image:
            return image
    return ""


def machines_for(db: Session, track: BaselineTrack, *, away: bool = False) -> list[Machine]:
    """The machines of the track's card type; `away` ones too when asked (the
    page lists them; the worker does not probe a machine it does not hold)."""
    query = select(Machine).where(Machine.gpu_type == track.gpu_type).order_by(Machine.id)
    if not away:
        query = query.where(Machine.state != MachineState.AWAY.value)
    return list(db.scalars(query).all())


# -- what placement reads --------------------------------------------------------------


@dataclass
class Verdict:
    # "present" | "absent" | "unknown" | "checking" | "nocards" (the weights
    # are only on nodes that offer none of the cards a run asks for)
    state: str
    nodes: list[str] = field(default_factory=list)  # nodes a run may use (k8s)
    narrow: bool = False  # some of the machine's nodes are not among them
    detail: str = ""


def row_of(db: Session, track: BaselineTrack, machine: Machine) -> TrackWeights | None:
    """The stored answer for the track's current path on this machine."""
    row = db.scalars(
        select(TrackWeights).where(
            TrackWeights.track_id == track.id, TrackWeights.machine_id == machine.id
        )
    ).first()
    return row if _current(row, track, machine) else None


def _current(row: TrackWeights | None, track: BaselineTrack, machine: Machine) -> bool:
    return (row is not None and row.model_path == track.model_path
            and row.node_selector == (machine.node_selector or ""))


def _no_cards(node: dict[str, Any]) -> bool:
    """The node said it offers none of the cards a run asks for. Not said
    (an older answer, a machine that is one box) is not none."""
    return node.get("cards") == 0


def verdict(db: Session, track: BaselineTrack, machine: Machine) -> Verdict:
    row = row_of(db, track, machine)
    if row is None:
        return Verdict("checking")
    nodes = list(row.nodes or [])
    holding = [str(n.get("node")) for n in nodes if n.get("present") is True]
    if row.present is True:
        usable = [
            str(n.get("node")) for n in nodes if n.get("present") is True and not _no_cards(n)
        ]
        if not usable:
            return Verdict(
                "nocards",
                detail=f"the weights are only on {', '.join(holding)}, which offers none of "
                       "the cards a run asks for",
            )
        narrow = len(usable) < len(nodes)
        return Verdict("present", usable, narrow)
    if row.present is False:
        detail = next((str(n.get("detail") or "") for n in nodes if n.get("detail")), "")
        return Verdict("absent", detail=detail or f"{track.model_path} is not there")
    return Verdict("unknown")


def blocker(db: Session, track: BaselineTrack | None, machine: Machine) -> str | None:
    """Why this machine cannot take the track's entries, as far as weights go."""
    if track is None or not track.model_path:
        return None
    found = verdict(db, track, machine)
    if found.state == "checking":
        return CHECKING
    if found.state == "absent":
        return f"the weights are not here ({found.detail})"
    if found.state == "nocards":
        return found.detail
    return None


# -- asking again ------------------------------------------------------------------------


def forget(db: Session, track: BaselineTrack, machine: Machine | None = None,
           *, older_than: timedelta | None = None) -> int:
    """Drop what is known about where the track's weights are — on one machine
    or on all — so the worker asks again within a tick or two and entries wait
    for the answer. With `older_than`, only answers that old. Returns how many
    were dropped."""
    query = select(TrackWeights).where(TrackWeights.track_id == track.id)
    if machine is not None:
        query = query.where(TrackWeights.machine_id == machine.id)
    dropped = 0
    for row in db.scalars(query).all():
        if older_than is not None and now() - as_utc(row.checked_at) <= older_than:
            continue
        db.delete(row)
        dropped += 1
    if dropped:
        db.flush()
    return dropped


def refresh_if_stale(db: Session, track: BaselineTrack | None, machine: Machine) -> bool:
    """Before an entry starts here: an answer older than FRESH_FOR is dropped
    and asked again. True when it was, and the entry waits for the new one."""
    if track is None or not track.model_path:
        return False
    return forget(db, track, machine, older_than=FRESH_FOR) > 0


def node_names(db: Session, track: BaselineTrack | None, machine: Machine) -> list[str]:
    """The nodes a run of the track may use on this machine: those holding the
    weights (and offering cards) when only some do, else all of them (an
    empty list)."""
    if track is None or (machine.driver or "") != "k8s":
        return []
    found = verdict(db, track, machine)
    return found.nodes if found.state == "present" and found.narrow else []


# -- the checks, in the worker -----------------------------------------------------------


def record(db: Session, track_id: int, machine_id: int, model_path: str,
           nodes: list[dict[str, Any]], *, node_selector: str) -> TrackWeights:
    row = db.scalars(
        select(TrackWeights).where(
            TrackWeights.track_id == track_id, TrackWeights.machine_id == machine_id
        )
    ).first()
    if row is None:
        row = TrackWeights(track_id=track_id, machine_id=machine_id)
        db.add(row)
    row.node_selector = node_selector
    row.model_path = model_path
    row.nodes = nodes
    row.present = summarize(nodes)
    row.checked_at = now()
    return row


class WeightsChecker:
    """The worker's checks in flight, keyed by (track, machine, path)."""

    def __init__(self) -> None:
        self.pool = ThreadPoolExecutor(max_workers=_PARALLEL, thread_name_prefix="hub-weights")
        self.inflight: dict[tuple[int, int, str, str], Future] = {}

    def collect(self, db: Session) -> None:
        for key, future in list(self.inflight.items()):
            if not future.done():
                continue
            del self.inflight[key]
            track_id, machine_id, path, selector = key
            track = db.get(BaselineTrack, track_id)
            machine = db.get(Machine, machine_id)
            if track is None or machine is None or (machine.node_selector or "") != selector:
                continue
            if track.model_path != path:
                continue  # moved while it was being checked; a new check follows
            nodes = future.result()
            record(db, track_id, machine_id, path, nodes, node_selector=selector)
            logger.info("weights of track %s on machine %d: %s", track.slug, machine_id,
                        summarize(nodes))

    def wanted(self, db: Session) -> list[tuple[BaselineTrack, Machine]]:
        tracks = db.scalars(
            select(BaselineTrack).where(BaselineTrack.status == BaselineTrackStatus.OPEN.value)
        ).all()
        waiting = set(db.scalars(
            select(BaselineSubmission.track_id).where(
                BaselineSubmission.status == BaselineSubmissionStatus.QUEUED.value
            )
        ).all())
        rows = {
            (r.track_id, r.machine_id): r for r in db.scalars(select(TrackWeights)).all()
        }
        out = []
        for track in tracks:
            if not track.model_path:
                continue
            for machine in machines_for(db, track):
                row = rows.get((track.id, machine.id))
                fresh = _current(row, track, machine)
                stale = fresh and track.id in waiting and (
                    now() - as_utc(row.checked_at) > RECHECK_AFTER
                )
                if not fresh or stale:
                    out.append((track, machine))
        return out

    def start(self, db: Session) -> None:
        for track, machine in self.wanted(db):
            key = (track.id, machine.id, track.model_path, machine.node_selector or "")
            if key in self.inflight:
                continue
            self.inflight[key] = self.pool.submit(
                probe, MachineInfo.of(machine), machine.driver or "", machine.cluster_id,
                image_of(track), track.model_path,
            )


def checker_of(supervisor) -> WeightsChecker:
    checker = getattr(supervisor, "_hub_weights", None)
    if checker is None:
        checker = WeightsChecker()
        supervisor._hub_weights = checker
    return checker


def check_weights(supervisor, session: Session) -> None:
    """Tick step: write the answers that came in, and start the checks due."""
    checker = checker_of(supervisor)
    checker.collect(session)
    checker.start(session)
