import assert from 'node:assert/strict'
import test from 'node:test'
import { reportErrorCode } from '../src/utils/reportError.ts'

const refusal = (status, data) => ({ isAxiosError: true, response: { status, data } })

test('only a confirmed missing report shows the missing message', async () => {
  const missing = { detail: { error: 'no_such_report', report_id: 37 } }
  assert.equal(await reportErrorCode(refusal(404, missing)), 'no_such_report')
  assert.equal(await reportErrorCode(refusal(503, missing)), undefined)
  assert.equal(await reportErrorCode(refusal(404, { detail: 'The agent API is not enabled.' })), undefined)
  assert.equal(await reportErrorCode(new Error('offline')), undefined)
})

test('HTML export recognizes the renderer refusal in a JSON blob without showing server paths', async () => {
  const body = JSON.stringify({ detail: { error: 'renderer_not_built', detail: '/server/build/path' } })
  const json = new Blob([body], { type: 'application/json; charset=utf-8' })
  assert.equal(await reportErrorCode(refusal(503, json)), 'renderer_not_built')
  assert.equal(await reportErrorCode(refusal(404, json)), undefined)
  const malformed = new Blob(['not JSON'], { type: 'application/json' })
  assert.equal(await reportErrorCode(refusal(503, malformed)), undefined)
  assert.equal(await reportErrorCode(refusal(503, new Blob([body], { type: 'text/html' }))), undefined)
})
