import assert from 'node:assert/strict'
import { test } from 'node:test'
import { nodeCapacityHint, preflightCapacityHint } from '../src/utils/capacityHints.ts'
import { workspaceFit } from '../src/utils/workspaceGrant.ts'

test('missing Kubernetes data is distinct from a known busy node or an SSH node', () => {
  const node = { driver: 'k8s', ready: false, gpu_free: null, gpus_free: 0 }
  assert.equal(nodeCapacityHint(node), 'freeUnknown')
  assert.equal(nodeCapacityHint({ ...node, gpu_free: 0 }), 'notReady')
  assert.equal(nodeCapacityHint({ ...node, driver: 'ssh_docker', ready: true }), 'freeCards')
})

test('a stale snapshot can warn without preventing a request that fits the registered quota', () => {
  for (const free of [0, 1]) {
    const node = {
      driver: 'k8s', name: 'n', id: 1, gpu_count: 3, node_gpu_max: 4,
      ready: free > 0, gpu_free: free, gpus_free: free,
    }
    const pools = [{ driver: 'k8s', pool_id: 1, nodes: [node] }]
    const grant = { count: 1, cards: 2, nodes: [1], group: '' }
    assert.equal(nodeCapacityHint(node), free ? 'freeCards' : 'notReady')
    assert.equal(workspaceFit(pools, grant), 'busy')
    assert.equal(workspaceFit(pools, { ...grant, cards: 4 }), 'noCapacity')
  }
})

test('an availability pass alone cannot imply a GPU capacity check', () => {
  const result = { all_ok: true, nodes: [{ checks: [{ key: 'availability', status: 'pass' }] }] }
  assert.equal(preflightCapacityHint('k8s', 0, null), 'capacitySkipped')
  assert.equal(preflightCapacityHint('k8s', 2, result), 'capacitySkipped')
  result.nodes[0].checks.push({ key: 'capacity', status: 'fail' })
  assert.equal(preflightCapacityHint('k8s', 2, result), 'capacitySnapshot')
  assert.equal(preflightCapacityHint('ssh_docker', 2, result), 'capacityRegistered')
})
