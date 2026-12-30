<script setup lang="ts">
/** Enrolled Agents management tab (enroll, archive, withdraw with mandatory
 *  confirmations). Workspace results live in the unified Leaderboard tab. */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import {
  AgentParamFields, agentParams, apiErrorText, invalidParam, useAuthStore, useI18n,
  type LlmEndpoint, type Scalar,
} from '@/plugins/api'

import { arenaApi, arenaErrorCode } from '../api'
import AgentImportButton from './AgentImportButton.vue'
import AgentExportButton from './AgentExportButton.vue'
import CancelCheckButton from './CancelCheckButton.vue'
import { agentKey, checking, pinned, useChecks } from '../checks'
import type { ArenaEnrollment, ArenaTournament, RegisteredAgent } from '../types'

const props = defineProps<{
  tournament: ArenaTournament
  agents: RegisteredAgent[]
  endpoints: LlmEndpoint[]
  isAdmin: boolean
  canImport: boolean
  contextBusy: boolean
}>()

const emit = defineEmits<{
  changed: []
  refresh: []
  registered: [agent: RegisteredAgent]
}>()

const { t } = useI18n()
const auth = useAuthStore()
function canManage(row: ArenaEnrollment | RegisteredAgent) {
  return props.isAdmin || (row.owner_id != null && row.owner_id === auth.user?.id)
}

const loading = ref(false)
const enrollments = ref<ArenaEnrollment[]>([])
const loadError = ref('')
const acting = ref(false)
const unavailable = computed(() => props.contextBusy || !!loadError.value || loading.value || acting.value)
let requestId = 0

const showEnroll = ref(false)
const enrollBusy = ref(false)
const replacementConflict = ref(false)
const importing = ref(false)
const raw = ref<string | null>(null)
const enrollForm = reactive({
  agent_key: '',
  params: {} as Record<string, Scalar>,
  supersede_previous: false,
  byo_llm_endpoint_id: null as number | null,
})

async function load() {
  const id = ++requestId
  loading.value = true
  try {
    const rows = await arenaApi.listEnrollments(props.tournament.slug)
    if (requestId !== id) return
    enrollments.value = rows
    loadError.value = ''
  } catch (error) {
    if (requestId === id) loadError.value = apiErrorText(error, t('arena.enrollments.loadFailed'))
  } finally {
    if (requestId === id) loading.value = false
  }
}

onMounted(load)
watch(() => props.tournament.slug, () => {
  showEnroll.value = false
  enrollments.value = []
  void load()
})

const candidates = computed(() => props.agents.filter(a =>
  canManage(a) && a.hosting === 'hosted' && a.status === 'active'))
const existing = computed(() => new Map(enrollments.value.map(e => [e.agent, e])))
const selected = computed(() => candidates.value.find(a => agentKey(a) === enrollForm.agent_key))
const previous = computed(() => [...enrollments.value].reverse().find(e =>
  e.status === 'active' && e.agent_kind === selected.value?.kind))
const canReplace = computed(() => !!previous.value && canManage(previous.value))
// A refresh can change the entry that would be stopped while this dialog is open.
watch(() => canReplace.value ? previous.value?.id : null, () => {
  enrollForm.supersede_previous = false
}, { flush: 'sync' })
const needsDefaults = computed(() => selected.value && invalidParam(selected.value, {}))
const values = computed<Record<string, Scalar> | null>(() => {
  if (raw.value === null) return enrollForm.params
  try {
    const parsed = JSON.parse(raw.value.trim() || '{}')
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed) || '' in parsed) return null
    return { ...agentParams(selected.value), ...parsed }
  } catch {
    return null
  }
})
const paramError = computed(() => {
  if (!selected.value) return ''
  if (!values.value) return t('arena.agents.invalidParams')
  const key = invalidParam(selected.value, values.value)
  return key ? t('workspaces.paramError', { key }) : ''
})

function toggleJson() {
  if (raw.value === null) {
    raw.value = JSON.stringify(enrollForm.params, null, 2)
  } else if (values.value && !paramError.value) {
    enrollForm.params = values.value
    raw.value = null
  }
}

function optionLabel(a: RegisteredAgent) {
  const entry = existing.value.get(agentKey(a))
  const reason = entry ? statusLabel(entry.status) : !pinned(a) ? t('arena.enrollments.unpinned') : ''
  return agentKey(a) + (reason ? ' · ' + reason : '')
}

const { history, latest, busy: checkingNow, error: checkError, refresh } =
  useChecks(() => showEnroll.value ? selected.value : null)
