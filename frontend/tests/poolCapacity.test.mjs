import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { test } from 'node:test'
import { compile, createSSRApp } from 'vue'
import { renderToString } from 'vue/server-renderer'
import en from '../src/i18n/en.ts'
import zh from '../src/i18n/zh.ts'

// Render the actual check row, including branch order and both dictionaries.
const view = readFileSync(new URL('../src/components/ResourcePoolsTab.vue', import.meta.url), 'utf8')
const render = compile(view.match(/<p v-for="c in node.checks"[^>]*>[\s\S]*?<\/p>/)[0])

function capacityRow(messages, check) {
  const node = { checks: [{ key: 'capacity', status: 'fail', ...check }] }
  const t = (path, values) => path.split('.').reduce((obj, k) => obj[k], messages)
    .replace(/\{(\w+)\}/g, (_, key) => values[key])
  return renderToString(createSSRApp({ render, setup: () => ({ node, cards: 8, t }) }))
}

for (const [locale, messages, limit] of [['en', en, /4 GPUs per node/], ['zh', zh, /单节点最多 4 张/]]) {
  test(`${locale} preflight distinguishes a node limit from the aggregate GPU reading`, async () => {
    for (const gpu_free of [7, 8]) {
      const html = await capacityRow(messages, { gpu_free, per_node_limit: 4 })
      assert.match(html, limit)
      assert.ok(html.includes(locale === 'en' ? `${gpu_free} in total` : `合计最多 ${gpu_free} 张`))
    }
    assert.doesNotMatch(await capacityRow(messages, { gpu_free: 3 }), limit)
    assert.match(await capacityRow(messages, { gpu_free: 8, detail: 'legacy detail' }), /legacy detail/)
    const stale = await capacityRow(messages, { refresh_required: true, per_node_limit: 4, gpu_free: 7 })
    assert.ok(stale.includes(messages.resources.pools.capacityExpired))
  })
}
