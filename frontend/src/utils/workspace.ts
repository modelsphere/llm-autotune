export type Scalar = string | number | boolean
export interface AgentParam {
  type?: 'string' | 'integer' | 'number' | 'boolean'
  description?: string
  default?: Scalar
  enum?: Scalar[]
  minimum?: number
  maximum?: number
  maxLength?: number
}

export interface AgentKind {
  kind: string
  version: string
  hosting: string
  status: string
  exclude_from_auto?: boolean
  owner?: string
  description?: string
  params_schema?: { properties?: Record<string, AgentParam>; required?: string[] }
  pod?: { containers?: { name: string; image: string }[] }
  capabilities?: string[]
}

export interface AgentPreset {
  kind: string
  version: string
  params?: Record<string, Scalar>
}

export interface AgentList {
  items: AgentKind[]
  default_agent?: AgentPreset | null
}

// Keep IDs as strings. Parsing them to JS numbers can silently change a reference.
export function validWorkspaceId(value: string) {
  return /^0*[1-9]\d*$/.test(value.trim())
}

export interface ConfigOption { id: string; label: string }
export interface WorkspaceChoice {
  id: string
  revision: number
  model: string
  cardType: string
  config: ConfigOption
}

interface ConfigSummary {
  id: string
  document: { model?: string; card_type?: string; cards?: number; engine?: string }
}

// Keep only the fields needed to distinguish choices. A config document
// can also include user-supplied chart values and inputs.
export function configOptions(records: ConfigSummary[]): ConfigOption[] {
  const options = new Map<string, ConfigOption>()
  for (const { id, document: doc } of records) {
    const cards = doc.cards ? doc.cards + ' × ' + (doc.card_type || 'GPU') : doc.card_type
    const label = ['#' + id, doc.model, doc.engine, cards].filter(Boolean).join(' · ')
    options.set(id, { id, label })
  }
  return [...options.values()]
}

export function agentKey(agent: Pick<AgentKind, 'kind' | 'version'>) {
  return agent.kind + '@' + agent.version
}

export function activeAgents(items: AgentKind[]) {
  // API lists versions by ascending registration ID within each kind.
  return items.filter(a => a.status === 'active').reverse()
}

// A pinned but unavailable version must never drift to a different agent.
export function workspaceAgent(active: AgentKind[], preset?: AgentPreset | null) {
  return preset
    ? active.find(agent => agentKey(agent) === agentKey(preset))
    : active.find(agent => agent.kind === 'tuning-agent' && !agent.exclude_from_auto)
}

export function agentParams(agent?: AgentKind, preset?: AgentPreset | null) {
  const values = agent && preset && agentKey(agent) === agentKey(preset) ? preset.params : undefined
  return { ...paramDefaults(agent), ...values }
}

export function paramDefaults(agent?: AgentKind): Record<string, Scalar> {
  return Object.fromEntries(Object.entries(agent?.params_schema?.properties ?? {})
    .flatMap(([key, spec]) => spec.default === undefined ? [] : [[key, spec.default]]))
}

export function invalidParam(agent: AgentKind, params: Record<string, Scalar>): string | undefined {
  const properties = agent.params_schema?.properties ?? {}
  const undeclared = Object.keys(params).find(key => !Object.prototype.hasOwnProperty.call(properties, key))
  if (undeclared !== undefined) return undeclared
  return Object.entries(properties).find(([key, spec]) => {
    const value = Object.prototype.hasOwnProperty.call(params, key) ? params[key] : spec.default
    if (value === undefined) return agent.params_schema?.required?.includes(key) && spec.default === undefined
    if (!['boolean', 'number', 'string'].includes(typeof value)) return true
    if (spec.enum && !spec.enum.includes(value)) return true
    if (spec.type === 'integer' && !Number.isSafeInteger(value)) return true
    if (spec.type && spec.type !== 'integer' && typeof value !== spec.type) return true
    if (typeof value === 'number') {
      return !Number.isFinite(value) || value < (spec.minimum ?? -Infinity) || value > (spec.maximum ?? Infinity)
    }
    return typeof value === 'string' && (value.includes('\0') || value.includes('$(') ||
      [...value].length > Math.min(spec.maxLength ?? Infinity, 1024))
  })?.[0]
}