const starting = ref(false)
const canEnroll = computed(() => props.tournament.status === 'open' && !unavailable.value &&
  !importing.value && !paramError.value && !checkError.value && !checkingNow.value && !starting.value &&
  !!selected.value && pinned(selected.value) && !existing.value.has(enrollForm.agent_key) &&
  !!history.value?.verified)

function openEnroll() {
  importing.value = false
  selectAgent('')
  showEnroll.value = true
}

type Imported = Awaited<ReturnType<typeof arenaApi.importAgent>>

function selectAgent(key: string, imported?: Imported) {
  enrollForm.agent_key = key
  replacementConflict.value = false
  // The parent receives a newly registered version on the next render.
  enrollForm.params = agentParams(imported?.registered ?? selected.value, imported?.agent)
  raw.value = null
  enrollForm.byo_llm_endpoint_id = null
  enrollForm.supersede_previous = false
}

function onImported(result: Imported) {
  if (!showEnroll.value) return
  const { registered } = result
  emit('registered', registered)
  if (registered.status !== 'active') return ElMessage.warning(t('workspaces.agentArchived'))
  const key = agentKey(registered)
  if (existing.value.has(key)) {
    return ElMessage.warning(t('arena.enrollments.alreadyEnrolled', { agent: key }))
  }
  selectAgent(key, result)
  ElMessage.success(t('arena.agents.imported', { agent: key }))
}

