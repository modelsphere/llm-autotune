import { ref, watch } from 'vue'

interface Query {
  field: 'model' | 'forwarded_to'
  source_url: string
  model: string
}

interface Values {
  values: { value: string; count: number }[]
  error: string | null
  victorialogs_url: string
}

/** Each suggestion list belongs to a single open dialog and log query.
 *  Discard even a late failure if the user has moved on or closed it. */
export function useDatasetValues(
  query: () => Query | null,
  read: (request: Query) => Promise<Values>,
  message: (failure: unknown) => string,
) {
  const values = ref<Values['values']>([])
  const error = ref('')
  const loading = ref(false)
  const defaultStore = ref<string | null>(null)
  const attempts = ref(0)
  watch([query, attempts], async ([request], _, cleanup) => {
    error.value = ''
    values.value = []
    loading.value = !!request
    if (!request) return
    let active = true
    cleanup(() => { active = false })
    try {
      const result = await read(request)
      if (!active) return
      defaultStore.value = result.victorialogs_url || ''
      values.value = result.values
      error.value = result.error || ''
    } catch (e) {
      if (active) {
        defaultStore.value ??= ''
        error.value = message(e)
      }
    } finally {
      if (active) loading.value = false
    }
  }, { immediate: true })
  return { values, loading, error, defaultStore, retry: () => { attempts.value++ } }
}