export interface TrackTarget { track: string; track_id?: number; track_revision?: string }

export function canIssueWorkspaceToken(workspace: {
  owner?: string; status?: string; agent?: { hosting?: string }; isolated?: boolean; hands_off?: boolean
}, username?: string) {
  return !!username && workspace.owner === username && workspace.agent?.hosting === 'external' &&
    !(workspace.isolated && workspace.hands_off) &&
    ['draft', 'ready', 'waiting', 'running', 'paused'].includes(workspace.status ?? '')
}

export function showFinalChoiceGuide(workspace: {
  owner?: string; status?: string; isolated?: boolean; hands_off?: boolean
}, user?: { username: string; role: string } | null) {
  if (workspace.status !== 'running' || workspace.isolated || workspace.hands_off) return false
  return user?.role === 'admin' ||
    (user?.role === 'user' && !!user.username && user.username === workspace.owner)
}

// Hosting reports Pending even when it cannot see a pod yet. The controller
// applying its workload or a ready container alone cannot establish a heartbeat.
export function hostedAgentNotice(ws: {
  status?: string
  hands_off?: boolean
  brief?: { status?: string }
  agent?: {
    hosting?: string
    stalled?: boolean
    last_heartbeat?: string | null
    pod?: { error?: string; pod?: { phase?: string; ready?: boolean; waiting?: string | null } | null }
  }
} | null) {
  const agent = ws?.agent
  if (!ws || agent?.hosting !== 'hosted') return
  // Neither raw hosting exceptions nor unknown container reasons belong in the page.
  if (agent.pod?.error) return { key: 'podError', type: 'error' } as const
  if (ws.hands_off || !(ws.status === 'running' ||
    (ws.status === 'ready' && ws.brief?.status === 'drafting') ||
    (ws.status === 'waiting' && ws.brief?.status === 'confirmed'))) return

  const pod = agent.pod?.pod
  if (pod && !pod.ready) {
    switch (pod.waiting) {
      case 'ErrImagePull':
      case 'ImagePullBackOff':
      case 'InvalidImageName': return { key: 'agentImageWait', type: 'warning' } as const
      case 'CreateContainerConfigError':
      case 'CreateContainerError':
      case 'RunContainerError': return { key: 'agentSetupWait', type: 'warning' } as const
      case 'CrashLoopBackOff': return { key: 'agentRestartWait', type: 'warning' } as const
    }
    return { key: pod.phase === 'Pending' ? 'agentPending' : 'agentNotReady', type: 'info' } as const
  }
  if (!agent.last_heartbeat) {
    return { key: 'agentFirstHeartbeat', type: agent.stalled ? 'warning' : 'info' } as const
  }
}

export interface WorkspaceEvent {
  id: string
  subject?: { type: string; id: string }
  at?: string
  kind?: string
  actor?: string
  data?: Record<string, unknown>
}

export interface WorkspaceJob {
  id: string
  config: { id: string }
  final: boolean
  status: string
  dataset: string
  steps?: { step: string; status: string; started_at?: string | null; ended_at?: string | null }[]
  created_at: string
  failure?: { class: string; reason: string; message?: string } | null
  runs?: string[]
}

/** A previous attempt's completed gate must never become the active timer. */
export function gateStart(job: WorkspaceJob): string | undefined {
  if (job.status !== 'gating') return
  return job.steps?.find(step => step.step === 'gate' && step.status === 'running' &&
    !step.ended_at)?.started_at || undefined
}

