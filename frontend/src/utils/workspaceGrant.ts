import type { ResourcePool } from '../api/client'

/** Keep invalid input visible for correction. An empty field omits the cap,
 *  while zero explicitly limits tuning to the starting configuration. */
export function candidateLimitInput(text: string) {
  const value = text.trim()
  if (!value) return undefined
  return /^\d+$/.test(value) && Number.isSafeInteger(Number(value)) ? Number(value) : value
}

export function validCandidateLimit(value: unknown) {
  return value === undefined || (typeof value === 'number' && Number.isSafeInteger(value) && value >= 0)
}

export interface PlacementPin {
  pool_id: number | null
  node_ids: number[]
  gpu_type: string
}

export function workspacePools(pools: ResourcePool[], pin?: PlacementPin) {
  // Independent workspaces require GPUs. CPU-only checks use a managed grant.
  return pools.filter(pool => pool.gpu_type !== 'CPU'
    && (!pin?.gpu_type || pool.gpu_type === pin.gpu_type)
    && (!pin?.pool_id || pool.pool_id === pin.pool_id))
    .map(pool => ({
      ...pool,
      nodes: pool.nodes.filter(node => !pin?.node_ids.length || pin.node_ids.includes(node.id)),
    })).filter(pool => pool.nodes.length)
}

interface Request {
  pool?: number
  nodes: number[]
  count: number
  cards: number
  group: string
}

// Match the structural checks in control.pools.placement_groups. The free
// count is a snapshot for the user. Scheduling may wait for busy cards.
export function workspaceFit(pools: ResourcePool[], request: Request) {
  const { pool, nodes, count, cards, group } = request
  const scope = pools.filter(p => !pool || p.pool_id === pool)
  if (!scope.length || nodes.some(id => !scope.some(p => p.nodes.some(n => n.id === id)))) {
    return 'staleCandidates'
  }
  if (count > 1 && scope.every(p => p.driver !== 'ssh_docker')) return 'singleNodeOnly'

  let canQueue = false
  for (const p of scope) {
    if (count > 1 && p.driver !== 'ssh_docker') continue
    const fits = (live: boolean) => {
      const names = new Set(p.nodes.filter(n =>
        (!nodes.length || nodes.includes(n.id))
        && Math.min(n.gpu_count, n.node_gpu_max || Infinity) >= cards
        && (!live || (n.ready !== false && (n.gpus_free ?? n.gpu_count) >= cards)),
      ).map(n => n.name))
      if (names.size < count) return false
      if (count === 1 || (!group && p.gang_mode !== 'explicit')) return true
      return p.gang_groups.some(g => (!group || g.name === group)
        && g.nodes.length === count && g.nodes.every(name => names.has(name)))
    }
    if (fits(true)) return 'ready'
    if (fits(false)) canQueue = true
  }
  if (canQueue) return 'busy'
  if (count > 1 && (group || scope.every(p => p.gang_mode === 'explicit'))) return 'noGroup'
  return 'noCapacity'
}
