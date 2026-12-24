<script setup lang="ts">
/** Enrolled Agents management tab (enroll, archive, withdraw with mandatory
 *  confirmations). Workspace results live in the unified Leaderboard tab. */
import { ElMessage, ElMessageBox } from 'element-plus'
import { onMounted, reactive, ref, watch } from 'vue'
import { apiErrorText, useAuthStore, useI18n, type LlmEndpoint } from '@/plugins/api'

import { arenaApi } from '../api'
import type { ArenaEnrollment, ArenaTournament, RegisteredAgent } from '../types'

const props = defineProps<{
  tournament: ArenaTournament
  agents: RegisteredAgent[]
  endpoints: LlmEndpoint[]
  isAdmin: boolean
}>()

const emit = defineEmits<{
  changed: []
}>()

const { t } = useI18n()
const auth = useAuthStore()
function canManage(row: ArenaEnrollment | RegisteredAgent) {
  return props.isAdmin || (row.owner_id != null && row.owner_id === auth.user?.id)
}

const loading = ref(false)
const enrollments = ref<ArenaEnrollment[]>([])

const showEnroll = ref(false)
const enrollBusy = ref(false)
const enrollForm = reactive({
  agent_key: '',
  params: '',
  supersede_previous: true,
  byo_llm_endpoint_id: null as number | null,
})

async function load() {
  loading.value = true
  try {
    enrollments.value = await arenaApi.listEnrollments(props.tournament.slug)
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.enrollments.loadFailed')))
  } finally {
    loading.value = false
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

watch(() => enrollForm.agent_key, () => { enrollForm.params = '' })

async function submitEnroll() {
  const [kind, version] = enrollForm.agent_key.split('@')
  if (!kind || !version) return
  enrollBusy.value = true
  try {
    const body: Record<string, unknown> = {
      agent_kind: kind,
      agent_version: version,
      supersede_previous: enrollForm.supersede_previous,
    }
    if (enrollForm.params.trim()) {
      try {
        body.params = JSON.parse(enrollForm.params)
      } catch {
        return ElMessage.error(t('arena.agents.invalidParams'))
      }
    }
    if (props.tournament.budget.llm_mode === 'byo' && enrollForm.byo_llm_endpoint_id) {
      body.byo_llm_endpoint_id = enrollForm.byo_llm_endpoint_id
    }
    await arenaApi.enrollAgent(props.tournament.slug, body)
    showEnroll.value = false
    await load()
    emit('changed')
    ElMessage.success(t('arena.enrollments.enrolled'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.enrollments.enrollFailed')))
  } finally {
    enrollBusy.value = false
  }
}

async function actEnrollment(row: ArenaEnrollment, action: 'archive' | 'withdraw' | 'reinstate') {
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
  try {
    await arenaApi.enrollmentAction(props.tournament.slug, row.id, action)
    await load()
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
        <el-button size="small" :loading="loading" @click="load">{{ t('common.refresh') }}</el-button>
        <el-button
          type="primary"
          size="small"
          :disabled="tournament.status !== 'open'"
          @click="showEnroll = true"
        >
          {{ t('arena.enrollments.enroll') }}
        </el-button>
      </div>
    </div>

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
          <template v-if="canManage(row) && row.status === 'active'">
            <el-button size="small" @click="actEnrollment(row, 'archive')">
              {{ t('arena.enrollments.archive') }}
            </el-button>
            <el-button size="small" type="danger" plain @click="actEnrollment(row, 'withdraw')">
              {{ t('arena.enrollments.withdraw') }}
            </el-button>
          </template>
          <el-button
            v-else-if="canManage(row) && row.status === 'withdrawn' && tournament.status !== 'archived'"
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

    <el-dialog v-model="showEnroll" :title="t('arena.enrollments.enrollTitle')" width="480px">
      <el-form label-position="top" @submit.prevent="submitEnroll">
        <el-form-item :label="t('arena.leaderboard.agent')">
          <el-select
            v-model="enrollForm.agent_key"
            filterable
            style="width: 100%"
            :placeholder="t('arena.enrollments.selectAgent')"
          >
            <el-option
              v-for="a in agents.filter((a) => canManage(a) && a.hosting === 'hosted' && a.status === 'active')"
              :key="`${a.kind}@${a.version}`"
              :label="`${a.kind}@${a.version} (${a.hosting})`"
              :value="`${a.kind}@${a.version}`"
            />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('arena.agents.params')">
          <el-input v-model="enrollForm.params" type="textarea" :rows="3" placeholder="{}" />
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
        <el-form-item>
          <el-checkbox v-model="enrollForm.supersede_previous">
            {{ t('arena.enrollments.supersedePrevious') }}
          </el-checkbox>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showEnroll = false">{{ t('common.cancel') }}</el-button>
        <el-button
          type="primary"
          :loading="enrollBusy"
          :disabled="!enrollForm.agent_key"
          @click="submitEnroll"
        >
          {{ t('arena.enrollments.enroll') }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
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
