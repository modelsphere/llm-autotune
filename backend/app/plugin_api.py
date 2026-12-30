"""Everything a plugin may import from the platform, and nothing else.

A plugin that imports only from here keeps working across releases with the
same PLUGIN_API_VERSION: a name in this module is changed or removed only
with a new major version, announced under "Plugin API" in the CHANGELOG.
Everything else in `app` is private to the platform and can change in any
release; a plugin that reaches into it is on its own (ruff's `banned-api`
enforces the boundary in the plugin's repository; docs/plugins.md shows how).

Three rules come with it (docs/plugins.md, "What a plugin may touch"):

- The platform's tables are read-only to a plugin. It reads runs, results,
  jobs and machines freely, and changes them only through the services here:
  what it needs measured is a job (`create_job`), and what it wants on the
  record goes through `record_event`.
- A plugin's own tables live on its own metadata and migrations, and point
  at the platform's only by primary key.
- A plugin that builds on another names it in `Plugin.requires`, and may then
  import that plugin's modules.

Names are added here when a plugin needs them, not ahead of time: each one
is something the platform can no longer change freely.
"""

from app.agent.loader import RunBundle, load_run
from app.agent.overlay import RunOverlay
from app.agent.parts import benchmark_part, launch_part, results_part
from app.api.v1 import ApiError
from app.api.v1.jobs import out as job_out
from app.control import pools as _pools
from app.control.engine_command import baseline_engine_args, parse_launch_command
from app.control.engines.base import MODEL_MOUNT
from app.control.engines.flags import (
    catalog_payload,
    known_flags,
    negated_flag,
    normalize_args,
    render_flag,
)
from app.control.launch import DeploymentHandle, MachineInfo, get_driver, preflight
from app.control.launch.base import LaunchSpec
from app.control.launch_config import LaunchConfig
from app.control.orchestrator.jobs import JobRefused, cancel_job, command_recipe, create_job
from app.control.orchestrator.jobs import failure_kind as job_failure_kind
from app.control.orchestrator.jobs import measurement_of as job_measurement_of
from app.control.orchestrator.jobs import runs_of as job_runs
from app.control.orchestrator.lifecycle import (
    accepts_new_work,
    as_utc,
    lease_expired,
    leased_target_count,
    machine_warnings,
    node_has_live_session,
    now,
)
from app.control.orchestrator.machine_queue import job_key
from app.control.orchestrator.occupancy import Reservation, busy_reason, reservations_on
from app.control.orchestrator.supervisor import Supervisor
from app.control.recipe.campaign import config_hash, file_digests, run_recipe
from app.control.recipe.check import recipe_problems, recipe_warnings
from app.control.recipe.command import command_flags as recipe_command_flags
from app.control.recipe.command import recipe_flags
from app.control.recipe.importer import NotARecipe
from app.control.recipe.importer import parse as parse_recipe
from app.control.recipe.legacy import from_fields as recipe_from_fields
from app.control.recipe.legacy import split_image, validate_image
from app.control.recipe.model import Recipe
from app.control.recipe.shape import pod_gpus as recipe_pod_gpus
from app.control.recipe.shape import shape as recipe_shape
from app.control.run_nodes import node_hosts_live_gang, run_ids_on_node
from app.control.search import CandidateConfig
from app.control.search.validation import cards_used
from app.core.auth import (
    Principal,
    contestant_access,
    get_current_user,
    get_principal,
    require_admin,
    require_admin_principal,
)
from app.core.config import get_settings
from app.core.platform_settings import (
    LlmTarget,
    agent_hosting_settings,
    arena_settings,
    reports_llm,
)
from app.core.secrets import decrypt_secret, encrypt_secret
from app.datasets import pinning
from app.datasets.profiles import BuildInFlight, DatasetBuild, DatasetProfileError
from app.db.base import get_async_session, sync_session_factory
from app.db.models import (
    JOB_TERMINAL,
    TERMINAL_RUN_STATES,
    AgentKindRow,
    AgentReport,
    Allocation,
    AllocationStatus,
    Baseline,
    Campaign,
    CampaignStatus,
    Candidate,
    CandidateKind,
    CandidateStatus,
    Cluster,
    ConfigRecord,
    Event,
    GangMode,
    Job,
    JobStatus,
    LlmEndpoint,
    Node,
    NodeState,
    Pool,
    Result,
    Run,
    RunKind,
    RunStatus,
    Target,
    TargetRevision,
    User,
    UserRole,
    Workspace,
    WorkspaceMessage,
    WorkspaceResult,
    WorkspaceStatus,
)
from app.db.models import JsonCol as JsonType
from app.evaluation import scenarios
from app.evaluation.aggregate import ResultSummary, summary_of
from app.evaluation.benchmark_pin import evaluation_rules_missing
from app.evaluation.benchmark_pin import reference as benchmark_reference
from app.evaluation.benchmark_spec import BenchmarkSpec, ensure_spec, metric_problem
from app.evaluation.benchmark_spec import document as benchmark_document
from app.evaluation.benchmarks import GROUP_TAG as BENCHMARK_GROUP_TAG
from app.evaluation.benchmarks import BenchmarkRefused, ensure_benchmark, ensure_document
from app.evaluation.bfcl_comparison import bfcl_protocol, bfcl_status
from app.evaluation.bfcl_sweep import BFCLSweepPlan, bfcl_levels, select_bfcl_level
from app.evaluation.gate import Gate
from app.evaluation.history_v1 import backfill as backfill_history_v1
from app.evaluation.llmbench import LLMBenchClient, instance_keys, module_reports
from app.evaluation.measurement_comparison import MeasurementEvidence, compare_measurements
from app.evaluation.point_values import MACHINE_GPUS, normalized_tpm, normalized_tps
from app.evaluation.track_metrics import comparison, evaluate_track
from app.evaluation.track_rules import (
    compile_limits,
    compile_measurement,
    metric_choices,
    metric_displays,
)
from app.hardware import GPU_TYPES, coerce_gpu_type, normalize_gpu_type
from app.ledger.configs import Found as ConfigFound
from app.ledger.configs import of_run as config_of_run
from app.ledger.configs import out as config_out
from app.ledger.configs import record as record_config
from app.measures import Reader as MeasureReader
from app.measures import problem_with as measure_problem
from app.measures.capabilities import (
    checked_metric_catalog,
    checked_preview,
    metric_options,
    metric_ref_problem,
)
from app.metrics_catalog import DEFAULT_TARGET_METRIC, DEFAULT_VERIFY_TARGET_METRIC
from app.objective import direction, evaluate_redlines, improvement_pct, sort_key, target_metric
from app.plugins import (
    PLUGIN_API_VERSION,
    ExportFindings,
    Plugin,
    QueueWaiter,
    SelectorRefused,
    TickStep,
    migration_env,
    record_event,
)
from app.quality import resolve as resolve_relative_redlines
from app.schemas.agent import (
    SCHEMA_VERSION,
    BenchmarkLLMBenchOut,
    BenchmarkPart,
    BenchmarkPlatformOut,
    ResultsHeadline,
    RunGroup,
)
from app.schemas.core import MachineWarningOut, UserOut
from app.schemas.launch import check_launch_files
from app.staging import SCREEN, VERIFY
from app.workspaces import core as _ws_core
from app.workspaces import targets as _ws_targets
from app.workspaces.agent_manifest import export_agent, registered_params
from app.workspaces.hosting import agent_image_snapshot, arena_hosting_ready
from app.workspaces.metering import managed_llm_snapshot, settle_managed_usage
from app.workspaces.targets import TARGET_DOCUMENT_KEYS

