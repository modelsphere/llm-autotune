import { computed, ref, watch } from 'vue'
import { apiErrorText, useI18n } from '@/plugins/api'
import { arenaApi } from './api'
import type { RegisteredAgent, SmokeCheckHistory, SmokeCheckItem } from './types'

export function agentKey(a: RegisteredAgent): string {
  return `${a.kind}@${a.version}`
}

export function images(a: RegisteredAgent) {
  return a.pod?.containers?.map(c => c.image) ?? []
}

export function pinned(a: RegisteredAgent) {
  const refs = images(a)
  return refs.length > 0 && refs.every(image => /^[^@\s]+@sha256:[a-f0-9]{64}$/.test(image))
}

export function checking(status?: SmokeCheckItem['status']) {
  return status === 'queued' || status === 'running'
}

/** Poll only while the visible version has a pending check. Discard stale responses. */
export function useChecks(selection: () => RegisteredAgent | null | undefined) {
  const { t } = useI18n()
  const history = ref<SmokeCheckHistory | null>(null)
  const latest = computed(() => history.value?.items[0])
  const busy = ref(false)
  const error = ref('')
  const revision = ref(0)
  const refresh = () => { revision.value++ }
  watch([selection, revision], ([agent], old, cleanup) => {
    if (!agent || old[0] !== agent) history.value = null
    error.value = ''
    busy.value = !!agent
    if (!agent) return
    let stale = false
    let timer: ReturnType<typeof setTimeout> | undefined
    cleanup(() => { stale = true; clearTimeout(timer) })
    async function load(target: RegisteredAgent) {
      try {
        const data = await arenaApi.getSmokeChecks(target.kind, target.version)
        if (stale) return
        history.value = data
        if (checking(data.items[0]?.status)) timer = setTimeout(() => load(target), 5000)
      } catch (e) {
        if (!stale) error.value = apiErrorText(e, t('arena.agents.checkFailed'))
      } finally {
        if (!stale) busy.value = false
      }
    }
    void load(agent)
  }, { immediate: true })
  return { history, latest, busy, error, refresh }
}
