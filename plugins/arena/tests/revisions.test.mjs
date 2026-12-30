import assert from 'node:assert/strict'
import test from 'node:test'

import { previousBindings, resultLabel, revisionLabel } from '../frontend/revisions.ts'

const source = { revision_numbers: { a: 2, b: 3 } }

test('Track revision labels require an explicit local publication number', () => {
  assert.equal(revisionLabel(source, 'a', true), 'v2')
  assert.equal(revisionLabel({ revision_numbers: { a: 1 } }, 'a', false), 'v1')
  for (const version of [undefined, 0, -1, '3', 2.5, Infinity, true]) {
    const slot = { revision_numbers: { a: version }, target_revision: 8, binding_version: 5 }
    assert.equal(revisionLabel(slot, 'a', true), '版本未知')
  }
  assert.equal(revisionLabel(null, 'hash', false), 'Unknown version')
})

test('use one label on a matching revision and distinguish rescoring from a fresh run', () => {
  const cell = { pinned_revision_id: 'a', scoring_revision_id: 'a', status: 'completed' }
  assert.equal(resultLabel(source, cell, true), 'v2')
  assert.equal(resultLabel(source, { ...cell, scoring_revision_id: 'b' }, true), '调优 v2 · 按 v3 重判')
  assert.equal(resultLabel(source, { ...cell, scoring_revision_id: 'b' }, false), 'Tuned v2 · Rejudged on v3')
  assert.equal(resultLabel(source, { ...cell, status: 'failed', scoring_revision_id: 'b' }, false),
    'Tuned v2 · Scored v3')
  assert.equal(resultLabel(source, { ...cell, pinned_revision_id: null }, false),
    'Tuned Unknown version · Scored v2')
  assert.equal(resultLabel(source, { ...cell, scoring_revision_id: null, status: 'running' }, true), 'v2')
})

test('rollback choices show the last retirement of each revision and omit the live revision', () => {
  const rows = ['a', 'c', 'b', 'a', ''].map((revision_id, i) => ({ revision_id, archived_at: i }))
  assert.deepEqual(previousBindings({ live_revision_id: 'b', binding_history: rows }),
    [rows[3], rows[1]])
  assert.deepEqual(previousBindings(null), [])
  assert.equal(rows[0].archived_at, 0)
})
