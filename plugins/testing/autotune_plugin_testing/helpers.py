"""Helpers the platform's own tests define, copied for the plugin's tests:
fake dataset profiles, a fake driver and an evaluator that always passes."""

from app.control.launch.base import (
    DeploymentDriver,
    DeploymentHandle,
    DeploymentState,
    LaunchSpec,
)
from app.datasets.profiles import BuildInFlight, DatasetBuild
from app.evaluation.base import EvalOutcome, EvalStatus, Evaluator

PROFILE = "prod-traffic-sample"


BUILD_A = {
    "build_id": "20260805T091004Z",
    "sha256": "db33e780d801471cdf5919570f21d692c57dd2f0485baac353b5330a7fa4be9f",
    "records": 779,
    "built_at": "2026-08-05T09:10:45Z",
    "window_start": "2026-08-04T09:00:00Z",
    "window_end": "2026-08-05T09:00:00Z",
}


BUILD_B = {**BUILD_A, "build_id": "20260806T091004Z", "sha256": "aa11" * 16, "records": 812}


class FakeProfiles:
    """The dataset-profile half of LLMBench, with a build that takes a tick."""

    def __init__(self, current=None, ticks_to_build=1, build_status="ready", build=None):
        self._current = current
        self.ticks_to_build = ticks_to_build
        self.build_status = build_status
        self._build = build or BUILD_A
        self.triggered = 0
        self.in_flight = False   # make trigger_build answer 409
        self.rows_seen: list[int] = []

    def find(self, name):
        return {"id": 2, "name": name, "current": self._current} if name == PROFILE else None

    def current(self, profile):
        return DatasetBuild.from_api((profile or {}).get("current") or {})

    def trigger_build(self, profile_id):
        if self.in_flight:
            raise BuildInFlight("already building")
        self.triggered += 1
        return 42

    def latest_build_row(self, profile_id):
        return 99

    def build(self, row):
        self.rows_seen.append(row)
        self.ticks_to_build -= 1
        if self.ticks_to_build > 0:
            return {"status": "running", "progress": "slice 3/24"}
        if self.build_status != "ready":
            return {"status": self.build_status, "error": "too few records collected"}
        # A published build also flips what the profile now serves.
        self._current = self._build
        return {"status": "ready", **self._build}


class FakeDriver(DeploymentDriver):
    name = "fake"

    def __init__(self, crash: bool = False, instant_ready: bool = False):
        self.crash = crash
        self.instant_ready = instant_ready
        self.exit_code: int | None = None
        self.oom_killed = False
        self.launched: list[str] = []
        self.torn_down: list[str] = []
        # A torn-down container is gone: attach stops finding it and state
        # reports GONE, so the teardown-confirmation janitor can see cleanup
        # complete (and _finish's fast path release the machine at once).
        self._gone: set[str] = set()
        self.cleared: list[str] = []
        self.restored: list[str] = []
        self._ready: set[str] = set()

    def launch(self, spec: LaunchSpec):
        self._gone.discard(spec.container_name)
        self.launched.append(spec.container_name)
        handle = DeploymentHandle(
            driver=self.name,
            container_name=spec.container_name,
            machine=spec.machine,
            endpoint_url=spec.endpoint_url,
        )
        return handle, f"fake-launch {spec.container_name}"

    def state(self, handle: DeploymentHandle) -> DeploymentState:
        if handle.container_name in self._gone:
            return DeploymentState.GONE
        if self.crash:
            return DeploymentState.CRASHED
        if self.instant_ready or handle.container_name in self._ready:
            return DeploymentState.READY
        self._ready.add(handle.container_name)  # ready on second poll
        return DeploymentState.STARTING

    def logs(self, handle: DeploymentHandle, tail: int = 200) -> str:
        return "torch.cuda.OutOfMemoryError: CUDA out of memory" if self.crash else ""

    def teardown(self, handle: DeploymentHandle) -> None:
        self.torn_down.append(handle.container_name)
        self._gone.add(handle.container_name)

    def attach(self, spec: LaunchSpec):
        if spec.container_name not in self.launched or spec.container_name in self._gone:
            return None
        return DeploymentHandle(
            driver=self.name,
            container_name=spec.container_name,
            machine=spec.machine,
            endpoint_url=spec.endpoint_url,
        )

    def exit_info(self, handle: DeploymentHandle):
        return (self.exit_code, self.oom_killed)

    def capture_baseline(self, machine) -> dict:
        return {"services": [{"container": "prod-svc", "endpoint_url": "http://x:8050"}]}

    def clear_baseline(self, machine, baseline) -> list[str]:
        self.cleared.append(machine.name)
        return ["prod-svc"]

    def restore_baseline(self, machine, baseline) -> list[str]:
        self.restored.append(machine.name)
        return ["prod-svc"]

    def verify_baseline(self, machine, baseline) -> list[dict]:
        return [{"port": "8050", "ok": True, "detail": "matches capture"}]


class PassEvaluator(Evaluator):
    name = "fake-eval"

    def __init__(self, polls_until_done: int = 0):
        self.polls_until_done = polls_until_done
        self._polls = 0

    def start(self, endpoint_url, served_model_name, context) -> str:
        return "ref-1"

    def poll(self, external_ref) -> EvalOutcome:
        self._polls += 1
        if self._polls <= self.polls_until_done:
            return EvalOutcome(status=EvalStatus.RUNNING)
        return EvalOutcome(status=EvalStatus.PASSED, metrics={"score_total": 123.0})


def create_track_consumer_tables(bind) -> None:
    """Run the enabled consumers' public test fixtures when Hub exercises real hooks."""
    from importlib import import_module
    from importlib.metadata import entry_points

    from app.plugins import ENTRY_POINT_GROUP, enabled

    for plugin in enabled():
        if plugin.track_impact is not None:
            entry, = entry_points(group=ENTRY_POINT_GROUP, name=plugin.name)
            package = entry.module.split(".")[0]
            import_module(f"{package}.public").create_tables(bind)
