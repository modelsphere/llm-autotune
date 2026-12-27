import assert from 'node:assert/strict'
import test from 'node:test'

import { formatScore, tieCosts } from '../frontend/standings.ts'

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
