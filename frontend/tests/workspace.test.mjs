import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  activeAgents, agentKey, findHandoff, handoffKey, invalidParam, isFinal, paramDefaults,
} from '../src/utils/workspace.ts'

test('active versions stay distinct and each version gets only its own defaults', () => {
  const v1 = { kind: 'a', version: '1', status: 'active', params_schema: {
    required: ['mode'], properties: {
      flag: { type: 'boolean', default: false }, rounds: { type: 'integer', default: 0, minimum: 0 },
      mode: { enum: ['auto', 'once'] },
    },
  } }
  const v2 = { kind: 'a', version: '2', status: 'active' }
  assert.deepEqual(activeAgents([v1, v2, { ...v2, version: '3', status: 'archived' }]).map(agentKey),
    ['a@2', 'a@1'])
  assert.deepEqual(paramDefaults(v1), { flag: false, rounds: 0 })
  assert.deepEqual(paramDefaults(v2), {})
  assert.equal(invalidParam(v1, {}), 'mode')
  assert.equal(invalidParam(v1, { mode: 'auto', rounds: 1.2 }), 'rounds')
  assert.equal(invalidParam(v1, { mode: 'once', rounds: -1 }), 'rounds')
  assert.equal(invalidParam(v1, { mode: 'once', rounds: 0, flag: false }), undefined)
})

test('an entry requires a declared final and successful remeasurement', () => {
  assert.equal(isFinal({ declared: 'best', final_check: { status: 'passed' } }), false)
  assert.equal(isFinal({ declared: 'final', final_check: { status: 'running' } }), false)
  assert.equal(isFinal({ declared: 'final', final_check: { status: 'passed' } }), true)
})

test('handoffs survive track rename and ignore reused slugs, other evidence and failed retries', () => {
  const target = { track: 'new', track_id: 2 }
  const sent = { id: '8', status: 'done', evidence: { workspace: { id: '1', result: '4' } },
    to: { track: { slug: 'old' } }, outcome: { entry: '13', track_id: 2 } }
  const failed = { ...sent, id: '9', status: 'failed', to: { track: { slug: 'new', track_id: 2 } }, outcome: null }
  assert.equal(findHandoff([failed, sent], '1', '4', target), sent)
  assert.equal(findHandoff([sent], '1', '5', target), undefined)
  assert.equal(findHandoff([sent], '1', '4', { track: 'old', track_id: 3 }), undefined)
  const key = handoffKey('1', '4', target)
  assert.equal(key, handoffKey('1', '4', { track: 'old', track_id: 2 }))
  assert.notEqual(key, handoffKey('1', '4', target, failed))
})
