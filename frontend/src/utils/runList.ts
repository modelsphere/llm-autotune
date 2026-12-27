import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch, type ComputedRef } from 'vue'
import { api, type Run } from '../api/client'
import { useI18n } from '../i18n'
import { apiErrorText } from './apiError'
import { usePoll } from './poll'
import { isLive } from './status'
import type { WorkspaceJob } from './workspace'

export interface JobDetail extends WorkspaceJob {
  benchmark: string
  benchmark_hash?: string | null
  qualification?: {
    status: 'qualified' | 'unqualified' | 'undetermined'
    reported_concurrency: Record<string, number>
  }
  benchmark_pin?: {
    target_id?: number | string | null
    target_revision?: number | null
    track_revision?: string | null
    measurement_only?: boolean
    benchmark_hash?: string | null
  } | null
  workspace: string | null
  pool?: string | null
  nodes?: string[]
  nodes_count: number
  cards?: number | null
  measurements?: {
    id: string
    module: string
    partial: boolean
    metrics: Record<string, number>
  }[]
}

// The pin may contain much more than identifiers. Only expose the public
// version fields, and leave missing fields blank for older jobs.
export function jobVersions(job: JobDetail) {
  const pin = job.benchmark_pin
  const token = (value: unknown) =>
    typeof value === 'string' && /^[a-zA-Z0-9_.:-]{1,128}$/.test(value) ? value : undefined
  const positiveId = (value: unknown) =>
    typeof value === 'number' && Number.isSafeInteger(value) && value > 0 ? String(value)
      : typeof value === 'string' && /^[1-9]\d*$/.test(value) ? value : undefined
  const pinned = token(pin?.benchmark_hash)
  const measured = token(job.benchmark_hash)
  const versions = {
    targetId: positiveId(pin?.target_id),
    targetRevision: positiveId(pin?.target_revision),
    trackRevision: token(pin?.track_revision),
    measurementOnly: pin?.measurement_only === true,
    pinned,
    // The ledger keeps only the first 16 characters of the measured hash.
    measured: measured && measured !== pinned?.slice(0, 16) && measured !== pinned ? measured : undefined,
  }
  return Object.values(versions).some(Boolean) ? versions : undefined
}

export function missingJobRules(job: JobDetail) {
  return job.status === 'failed' &&
    job.failure?.message === 'No pinned evaluation rules for managed measurement'
}

/** A queued job may have no runs or only failed attempts. Its own state
 *  and measurements are authoritative, independent of the run status filter. */
export function useJobDetail(filter: ComputedRef<URLSearchParams>) {
  const { t } = useI18n()
  const id = computed(() => {
    const ids = filter.value.getAll('job_id')
    if (ids.length === 1 && !filter.value.has('campaign_id') && /^[1-9]\d*$/.test(ids[0])) return ids[0]
  })
  const job = shallowRef<JobDetail>()
  const error = ref('')
  let current: AbortController | undefined
  onBeforeUnmount(() => current?.abort())
  async function load() {
    current?.abort()
    current = undefined
    if (!id.value) return
    const request = new AbortController()
    current = request
    try {
      const { data } = await api.get<JobDetail>(`/v1/jobs/${id.value}`, { signal: request.signal })
      if (request.signal.aborted) return
      job.value = data
      error.value = ''
    } catch (e) {
      if (request.signal.aborted) return
      job.value = undefined
      error.value = apiErrorText(e, t('runs.jobLoadFailed'))
    } finally {
      if (current === request) current = undefined
    }
  }
  const poll = usePoll(() => {
    if (!current && !['done', 'cancelled', 'failed'].includes(job.value?.status ?? '')) return load()
  }, 10_000)
  watch(id, value => {
    job.value = undefined
    error.value = ''
    if (value) poll.start()
    else poll.stop()
    void load()
  }, { immediate: true })
  return { job, error, load }
}

/** Both the runs page and an embedded job list must invalidate the old
 *  selection before exposing actions on the new one. */
export function useRunList(
  filter: ComputedRef<URLSearchParams | Record<string, number> | null>,
  pollFinished = false,
) {
  const { t } = useI18n()
  const runs = ref<Run[]>([])
  const error = ref('')
  const loading = ref(false)
  const stopping = ref<number | null>(null)
  let current: AbortController | undefined
  let closed = false
  onBeforeUnmount(() => {
    closed = true
    current?.abort()
  })

  async function load() {
    if (closed) return
    current?.abort()
    const params = filter.value
    if (params == null) {
      current = undefined
      loading.value = false
      return
    }
    const request = new AbortController()
    current = request
    if (!runs.value.length) loading.value = true
    try {
      const { data } = await api.get<Run[]>('/runs', { params, signal: request.signal })
      if (request.signal.aborted) return
      runs.value = data
      error.value = ''
    } catch (e) {
      if (!request.signal.aborted) error.value = apiErrorText(e, t('runs.listFailed'))
    } finally {
      if (current === request) {
        current = undefined
        loading.value = false
      }
    }
  }
  watch(filter, () => {
    runs.value = []
    error.value = ''
    void load()
  }, { immediate: true })
  const poll = usePoll(() => {
    if (current) return
    if (pollFinished || error.value || !runs.value.length || runs.value.some(r => isLive(r.status))) {
      return load()
    }
  }, 10_000)
  onMounted(poll.start)

  function canStop(run: Run) {
    return !closed && !error.value && run.can_stop !== false && isLive(run.status)
  }

  async function stopRun(run: Run) {
    if (stopping.value != null || !canStop(run)) return
    const scope = filter.value
    stopping.value = run.id
    try {
      const prompt = run.job_id != null
        ? t('runs.stopJobConfirm', { id: run.id, job: run.job_id })
        : t('runs.stopConfirm', { id: run.id })
      try {
        await ElMessageBox.confirm(prompt, t('runs.stopTitle'), {
          confirmButtonText: t('runs.stopIt'), cancelButtonText: t('common.cancel'), type: 'warning',
        })
      } catch { return }
      // Polls may have completed the run or changed its permissions in the meantime.
      const latest = runs.value.find(row => row.id === run.id)
      if (closed || scope !== filter.value) return
      if (!latest || !canStop(latest)) {
        ElMessage.info(t('runs.stopUnavailable'))
        return
      }
      try {
        await api.post(`/runs/${run.id}/stop`)
        ElMessage.success(t('runs.stopRequested'))
      } catch (e) {
        ElMessage.error(apiErrorText(e, t('runs.stopFailed')))
      }
      if (scope === filter.value) await load()
    } finally {
      stopping.value = null
    }
  }

  return { runs, error, loading, load, stopping, canStop, stopRun }
}
