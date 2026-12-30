import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import test from 'node:test'
import { runInNewContext } from 'node:vm'

const ui = createRequire(new URL('../../../frontend/package.json', import.meta.url))
const { compileScript, parse } = ui('vue/compiler-sfc')
const { createRenderer } = ui('vue')
const ts = ui('typescript')
const read = name => readFileSync(new URL('../frontend/' + name, import.meta.url), 'utf8')

// Mount the real dialog logic, including its version watcher, without a DOM.
function mount(t, api) {
  const mocks = {
    vue: ui('vue'), 'element-plus': { ElMessage: { error() {} } },
    '@/plugins/api': {
      api, useAuthStore: () => ({}), useI18n: () => ({ t: key => key }), apiErrorText: () => '',
      agentKey: a => a.kind + '@' + a.version, agentParams: () => ({}), invalidParam: () => '',
    },
  }
  function load(source) {
    const { outputText } = ts.transpileModule(source, {
      compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
    })
    const exports = {}
    runInNewContext(outputText, { exports, require: name => mocks[name] ?? {}, clearTimeout })
    return exports
  }
  mocks['../api'] = mocks['./api'] = load(read('api.ts'))
  mocks['../checks'] = load(read('checks.ts'))
  const { content } = compileScript(parse(read('components/EnrollmentsTab.vue')).descriptor, { id: 'test' })
  const agent = { kind: 'tuner', version: '3', hosting: 'hosted', status: 'active',
    pod: { containers: [{ image: 'example@sha256:' + 'a'.repeat(64) }] } }
  const renderer = createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  const app = renderer.createApp({ ...load(content).default, render: () => null }, {
    tournament: { slug: 'cup', status: 'open', budget: {} }, isAdmin: true, agents: [agent],
    endpoints: [], canImport: false, contextBusy: false,
  })
  app.mount({})
  t.after(() => app.unmount())
  return app._instance.setupState
}

test('a conflicting enrollment preserves edits and requires a fresh replacement decision', async t => {
  let latest = 1, verified = true
  const sent = [], checks = []
  const state = mount(t, {
    get: async url => {
      if (url.endsWith('/checks')) {
        checks.push(verified)
        return { data: { verified, items: [] } }
      }
      return { data: { items: [{ id: latest, agent_kind: 'tuner', agent: 'tuner@' + latest, status: 'active' }] } }
    },
    post: async (_, body) => {
      sent.push(body.supersedes_id)
      const code = sent.length === 1 ? 'state_conflict' : 'verification_required'
      if (sent.length === 1) latest = 2
      else verified = false
      throw { response: { data: { error: { code } } } }
    },
  })
  state.openEnroll()
  state.selectAgent('tuner@3')
  await new Promise(setImmediate)
  state.enrollForm.params = { rounds: 0 }
  for (const target of [1, 2]) {
    assert.equal(state.previous.id, target)
    assert.equal(state.enrollForm.supersede_previous, false)
    assert.equal(state.canEnroll, true)
    state.enrollForm.supersede_previous = true
    await state.submitEnroll()
    await new Promise(setImmediate)
    assert.deepEqual(sent, [1, 2].slice(0, target))
    assert.equal(state.enrollForm.params.rounds, 0)
  }
  assert.deepEqual(checks, [true, false])
  assert.equal(state.canEnroll, false)
})
