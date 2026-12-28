import type { Machine, PoolPreflight } from '../api/client'

// The API conservatively returns gpus_free=0 when a Kubernetes reading is
// missing. Preserve that distinction in the label without changing admission.
export function nodeCapacityHint(node: Machine) {
  if (node.driver === 'k8s' && node.gpu_free == null) return 'freeUnknown'
  if (node.ready === false) return 'notReady'
  return node.gpus_free != null ? 'freeCards' : ''
}

// Describe the checks actually returned once the response is available.
export function preflightCapacityHint(driver: string, cards: number, result: PoolPreflight | null) {
  const checked = result
    ? result.nodes.some(node => node.checks.some(check => check.key === 'capacity'))
    : cards > 0
  if (!checked) return 'capacitySkipped'
  return driver === 'k8s' ? 'capacitySnapshot' : 'capacityRegistered'
}
