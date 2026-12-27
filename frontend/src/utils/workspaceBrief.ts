/** Keep the user's draft separate from the plan the agent last submitted. */
export interface WorkspaceBrief {
  status: string
  inference?: {
    status: 'available' | 'expired' | 'token_limit' | 'budget_exhausted' | 'unauthorized'
    tokens_used: number
    token_limit: number
    expires_at?: string | null
  }
  plan: string
  questions: { id: string; blocking?: boolean; text?: string }[]
  search_datasets: string[]
  levers: Record<string, unknown>
}

export function supportsBrief(ws: {
  status?: string; hands_off?: boolean; agent?: { capabilities?: string[] }
} | null) {
  return ws?.status === 'ready' && !ws.hands_off && !!ws.agent?.capabilities?.includes('brief')
}

export function planLimit(brief: WorkspaceBrief | null) {
  if (brief?.status !== 'drafting') return
  switch (brief.inference?.status) {
    case 'expired': return 'planExpired'
    case 'token_limit': return 'planLimit'
    case 'unauthorized': return 'planUnauthorized'
  }
}

export function briefRevision(brief: WorkspaceBrief) {
  return JSON.stringify([brief.status, brief.plan, brief.search_datasets, brief.levers, planLimit(brief)])
}

export interface PlanEdit { source: string; plan: string }

export function updatePlan(brief: WorkspaceBrief, plan: string): PlanEdit | undefined {
  if (brief.plan !== plan) return { source: briefRevision(brief), plan }
}

export function planIssue(brief: WorkspaceBrief | null, edit?: PlanEdit) {
  if (!brief) return
  if (brief.status === 'drafting' && brief.inference?.status === 'budget_exhausted') {
    return 'planBudget'
  }
  if (edit && edit.source !== briefRevision(brief)) return 'planChanged'
  if (brief.questions.some(question => question.blocking)) return 'planQuestions'
  if (brief.status === 'waiting_for_user' && !(edit?.plan ?? brief.plan).trim()) return 'emptyPlan'
}
