import assert from 'node:assert/strict'
import test from 'node:test'

import { configurationMatch, formatScore, showWorkspaceLink, tieCosts } from '../frontend/standings.ts'

test('workspace links are for administrators and regular users viewing their own entry', () => {
  const user = { role: 'user', username: 'alice' }
  assert.ok(showWorkspaceLink('alice', user))
  assert.equal(showWorkspaceLink('bob', user), false)
  assert.ok(showWorkspaceLink('bob', { ...user, role: 'admin' }))
  assert.equal(showWorkspaceLink('alice', { ...user, role: 'contestant' }), false)
  assert.equal(showWorkspaceLink('alice', null), false)
})

const rules = {
  aggregator: 'weighted_mean',
  normalizer: 'ratio_to_reference',
  tie_breakers: ['llm_cost_usd', 'gpu_hours'],
}

test('the leaderboard score uses its own units and keeps six decimal places when needed', () => {
  assert.equal(formatScore(1, rules), '1.00×')
  assert.equal(formatScore(1.000001, rules), '1.000001×')
  const pct = { ...rules, normalizer: 'pct_gain' }
  assert.equal(formatScore(25, pct), '+25.0%')
  assert.equal(formatScore(-0.000001, pct), '-0.000001%')
  assert.equal(formatScore(0.333333, { ...rules, aggregator: 'pairwise_win_rate' }), '33.3333%')
  assert.equal(formatScore(0, { ...rules, aggregator: 'points' }), '0 pts')
  assert.equal(formatScore(null, rules), '—')
})

const entry = (enrollment_id, rank, score) => ({
  enrollment_id, rank, score, usage: { gpu_hours: 0.0001, llm_cost_usd: 0.000002 },
})

test('compare only equal scores with official ranks, even if sorted by efficiency', () => {
  const rows = [entry(1, 2, 1), entry(2, null, 1), entry(3, 1, 1.000001), entry(4, 2, 1)]
  assert.equal(tieCosts(rows.slice(0, 3), rules).size, 0)
  assert.deepEqual([...tieCosts(rows, rules)], [
    [1, '$0.000002 → 0.0001 GPU·h'],
    [4, '$0.000002 → 0.0001 GPU·h'],
  ])
})

test('honor the cost order, keep zeroes and omit empty or legacy-only cost lists', () => {
  const rows = [entry(1, 1, 1), entry(2, 2, 1)]
  rows[0].usage = { gpu_hours: 0, llm_cost_usd: 0 }
  const reversed = { ...rules, tie_breakers: ['gpu_hours', 'llm_cost_usd'] }
  assert.equal(tieCosts(rows, reversed).get(1), '0 GPU·h → $0.000000')
  assert.equal(tieCosts(rows, { ...rules, tie_breakers: [] }).size, 0)
  assert.equal(tieCosts(rows, { ...rules, tie_breakers: ['enrolled_at'] }).size, 0)
})

test('the server can skip USD for every tied entry while retaining GPU hours', () => {
  const rows = [entry(1, 1, 1), entry(2, 2, 1)]
  for (const row of rows) row.llm_cost_tie_skipped = true
  rows[0].usage = { gpu_hours: 1, llm_cost_usd: 0.1 }
  rows[1].usage = { gpu_hours: 2, llm_cost_usd: null }
  assert.deepEqual([...tieCosts(rows, rules).values()], ['1 GPU·h', '2 GPU·h'])
  assert.equal(tieCosts(rows, { ...rules, tie_breakers: ['llm_cost_usd'] }).size, 0)
})

test('show configuration matches only for completed, qualifying results with evidence', () => {
  const c = { status: 'completed', feasible: true, final_config_id: 8, measured_ratio: 1.032013 }
  assert.equal(configurationMatch(c), '')
  const start = { ...c, matches_start_config: true }
  const ref = { ...c, matches_reference_config: true }
  const both = { ...start, ...ref }
  assert.equal(configurationMatch(start), 'start')
  assert.equal(configurationMatch(ref), 'reference')
  assert.equal(configurationMatch(both), 'both')
  assert.equal(configurationMatch({ ...both, status: 'failed' }), '')
  assert.equal(configurationMatch({ ...both, feasible: false }), '')
  assert.equal(configurationMatch({ ...both, final_config_id: null }), '')
  assert.equal(configurationMatch({ ...both, measured_ratio: 0.95, floor_applied: true }), 'both')
})