# Thin service wrappers for plugins (Arena, Hub) so they never touch private modules.
WorkspaceRefused = _ws_core.WorkspaceRefused
create_workspace = _ws_core.create
confirm_workspace = _ws_core.confirm
stop_workspace = _ws_core.request_stop
issue_workspace_token = _ws_core.issue_token
workspace_out = _ws_core.out
workspace_outcome = _ws_core.outcome
workspace_summary = _ws_core.summary
workspace_results = _ws_core.results
workspace_final_measurement = _ws_core.final_measurement
target_of_track = _ws_targets.of_track
bind_track_target = _ws_targets.bind_track_target


def track_impacts(session, track_id, candidate):
    from app import plugins

    return [row for plugin in plugins.enabled() if getattr(plugin, "track_impact", None)
            for row in plugin.track_impact(session, track_id, candidate)]

create_target = _ws_targets.create
target_document_from_input = _ws_targets.document_from_input
PlacementRefused = _pools.PlacementRefused
resolve_cluster = _pools.resolve_cluster
resolve_pool = _pools.resolve_pool
resolve_node = _pools.resolve_node
resolve_placement = _pools.resolve_placement
resolve_placement_nodes = _pools.resolve_placement_nodes
pool_nodes = _pools.pool_nodes
pool_gangs = _pools.pool_gangs
resolve_gang_candidates = _pools.resolve_gang_candidates
node_blockers = _pools.node_blockers
gang_blockers = _pools.gang_blockers
gang_lease_warnings = _pools.gang_lease_warnings
preflight_pool = _pools.preflight_pool
capacity_problem = _pools.capacity_problem
placement_groups = _pools.placement_groups
grant_nodes = _pools.grant_nodes
placement_shape = _pools.placement_shape

