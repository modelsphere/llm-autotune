<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessageBox } from 'element-plus'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import { useAuthStore } from '../stores/auth'
import { apiErrorText } from '../utils/apiError'
import {
  checkProgress, findHandoff, handoffKey, isFinal, showFinalChoiceGuide,
  type Handoff, type Problem, type TrackTarget, type WorkspaceResult,
} from '../utils/workspace'

const props = defineProps<{
  workspace: Record<string, any>
  managed: boolean
}>()
const emit = defineEmits<{ showJob: [id: string]; showConfig: [id: string]; showMessages: [] }>()
const { t } = useI18n()
const auth = useAuthStore()
const finalGuide = 'https://github.com/modelsphere/llm-autotune/blob/main/docs/guide/workspaces.md#verify-a-specific-configuration'
const rows = ref<WorkspaceResult[]>([])
const handoffs = ref<Handoff[]>([])
const loading = ref(false)
const sending = ref(false)
const error = ref('')
const handoffError = ref('')
const final = computed(() => rows.value.find(isFinal))
const checks = computed(() => checkProgress(rows.value))
const verifying = computed(() => checks.value.some(row => row.final_check?.status === 'running'))
const target = computed<TrackTarget | null>(() =>
  !props.managed && props.workspace.target?.track ? props.workspace.target : null)
const sent = computed(() => final.value && target.value
  ? findHandoff(handoffs.value, props.workspace.id, final.value.id, target.value) : undefined)
const entryUrl = computed(() => {
  const url = sent.value?.outcome?.entry_url
  return url && /^https?:\/\//i.test(url) ? url : undefined
})

function format(value?: number, percent = false) {
  if (value == null || !Number.isFinite(value)) return '—'
  if (percent) return (value > 0 ? '+' : '') + (value * 100).toFixed(2) + '%'
  return String(Number(value.toPrecision(7)))
}

function problems(items?: Problem[]) {
  return items?.map(p => [p.path, p.message].filter(Boolean).join(' · ')).join(' / ')
}

let request = 0
async function load() {
  if (sending.value) return
  const current = ++request
  const id = props.workspace.id
  loading.value = true
  error.value = ''
  try {
    const { data } = await api.get('/v1/workspaces/' + id + '/results')
    if (current !== request) return
    rows.value = data.items
    if (target.value && final.value) {
      // Complete the history lookup before offering a send action, even if
      // other destinations pushed this entry off the first page.
      const history: Handoff[] = []
      let cursor: string | undefined
      do {
        const response = await api.get('/v1/handoffs', { params: { workspace: id, cursor } })
        if (current !== request) return
        history.push(...response.data.items)
        cursor = response.data.next_cursor
      } while (cursor)
      const previous = sent.value?.id
      handoffs.value = history
      if (sent.value?.id !== previous) handoffError.value = ''
    }
  } catch (err) {
    if (current === request) error.value = apiErrorText(err, t('common.loadFailed'))
  } finally {
    if (current === request) loading.value = false
  }
}

async function send() {
  const row = final.value
  const track = target.value
  const id = props.workspace.id
  if (!track || !row || sending.value || loading.value || error.value ||
      (sent.value && sent.value.status !== 'failed')) return
  const key = handoffKey(id, row.id, track, sent.value)
  sending.value = true
  try {
    await ElMessageBox.confirm(t('workspaces.returnConfirm', {
      config: row.config.id, track: track.track, revision: track.track_revision ?? '—',
    }), t('workspaces.returnToHub'), {
      type: 'warning', confirmButtonText: t('workspaces.returnToHub'), cancelButtonText: t('common.cancel'),
    })
  } catch {
    sending.value = false
    return
  }
  handoffError.value = ''
  try {
    const { data } = await api.post<Handoff>('/v1/handoffs', {
      config: row.config.id,
      evidence: { workspace: { id, result: row.id } },
      to: { track: { slug: track.track, track_id: track.track_id } },
    }, { headers: { 'Idempotency-Key': key } })
    if (data?.id && data.status && data.evidence?.workspace && data.to?.track &&
        findHandoff([data], id, row.id, track)) {
      handoffs.value.unshift(data)
      return
    }
  } catch (err: any) {
    const status = err?.response?.status
    if (status && status !== 408 && status < 500) {
      handoffError.value = apiErrorText(err, t('workspaces.returnRefused'))
      return
    }
  } finally {
    sending.value = false
  }
  // A timeout or incomplete receipt can follow a successful POST. Reconcile
  // with the server once without issuing another measurement.
  handoffError.value = t('workspaces.returnUnconfirmed')
  await load()
}

watch(() => props.workspace, load, { immediate: true })
</script>

