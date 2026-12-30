/** TypeScript models for the TuningAgent Arena frontend plugin. */

import type { AgentKind } from '@/plugins/api'

export type TournamentStatus = 'draft' | 'open' | 'paused' | 'closed' | 'archived'
export type TrackSlotStatus = 'initializing' | 'active' | 'paused' | 'retired' | 'removed'
export type EnrollmentStatus = 'active' | 'superseded' | 'archived' | 'withdrawn'
export type ArenaRunStatus =
  | 'scheduled'
  | 'running'
  | 'completed'
  | 'failed'
  | 'invalid'
  | 'cancelled'
export type NormalizerKind = 'ratio_to_reference' | 'pct_gain' | 'sota_gap_closed' | 'track_rank'
export type AggregatorKind = 'geometric_mean' | 'weighted_mean' | 'points' | 'pairwise_win_rate'
export type FailurePolicyKind = 'clamp_1x' | 'zero' | 'exclude'
export type DiffImpact = 'metadata' | 'rejudge' | 'breaking'

export interface TournamentBudget {
  max_gpus: number
  nodes_count: number
  cards_per_node: number
  gang_name: string
  wall_clock_hours: number
  gpu_hours: number | null
  llm_tokens: number | null
  llm_cost_usd: number | null
  llm_mode: 'fixed' | 'byo'
  llm_endpoint_id: number | null
}

export interface TournamentRules {
  allowed_levers: Record<string, unknown>
  hands_off: boolean
  dataset_mode: string
  allow_custom_images: boolean
  hub_handoff: 'off' | 'approve' | 'auto'
}

export interface TournamentSchedule {
  mode: 'immediate' | 'window' | 'wave'
  window_cron: string
  window_duration_hours: number | null
  window_open: boolean
  wave_open: boolean
  max_concurrent_runs: number
  max_concurrent_per_agent: number
}

export interface TournamentScoring {
  normalizer: NormalizerKind
  aggregator: AggregatorKind
  failure_policy: FailurePolicyKind
  min_track_coverage: number
  tie_breakers: string[]
}

export interface ArenaPool {
  id: string
  name: string
  gpu_type: string
  ready_count: number
  node_count: number
}

export interface ArenaPoolPreflight {
  ok: boolean
  homogeneity_error: string
  nodes: { node: string; ok: boolean; checks: { key: string; detail: string }[] }[]
}

export interface ArenaTrackSlot {
  revision_numbers?: Record<string, number>
  measurement_batch?: number | null
  track_id: number | null
  binding_version: number
  binding_history: { revision_id: string; reference_value: number; archived_at: string }[]
  ranking_metric: string
  objective?: { name?: string; unit?: string; direction?: string } | null
  metric_displays?: Record<string, {
    name: string
    unit: string
    ref: { id: string; stat?: string | null; dimensions?: Record<string, string | number | boolean> }
  }>
  metric_categories: Record<string, 'performance' | 'quality'>
  metric_rules: Record<string, { category: 'performance' | 'quality'; min?: number; max?: number }>
  sync_required: boolean
  live_revision_id: string | null
  live_write_sequence: number | null
  live_slo: { ttft_ms?: number; ttft_percentile?: string; min_request_output_tps?: number } | null
  target_id: number | null
  target_revision: number | null
  id: number
  tournament_id: number
  track_slug: string
  track_name: string
  weight: number
  status: TrackSlotStatus
  pinned_revision_id: string
  pinned_reference_value: number | null
  pinned_reference_measurement_id: number | null
  pinned_start_config_id: number | null
  budget_override: Record<string, unknown>
  pool_id: number | null
  pinned_node_names: string[]
  init_submission_id: number | null
  init_error: string
  added_at: string | null
  synced_at: string | null
}

export interface EndpointLabel {
  id: number
  name: string
  model: string
}

export interface ArenaTournament {
  scoring_version: 1 | 2
  proposed_scoring?: TournamentScoring | null
  pool_name: string
  hosting_endpoint?: EndpointLabel | null
  fixed_endpoint?: EndpointLabel | null
  id: number
  slug: string
  name: string
  description: string
  status: TournamentStatus
  budget: TournamentBudget
  rules: TournamentRules
  schedule: TournamentSchedule
  scoring: TournamentScoring
  pin_sync_policy: string
  pool_id: number | null
  pinned_node_names: string[]
  track_count: number
  enrollment_count: number
  created_by: string
  created_at: string | null
  updated_at: string | null
  tracks?: ArenaTrackSlot[]
}

export interface ArenaEnrollment {
  id: number
  tournament_id: number
  agent_kind: string
  agent_version: string
  agent: string
  owner_id: number | null
  owner: string
  params: Record<string, unknown>
  byo_llm_endpoint_id: number | null
  status: EnrollmentStatus
  supersedes_id: number | null
  enrolled_at: string | null
  updated_at: string | null
}

export interface ArenaRunUsage {
  wall_clock_hours?: number
  gpu_hours?: number
  llm_input_tokens?: number
  llm_cached_input_tokens?: number
  llm_output_tokens?: number
  llm_cost_usd?: number | null
  measured_configs?: number
}

