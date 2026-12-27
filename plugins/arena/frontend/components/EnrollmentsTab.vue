<script setup lang="ts">
/** Enrolled Agents management tab (enroll, archive, withdraw with mandatory
 *  confirmations). Workspace results live in the unified Leaderboard tab. */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { apiErrorText, useAuthStore, useI18n, type LlmEndpoint } from '@/plugins/api'

import { arenaApi } from '../api'
import CancelCheckButton from './CancelCheckButton.vue'
import { agentKey, checking, images, pinned, useChecks } from '../checks'
import type { ArenaEnrollment, ArenaTournament, RegisteredAgent } from '../types'

const props = defineProps<{
  tournament: ArenaTournament
  agents: RegisteredAgent[]
  endpoints: LlmEndpoint[]
  isAdmin: boolean
  contextBusy: boolean
}>()

const emit = defineEmits<{
  changed: []
  refresh: []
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
const enrollForm = reactive({
  agent_key: '',
  params: '',
  supersede_previous: true,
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
watch(() => props.tournament.slug, load)

async function download(row: ArenaEnrollment) {
  try {
    await arenaApi.exportAgent(row.agent_kind, row.agent_version, {
      slug: props.tournament.slug,
      id: row.id,
    })
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.exportFailed')))
  }
}

const candidates = computed(() => props.agents.filter(a =>
  canManage(a) && a.hosting === 'hosted' && a.status === 'active'))
const existing = computed(() => new Map(enrollments.value.map(e => [e.agent, e])))
const selected = computed(() => candidates.value.find(a => agentKey(a) === enrollForm.agent_key))
const previous = computed(() => [...enrollments.value].reverse().find(e =>
  e.status === 'active' && e.agent_kind === selected.value?.kind))
const canReplace = computed(() => !!previous.value && canManage(previous.value))
const params = computed(() => selected.value?.params_schema?.properties ?? {})
const defaults = computed(() => JSON.stringify(Object.fromEntries(
  Object.entries(params.value).filter(([, p]) => p.default !== undefined).map(([k, p]) => [k, p.default]),
), null, 2))

function optionLabel(a: RegisteredAgent) {
  const entry = existing.value.get(agentKey(a))
  const reason = entry ? statusLabel(entry.status) : !pinned(a) ? t('arena.enrollments.unpinned') : ''
  return agentKey(a) + (reason ? ' · ' + reason : '')
}

const { history, latest, busy: checkingNow, error: checkError, refresh } =
  useChecks(() => showEnroll.value ? selected.value : null)
const starting = ref(false)
const canEnroll = computed(() => props.tournament.status === 'open' && !unavailable.value &&
  !checkError.value && !checkingNow.value && !starting.value &&
  !!selected.value && pinned(selected.value) && !existing.value.has(enrollForm.agent_key) &&
  !!history.value?.verified)

function openEnroll() {
  enrollForm.agent_key = ''
  showEnroll.value = true
}

watch(() => enrollForm.agent_key, () => {
  enrollForm.params = ''
  enrollForm.byo_llm_endpoint_id = null
  enrollForm.supersede_previous = true
})

async function checkSelected() {
  const a = selected.value
  if (!a || starting.value || checking(latest.value?.status)) return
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
  enrollBusy.value = true
  try {
    const body: Record<string, unknown> = {
      agent_kind: kind,
      agent_version: version,
      supersede_previous: canReplace.value && enrollForm.supersede_previous,
      supersedes_id: canReplace.value && enrollForm.supersede_previous ? previous.value?.id : undefined,
    }
    if (enrollForm.params.trim()) {
      try {
        const parsed = JSON.parse(enrollForm.params)
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed) ||
            Object.keys(parsed).some(k => !Object.prototype.hasOwnProperty.call(params.value, k))) {
          return ElMessage.error(t('arena.agents.invalidParams'))
        }
        body.params = parsed
      } catch {
        return ElMessage.error(t('arena.agents.invalidParams'))
      }
    }
    if (props.tournament.budget.llm_mode === 'byo' && enrollForm.byo_llm_endpoint_id) {
      body.byo_llm_endpoint_id = enrollForm.byo_llm_endpoint_id
    }
    await arenaApi.enrollAgent(props.tournament.slug, body)
    showEnroll.value = false
    emit('changed')
    ElMessage.success(t('arena.enrollments.enrolled'))
  } catch (error) {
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
          <el-button v-if="canManage(row)" size="small" @click="download(row)">
            {{ t('arena.agents.exportInstance') }}
          </el-button>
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

    <el-dialog v-model="showEnroll" :title="t('arena.enrollments.enrollTitle')" width="min(540px, 95vw)">
      <el-form label-position="top" @submit.prevent="submitEnroll">
        <el-form-item :label="t('arena.leaderboard.agent')">
          <RouterLink to="/arena/agents">{{ t('arena.agents.title') }}</RouterLink>
          <span v-if="!candidates.length">{{ t('arena.enrollments.noCandidates') }}</span>
          <el-select
            v-else
            v-model="enrollForm.agent_key"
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
            <summary>{{ t('arena.agents.image') }} ({{ images(selected).length }})</summary>
            <p v-for="(image, i) in images(selected)" :key="i" class="mono">{{ image }}</p>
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
              <p>{{ t('arena.agents.checkInfo') }}</p>
              <el-button :loading="starting" :disabled="checkingNow || tournament.status !== 'open'" @click="checkSelected">
                {{ t('arena.agents.runCheck') }}
              </el-button>
            </template>
          </template>
          <el-button link type="primary" :loading="checkingNow" @click="refresh">{{ t('common.refresh') }}</el-button>
        </section>
        <el-form-item v-if="Object.keys(params).length" :label="t('arena.agents.params')">
          <div class="params">
            <div v-for="(p, name) in params" :key="name" class="mono">
              {{ name }} · {{ p.type }} {{ p.minimum != null ? '≥ ' + p.minimum : '' }}
              {{ p.maximum != null ? '≤ ' + p.maximum : '' }}
            </div>
            <el-input v-model="enrollForm.params" type="textarea" :rows="3" :placeholder="defaults" />
          </div>
        </el-form-item>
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
          <el-checkbox v-model="enrollForm.supersede_previous">
            {{ t('arena.enrollments.supersedePrevious', { agent: previous.agent }) }}
          </el-checkbox>
          <el-alert v-if="enrollForm.supersede_previous" type="warning" :closable="false"
            :title="t('arena.enrollments.replaceWarning')" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showEnroll = false">{{ t('common.cancel') }}</el-button>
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
.verification summary { cursor: pointer; }
.params { width: 100%; }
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
