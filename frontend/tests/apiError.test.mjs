import assert from 'node:assert/strict'
import { test } from 'node:test'
import { apiErrorText } from '../src/utils/apiError.ts'

const message = data => apiErrorText({ response: { data } }, 'Action failed')

test('Arena keeps the v1 refusal and distinct field guidance without exposing input', () => {
  const problem = { path: '/pool', message: 'Select a compatible pool', input: 'private' }
  assert.equal(message({ error: {
    code: 'handoff_failed',
    message: 'No compatible node',
    problems: [problem, problem, null, { message: 'No compatible node' }],
    details: { private: 'raw response' },
  } }), 'No compatible node · /pool · Select a compatible pool')
  assert.equal(message({ error: { code: 'conflict', message: 'Preview again' } }), 'Preview again')
  assert.equal(message({ error: { problems: [problem] } }), '/pool · Select a compatible pool')
})

test('FastAPI detail and network fallbacks still work', () => {
  assert.equal(message({ detail: 'Unavailable' }), 'Unavailable')
  assert.equal(message({ detail: { message: 'Try again' } }), 'Try again')
  assert.equal(message({ detail: [{ loc: ['body', 'cards'], msg: 'Value error, too few' }] }),
    'cards: too few')
  assert.equal(message({ error: { problems: [{}], code: 'invalid' } }), 'Action failed')
  assert.equal(apiErrorText(new Error('offline'), 'Please retry'), 'Please retry')
})

test('text-mode log requests recognize JSON refusals and never echo raw response bodies', () => {
  assert.equal(message(JSON.stringify({ error: { message: 'Worker unavailable' } })), 'Worker unavailable')
  assert.equal(message('{"detail":"Permission denied"}'), 'Permission denied')
  assert.equal(message('<html>upstream error</html>'), 'Action failed')
  assert.equal(message('not JSON'), 'Action failed')
})
