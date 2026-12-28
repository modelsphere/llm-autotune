import assert from 'node:assert/strict'
import { after, test } from 'node:test'
import { createServer } from 'vite'

const vite = await createServer({
  configFile: false,
  optimizeDeps: { noDiscovery: true, include: [] },
  server: { middlewareMode: true, ws: false, watch: null },
})
after(() => vite.close())
const charts = await vite.ssrLoadModule('/src/report/charts.ts')
const tables = await vite.ssrLoadModule('/src/report/tables.ts')

test('replay charts read directional cache rates and frozen reports without rewriting either', () => {
  const check = (metrics) => {
    const before = structuredClone(metrics)
    const scenario = { key: 'replay', kind: 'replay', summary: { concurrency: 2 }, metrics }
    const doc = {
      baseline: { run_id: 1, label: 'reference', launch: { cards: 8 }, results: { scenarios: [scenario] } },
      attempts: [],
    }
    const option = charts.agenticChart(doc, 'en', new Map(), 'replay', 900)
    assert.deepEqual(metrics, before)
    return option.series[0].data.map(({ value }) => value)
  }
  assert.deepEqual(check({ cached_tpm: 120, uncached_input_tpm: 480, output_tpm: 1200 }), [8, 2, 20])
  assert.deepEqual(check({ cached_tpm: 120, uncached_tpm: 480, output_tpm: 1200 }), [8, 2, 20])
  assert.deepEqual(check({ cached_input_tpm: 120, uncached_input_tpm: 480, output_tpm: 1200 }), [8, 2, 20])
  assert.deepEqual(check({ cached_input_tpm: null, cached_tpm: 120, uncached_input_tpm: 0 }), [0, null, null])
})
test('timed replay never borrows the closed concurrency or the normalized throughput scale', () => {
  const s = { kind: 'replay', key: 'replay', best_level: {}, levels: [], summary: {
    schedule: 'timed', concurrency: null, schedule_lag_p99_s: 0.25, equivalent_tpm: 8123, fell_behind: false,
  } }
  const doc = {
    benchmark: { modules: [{ key: 'replay', params: { concurrency: 4, schedule: 'timed' } }], platform: {} },
    baseline: { run_id: 1, launch: { cards: 2 }, results: { status: "measured", headline: {}, verdicts: [], scenarios: [s] } }, attempts: [],
  }
  const show = (lang) => tables.scenariosTable(doc, lang) + tables.summaryTable(doc, lang, new Map())
  assert.match(show('zh'), /按时间戳回放/)
  assert.doesNotMatch(show('zh'), /固定并发|并发 [04]/)
  assert.match(show('en'), /On time/)
  assert.match(show('en'), /8,123/)
  assert.match(show('en'), /0.250/)
  s.summary.fell_behind = true
  assert.match(show('en'), /Behind/)
  delete s.summary.schedule
  s.summary.concurrency = 4
  assert.doesNotMatch(show('en'), /concurrency 4|fixed concurrency/i)
  s.summary = { schedule: 'closed', concurrency: 12, window: 'steady_state' }
  assert.match(show('en'), /concurrency (of )?12/)
  assert.match(show('en'), /Steady state/)
})

test('BFCL tables identify the two latency clocks and preserve zero passed cases', () => {
  const s = { kind: 'bfcl', key: 'bfcl_v4', best_level: {}, levels: [], summary: { case_concurrency: 2 },
    metrics: { first_token_p90_ms: 381, ttft_p90_ms: 29755, passed_cases_per_hour: 0 } }
  const doc = {
    baseline: { run_id: 1, launch: { cards: 2 }, results: { status: "measured", headline: {}, verdicts: [], scenarios: [s] } }, attempts: [],
  }
  const html = tables.bfclTable(doc, 'en', new Map())
  assert.match(html, /First generated token p90/)
  assert.match(html, /First answer token p90/)
  assert.match(html, />0<.*>381<.*>29,755</)
})