export function jobStatusKey(job: WorkspaceJob) {
  // A requeued job keeps its earlier runs. Only the job status distinguishes
  // an automatic retry from a terminal failure.
  if (job.status === 'queued' && job.runs?.length) return 'requeued'
  return job.status
}

export function messageKinds(capabilities?: string[] | null) {
  // An empty composer defaults to a read-only question if the agent supports it.
  return ['query', 'steer', 'review'].filter(kind => capabilities?.includes(kind))
}

// Core stores the full message but its workspace.message event only carries
// the first 4,000 Unicode code points. TuningAgent reads this event.
export function messageTooLong(text: string) {
  return [...text.trim()].length > 4000
}

export function messageDraft(kind: string, text: string, replyTo: string,
  messages: { id: string; kind?: string; status?: string }[]) {
  const content = text.trim()
  if (!content) return
  if (!replyTo) return kind ? { kind, text: content } : undefined
  // A refresh must never turn an answer into an unsolicited steering command.
  if (!messages.some(m => m.id === replyTo && m.kind === 'ask' && m.status === 'open')) return
  return { kind: 'answer', in_reply_to: replyTo, text: content }
}

export function messageThread<T extends { kind?: string; status?: string; blocking?: boolean }>(items: T[]) {
  // Questions waiting for a person stay next to the composer, including when
  // the thread is long enough to hide older messages.
  const priority = (m: T) => m.kind === 'ask' && m.status === 'open' ? (m.blocking ? 0 : 1) : 2
  return [...items].reverse().sort((a, b) => priority(a) - priority(b))
}

// The server pages forward from the oldest event, including events for jobs.
// Publish a complete batch at once so a failed intermediate page is retryable.
export async function workspaceEvents(
  read: (after?: string) => Promise<{ items: WorkspaceEvent[]; next_cursor?: string | null }>,
  after?: string,
) {
  const items: WorkspaceEvent[] = []
  do {
    const page = await read(after)
    items.push(...page.items)
    after = page.next_cursor ?? undefined
  } while (after)
  return items.reverse()
}

export interface WorkspaceResult {
  id: string
  config: { id: string }
  runs: number
  dataset: string
  feasible: boolean
  declared?: string
  objective?: { mean: number; gain?: number }
  final_check?: { status: string; job?: string | null; start_job?: string; value?: number; gain?: number; problems: Problem[] }
}

export interface WorkspaceConfig {
  id: string
  config_hash: string
  document: {
    engine: string
    chart: Record<string, string>
    values: Record<string, unknown>
    image: { digest: string }
    inputs: unknown[]
    files: { path: string; sha256: string; size: number }[]
  }
}

// The ledger adds display and measurement fields. Preserve the recipe digest
// when copying to Hub, and keep file fingerprints out of the recipe.
export function workspaceRecipe(config: WorkspaceConfig, id: string) {
  const doc = config?.document
  if (config?.id !== id || !doc?.engine || !doc.chart || !doc.values ||
    !doc.image || !Array.isArray(doc.inputs) || !Array.isArray(doc.files)) return
  return {
    engine: doc.engine, chart: doc.chart, values: doc.values,
    image_digest: doc.image.digest, inputs: doc.inputs,
  }
}

export interface Problem { path?: string; message?: string }
export interface Handoff {
  id: string
  status: string
  evidence: { workspace?: { id: string; result: string } }
  to: { track?: { slug: string; track_id?: number } }
  outcome?: { entry: string; entry_url?: string; track_id?: number; track_revision?: string }
  problems: Problem[]
}

export function isFinal(row: WorkspaceResult) {
  return row.declared === 'final' && row.final_check?.status === 'passed'
}

// Results are ordered by search result ID. A fresh verification can reuse
// any result, and a failed check does not replace a previous verified final.
export function checkProgress(rows: WorkspaceResult[]) {
  const running = rows.filter(r => r.final_check?.status === 'running')
  if (running.length) return running
  let latest: WorkspaceResult | undefined
  for (const row of rows) {
    const job = row.final_check?.job
    if (job && validWorkspaceId(job) && BigInt(job) > BigInt(latest?.final_check?.job ?? '0')) latest = row
  }
  return latest?.final_check?.status === 'failed' ? [latest] : []
}

