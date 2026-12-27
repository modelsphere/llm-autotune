import assert from 'node:assert/strict'
import test from 'node:test'

import { TrackPreview } from '../frontend/trackPreview.ts'

test('a delayed response cannot replace the newly selected track and reference', async () => {
  const preview = new TrackPreview()
  const old = Promise.withResolvers()
  const previous = preview.load(() => old.promise, String)
  await preview.load(async () => ({ track: 'b', reference: null }), String)
  old.resolve({ track: 'a', reference: 1 })
  await previous
  assert.deepEqual(preview.data, { track: 'b', reference: null })
})

test('editing a draft revokes the pending preview even before a new request', async () => {
  const preview = new TrackPreview()
  const pending = preview.load(async () => ({ preview_id: 'draft A' }), String)
  preview.clear()
  await pending
  assert.equal(preview.pending, false)
  assert.equal(preview.data, null)
})

test('a stale failure cannot end a newer preflight, and retry clears the current error', async () => {
  const preview = new TrackPreview()
  const first = preview.load(async () => { throw 'old failure' }, String)
  const check = Promise.withResolvers()
  const second = preview.load(() => check.promise, String)
  await first
  assert.equal(preview.pending, true)
  assert.equal(preview.error, '')
  check.reject('try again')
  await second
  assert.equal(preview.error, 'try again')
  await preview.load(async () => ({ ok: true }), String)
  assert.equal(preview.error, '')
  assert.equal(preview.data.ok, true)
})