<template>
  <div>
    <el-alert v-if="error" type="error" :closable="false" :title="error" />
    <div v-if="final" class="official">
      <div>
        <strong>{{ t('workspaces.officialResult') }} · </strong>
        <strong v-if="managed">Config #{{ final.config.id }}</strong>
        <el-button v-else class="config-link" type="primary" link @click="emit('showConfig', final.config.id)">
          Config #{{ final.config.id }}
        </el-button>
        <div class="value">
          {{ format(final.final_check?.value) }} {{ workspace.target?.objective?.unit }}
          <small v-if="final.final_check?.gain != null">{{ format(final.final_check.gain, true) }}</small>
        </div>
        <el-button v-if="final.final_check?.job" type="primary" link @click="emit('showJob', final.final_check.job)">
          Job #{{ final.final_check.job }}
        </el-button>
        <span> · {{ t('workspaces.tuningRevision') }}
          {{ workspace.target?.track_revision ?? workspace.target?.revision }}</span>
      </div>
      <template v-if="target">
        <div v-if="sent?.outcome?.entry">
          <a v-if="entryUrl" :href="entryUrl" target="_blank" rel="noopener noreferrer">
            Hub Entry #{{ sent.outcome.entry }} ↗
          </a>
          <strong v-else>Hub Entry #{{ sent.outcome.entry }}</strong>
          <p v-if="sent.outcome.track_revision">{{ t('workspaces.entryRevision') }} {{ sent.outcome.track_revision }}</p>
          <p>{{ t('workspaces.hubRecheck') }}</p>
        </div>
        <span v-else-if="sent && sent.status !== 'failed'">#{{ sent.id }} · {{ sent.status }}</span>
        <div v-else>
          <el-button type="primary" :disabled="loading || !!error" :loading="sending" @click="send">
            {{ t(sent ? 'workspaces.retryReturn' : 'workspaces.returnToHub') }}
          </el-button>
          <p v-if="handoffError" class="error">{{ handoffError }}</p>
          <p v-else-if="sent" class="error">{{ problems(sent.problems) || sent.status }}</p>
        </div>
      </template>
    </div>
    <p v-else-if="!loading && !error && (!checks.length || workspace.status === 'stopped')">
      {{ t(workspace.status === 'stopped' ? 'workspaces.noFinal' : 'workspaces.awaitingFinal') }}
    </p>
    <template v-if="!error">
      <div v-for="row in checks" :key="row.id" class="check">
        <strong>{{ t(verifying ? 'workspaces.checkRunning' : 'workspaces.checkFailed', { config: row.config.id }) }}</strong>
        <el-button v-if="row.final_check?.job" type="primary" link @click="emit('showJob', row.final_check.job)">
          Job #{{ row.final_check.job }}
        </el-button>
        <el-button v-if="row.final_check?.start_job" type="primary" link @click="emit('showJob', row.final_check.start_job)">
          {{ t('workspaces.startCheck') }} #{{ row.final_check.start_job }}
        </el-button>
        <div v-if="row.final_check?.problems?.length" class="error">{{ problems(row.final_check.problems) }}</div>
      </div>
      <p v-if="!managed && workspace.status === 'running' && (final || checks.length)">
        {{ t(verifying ? 'workspaces.waitForCheck' : 'workspaces.releaseAfterCheck') }}
        <el-button v-if="!verifying && !workspace.hands_off && workspace.agent?.capabilities?.includes('steer')"
          type="primary" link @click="emit('showMessages')">{{ t('workspaces.steerNext') }}</el-button>
      </p>
      <p v-if="!managed && rows.length && !verifying && showFinalChoiceGuide(workspace, auth.user)">
        <a :href="finalGuide" target="_blank" rel="noopener noreferrer">{{ t('workspaces.finalChoiceGuide') }} ↗</a>
      </p>
    </template>
    <el-table v-if="rows.length" :data="rows" row-key="id" style="width: 100%">
      <el-table-column label="Config" width="140">
        <template #default="{ row }">
          <span v-if="managed">#{{ row.config.id }}</span>
          <el-button v-else type="primary" link @click="emit('showConfig', row.config.id)">#{{ row.config.id }}</el-button>
          <el-tag v-if="row.declared" size="small">{{ row.declared }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column prop="dataset" :label="t('workspaces.searchDataset')" min-width="130" />
      <el-table-column prop="runs" :label="t('workspaces.runs')" width="90" />
      <el-table-column :label="t('workspaces.searchMean')" min-width="125">
        <template #default="{ row }">{{ format(row.objective?.mean) }}</template>
      </el-table-column>
      <el-table-column :label="t('workspaces.searchGain')" min-width="130">
        <template #default="{ row }">{{ format(row.objective?.gain, true) }}</template>
      </el-table-column>
      <el-table-column :label="t('workspaces.searchStatus')" min-width="130">
        <template #default="{ row }">
          {{ row.runs ? t(row.feasible ? 'workspaces.feasible' : 'workspaces.infeasible') : '—' }}
        </template>
      </el-table-column>
      <el-table-column :label="t('workspaces.finalCheck')" min-width="192">
        <template #default="{ row }">
          <template v-if="row.final_check">
            {{ row.final_check.status }}
            <el-button v-if="row.final_check.job" type="primary" link @click="emit('showJob', row.final_check.job)">
              Job #{{ row.final_check.job }}
            </el-button>
            <div class="error">{{ problems(row.final_check.problems) }}</div>
          </template>
          <template v-else>—</template>
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>

<style scoped>
.official {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 16px;
  margin-bottom: 14px;
  background: var(--el-fill-color-lighter);
  border-radius: 6px;
  overflow-wrap: anywhere;
}
.value { font-size: 22px; margin: 6px 0; }
.error { color: var(--el-color-danger); }
.check { margin: 8px 0; overflow-wrap: anywhere; }
.check .el-button { margin-left: 6px; }
p { margin: 8px 0; line-height: 1.5; }
a { color: var(--el-color-primary); }
</style>