async function checkSelected() {
  const a = selected.value
  if (!a || needsDefaults.value || starting.value || checking(latest.value?.status)) return
  starting.value = true
  try {
    await arenaApi.triggerSmokeCheck(a.kind, a.version, props.tournament.slug)
    if (a === selected.value) refresh()
    ElMessage.success(t('arena.agents.checkTriggered'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.checkFailed')))
  } finally {
    starting.value = false
  }
}

async function submitEnroll() {
  if (!canEnroll.value || enrollBusy.value || !selected.value) return
  const { kind, version } = selected.value
  const slug = props.tournament.slug
  enrollBusy.value = true
  try {
    const body: Record<string, unknown> = {
      agent_kind: kind,
      agent_version: version,
      supersede_previous: canReplace.value && enrollForm.supersede_previous,
      supersedes_id: canReplace.value && enrollForm.supersede_previous ? previous.value?.id : undefined,
      params: values.value,
    }
    if (props.tournament.budget.llm_mode === 'byo' && enrollForm.byo_llm_endpoint_id) {
      body.byo_llm_endpoint_id = enrollForm.byo_llm_endpoint_id
    }
    await arenaApi.enrollAgent(slug, body)
    if (slug !== props.tournament.slug) return
    showEnroll.value = false
    emit('changed')
    ElMessage.success(t('arena.enrollments.enrolled'))
  } catch (error) {
    if (slug !== props.tournament.slug) return
    const code = arenaErrorCode(error)
    if (code === 'state_conflict' || code === 'conflict') {
      // Never retry against a different entry without reviewing it first.
      replacementConflict.value = enrollForm.supersede_previous
      enrollForm.supersede_previous = false
      emit('refresh')
      void load()
    } else if (code === 'verification_required') {
      refresh()
    }
    ElMessage.error(apiErrorText(error, t('arena.enrollments.enrollFailed')))
  } finally {
    enrollBusy.value = false
  }
}

async function actEnrollment(row: ArenaEnrollment, action: 'archive' | 'withdraw' | 'reinstate') {
  if (unavailable.value) return
  const slug = props.tournament.slug
  const confirmMsg =
    action === 'withdraw'
      ? t('arena.enrollments.withdrawConfirm', { agent: row.agent })
      : action === 'reinstate'
        ? t('arena.enrollments.restoreConfirm', { agent: row.agent })
        : t('arena.enrollments.archiveConfirm', { agent: row.agent })
  const confirmTitle =
    action === 'withdraw'
      ? t('arena.enrollments.withdraw')
      : action === 'reinstate'
        ? t('arena.enrollments.restore')
        : t('arena.enrollments.archive')
  try {
    await ElMessageBox.confirm(confirmMsg, confirmTitle, {
      type: action === 'reinstate' ? 'info' : 'warning',
      confirmButtonText: confirmTitle,
      cancelButtonText: t('common.cancel'),
    })
  } catch {
    return
  }
  if (slug !== props.tournament.slug || unavailable.value || !enrollments.value.includes(row)) return
  acting.value = true
  try {
    await arenaApi.enrollmentAction(slug, row.id, action)
    if (slug !== props.tournament.slug) return
    emit('changed')
    ElMessage.success(
      action === 'withdraw'
        ? t('arena.enrollments.withdrawnOk')
        : action === 'reinstate'
          ? t('arena.enrollments.reinstatedOk')
          : t('arena.enrollments.archivedOk'),
    )
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.enrollments.actionFailed')))
  } finally {
    acting.value = false
  }
}

function statusTagType(status: string): 'success' | 'warning' | 'danger' | 'info' {
  if (status === 'active') return 'success'
  if (status === 'withdrawn') return 'danger'
  return 'info'
}

function statusLabel(status: string): string {
  if (status === 'active') return t('arena.enrollments.statusActive')
  if (status === 'withdrawn') return t('arena.enrollments.statusWithdrawn')
  if (status === 'archived') return t('arena.enrollments.statusArchived')
  if (status === 'superseded') return t('arena.enrollments.statusSuperseded')
  return status
}

defineExpose({ reload: load })
</script>

<template>
  <div class="enrollments-tab">
    <div class="head">
      <h3>{{ t('arena.enrollments.title') }} ({{ enrollments.length }})</h3>
      <div class="actions">
        <el-button size="small" :loading="loading" :disabled="acting"
          @click="emit('refresh'); load()">{{ t('common.refresh') }}</el-button>
        <el-button
          type="primary"
          size="small"
          :disabled="tournament.status !== 'open' || unavailable"
          @click="openEnroll"
        >
          {{ t('arena.enrollments.enroll') }}
        </el-button>
      </div>
    </div>

    <el-alert v-if="loadError" type="error" :title="loadError" :closable="false" />
    <el-table v-loading="loading" :data="enrollments" :empty-text="t('arena.enrollments.empty')">
      <el-table-column prop="agent" :label="t('arena.leaderboard.agent')" min-width="200">
        <template #default="{ row }">
          <span class="mono"><b>{{ row.agent }}</b></span>
          <details v-if="canManage(row) && Object.keys(row.params ?? {}).length">
            <summary>{{ t('arena.agents.params') }}</summary>
            <pre>{{ JSON.stringify(row.params, null, 2) }}</pre>
          </details>
        </template>
      </el-table-column>
      <el-table-column prop="owner" :label="t('arena.agents.owner')" width="140" />
      <el-table-column :label="t('arena.tracks.status')" width="130">
        <template #default="{ row }">
          <el-tag size="small" :type="statusTagType(row.status)">
            {{ statusLabel(row.status) }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column width="320" align="right">
        <template #default="{ row }">
          <AgentExportButton v-if="canManage(row)" :kind="row.agent_kind" :version="row.agent_version"
            :enrollment="{ slug: tournament.slug, id: row.id }" />
          <template v-if="tournament.status !== 'archived' && canManage(row) && row.status === 'active'">
            <el-button size="small" :disabled="unavailable" @click="actEnrollment(row, 'archive')">
              {{ t('arena.enrollments.archive') }}
            </el-button>
            <el-button size="small" type="danger" plain :disabled="unavailable" @click="actEnrollment(row, 'withdraw')">
              {{ t('arena.enrollments.withdraw') }}
            </el-button>
          </template>
          <el-button
            v-else-if="canManage(row) && row.status === 'withdrawn' && !['closed', 'archived'].includes(tournament.status)"
            :disabled="unavailable"
            size="small"
            type="success"
            plain
            @click="actEnrollment(row, 'reinstate')"
          >
            {{ t('arena.enrollments.restore') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="showEnroll" :title="t('arena.enrollments.enrollTitle')" width="min(600px, 95vw)"
      :close-on-click-modal="false" :show-close="!enrollBusy" :close-on-press-escape="!enrollBusy">
      <el-form label-position="top" :disabled="enrollBusy || importing" @submit.prevent="submitEnroll">
        <div v-if="showEnroll && canImport" class="import">
          <AgentImportButton v-model:busy="importing" :disabled="unavailable" @imported="onImported" />
          <span class="muted">{{ t('arena.enrollments.importHint') }}</span>
        </div>
        <el-form-item :label="t('arena.leaderboard.agent')">
          <RouterLink to="/arena/agents">{{ t('arena.agents.title') }}</RouterLink>
          <span v-if="!candidates.length">{{ t('arena.enrollments.noCandidates') }}</span>
          <el-select
            v-else
            :model-value="enrollForm.agent_key"
            @update:model-value="selectAgent"
            filterable
            style="width: 100%"
            :placeholder="t('arena.enrollments.selectAgent')"
          >
            <el-option
              v-for="a in candidates"
              :key="agentKey(a)"
              :disabled="existing.has(agentKey(a)) || !pinned(a)"
              :label="optionLabel(a)"
              :value="agentKey(a)"
            />
          </el-select>
          <span v-if="candidates.length && !candidates.some(a => !existing.has(agentKey(a)) && pinned(a))"
            class="muted">{{ t('arena.enrollments.noAvailable') }}</span>
        </el-form-item>
        <section v-if="selected" class="verification">
          <details>
            <summary>{{ t('arena.agents.image') }} ({{ selected.pod?.containers?.length }})</summary>
            <p v-for="c in selected.pod?.containers" :key="c.name" class="mono">{{ c.name }} · {{ c.image }}</p>
          </details>
          <el-alert v-if="checkError" :title="checkError" type="error" :closable="false" />
          <template v-else-if="history">
            <el-tag :type="history.verified ? 'success' : latest?.status === 'failed' ? 'danger' : 'warning'">
              {{ t('arena.agents.' + (latest?.phase ?? latest?.status ?? 'unverified')) }}
            </el-tag>
            <span v-if="history.verified && latest?.status !== 'passed'">{{ t('arena.agents.previousPass') }}</span>
            <CancelCheckButton v-if="latest" :key="latest.id" :item="latest" @refresh="refresh" />
            <p v-if="latest?.error">{{ latest.error }}</p>
            <p v-for="step in latest?.checks.filter(s => !s.ok)" :key="step.name">{{ step.name }} · {{ step.detail }}</p>
            <template v-if="!history.verified && !checking(latest?.status)">
              <el-alert v-if="needsDefaults" type="warning" :closable="false"
                :title="t('arena.agents.checkDefaults', { key: needsDefaults })" />
              <p v-else>{{ t('arena.agents.checkInfo') }}</p>
              <el-button v-if="!needsDefaults" :loading="starting" :disabled="checkingNow || tournament.status !== 'open'" @click="checkSelected">
                {{ t('arena.agents.runCheck') }}
              </el-button>
            </template>
          </template>
          <el-button link type="primary" :loading="checkingNow" @click="refresh">{{ t('common.refresh') }}</el-button>
        </section>
        <section v-if="selected && Object.keys(selected.params_schema?.properties ?? {}).length">
          <div class="head">
            <b>{{ t('arena.agents.params') }}</b>
            <div>
              <el-button link type="primary" @click="raw = null; enrollForm.params = agentParams(selected)">
                {{ t('arena.agents.resetParams') }}
              </el-button>
              <el-button link type="primary" :disabled="raw !== null && !!paramError" @click="toggleJson">
                {{ raw === null ? 'JSON' : t('arena.agents.editFields') }}
              </el-button>
            </div>
          </div>
          <el-input v-if="raw !== null" v-model="raw" type="textarea" :rows="5"
            :aria-label="t('arena.agents.params')" />
          <AgentParamFields v-else v-model="enrollForm.params" :agent="selected" />
          <el-alert v-if="paramError" :title="paramError" type="warning" :closable="false" />
        </section>
        <el-form-item
          v-if="isAdmin && tournament.budget.llm_mode === 'byo'"
          :label="t('arena.tournament.llmEndpoint')"
        >
          <el-select v-model="enrollForm.byo_llm_endpoint_id" clearable style="width: 100%">
            <el-option
              v-for="e in endpoints"
              :key="e.id"
              :label="`${e.name} (${e.model})`"
              :value="e.id"
            />
          </el-select>
        </el-form-item>
        <el-form-item v-if="canReplace && previous">
          <el-alert v-if="replacementConflict && !enrollForm.supersede_previous" type="warning"
            :closable="false" :title="t('arena.enrollments.replaceConflict')" />
          <el-checkbox v-model="enrollForm.supersede_previous">
            {{ t('arena.enrollments.supersedePrevious', { agent: previous.agent }) }}
          </el-checkbox>
          <el-alert v-if="enrollForm.supersede_previous" type="warning" :closable="false"
            :title="t('arena.enrollments.replaceWarning')" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="enrollBusy" @click="showEnroll = false">{{ t('common.cancel') }}</el-button>
        <el-button
          type="primary"
          :loading="enrollBusy"
          :disabled="!canEnroll"
          @click="submitEnroll"
        >
          {{ t('arena.enrollments.enroll') }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.verification { margin-bottom: 16px; overflow-wrap: anywhere; }
.verification details { margin-bottom: 12px; }
summary { cursor: pointer; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; }
.import { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; font-size: 13px; }
section { margin-bottom: 16px; }
.head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 12px;
}
.head h3 {
  margin: 0;
}
.actions {
  display: flex;
  gap: 8px;
  align-items: center;
}
</style>
