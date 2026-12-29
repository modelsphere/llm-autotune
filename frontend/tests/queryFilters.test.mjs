import assert from 'node:assert/strict'
import test from 'node:test'
import { createRenderer, nextTick } from 'vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import { useQueryFilters } from '../src/utils/queryFilters.ts'

test('the Runs menu clears a legacy filter while drawer navigation preserves the list', async t => {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/runs', component: {} }],
  })
  await router.push('/runs?campaign=4&campaign=9&run=1')
  let filters
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  const app = renderer.createApp({
    setup() {
      filters = useQueryFilters(['status', 'job', 'campaign'])
      return () => null
    },
  })
  app.use(router)
  app.mount({})
  t.after(() => app.unmount())
  const initial = filters.selected.value
  assert.deepEqual(initial.campaign, ['4', '9'])
  await router.replace('/runs?campaign=4&campaign=9&run=2')
  assert.equal(filters.selected.value, initial)

  const changed = Promise.withResolvers()
  router.afterEach(changed.resolve)
  filters.selected.value = { ...initial, status: ['live'] }
  await changed.promise
  assert.equal(router.currentRoute.value.query.run, '2')
  assert.deepEqual(router.currentRoute.value.query.status, ['live'])
  await router.push('/runs')
  await nextTick()
  assert.deepEqual(filters.selected.value, { status: [], job: [], campaign: [] })
  assert.equal(router.currentRoute.value.fullPath, '/runs')
})
