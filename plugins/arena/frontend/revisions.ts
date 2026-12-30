import type { ArenaTrackSlot, LeaderboardTrackCell } from './types'

type Source = { revision_numbers?: Record<string, number> } | null | undefined

/** Numbers are scoped to one Track. Neither Target versions nor slot counters are Track versions. */
export function revisionLabel(source: Source, id: string | null | undefined, zh: boolean): string {
  const n = id ? source?.revision_numbers?.[id] : undefined
  if (typeof n === 'number' && Number.isSafeInteger(n) && n > 0) return `v${n}`
  return zh ? '版本未知' : 'Unknown version'
}

export function resultLabel(source: Source, cell: LeaderboardTrackCell, zh: boolean): string {
  const tuned = cell.pinned_revision_id
  const scored = cell.scoring_revision_id
  const first = revisionLabel(source, tuned, zh)
  if (!scored || scored === tuned) return first
  const next = revisionLabel(source, scored, zh)
  // An Arena run keeps its original measurement. A changed scoring revision rejudges it.
  if (!tuned || cell.status !== 'completed') {
    return zh ? `调优 ${first} · 计分 ${next}` : `Tuned ${first} · Scored ${next}`
  }
  return zh ? `调优 ${first} · 按 ${next} 重判` : `Tuned ${first} · Rejudged on ${next}`
}

export function previousBindings(slot?: ArenaTrackSlot | null) {
  const seen = new Set([slot?.live_revision_id])
  return [...(slot?.binding_history ?? [])].reverse().filter(row => {
    if (!row.revision_id || seen.has(row.revision_id)) return false
    seen.add(row.revision_id)
    return true
  })
}
