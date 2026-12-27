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
  owner?: string
  description?: string
  params_schema?: { properties?: Record<string, AgentParam>; required?: string[] }
}

export function agentKey(agent: Pick<AgentKind, 'kind' | 'version'>) {
  return agent.kind + '@' + agent.version
}

export function activeAgents(items: AgentKind[]) {
  // API lists versions by ascending registration ID within each kind.
  return items.filter(a => a.status === 'active').reverse()
}

export function paramDefaults(agent?: AgentKind): Record<string, Scalar> {
  return Object.fromEntries(Object.entries(agent?.params_schema?.properties ?? {})
    .flatMap(([key, spec]) => spec.default === undefined ? [] : [[key, spec.default]]))
}

export function invalidParam(agent: AgentKind, params: Record<string, Scalar>): string | undefined {
  return Object.entries(agent.params_schema?.properties ?? {}).find(([key, spec]) => {
    const value = params[key] ?? spec.default
    if (value === undefined) return agent.params_schema?.required?.includes(key)
    if (spec.enum && !spec.enum.includes(value)) return true
    if (spec.type === 'integer' && !Number.isSafeInteger(value)) return true
    if (spec.type && spec.type !== 'integer' && typeof value !== spec.type) return true
    if (typeof value === 'number') {
      return !Number.isFinite(value) || value < (spec.minimum ?? -Infinity) || value > (spec.maximum ?? Infinity)
    }
    return typeof value === 'string' && [...value].length > (spec.maxLength ?? Infinity)
  })?.[0]
}

export interface TrackTarget { track: string; track_id?: number; track_revision?: string }
export interface WorkspaceResult {
  id: string
  config: { id: string }
  runs: number
  dataset: string
  feasible: boolean
  declared?: string
  objective?: { mean: number; gain?: number }
  final_check?: { status: string; job: string; value?: number; gain?: number; problems: Problem[] }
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
