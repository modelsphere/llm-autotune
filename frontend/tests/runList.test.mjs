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
  export const usePoll = () => ({ start() {} })
`
const { outputFiles } = await build({
  stdin: {
    contents: `export { useRunList } from './src/utils/runList.ts'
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
const { useRunList, api, ElMessageBox } =
  await import(`data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString('base64')}`)

function mount(t) {
  const job = ref(1)
  let state
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  const app = renderer.createApp({
    setup() {
      state = useRunList(computed(() => ({ job_id: job.value })))
      return () => null
    },
  })
  app.mount({})
  t.after(() => app.unmount())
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
