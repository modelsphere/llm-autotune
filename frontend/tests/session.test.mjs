import assert from 'node:assert/strict'
import { test } from 'node:test'
import { createMemoryHistory, createRouter } from 'vue-router'
import { guardSession } from '../src/router/session.ts'

const detail = '/arena/tournaments/open?tab=agents#versions'

function setup(role, slow = false) {
  const events = []
  const router = createRouter({
    history: createMemoryHistory(),
    routes: ['/login', '/runs', '/account', '/about', '/arena', '/arena/agents', '/arena/tournaments/:slug']
      .map(path => ({ path, component: async () => {
        events.push(path)
        return {}
      } })),
  })
  const auth = {
    isAuthenticated: true,
    user: null,
    async fetchMe() {
      if (slow) await new Promise(resolve => setTimeout(resolve, 5))
      events.push('session')
      if (!role) throw new Error('expired')
      this.user = { role }
    },
    logout() { this.isAuthenticated = false },
  }
  router.beforeEach(to => guardSession(router, to, auth))
  return { router, events }
}

for (const slow of [false, true]) {
  test(`contestant deep links survive a ${slow ? 'slow' : 'fast'} session response`, async () => {
    const { router, events } = setup('contestant', slow)
    await router.push(detail)
    assert.equal(router.currentRoute.value.fullPath, detail)
    await router.push('/arena/agents')
    assert.equal(router.currentRoute.value.path, '/arena/agents')
    await router.push('/account')
    assert.equal(router.currentRoute.value.path, '/account')
    assert.deepEqual(events, ['session', '/arena/tournaments/:slug', '/arena/agents', '/account'])
  })
}

test('only contestants are redirected before loading non-Arena pages', async () => {
  for (const role of ['contestant', 'admin', 'user']) {
    const { router, events } = setup(role)
    await router.push('/runs')
    assert.deepEqual(events, ['session', role === 'contestant' ? '/arena' : '/runs'])
  }
})

test('only admins load the About page, including from a bookmarked URL', async () => {
  for (const [role, path] of [['admin', '/about'], ['user', '/account'], ['contestant', '/arena'], [null, '/login']]) {
    const { router, events } = setup(role)
    await router.push('/about')
    assert.deepEqual(events, ['session', path])
  }
})

test('expired sessions keep the complete requested URL at login', async () => {
  const { router, events } = setup(null)
  await router.push(detail)
  assert.equal(router.currentRoute.value.path, '/login')
  assert.equal(router.currentRoute.value.query.redirect, detail)
  assert.deepEqual(events, ['session', '/login'])
})
