/** Typed API wrapper for Arena (/api/v1/arena/*), Agents (/api/v1/agents),
 *  Pools (/api/v1/pools), and Hub Tracks (/api/v1/hub/tracks).
 *  Imports ONLY from `@/plugins/api`. */
import { api, downloadText, toYaml, type LlmEndpoint } from '@/plugins/api'
import type { ArenaPool, ArenaPoolPreflight } from './types'

import type {
  ArenaEnrollment,
  CheckStatus,
  ArenaRun,
  ArenaTournament,
  ArenaTrackSlot,
  ConvergenceResponse,
  HubTrackSummary,
  LeaderboardResponse,
  MatrixResponse,
  RegisteredAgent,
  RegistrationQuota,
  SmokeCheckHistory,
  SmokeCheckItem,
  SyncPreview,
  ScoringPreview,
} from './types'

const BASE = '/v1/arena'

export function arenaErrorCode(error: unknown) {
  const response = (error as { response?: { data?: { error?: { code?: string } } } })?.response
  return response?.data?.error?.code
}

export const arenaApi = {
  async importAgent(file: File) {
    const { data } = await api.post<{
      agent: { kind: string; version: string; params?: Record<string, unknown> }
    }>('/v1/agents/import', file, { headers: { 'Content-Type': 'application/yaml' } })
    return data.agent
  },
  async exportAgent(
    name: string, version: string, enrollment?: { slug: string; id: number },
    format: 'yaml' | 'json' = 'yaml',
  ) {
    const url = enrollment
      ? `${BASE}/tournaments/${encodeURIComponent(enrollment.slug)}/enrollments/${enrollment.id}/export`
      : `/v1/agents/${encodeURIComponent(name)}/${encodeURIComponent(version)}/export`
    const { data } = await api.get(url)
    // Import limits apply to the encoded file, including whitespace.
    let text = format === 'yaml' ? toYaml(data) : JSON.stringify(data, null, 2) + '\n'
    if (new Blob([text]).size > 65536) {
      format = 'json'
      text = JSON.stringify(data)
      if (new Blob([text]).size > 65536) return
    }
    downloadText(`${name}-${version}${enrollment ? '-instance' : ''}.${format}`, text)
    return format
  },
  // -- Tournaments -----------------------------------------------------------
  async listTournaments(status?: string): Promise<ArenaTournament[]> {
    const params = status ? { status } : undefined
    const { data } = await api.get<{ items: ArenaTournament[] }>(`${BASE}/tournaments`, { params })
    return data.items ?? []
  },
  async getTournament(slug: string): Promise<ArenaTournament> {
    const { data } = await api.get<ArenaTournament>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}`,
    )
    return data
  },
  async createTournament(body: Record<string, unknown>): Promise<ArenaTournament> {
    const { data } = await api.post<ArenaTournament>(`${BASE}/tournaments`, body)
    return data
  },
  async updateTournament(slug: string, body: Record<string, unknown>): Promise<ArenaTournament> {
    const { data } = await api.patch<ArenaTournament>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}`,
      body,
    )
    return data
  },
  async transitionTournament(
    slug: string,
    action: 'open' | 'pause' | 'close' | 'archive',
  ): Promise<ArenaTournament> {
    const { data } = await api.post<ArenaTournament>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/${action}`,
    )
    return data
  },

  // -- Tracks & Pin/Sync -----------------------------------------------------
  async addTrack(slug: string, body: Record<string, unknown>): Promise<ArenaTrackSlot> {
    const { data } = await api.post<ArenaTrackSlot>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/tracks`,
      body,
    )
    return data
  },
  async updateTrackSlot(
    slug: string,
    trackSlug: string,
    body: Record<string, unknown>,
  ): Promise<ArenaTrackSlot> {
    const { data } = await api.patch<ArenaTrackSlot>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/tracks/${encodeURIComponent(trackSlug)}`,
      body,
    )
    return data
  },
  async previewScoring(slug: string, scoring?: Record<string, unknown>) {
    const { data } = await api.post<ScoringPreview>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/scoring/preview`, { scoring },
    )
    return data
  },
  async scoringHistory(slug: string) {
    const { data } = await api.get<{ items: { actor: string; at: string; standings: LeaderboardResponse }[] }>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/scoring/history`,
    )
    return data.items
  },
  async syncTrack(slug: string, trackSlug: string, dryRun: boolean, revision?: string, previewId?: string): Promise<SyncPreview> {
    const { data } = await api.post<SyncPreview>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/tracks/${encodeURIComponent(trackSlug)}/sync`,
      null,
      { params: { dry_run: dryRun, revision_id: revision, preview_id: previewId } },
    )
    return data
  },
  async editHubTrack(
    slug: string,
    trackSlug: string,
    body: Record<string, unknown>,
    dryRun: boolean,
  ): Promise<SyncPreview> {
    const { data } = await api.post<SyncPreview>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/tracks/${encodeURIComponent(trackSlug)}/edit-track`,
      body,
      { params: { dry_run: dryRun } },
    )
    return data
  },
  async preflightTrack(slug: string, trackSlug: string): Promise<ArenaPoolPreflight> {
    const { data } = await api.post<ArenaPoolPreflight>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/tracks/${encodeURIComponent(trackSlug)}/preflight`,
    )
    return data
  },

  // -- Enrollments -----------------------------------------------------------
  async listEnrollments(slug: string): Promise<ArenaEnrollment[]> {
    const { data } = await api.get<{ items: ArenaEnrollment[] }>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/enrollments`,
    )
    return data.items ?? []
  },
  async enrollAgent(slug: string, body: Record<string, unknown>): Promise<ArenaEnrollment> {
    const { data } = await api.post<ArenaEnrollment>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/enrollments`,
      body,
    )
    return data
  },
  async enrollmentAction(
    slug: string,
    enrollmentId: number,
    action: 'archive' | 'withdraw' | 'reinstate',
  ): Promise<ArenaEnrollment> {
    const { data } = await api.post<ArenaEnrollment>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/enrollments/${enrollmentId}/${action}`,
    )
    return data
  },

  // -- Runs & Hub Handoff ----------------------------------------------------
  async listRuns(
    slug: string,
    filters?: { track?: string; status?: string },
  ): Promise<ArenaRun[]> {
    const { data } = await api.get<{ items: ArenaRun[] }>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/runs`,
      { params: filters },
    )
    return data.items ?? []
  },
  async cancelRun(slug: string, runId: number): Promise<ArenaRun> {
    const { data } = await api.post<ArenaRun>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/runs/${runId}/cancel`,
    )
    return data
  },
  async retryRun(slug: string, runId: number): Promise<ArenaRun> {
    const { data } = await api.post<ArenaRun>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/runs/${runId}/retry`,
    )
    return data
  },
  async approveHandoff(slug: string, runId: number): Promise<Record<string, unknown>> {
    const { data } = await api.post<Record<string, unknown>>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/runs/${runId}/approve-handoff`,
    )
    return data
  },

  // -- Leaderboard, Matrix & Convergence -------------------------------------
  async getLeaderboard(
    slug: string,
    params?: {
      normalizer?: string
      aggregator?: string
      failure_policy?: string
      include_provisional?: boolean
      include_archived?: boolean
    },
  ): Promise<LeaderboardResponse> {
    const { data } = await api.get<LeaderboardResponse>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/leaderboard`,
      { params },
    )
    return data
  },
  async getMatrix(slug: string): Promise<MatrixResponse> {
    const { data } = await api.get<MatrixResponse>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/matrix`,
    )
    return data
  },
  async getConvergence(slug: string, track?: string): Promise<ConvergenceResponse> {
    const { data } = await api.get<ConvergenceResponse>(
      `${BASE}/tournaments/${encodeURIComponent(slug)}/convergence`,
      { params: track ? { track } : undefined },
    )
    return data
  },

  // -- Agents & 0-GPU Smoke Checks -------------------------------------------
  async registry(mine: boolean) {
    const { data } = await api.get<{ items: RegisteredAgent[]; registration?: RegistrationQuota }>(
      '/v1/agents', { params: { mine } },
    )
    return data
  },
  async listAgents(): Promise<RegisteredAgent[]> {
    const { data } = await api.get<{ items?: RegisteredAgent[] } | RegisteredAgent[]>('/v1/agents')
    return Array.isArray(data) ? data : (data.items ?? [])
  },
  async registerAgent(body: Record<string, unknown>): Promise<RegisteredAgent> {
    const { data } = await api.post<RegisteredAgent>('/v1/agents', body)
    return data
  },
  async triggerSmokeCheck(kind: string, version: string, tournament: string): Promise<SmokeCheckItem> {
    const { data } = await api.post<SmokeCheckItem>(
      `${BASE}/agents/${encodeURIComponent(kind)}/${encodeURIComponent(version)}/check`,
      null, { params: { tournament } },
    )
    return data
  },
  async checkStatuses() {
    const { data } = await api.get<{ items: Record<string, CheckStatus> }>(`${BASE}/agents/checks`)
    return data.items
  },
  async cancelSmokeCheck(kind: string, version: string, id: number): Promise<SmokeCheckItem> {
    const { data } = await api.post<SmokeCheckItem>(
      `${BASE}/agents/${encodeURIComponent(kind)}/${encodeURIComponent(version)}/checks/${id}/cancel`,
    )
    return data
  },
  async getSmokeChecks(kind: string, version: string): Promise<SmokeCheckHistory> {
    const { data } = await api.get<SmokeCheckHistory>(
      `${BASE}/agents/${encodeURIComponent(kind)}/${encodeURIComponent(version)}/checks`,
    )
    return data
  },

  // -- Shared Platform Lookups -----------------------------------------------
  async listPools(): Promise<ArenaPool[]> {
    const { data } = await api.get<{ items: ArenaPool[] }>('/v1/pools')
    return data.items ?? []
  },
  async listHubTracks(): Promise<HubTrackSummary[]> {
    const { data } = await api.get<{ items?: HubTrackSummary[] }>('/v1/hub/tracks')
    return data.items ?? []
  },
  async listLlmEndpoints(): Promise<LlmEndpoint[]> {
    const { data } = await api.get<LlmEndpoint[]>('/llm-endpoints')
    return Array.isArray(data) ? data : []
  },
}
