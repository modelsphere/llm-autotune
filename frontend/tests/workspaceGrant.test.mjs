import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  candidateLimitInput, validCandidateLimit, workspaceFit, workspacePools,
} from '../src/utils/workspaceGrant.ts'

test('a blank cap is omitted and zero is independent of concurrent deployments', () => {
  const request = input => JSON.parse(JSON.stringify({
    max_deployments: 2, max_candidates: candidateLimitInput(input),
  }))
  assert.deepEqual(request('  '), { max_deployments: 2 })
  assert.deepEqual(request('0'), { max_deployments: 2, max_candidates: 0 })
  assert.deepEqual(request(' 03 '), { max_deployments: 2, max_candidates: 3 })
})

test('candidate limits reject malformed inputs and require numbers in manual JSON', () => {
  for (const text of ['-1', '0.5', '1e2', 'two', '9007199254740993']) {
    assert.equal(validCandidateLimit(candidateLimitInput(text)), false)
  }
  for (const raw of [null, false, '0', '', -1, 2.1, NaN, Infinity]) {
    assert.equal(validCandidateLimit(raw), false)
  }
  for (const raw of [undefined, 0, 2]) assert.equal(validCandidateLimit(raw), true)
})

const pool = {
  pool_id: 1, driver: 'ssh_docker', gpu_type: 'RTX3090', gang_mode: 'dynamic', gang_groups: [],
  nodes: [1, 2, 3].map(id => ({ id, name: 'n' + id, gpu_count: 4, ready: true, gpus_free: 3 })),
}
const request = { count: 2, cards: 2, nodes: [], group: '' }

test('CPU pools and nodes outside a track pin never enter GPU choices', () => {
  const pools = [pool, { ...pool, pool_id: 2, gpu_type: 'CPU' }]
  assert.deepEqual(workspacePools(pools), [pool])
  assert.deepEqual(workspacePools(pools, { node_ids: [1] })[0].nodes, [pool.nodes[0]])
  assert.deepEqual(workspacePools(pools, { node_ids: [], pool_id: 9 }), [])
  assert.equal(workspaceFit([pool], { ...request, nodes: [1, 2, 99] }), 'staleCandidates')
})

test('a busy grant can queue, while an impossible topology cannot start', () => {
  assert.equal(workspaceFit([pool], request), 'ready')
  assert.equal(workspaceFit([pool], { ...request, cards: 4 }), 'busy')
  assert.equal(workspaceFit([pool], { ...request, cards: 5 }), 'noCapacity')
  const k8s = { ...pool, driver: 'k8s' }
  assert.equal(workspaceFit([k8s], request), 'singleNodeOnly')
  assert.equal(workspaceFit([k8s], { ...request, count: 1 }), 'ready')
  assert.equal(workspaceFit([pool, k8s], request), 'ready')
})

test('explicit groups require all members in one pool and enough cards on each', () => {
  const explicit = { ...pool, gang_mode: 'explicit', gang_groups: [{ name: 'pair', nodes: ['n1', 'n2'] }] }
  assert.equal(workspaceFit([explicit], request), 'ready')
  assert.equal(workspaceFit([explicit], { ...request, nodes: [2, 3] }), 'noGroup')
  assert.equal(workspaceFit([explicit], { ...request, group: 'missing' }), 'noGroup')
  const busy = { ...explicit, nodes: [{ ...pool.nodes[0], ready: false }, ...pool.nodes.slice(1)] }
  assert.equal(workspaceFit([busy], request), 'busy')
})
