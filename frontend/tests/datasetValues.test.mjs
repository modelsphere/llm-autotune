import assert from 'node:assert/strict'
import test from 'node:test'
import { effectScope, nextTick, ref } from 'vue'
import { useDatasetValues } from '../src/utils/datasetValues.ts'

function lookup(t) {
  const scope = effectScope()
  t.after(() => scope.stop())
  const model = ref('A')
  const requests = []
  const suggestions = scope.run(() => useDatasetValues(
    () => model.value ? { source_url: '', field: 'forwarded_to', model: model.value } : null,
    () => {
      const request = Promise.withResolvers()
      requests.push(request)
      return request.promise
    },
    e => e.message,
  ))
  return { ...suggestions, requests, model }
}

test('slow model A suggestions cannot replace model B nodes or log source', async t => {
  const { model, requests, values, defaultStore } = lookup(t)
  model.value = 'B'
  await nextTick()
  requests[1].resolve({ values: [{ value: 'B1' }], victorialogs_url: 'store-b' })
  await nextTick()
  requests[0].resolve({ values: [{ value: 'A1' }], victorialogs_url: 'store-a' })
  await nextTick()
  assert.equal(values.value[0].value, 'B1')
  assert.equal(defaultStore.value, 'store-b')
})

test('lookup failure can retry and closing discards pending errors', async t => {
  const { model, requests, retry, error, loading } = lookup(t)
  requests[0].reject(new Error('unavailable'))
  await nextTick()
  assert.equal(error.value, 'unavailable')
  retry()
  await nextTick()
  assert.equal(loading.value, true)
  model.value = ''
  await nextTick()
  requests[1].reject(new Error('too late'))
  await nextTick()
  assert.equal(loading.value, false)
  assert.equal(error.value, '')
})
