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

function ranking() {
  const key = 'perf_guidellm_sweep'
  const run = (run_id, ranking_value, total_tps_per_gpu) => ({
    run_id, label: 'run ' + run_id, launch: { cards: 2 },
    results: {
      status: 'measured', headline: { ranking_metric: key + '.output_tps', ranking_value },
      scenarios: [{ key, kind: 'sweep', metrics: { reported_concurrency: 4 },
        best_level: { concurrency: 4, total_tps_per_gpu } }],
    },
  })
  const deltas = {
    comparison: { direction: 'maximize', unit: null, gain: 0.10 },
    scenarios: [{ key, best_level: { total_tps_per_gpu: { pct: 8.57, improved: true } } }],
  }
  return { comparable: true, catalog: { output_tps: { unit: 'tok/s' } },
    baseline: run(1, 100, 175), attempts: [{ ...run(2, 110, 190), deltas }] }
}

test('summary keeps ranking gain separate from normalized capacity', () => {
  const doc = ranking()
  const original = structuredClone(doc)
  const show = lang => tables.summaryTable(doc, lang, new Map([[2, 'Hub <verification>']]))
  assert.match(show('en'), /Ranking metric.*Value \(tok\/s\).*Gain vs baseline/)
  assert.match(show('en'), /Hub &lt;verification&gt;.*perf_guidellm_sweep.output_tps.*Higher is better.*>110<.*\+10\.0%/)
  assert.match(show('en'), /Normalized total throughput.*1,520.*\+8\.6%/)
  assert.match(show('zh'), /排名指标.*相对基线提升.*越高越好.*\+10\.0%.*归一化总吞吐.*\+8\.6%/)
  assert.deepEqual(doc, original)
  delete doc.attempts[0].deltas.comparison
  assert.doesNotMatch(show('en'), /Ranking metric/)
  assert.match(show('en'), /\+8\.6%/)
})

test('summary displays Core gain for lower-is-better, ties and unavailable comparisons', () => {
  const doc = ranking()
  const a = doc.attempts[0]
  for (const r of [doc.baseline, a]) r.results.headline.ranking_metric = 'ttft_ms@p50'
  a.results.headline.ranking_value = 87.625
  a.deltas.comparison = { direction: 'minimize', unit: 'ms', gain: 0.12375 }
  a.deltas.headline = { ranking_value: { pct: -12.38 } }
  const tie = structuredClone(a)
  tie.run_id = 3
  tie.results.headline.ranking_value = 100
  tie.deltas.comparison.gain = 0
  doc.attempts.push(tie)
  const show = () => tables.summaryTable(doc, 'en', new Map())
  assert.match(show(), /Value \(ms\).*Lower is better.*>87\.625<.*\+12\.4%.*ar-flat">0\.0%/)
  assert.doesNotMatch(show(), /−12\.4%/)
  a.deltas.comparison = { direction: 'minimize', gain: null, reason: 'below <threshold>' }
  assert.match(show(), /below &lt;threshold&gt;/)
  assert.doesNotMatch(show(), /12\.4%/)
  doc.comparable = false
  assert.doesNotMatch(show(), /ar-flat|Lower is better/)
})

test('ranking cells compact live precision and keep the original number on hover', () => {
  const doc = ranking()
  const headline = doc.baseline.results.headline
  const score = () => tables.summaryTable(doc, 'en', new Map()).split('</tbody>')[0]
  headline.ranking_value = 209.66179261035336
  assert.match(score(), /title="209\.66179261035336">209\.66<\/span>/)
  headline.ranking_value = 0
  assert.match(score(), /title="0">0<\/span>/)
  for (const bad of [null, undefined, NaN, Infinity, '123']) {
    headline.ranking_value = bad
    assert.match(score(), /Higher is better<\/td><td class="ar-num">—<\/td>/)
  }
  headline.ranking_metric = 'perf_guidellm_sweep.total_tpm_card_norm'
  headline.ranking_value = 123456.789
  assert.match(score(), /title="123456\.789">123,457<\/span>/)
})
