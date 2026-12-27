import assert from 'node:assert/strict'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { build } from 'esbuild'
import { computed, createRenderer, nextTick, ref } from 'vue'

// Mount the same composable used on both run lists, with no DOM, timer or network.
const stubs = `
  export const api = {}
  export const ElMessageBox = {}
  export const ElMessage = { success() {}, error() {}, info() {} }
  export const useI18n = () => ({ t: key => key })
  export const usePoll = () => ({ start() {}, stop() {} })
`
const { outputFiles } = await build({
  stdin: {
    contents: `export { useJobDetail, useRunList } from './src/utils/runList.ts'
      export { api, ElMessageBox } from 'element-plus'`,
    resolveDir: fileURLToPath(new URL('..', import.meta.url)),
  },
  bundle: true, write: false, platform: 'node', format: 'esm',
  plugins: [{
    name: 'run-list',
    setup(build) {
      build.onResolve({ filter: /^vue$/ }, () => ({ path: import.meta.resolve('vue'), external: true }))
      build.onResolve({ filter: /^(element-plus|\.\.\/api\/client|\.\.\/i18n|\.\/poll)$/ },
        () => ({ path: 'stubs', namespace: 'test' }))
      build.onLoad({ filter: /.*/, namespace: 'test' }, () => ({ contents: stubs }))
    },
  }],
})
const { useJobDetail, useRunList, api, ElMessageBox } =
  await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString('base64')}`)

function mountState(t, create) {
  let state
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  const app = renderer.createApp({
    setup() {
      state = create()
      return () => null
    },
  })
  app.mount({})
  t.after(() => app.unmount())
  return state
}

function mountJob(t, scope) {
  return mountState(t, () => useJobDetail(computed(() => new URLSearchParams(scope.value))))
}

test('a single job has its own status even without runs, and older requests cannot replace it', async t => {
  const first = Promise.withResolvers()
  const calls = []
  const scope = ref('job_id=1')
  const failed = { id: '2', status: 'failed', runs: [], failure: { reason: 'unplaceable' } }
  api.get = path => {
    calls.push(path)
    return path.endsWith('/1') ? first.promise : { data: failed }
  }
  const details = mountJob(t, scope)
  scope.value = 'job_id=2&status=failed'
  await nextTick()
  first.resolve({ data: { id: '1', status: 'done' } })
  await first.promise
  assert.deepEqual(details.job.value, failed)
  for (const q of ['job_id=1&job_id=2', 'job_id=1&campaign_id=3', 'job_id=abc', '']) {
    scope.value = q
    await nextTick()
    assert.equal(details.job.value, undefined)
  }
  assert.deepEqual(calls, ['/v1/jobs/1', '/v1/jobs/2'])
})

test('retrying job details clears stale outcomes and keeps server metrics and requested GPUs', async t => {
  const previous = { id: '4', status: 'queued', runs: ['3'] }
  api.get = () => ({ data: previous })
  const details = mountJob(t, ref('job_id=4'))
  await nextTick()
  assert.equal(details.job.value.cards, undefined)
  api.get = async () => { throw { response: { data: { error: { message: 'Unavailable' } } } } }
  await details.load()
  assert.equal(details.error.value, 'Unavailable')
  assert.equal(details.job.value, undefined)
  const measured = {
    ...previous, status: 'done', cards: 4,
    measurements: [{ module: 'guidellm', metrics: { output_tpm_per_gpu: 13500, error_rate: 0 } }],
  }
  api.get = () => ({ data: measured })
  await details.load()
  assert.equal(details.error.value, '')
  assert.deepEqual(details.job.value, measured)
})

function mount(t) {
  const job = ref(1)
  const state = mountState(t, () => useRunList(computed(() => ({ job_id: job.value }))))
  return { ...state, job }
}

test('old responses and failed filters cannot leave actions on the wrong job', async t => {
  const first = Promise.withResolvers()
  api.get = (_, { params }) => params.job_id === 1 ? first.promise : { data: [{ id: 2 }] }
  const list = mount(t)
  list.job.value = 2
  await nextTick()
  first.resolve({ data: [{ id: 1 }] })
  await first.promise
  assert.deepEqual(list.runs.value, [{ id: 2 }])
  api.get = async () => { throw { response: { data: { detail: 'Request failed' } } } }
  list.job.value = 3
  await nextTick()
  assert.deepEqual(list.runs.value, [])
  assert.equal(list.error.value, 'Request failed')
  api.get = async () => ({ data: [{ id: 3 }] })
  await list.load()
  assert.equal(list.error.value, '')
  assert.deepEqual(list.runs.value, [{ id: 3 }])
})

test('check permission again after the prompt and support older servers without can_stop', async t => {
  const run = { id: 3, job_id: 1, status: 'benching' }
  api.get = async () => ({ data: [run] })
  const posts = []
  api.post = async path => posts.push(path)
  const list = mount(t)
  await nextTick()
  assert.equal(list.canStop(run), true)
  assert.equal(list.canStop({ ...run, status: 'succeeded' }), false)
  const dialog = Promise.withResolvers()
  ElMessageBox.confirm = () => dialog.promise
  const pending = list.stopRun(run)
  api.get = async () => ({ data: [{ ...run, can_stop: false }] })
  await list.load()
  dialog.resolve()
  await pending
  assert.equal(list.canStop(list.runs.value[0]), false)
  assert.deepEqual(posts, [])
  api.get = async () => ({ data: [run] })
  await list.load()
  await list.stopRun(run)
  assert.deepEqual(posts, ['/runs/3/stop'])
})