export interface ArenaRun {
  id: number
  tournament_id: number
  enrollment_id: number
  track_slot_id: number
  track_slug: string
  agent: string
  workspace_id: string | null
  status: ArenaRunStatus
  pinned_revision_id: string
  pinned_benchmark_hash: string
  trigger_reason: string
  final_config_id: number | null
  scoring_revision_id: string
  judged_objective: number | null
  raw_objective: number | null
  reference_value: number | null
  normalized_score: number | null
  feasible: boolean | null
  metrics: Record<string, number>
  usage: ArenaRunUsage
  hub_handoff_status: string
  hub_entry_id: number | null
  invalidated_reason: string
  error: string
  created_at: string | null
  started_at: string | null
  finished_at: string | null
}

export interface LeaderboardTrackCell {
  failures?: Record<string, string>
  pinned_revision_id?: string
  scoring_revision_id?: string
  measured_ratio?: number | null
  matches_start_config?: boolean | null
  matches_reference_config?: boolean | null
  floor_applied?: boolean
  judgement_history?: { revision_id: string; objective: number; score: number | null }[]
  status: string
  run_id: number | null
  workspace_id?: string | null
  final_config_id?: number | null
  feasible?: boolean
  judged_objective?: number | null
  raw_objective?: number | null
  reference_value?: number | null
  ratio?: number | null
  normalized_score?: number | null
  track_rank?: number | null
  gpu_hours?: number
  llm_cost_usd?: number | null
  hub_handoff_status?: string
  hub_entry_id?: number | null
  error?: string
}

export interface LeaderboardRow {
  rank: number | null
  enrollment_id: number
  agent_kind: string
  agent_version: string
  agent: string
  owner: string
  status: string
  score: number | null
  geo_mean_ratio: number | null
  coverage: number
  completed_tracks: number
  feasible_tracks: number
  total_tracks: number
  provisional: boolean
  llm_cost_tie_skipped?: boolean
  usage: {
    gpu_hours: number
    wall_clock_hours: number
    llm_tokens: number
    llm_cost_usd: number | null
  }
  efficiency: {
    gain_pct: number | null
    gain_per_gpu_hour: number | null
    gain_per_usd: number | null
  }
  enrolled_at: string
  tracks: Record<string, LeaderboardTrackCell>
}

export interface LeaderboardResponse {
  tournament: string
  scoring: TournamentScoring
  active_tracks: {
    revision_numbers?: Record<string, number>
    slug: string
    weight: number
    pinned_revision_id: string
    reference_value: number | null
  }[]
  rows: LeaderboardRow[]
}

export interface MatrixResponse {
  tournament: string
  tracks: { slug: string; weight: number; reference_value: number | null }[]
  rows: {
    rank: number | null
    agent: string
    owner: string
    score: number | null
    provisional: boolean
    cells: Record<string, LeaderboardTrackCell>
  }[]
}

export interface ConvergencePoint {
  run_id: number
  track_slug: string
  at: string | null
  normalized_score: number | null
  gpu_hours: number
  llm_cost_usd: number | null
}

export interface ConvergenceResponse {
  tournament: string
  series: Record<string, ConvergencePoint[]>
}

export interface ScoringPreview {
  preview_id: string
  changes: { agent: string; rank: number | null; before_rank: number | null
    score: number | null; before_score: number | null }[]
  before: LeaderboardResponse
  after: LeaderboardResponse
  reasons: string[]
}

export interface SyncPreview {
  revision_numbers?: Record<string, number>
  applied?: boolean
  start_config_id?: number | null
  reference?: { measurement_id: number; objective_value: number } | null
  preview_id: string
  restore_ids?: number[]
  rejudge_ids: number[]
  remeasure_config_ids: number[]
  missing_evidence_ids: number[]
  retain_ids: number[]
  reassign_ids: number[]
  hub?: { from_revision: string; impact: DiffImpact; tournaments: {
    tournament: string; from_revision: string; impact: DiffImpact
  }[] }
  track_slug: string
  from_revision: string
  to_revision: string | null
  in_sync: boolean
  impact: DiffImpact
  changed_fields: string[]
  reasons: string[]
  affected_runs: number
  reference_required?: boolean
  scheduled_reruns: number
  rejudged_runs?: number
  invalidated_runs?: number
}

export interface RegistrationQuota {
  enabled: boolean
  max_agent_kinds_per_user: number
  max_versions_per_kind: number
  versions_by_kind: Record<string, number>
}

export interface RegisteredAgent extends AgentKind {
  contract: string
  hosting: 'hosted' | 'external'
  image: string | null
  owner: string
  owner_id: number | null
  capabilities: string[]
  created_at?: string | null
}

export interface SmokeCheckStep {
  name: string
  ok: boolean
  detail: string
}

export interface SmokeCheckItem {
  phase?: 'waitingForNode' | 'waitingForAgent' | 'finishing'
  tournament_slug: string | null
  id: number
  agent_kind: string
  agent_version: string
  status: 'queued' | 'running' | 'passed' | 'failed' | 'cancelled'
  workspace_id: string | null
  checks: SmokeCheckStep[]
  error: string
  triggered_by: string
  created_at: string | null
  finished_at: string | null
}

export interface CheckStatus {
  phase?: SmokeCheckItem['phase']
  status: SmokeCheckItem['status']
  verified: boolean
}

export interface SmokeCheckHistory {
  agent: string
  verified: boolean
  items: SmokeCheckItem[]
}

export interface HubTrackSummary {
  slug: string
  title?: string
  name?: string
  status: string
  reference_entry?: string | null
}
