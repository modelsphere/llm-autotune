"""Why a run died, in substrate-neutral terms.

These rules used to live in the ssh+docker driver, which made the orchestrator
import a *concrete* driver to interpret failures — the one place it reached
past the DeploymentDriver interface. A k8s driver would then have had its
container deaths classified by rules named after docker.

The two predicates matter more than the classifier. Everything downstream —
whether to retry, whether a search should learn from it — turns on one
question: did the CONFIGURATION fail, or did the infrastructure?
"""

import re

from app.control.launch.base import WaitingFor

# The machine, the network or the registry misbehaved. A config is only ever
# condemned by its own behaviour, never by flaky infrastructure, so these are
# retried on a fresh placement and kept out of a search's model.
INFRASTRUCTURE_FAILURES = frozenset(
    {
        "ssh_timeout",
        "image_missing",
        "image_pull",
        "gone",
        "orphaned",
        "killed_externally",
        # A serving engine's pod was replaced (deleted, evicted, preempted):
        # the process did not die of its config, the cluster moved it.
        "engine_replaced",
        # Another service grabbed the port between placement and launch. The
        # config is blameless, and the next attempt gets a fresh port.
        "port_conflict",
        # A card the scheduler picked was still physically busy at launch — a
        # previous run's container had not finished dying. The config is
        # blameless; the next attempt (once the janitor confirms the card free)
        # gets clean hardware instead of a spurious model-load crash.
        "gpu_busy",
        # k8s placement problems: the scheduler put the pod where the model's
        # hostPath is not present (mount_failed), no node fit it (unschedulable),
        # or the sandbox could not be created. The parameters are blameless —
        # the next attempt (with a corrected nodeSelector, or as the cluster
        # frees a fitting node) can succeed. Bounded by MAX_ATTEMPTS_PER_CANDIDATE.
        "mount_failed",
        "unschedulable",
        "sandbox_failed",
        # A pod no node could EVER take: a node selector that matches nothing,
        # or more cards than the biggest matched node has. Blameless like its
        # siblings — the machine is misdescribed, not the config — but unlike
        # "unschedulable" it will not come true by waiting, so it fails the run
        # at once instead of queueing.
        "unplaceable",
        # The cluster cannot install the engine chart at all (its repository
        # refused or unreachable, a release someone else owns): every config
        # would fail the same way, so none is to blame.
        "cluster_setup",
    }
)

# Not failures at all: the substrate has not placed the run YET. A queued pod
# schedules the moment a node frees the cards it asked for — which happens
# routinely between our own rounds and whenever production holds the cluster —
# so this reads as "still coming up" and never ends a run. Leasing a k8s pool
# buys the right to ASK for a schedule, not a guarantee of one, and waiting is
# what asking looks like. The outer bound is the machine's lease, not a timer:
# when the lease ends the run is drained like any other.
# A pod no node matches: the same "not placed yet" from the scheduler's point
# of view, but it does NOT clear on its own — a pool label that moved, a
# product label nothing carries. Still transient (a label can come back, and
# failing a run needs proof), but it must not be shown as a queue for cards:
# that sent a reader looking at a busy cluster instead of at the labels.
NO_MATCHING_NODE = "no_matching_node"

TRANSIENT_PLACEMENT_FAILURES = frozenset({"unschedulable", NO_MATCHING_NODE})

# What each transient placement is shown as waiting for.
_WAITING_KINDS = {
    "unschedulable": WaitingFor.CARDS,
    NO_MATCHING_NODE: WaitingFor.PLACEMENT,
}


def waiting_kind_for(failure_class: str) -> str:
    """A WaitingFor value for a transient placement class: cards that are busy,
    or no node that matches at all. Anything else reads as cards, which is what
    a queued run meant before the two were told apart."""
    return _WAITING_KINDS.get(failure_class, WaitingFor.CARDS)

# Not a failure either, and not the substrate's doing: WE withdrew the run.
# A paused campaign gives its unplaced runs back so they stop competing for
# cards, and a withdrawn run must not count against a candidate's retry budget
# — nothing was learned and nothing went wrong.
RELEASED = "released"

# The configuration itself is at fault: these reproduce if you run the same
# parameters again, which makes them genuine observations — an optimizer
# should learn to avoid the region rather than treat the point as missing.
CONFIG_FAILURES = frozenset(
    {
        "oom",
        "bad_config",
        "benchmark_not_passed",
        "ready_timeout",
        "nccl",
        "segfault",
        "model_load",
        # A serving engine's process exited and its substrate restarted it.
        "engine_crashed",
    }
)

# Deliberately in NEITHER set:
#   supervisor_error   our own bug — says nothing about the config, but is not
#                      transient either, so retrying just burns the night.
#   health_check       the service came up and then answered wrongly; usually
#                      the config, but observed often enough for unrelated
#                      reasons (a wedged tokenizer worker) that condemning the
#                      parameters would be guessing.
#   bench_preflight    the benchmark platform rejected the request or endpoint.
#   submission_unknown LLMBench may have accepted it. Check before retrying.
#   terminated         a clean SIGTERM: a stop, a window cutoff, a redeploy.
#   released           we took the run back (pause); see RELEASED above.
#   unknown            by definition unclassified.


