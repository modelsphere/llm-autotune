import type { LeaderboardRow, LeaderboardTrackCell, TournamentScoring } from './types'

export function configurationMatch(cell: LeaderboardTrackCell) {
  if (cell.status !== 'completed' || !cell.feasible || !cell.final_config_id) return ''
  if (cell.matches_start_config) return cell.matches_reference_config ? 'both' : 'start'
  return cell.matches_reference_config ? 'reference' : ''
}

// The board identifies owners by username. The API enforces visibility by ID.
export function showWorkspaceLink(owner: string, user?: { role: string; username: string } | null) {
  return user?.role === 'admin' || (user?.role === 'user' && !!owner && owner === user.username)
}

const ratios = new Intl.NumberFormat('en-US', {
  minimumFractionDigits: 2, maximumFractionDigits: 6, useGrouping: false,
})
const percentages = new Intl.NumberFormat('en-US', {
  minimumFractionDigits: 1, maximumFractionDigits: 6, useGrouping: false,
})

// Keep the precision used for ranking. Rounding two distinct results to the
// same display value makes it look as though a cost rule broke the tie.
export function formatScore(value: number | null, scoring: TournamentScoring) {
  if (value == null || !Number.isFinite(value)) return '—'
  if (scoring.aggregator === 'points') return `${value} pts`
  if (scoring.aggregator === 'pairwise_win_rate') return percentages.format(value * 100) + '%'
  if (scoring.normalizer === 'pct_gain') {
    return (value > 0 ? '+' : '') + percentages.format(value) + '%'
  }
  if (scoring.normalizer === 'ratio_to_reference') return ratios.format(value) + '×'
  return ratios.format(value)
}

// Rows without an official rank never participate in a tie.
export function tieCosts(rows: LeaderboardRow[], scoring: TournamentScoring) {
  const seen = new Set<number>()
  const tied = new Set<number>()
  for (const { score, rank } of rows) {
    if (rank == null || score == null) continue
    if (seen.has(score)) tied.add(score)
    seen.add(score)
  }
  const costs = new Map<number, string>()
  for (const row of rows) {
    if (row.rank == null || row.score == null || !tied.has(row.score)) continue
    const values = scoring.tie_breakers.flatMap(key => {
      if (key === 'gpu_hours' && row.usage.gpu_hours != null) return [row.usage.gpu_hours + ' GPU·h']
      if (key === 'llm_cost_usd' && !row.llm_cost_tie_skipped && row.usage.llm_cost_usd != null) {
        return ['$' + row.usage.llm_cost_usd.toFixed(6)]
      }
      return []
    })
    if (values.length) costs.set(row.enrollment_id, values.join(' → '))
  }
  return costs
}
