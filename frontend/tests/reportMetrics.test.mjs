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
