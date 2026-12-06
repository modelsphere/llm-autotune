"""Everything a plugin may import from the platform, and nothing else.

A plugin that imports only from here keeps working across releases with the
same PLUGIN_API_VERSION: a name in this module is changed or removed only
with a new major version, announced under "Plugin API" in the CHANGELOG.
Everything else in `app` is private to the platform and can change in any
release; a plugin that reaches into it is on its own (ruff's `banned-api`
enforces the boundary in the plugin's repository; docs/plugins.md shows how).

Three rules come with it (docs/plugins.md, "What a plugin may touch"):

- The platform's tables are read-only to a plugin. It reads campaigns, runs,
  results and machines freely, and changes them only through the services
  here: a campaign it needs is a managed campaign, and what it wants on the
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
from app.campaign_rules import campaign_errors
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
from app.control.managed import (
    ManagedCampaignRefused,
    Owner,
    create_managed_campaign,
    extend_managed_campaign,
    owners_of,
    pin_managed_dataset,
    record_event,
    start_managed_campaign,
    stop_managed_campaign,
)
from app.control.orchestrator.groups import group_blockers, group_lease_warnings, members_by_rank
from app.control.orchestrator.jobs import JobRefused, cancel_job, create_job
from app.control.orchestrator.jobs import failure_kind as job_failure_kind
from app.control.orchestrator.jobs import measurement_of as job_measurement_of
from app.control.orchestrator.jobs import runs_of as job_runs
from app.control.orchestrator.lifecycle import (
    accepts_new_work,
    as_utc,
    lease_expired,
    leased_target_count,
    machine_has_live_session,
    machine_warnings,
    now,
)
from app.control.orchestrator.machine_queue import campaign_key, job_key, session_key
from app.control.orchestrator.occupancy import Reservation, busy_reason, reservations_on
from app.control.orchestrator.policy_lifecycle import settings_of as policy_settings_of
from app.control.orchestrator.supervisor import Supervisor
from app.control.recipe.campaign import config_hash, file_digests, run_recipe
from app.control.recipe.check import recipe_problems, recipe_warnings
from app.control.recipe.command import command_flags as recipe_command_flags
from app.control.recipe.command import recipe_flags
from app.control.recipe.importer import NotARecipe
from app.control.recipe.importer import parse as parse_recipe
from app.control.recipe.model import Recipe
from app.control.recipe.shape import pod_gpus as recipe_pod_gpus
from app.control.recipe.shape import shape as recipe_shape
from app.control.run_nodes import run_ids_on_machine
from app.control.search import CandidateConfig
from app.control.search.space import (
    RangeSpec,
    axes,
    candidate_count,
    expand,
    grid_values,
    prune_inactive,
    range_specs,
    space_errors,
    tied_groups,
)
from app.control.search.validation import cards_used, widest_cards
from app.core.auth import (
    Principal,
    get_current_user,
    get_principal,
    require_admin,
    require_admin_principal,
)
from app.core.config import get_settings
from app.core.platform_settings import LlmTarget, reports_llm
from app.core.secrets import decrypt_secret, encrypt_secret
from app.datasets import pinning
from app.datasets.profiles import BuildInFlight, DatasetBuild, DatasetProfileError
from app.db.base import get_async_session, sync_session_factory
from app.db.models import (
    JOB_TERMINAL,
    TERMINAL_RUN_STATES,
    TERMINAL_SESSION_STATES,
    AgentReport,
    Baseline,
    Campaign,
    CampaignStatus,
    Candidate,
    CandidateKind,
    CandidateStatus,
    Cluster,
    ConfigRecord,
    Event,
    Job,
    JobStatus,
    Machine,
    MachineGroup,
    MachineState,
    Policy,
    PolicySession,
    PolicySessionStatus,
    Result,
    Run,
    RunKind,
    RunStatus,
    User,
    UserRole,
    Workspace,
    WorkspaceResult,
)
from app.db.models import JsonCol as JsonType
from app.evaluation import scenarios
from app.evaluation.aggregate import ResultSummary, summary_of
from app.evaluation.benchmark_spec import BenchmarkSpec, ensure_spec, metric_problem
from app.evaluation.benchmark_spec import document as benchmark_document
from app.evaluation.benchmarks import GROUP_TAG as BENCHMARK_GROUP_TAG
from app.evaluation.benchmarks import BenchmarkRefused, ensure_document
from app.evaluation.bfcl_sweep import BFCLSweepPlan, bfcl_levels, select_bfcl_level
from app.evaluation.gate import Gate
from app.evaluation.llmbench import LLMBenchClient, instance_keys, module_reports
from app.hardware import coerce_gpu_type, normalize_gpu_type
from app.ledger.configs import Found as ConfigFound
from app.ledger.configs import of_run as config_of_run
from app.ledger.configs import out as config_out
from app.ledger.configs import record as record_config
from app.measures import Reader as MeasureReader
from app.measures import problem_with as measure_problem
from app.metrics_catalog import DEFAULT_TARGET_METRIC, DEFAULT_VERIFY_TARGET_METRIC
from app.objective import direction, evaluate_redlines, improvement_pct, sort_key, target_metric
from app.plugins import (
    PLUGIN_API_VERSION,
    CampaignCreated,
    CampaignExtensions,
    ExportFindings,
    ExtensionRefused,
    Plugin,
    QueueWaiter,
    SelectorRefused,
    TickStep,
    migration_env,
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
from app.schemas.core import CampaignCreate, MachineWarningOut, UserOut
from app.schemas.policy import check_launch_files
from app.staging import SCREEN, VERIFY

__all__ = [
    # Hooks and the plugin itself
    "PLUGIN_API_VERSION",
    "CampaignCreated",
    "CampaignExtensions",
    "ExportFindings",
    "ExtensionRefused",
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
    "ensure_document",
    # Why a benchmark running these modules can never report a measure ref.
    "measure_problem",
    # Judging runs a plugin measured: a run's numbers by any name (measure ref
    # or raw key), relative redlines made absolute from the start's scores,
    # and every redline's verdict.
    "MeasureReader",
    "evaluate_redlines",
    "resolve_relative_redlines",
    # Managed campaigns: how a plugin runs work
    "CampaignCreate",
    "ManagedCampaignRefused",
    "Owner",
    "campaign_errors",
    "create_managed_campaign",
    "extend_managed_campaign",
    "owners_of",
    "pin_managed_dataset",
    "record_event",
    "start_managed_campaign",
    "stop_managed_campaign",
    # The platform's tables (read-only to plugins)
    "TERMINAL_RUN_STATES",
    "TERMINAL_SESSION_STATES",
    "AgentReport",
    "Baseline",
    "Campaign",
    "Cluster",
    "CampaignStatus",
    "Candidate",
    "CandidateKind",
    "CandidateStatus",
    "Event",
    "JsonType",
    "Machine",
    "MachineGroup",
    "MachineState",
    "Policy",
    "PolicySession",
    "PolicySessionStatus",
    "Result",
    "Run",
    "RunKind",
    "RunStatus",
    "User",
    "UserRole",
    # Users, sessions, settings, secrets
    "Principal",
    "UserOut",
    "decrypt_secret",
    "encrypt_secret",
    "get_async_session",
    "get_current_user",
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
    "campaign_key",
    "get_driver",
    "group_blockers",
    "group_lease_warnings",
    "lease_expired",
    "leased_target_count",
    "machine_has_live_session",
    "machine_warnings",
    "members_by_rank",
    "now",
    "policy_settings_of",
    "preflight",
    "reservations_on",
    "run_ids_on_machine",
    "session_key",
    # The search space
    "CandidateConfig",
    "RangeSpec",
    "axes",
    "candidate_count",
    "cards_used",
    "expand",
    "grid_values",
    "prune_inactive",
    "range_specs",
    "space_errors",
    "tied_groups",
    "widest_cards",
    # Recipes: a configuration as the chart and the catalog read it
    "NotARecipe",
    "Recipe",
    "parse_recipe",
    "recipe_command_flags",
    "recipe_flags",
    "recipe_pod_gpus",
    "recipe_problems",
    "recipe_warnings",
    "recipe_shape",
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
    "create_job",
    "job_failure_kind",
    "job_key",
    "job_measurement_of",
    "job_out",
    "job_runs",
    # Workspaces: what a track's target and a hand-off to a track read
    "Workspace",
    "WorkspaceResult",
    # Engines and configs
    "MODEL_MOUNT",
    "LaunchConfig",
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
    "ResultSummary",
    "direction",
    "improvement_pct",
    "instance_keys",
    "module_reports",
    "pinning",
    "scenarios",
    "BFCLSweepPlan",
    "bfcl_levels",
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
    "benchmark_part",
    "launch_part",
    "load_run",
    "results_part",
]