def classify_failure(log_text: str) -> str:
    """Cheap keyword-based failure classification. An LLM triage pass can
    replace/extend this later — the interface is just log text in, class out."""
    lowered = log_text.lower()
    rules: list[tuple[str, tuple[str, ...]]] = [
        # First: an engine refuses its arguments before it does anything else,
        # so a log that says so failed for that reason, whatever else it
        # mentions (its own args dump names nccl options, for one).
        (
            "bad_config",
            (
                "unrecognized arguments",
                "invalid argument",
                "error: argument",
                # The engine chart's render guards, and our own recipe checks.
                "the chart refuses",
            ),
        ),
        ("cluster_setup", ("cluster setup:",)),
        ("oom", ("cuda out of memory", "outofmemoryerror", "out of memory")),
        # NCCL's own error spellings, not the word: a startup banner or an
        # args dump (`enable_nccl_nvls=False`) mentions it on every launch.
        (
            "nccl",
            (
                "nccl error", "ncclsystemerror", "ncclinternalerror", "ncclunhandledcudaerror",
                "ncclinvalidusage", "ncclremoteerror", "nccl failure", "nccl timeout",
                "nccl watchdog", "communicator was aborted", "nccl communicator",
            ),
        ),
        # Before port_conflict: the GPU-busy message is worded to avoid the
        # "already in use" needle so the two never cross-classify.
        ("gpu_busy", ("gpu busy on", "gpus busy on")),
        # k8s's wording for a NodePort another Service holds.
        (
            "port_conflict",
            ("address already in use", "already in use on", "provided port is already allocated"),
        ),
        (
            "image_missing",
            (
                "unable to find image",
                "failed to resolve reference",
                "pull access denied",
                "manifest unknown",
            ),
        ),
        ("model_load", ("no such file", "not a valid model", "safetensors")),
        ("ssh_timeout", ("timed out after",)),
        ("image_pull", ("image_pull:", "pulling from", "manifest for", "denied")),
    ]
    for failure_class, needles in rules:
        if any(needle in lowered for needle in needles):
            return failure_class
    return "unknown"


# The last line of a Python traceback: `SomeError: message`.
_EXCEPTION_LINE = re.compile(r"^\s*((?:[A-Za-z_][\w.]*\.)?[A-Z]\w*(?:Error|Exception)): (\S.*)$")
# An argparse refusal, which exits with status 2 and no traceback:
# `vllm: error: unrecognized arguments: --tool-call-parser qwen3-coder`.
_ARGPARSE_LINE = re.compile(r"^\s*([\w.\-/]+): error: (\S.*)$")
# What a process reports when ANOTHER one died: a pipeline or tensor-parallel
# peer losing the rank that failed. Never the cause when the cause is there.
_ECHOES = (
    "connection closed by peer",
    "connection reset by peer",
    "broken pipe",
    "store unavailable",
    "remote worker crash",
)


def first_exception(log_text: str) -> str:
    """The exception that explains a crash, as `SomeError: message`: the
    first one the log raises that is not another process reporting a peer
    gone. Under a multi-pod group the pod that failed first logs the cause and
    the rest only lose it. An engine refusing its arguments raises nothing; its
    `<prog>: error: <message>` line is the cause then, kept as it is. "" when
    the log raises nothing."""
    echo = ""
    for line in log_text.splitlines():
        refused = _ARGPARSE_LINE.match(line)
        if refused:
            return f"{refused.group(1)}: error: {refused.group(2)}".strip()[:300]
        found = _EXCEPTION_LINE.match(line)
        if not found:
            continue
        text = f"{found.group(1)}: {found.group(2)}".strip()
        if any(e in text.lower() for e in _ECHOES):
            echo = echo or text
            continue
        return text[:300]
    return echo[:300]


def restart_kind(before: str, now: str) -> str:
    """How a serving engine came back, from two incarnations (`uid:restarts`
    per pod, see DeploymentDriver.incarnation): "crashed" when a pod it was
    serving from is still there with more restarts (the process exited and
    was restarted in place), else "replaced" (a different pod)."""

    def parse(text: str) -> dict[str, int]:
        out = {}
        for part in filter(None, text.split(",")):
            uid, _, count = part.rpartition(":")
            out[uid] = int(count) if count.isdigit() else 0
        return out

    was, is_ = parse(before), parse(now)
    if any(uid in is_ and is_[uid] > count for uid, count in was.items()):
        return "crashed"
    return "replaced"


def classify_exit(exit_code: int | None, oom_killed: bool) -> str | None:
    """Classify from container exit status when the logs said nothing."""
    if oom_killed:
        return "oom"  # host/cgroup OOM-killer
    if exit_code == 137:
        return "killed_externally"  # SIGKILL: docker kill, a human, or the OOM reaper
    if exit_code == 143:
        return "terminated"  # SIGTERM
    if exit_code == 139:
        return "segfault"
    return None


def is_infrastructure(failure_class: str) -> bool:
    """Retry this elsewhere; do not hold it against the configuration."""
    return failure_class in INFRASTRUCTURE_FAILURES


def is_transient_placement(failure_class: str) -> bool:
    """Still queueing, not yet wedged. Keep waiting rather than failing the run."""
    return failure_class in TRANSIENT_PLACEMENT_FAILURES


def is_config_induced(failure_class: str) -> bool:
    """A verdict on the parameters. Feed it back as an infeasible point rather
    than dropping it — a config that OOMs is information, and a searcher that
    never hears about it will propose the same region again."""
    return failure_class in CONFIG_FAILURES