// Prefer an existing entry over any later failed attempt. Slugs can be renamed or reused.
export function findHandoff(items: Handoff[], workspace: string, result: string, target: TrackTarget) {
  const attempts = items.filter(({ evidence, to, outcome }) => {
    const id = outcome?.track_id ?? to.track?.track_id
    return evidence.workspace?.id === workspace && evidence.workspace.result === result && to.track &&
      (id && target.track_id ? String(id) === String(target.track_id) : to.track.slug === target.track)
  })
  return attempts.find(item => item.status !== 'failed') ?? attempts[0]
}

export function handoffKey(workspace: string, result: string, target: TrackTarget, prior?: Handoff) {
  const key = 'ws-' + workspace + '-result-' + result + '-track-' + (target.track_id ?? target.track)
  return prior?.status === 'failed' ? key + '-retry-' + prior.id : key
}

interface WorkspaceGrant {
  llm?: { tokens?: number; cost_usd?: number }
  used?: { llm_tokens?: number; llm_cost_usd?: number | null }
}

export interface WorkspaceAllocation {
  status: 'waiting' | 'held' | 'released'
  pool_id?: number | null
  cards?: Record<string, number[]>
  blockers?: Record<string, string>
}

export function workspaceWaitReason(reason: string, t: (key: string) => string) {
  switch (reason) {
    case 'exclusive node access required': return t('workspaces.waitExclusive')
    case 'insufficient unreserved cards': return t('workspaces.waitCards')
    case 'waiting for an earlier request': return t('workspaces.waitEarlier')
    case 'busy': return t('workspaces.waitBusy')
    default: return reason
  }
}

export function workspacePlacement(allocation?: WorkspaceAllocation | null) {
  // The scheduler retains the last card map after release and blockers after
  // a successful grant. Only the current allocation state tells us which apply.
  const status = allocation?.status
  return {
    status,
    pool: status === 'held' ? allocation?.pool_id : null,
    assigned: status === 'held' ? Object.entries(allocation?.cards ?? {}).map(
      ([node, cards]) => ({ node, count: cards.length }),
    ) : [],
    blockers: status === 'waiting' ? Object.entries(allocation?.blockers ?? {}) : [],
  }
}

const usd = new Intl.NumberFormat('en-US', {
  style: 'currency', currency: 'USD', maximumFractionDigits: 8,
})
const count = new Intl.NumberFormat('en-US')

function usageText(used: number | null | undefined, limit: number | undefined, format: Intl.NumberFormat) {
  const measured = used == null ? '—' : format.format(used)
  if (limit != null) return measured + ' / ' + format.format(limit)
  return used != null && used > 0 ? measured : ''
}

export function workspaceUsage(ws: {
  status?: string; outcome?: string; grant?: WorkspaceGrant
} | null) {
  const { llm, used } = ws?.grant ?? {}
  const tokens = usageText(used?.llm_tokens, llm?.tokens, count)
  const cost = usageText(used?.llm_cost_usd, llm?.cost_usd, usd)
  let notice = ''
  // Only the server's outcome establishes why a workspace stopped. The
  // returned cost may be rounded, so don't infer a cause from it alone.
  if (ws?.status === 'stopped') {
    if (ws.outcome === 'missing_llm_usage') notice = 'missingUsage'
    if (ws.outcome === 'budget') {
      if (llm?.tokens != null && used?.llm_tokens != null && used.llm_tokens >= llm.tokens) {
        notice = 'tokenBudgetReached'
      } else if (llm?.cost_usd != null && (llm.tokens == null || used?.llm_tokens != null)) {
        notice = 'costBudgetReached'
      } else {
        notice = 'budgetReached'
      }
    }
  }
  return { tokens, cost, notice }
}