__all__ = [
    # Hooks and the plugin itself
    "PLUGIN_API_VERSION",
    "ExportFindings",
    "Plugin",
    "QueueWaiter",
    "Reservation",
    "RunOverlay",
    "SelectorRefused",
    "Supervisor",
    "TickStep",
    "migration_env",
    # Benchmarks described by their workload: created and locked on LLMBench
    "BenchmarkRefused",
    "BenchmarkSpec",
    "ensure_spec",
    "metric_problem",
    # ...and any LLMBench export-format document: a spec's, or one a plugin
    # derives (a benchmark's modules split in two), created once and locked.
    "BENCHMARK_GROUP_TAG",
    "benchmark_document",
    "ensure_benchmark",
    "ensure_document",
    # Why a benchmark running these modules can never report a measure ref.
    "measure_problem",
    # Judging runs a plugin measured: a run's numbers by any name (measure ref
    # or raw key), relative redlines made absolute from the start's scores,
    # and every redline's verdict.
    "MeasureReader",
    "evaluate_redlines",
    "resolve_relative_redlines",
    # The event log
    "record_event",
    # The platform's tables (read-only to plugins; campaigns and candidates
    # only as old runs' records)
    "TERMINAL_RUN_STATES",
    "AgentKindRow",
    "AgentReport",
    "Allocation",
    "AllocationStatus",
    "Baseline",
    "Campaign",
    "Cluster",
    "CampaignStatus",
    "Candidate",
    "CandidateKind",
    "CandidateStatus",
    "Event",
    "GangMode",
    "JsonType",
    "LlmEndpoint",
    "Node",
    "NodeState",
    "Pool",
    "Result",
    "Run",
    "RunKind",
    "RunStatus",
    "Target",
    "TargetRevision",
    "User",
    "UserRole",
    # Users, sessions, settings, secrets
    "Principal",
    "UserOut",
    "agent_hosting_settings",
    "agent_image_snapshot",
    "settle_managed_usage",
    "managed_llm_snapshot",
    "arena_hosting_ready",
    "export_agent",
    "registered_params",
    "arena_settings",
    "decrypt_secret",
    "encrypt_secret",
    "get_async_session",
    "get_current_user",
    "contestant_access",
    "get_principal",
    "get_settings",
    # The LLM endpoint an admin chose for report writing (Settings), or None.
    "LlmTarget",
    "reports_llm",
    "require_admin",
    "require_admin_principal",
    "sync_session_factory",
    # Machines, the queue and the clock
    "LaunchSpec",
    "DeploymentHandle",
    "MachineInfo",
    "MachineWarningOut",
    "accepts_new_work",
    "as_utc",
    "busy_reason",
    "gang_blockers",
    "gang_lease_warnings",
    "get_driver",
    "lease_expired",
    "leased_target_count",
    "machine_warnings",
    "node_blockers",
    "node_has_live_session",
    "node_hosts_live_gang",
    "now",
    "preflight",
    "reservations_on",
    "run_ids_on_node",
    # A config's cards, and the identity of an old campaign's configs
    "CandidateConfig",
    "cards_used",
    # Recipes: a configuration as the chart and the catalog read it
    "NotARecipe",
    "Recipe",
    "parse_recipe",
    "recipe_command_flags",
    "recipe_flags",
    "recipe_from_fields",
    "recipe_pod_gpus",
    "recipe_problems",
    "recipe_warnings",
    "recipe_shape",
    "split_image",
    "validate_image",
    # What a run ran, as a recipe with its image, and its identity with its files
    "check_launch_files",
    "config_hash",
    "file_digests",
    "run_recipe",
    # The shared config record (app/ledger): one row per configuration
    "ConfigFound",
    "ConfigRecord",
    "config_of_run",
    "config_out",
    "record_config",
    # The product API's error (`{"error": {code, message, problems}}`), for a
    # plugin's own routes under /api/v1
    "ApiError",
    # Jobs: one config measured once, with no campaign (Supervisor.place_job
    # places one a plugin made in its own turn in the queue)
    "JOB_TERMINAL",
    "Job",
    "JobRefused",
    "JobStatus",
    "cancel_job",
    "command_recipe",
    "create_job",
    "job_failure_kind",
    "job_key",
    "job_measurement_of",
    "job_out",
    "job_runs",
    # Workspaces & machine pools: what Hub and Arena plugins read and orchestrate
    "Workspace",
    "WorkspaceMessage",
    "WorkspaceRefused",
    "WorkspaceResult",
    "WorkspaceStatus",
    "confirm_workspace",
    "create_target",
    "create_workspace",
    "issue_workspace_token",
    "stop_workspace",
    "target_document_from_input",
    "target_of_track",
    "bind_track_target",
    "track_impacts",
    "workspace_out",
    "workspace_outcome",
    "workspace_final_measurement",
    "workspace_results",
    "workspace_summary",
    "PlacementRefused",
    "pool_gangs",
    "pool_nodes",
    "capacity_problem",
    "placement_groups",
    "grant_nodes",
    "placement_shape",
    "preflight_pool",
    "resolve_cluster",
    "resolve_gang_candidates",
    "resolve_node",
    "resolve_placement",
    "resolve_placement_nodes",
    "resolve_pool",
    # Engines and configs
    "MODEL_MOUNT",
    "LaunchConfig",
    "GPU_TYPES",
    "baseline_engine_args",
    "catalog_payload",
    "coerce_gpu_type",
    "known_flags",
    "negated_flag",
    "normalize_args",
    "normalize_gpu_type",
    "parse_launch_command",
    "render_flag",
    # Measuring: objectives, results, LLMBench, datasets
    "DEFAULT_TARGET_METRIC",
    "DEFAULT_VERIFY_TARGET_METRIC",
    "SCREEN",
    "VERIFY",
    "BuildInFlight",
    "DatasetBuild",
    "DatasetProfileError",
    "Gate",
    "LLMBenchClient",
    "checked_metric_catalog",
    "checked_preview",
    "metric_options",
    "metric_ref_problem",
    "benchmark_reference",
    "evaluation_rules_missing",
    "ResultSummary",
    "direction",
    "improvement_pct",
    "instance_keys",
    "module_reports",
    "pinning",
    "scenarios",
    "BFCLSweepPlan",
    "bfcl_levels",
    "evaluate_track",
    "normalized_tpm",
    "normalized_tps",
    "MACHINE_GPUS",
    "backfill_history_v1",
    "bfcl_protocol",
    "bfcl_status",
    "MeasurementEvidence",
    "compare_measurements",
    "comparison",
    "compile_limits",
    "compile_measurement",
    "metric_choices",
    "metric_displays",
    "select_bfcl_level",
    "sort_key",
    "summary_of",
    "target_metric",
    # The agent API's run documents
    "SCHEMA_VERSION",
    "BenchmarkLLMBenchOut",
    "BenchmarkPlatformOut",
    "RunGroup",
    "BenchmarkPart",
    "ResultsHeadline",
    "RunBundle",
    "TARGET_DOCUMENT_KEYS",
    "benchmark_part",
    "launch_part",
    "load_run",
    "results_part",
]
