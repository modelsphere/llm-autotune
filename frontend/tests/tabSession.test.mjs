import assert from 'node:assert/strict'
import test from 'node:test'
import { api, bindSession, postLines, TOKEN_KEY } from '../src/api/client.ts'

// Model two tabs sharing storage, with the current tab's identity held in Pinia.
const shared = new Map()
const session = { token: null }
const navigations = []
Object.defineProperty(globalThis, 'localStorage', { value: {
  getItem: key => shared.get(key) ?? null,
  removeItem: key => shared.delete(key),
} })
globalThis.window = new EventTarget()
globalThis.location = {
  pathname: '/runs', search: '?run=42', hash: '#log',
  reload: () => navigations.push('reload'),
  replace: path => navigations.push(path),
}
bindSession(session)
test.beforeEach(() => {
  shared.clear()
  session.token = null
  navigations.length = 0
  api.defaults.adapter = async config => ({ config, status: 200, data: null })
})

test('anonymous requests and same-tab login keep working', async () => {
  assert.equal((await api.get('/auth/options')).config.headers.Authorization, undefined)
  shared.set(TOKEN_KEY, 'example')
  session.token = 'example'
  assert.equal((await api.get('/auth/me')).config.headers.Authorization, 'Bearer example')
  window.dispatchEvent(new Event('pageshow'))
  assert.deepEqual(navigations, [])
})

test('a changed session cancels requests even before the storage event is delivered', async () => {
  session.token = 'previous'
  shared.set(TOKEN_KEY, 'replacement')
  let calls = 0
  api.defaults.adapter = globalThis.fetch = async () => { calls++ }
  await assert.rejects(api.get('/runs'), { code: 'ERR_CANCELED' })
  await assert.rejects(postLines('/probe', () => {}), { code: 'ERR_CANCELED' })
  assert.equal(calls, 0)
  window.dispatchEvent(Object.assign(new Event('storage'), { key: TOKEN_KEY }))
  assert.deepEqual(navigations, ['reload'])
})

test('a late 401 or successful response cannot clear or populate a new session', async () => {
  for (const status of [401, 200]) {
    session.token = 'previous'
    shared.set(TOKEN_KEY, 'previous')
    api.defaults.adapter = async config => {
      session.token = 'replacement'
      shared.set(TOKEN_KEY, 'replacement')
      if (status === 401) throw { config, response: { status } }
      return { config, status, data: 'old response' }
    }
    await assert.rejects(api.get('/runs'), { code: 'ERR_CANCELED' })
    assert.equal(shared.get(TOKEN_KEY), 'replacement')
    assert.deepEqual(navigations, [])
  }
})

test('an expired current session is cleared and retains the full destination', async () => {
  session.token = 'expired'
  shared.set(TOKEN_KEY, 'expired')
  api.defaults.adapter = async config => { throw { config, response: { status: 401 } } }
  await assert.rejects(api.get('/runs'))
  assert.equal(shared.has(TOKEN_KEY), false)
  assert.deepEqual(navigations, ['/login?redirect=%2Fruns%3Frun%3D42%23log'])
})

test('requests keep the identity visible at dispatch, including same-turn sign-in', async () => {
  shared.set(TOKEN_KEY, 'previous')
  session.token = 'previous'
  let sent
  api.defaults.adapter = async config => {
    sent = config.headers.Authorization
    return { config, status: 200, data: null }
  }
  const request = api.get('/runs')
  shared.set(TOKEN_KEY, 'replacement')
  session.token = 'replacement'
  await assert.rejects(request, { code: 'ERR_CANCELED' })
  assert.equal(sent, 'Bearer previous')
})
