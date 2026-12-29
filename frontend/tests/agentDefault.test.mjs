import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { runInNewContext } from 'node:vm'
import ts from 'typescript'
import * as vue from 'vue'
import { compileScript, parse } from 'vue/compiler-sfc'
import * as apiError from '../src/utils/apiError.ts'
import * as workspace from '../src/utils/workspace.ts'

const file = new URL('../src/components/AgentDefaultSettings.vue', import.meta.url)
const { descriptor } = parse(readFileSync(file, 'utf8'))
const { content } = compileScript(descriptor, { id: 'agent-default' })
const { outputText } = ts.transpileModule(content, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
})

function mount(t, api) {
  const modules = {
    vue, '../api/client': { api }, '../utils/workspace': workspace, '../utils/apiError': apiError,
    '../i18n': { useI18n: () => ({ t: key => key }) },
    'element-plus': { ElMessage: { success() {} } },
  }
  const exports = {}
  runInNewContext(outputText, { exports, require: name => modules[name] ?? {} })
  const renderer = vue.createRenderer({ createComment: () => ({}), insert() {}, remove() {} })
  const app = renderer.createApp({ ...exports.default, render: () => null })
  app.mount({})
  t.after(() => app.unmount())
  return app._instance.setupState
}

for (const failure of ['conflict', 'oversized', 'archived']) {
  test('rejected manifest clears the pending default (' + failure + ')', async t => {
    const saved = { kind: 'tuner', version: '1', params: { rounds: 1 } }
    const next = { kind: 'tuner', version: '2', params: { rounds: 2 } }
    const registered = {
      kind: 'tuner', version: '2', hosting: 'hosted', status: 'active',
      params_schema: { properties: { rounds: { type: 'integer', default: 4 } } },
      pod: { containers: [{ image: 'example@sha256:' + 'a'.repeat(64) }] },
    }
    const writes = []
    const state = mount(t, {
      get: async () => ({ data: { items: [{ ...registered, version: '1' }], default_agent: saved } }),
      post: async (_, file) => {
        if (file.invalid && failure === 'conflict') throw new Error('conflict')
        const status = file.invalid ? 'archived' : 'active'
        return { data: { registered: { ...registered, status }, agent: next } }
      },
      put: async (_, agent) => {
        writes.push(agent.version)
        return { data: { default_agent: agent } }
      },
    })
    await vue.nextTick()
    state.picker = { files: [{ size: 128 }] }
    await state.importFile()
    assert.equal(state.params.rounds, 2)
    state.picker = { files: [{ size: failure === 'oversized' ? 65537 : 128, invalid: true }] }
    await state.importFile()
    assert.ok(state.error)
    await state.save()
    assert.deepEqual(writes, [])
    assert.equal(state.saved.version, '1')
    assert.equal(state.selected, undefined)
    state.select('tuner@2')
    assert.equal(state.params.rounds, 4)
    state.picker = { files: [{ size: 128 }] }
    await state.importFile()
    await state.save()
    assert.deepEqual(writes, ['2'])
    assert.equal(state.saved.params.rounds, 2)
  })
}
