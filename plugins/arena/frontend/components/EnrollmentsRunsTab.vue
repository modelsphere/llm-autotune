<script setup lang="ts">
/** Enrolled agents management + ArenaRuns execution table with Workspace links,
 *  retry/cancel controls, and Approve Hub Handoff action. */
import { ElMessage } from 'element-plus'
import { onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { apiErrorText, useI18n, type LlmEndpoint } from '@/plugins/api'

import { arenaApi } from '../api'
import type { ArenaEnrollment, ArenaRun, ArenaTournament, RegisteredAgent } from '../types'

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
const router = useRouter()

const loading = ref(false)
const enrollments = ref<ArenaEnrollment[]>([])
const runs = ref<ArenaRun[]>([])
const trackFilter = ref('')
const statusFilter = ref('')

const showEnroll = ref(false)
const enrollBusy = ref(false)
const enrollForm = reactive({
  agent_key: '',
  supersede_previous: true,
  skip_smoke_check: false,
  byo_llm_endpoint_id: null as number | null,
})

async function load() {
  loading.value = true
  try {
    const [e, r] = await Promise.all([
      arenaApi.listEnrollments(props.tournament.slug),
      arenaApi.listRuns(props.tournament.slug, {
        track: trackFilter.value || undefined,
        status: statusFilter.value || undefined,
      }),
    ])
    enrollments.value = e
    runs.value = r
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.runs.loadFailed')))
  } finally {
    loading.value = false
  }
}

onMounted(load)
watch(() => [props.tournament.slug, trackFilter.value, statusFilter.value], load)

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
    if (props.isAdmin && enrollForm.skip_smoke_check) body.skip_smoke_check = true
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

async function actEnrollment(row: ArenaEnrollment, action: 'archive' | 'withdraw') {
  try {
    await arenaApi.enrollmentAction(props.tournament.slug, row.id, action)
    await load()
    emit('changed')
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.enrollments.actionFailed')))
  }
}

async function cancelRun(row: ArenaRun) {
  try {
    await arenaApi.cancelRun(props.tournament.slug, row.id)
    await load()
    emit('changed')
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.runs.actionFailed')))
  }
}

async function retryRun(row: ArenaRun) {
  try {
    await arenaApi.retryRun(props.tournament.slug, row.id)
    await load()
    emit('changed')
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.runs.actionFailed')))
  }
}

async function approveHandoff(row: ArenaRun) {
  try {
    await arenaApi.approveHandoff(props.tournament.slug, row.id)
    await load()
    emit('changed')
    ElMessage.success(t('arena.runs.handoffSubmitted'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.runs.actionFailed')))
  }
}

function runTagType(status: string): 'success' | 'warning' | 'danger' | 'info' {
  if (status === 'completed') return 'success'
  if (status === 'running') return 'warning'
  if (status === 'failed' || status === 'invalid') return 'danger'
  return 'info'
}

defineExpose({ reload: load })
</script>

<template>
  <div class="enrollments-runs">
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

    <el-table :data="enrollments" size="small" :empty-text="t('arena.enrollments.empty')">
      <el-table-column prop="agent" :label="t('arena.leaderboard.agent')" min-width="180">
        <template #default="{ row }">
          <span class="mono"><b>{{ row.agent }}</b></span>
        </template>
      </el-table-column>
      <el-table-column prop="owner" :label="t('arena.agents.owner')" width="130" />
      <el-table-column :label="t('arena.tracks.status')" width="120">
        <template #default="{ row }">
          <el-tag
            size="small"
            :type="row.status === 'active' ? 'success' : row.status === 'superseded' ? 'info' : 'warning'"
          >
            {{ row.status }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column width="190" align="right">
        <template #default="{ row }">
          <template v-if="row.status === 'active'">
            <el-button size="small" @click="actEnrollment(row, 'archive')">
              {{ t('arena.enrollments.archive') }}
            </el-button>
            <el-button size="small" type="danger" plain @click="actEnrollment(row, 'withdraw')">
              {{ t('arena.enrollments.withdraw') }}
            </el-button>
          </template>
        </template>
      </el-table-column>
    </el-table>

    <div class="head mt">
      <h3>{{ t('arena.runs.title') }} ({{ runs.length }})</h3>
      <div class="actions">
        <el-select
          v-model="trackFilter"
          size="small"
          clearable
          :placeholder="t('arena.matrix.allTracks')"
          style="width: 170px"
        >
          <el-option
            v-for="s in tournament.tracks ?? []"
            :key="s.id"
            :label="s.track_slug"
            :value="s.track_slug"
          />
        </el-select>
        <el-select
          v-model="statusFilter"
          size="small"
          clearable
          :placeholder="t('arena.runs.allStatuses')"
          style="width: 140px"
        >
          <el-option value="scheduled" label="scheduled" />
          <el-option value="running" label="running" />
          <el-option value="completed" label="completed" />
          <el-option value="failed" label="failed" />
          <el-option value="invalid" label="invalid" />
        </el-select>
      </div>
    </div>

    <el-table v-loading="loading" :data="runs" size="small" :empty-text="t('arena.runs.empty')">
      <el-table-column prop="id" label="#" width="64" />
      <el-table-column :label="t('arena.leaderboard.agent')" min-width="150">
        <template #default="{ row }">
          <span class="mono">{{ row.agent }}</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('arena.tracks.track')" min-width="140">
        <template #default="{ row }">
          <div class="mono">{{ row.track_slug }}</div>
          <div class="muted tiny mono">{{ row.pinned_revision_id }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t('arena.tracks.status')" width="115">
        <template #default="{ row }">
          <el-tag size="small" :type="runTagType(row.status)">{{ row.status }}</el-tag>
          <div v-if="row.error" class="bad tiny">{{ row.error }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t('arena.leaderboard.score')" width="110" align="right">
        <template #default="{ row }">
          <span class="mono">
            {{ row.normalized_score != null ? row.normalized_score.toFixed(3) : '—' }}
          </span>
        </template>
      </el-table-column>
      <el-table-column :label="t('arena.runs.workspace')" width="110">
        <template #default="{ row }">
          <el-button
            v-if="row.workspace_id"
            link
            type="primary"
            size="small"
            @click="router.push(`/workspaces/${row.workspace_id}`)"
          >
            #{{ row.workspace_id }}
          </el-button>
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('arena.runs.handoff')" width="130">
        <template #default="{ row }">
          <el-tag
            v-if="row.hub_handoff_status && row.hub_handoff_status !== 'skipped'"
            size="small"
            :type="row.hub_handoff_status === 'submitted' ? 'success' : 'warning'"
          >
            {{ row.hub_handoff_status }}
          </el-tag>
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column width="200" align="right">
        <template #default="{ row }">
          <el-button
            v-if="isAdmin && row.hub_handoff_status === 'pending_approval'"
            size="small"
            type="success"
            plain
            @click="approveHandoff(row)"
          >
            {{ t('arena.runs.approveHandoff') }}
          </el-button>
          <el-button
            v-if="['scheduled', 'running'].includes(row.status)"
            size="small"
            type="danger"
            plain
            @click="cancelRun(row)"
          >
            {{ t('arena.runs.cancel') }}
          </el-button>
          <el-button
            v-if="['failed', 'cancelled'].includes(row.status)"
            size="small"
            @click="retryRun(row)"
          >
            {{ t('arena.runs.retry') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>

    <!-- Enroll Agent Dialog -->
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
              v-for="a in agents"
              :key="`${a.kind}@${a.version}`"
              :label="`${a.kind}@${a.version} (${a.hosting})`"
              :value="`${a.kind}@${a.version}`"
            />
          </el-select>
        </el-form-item>
        <el-form-item
          v-if="tournament.budget.llm_mode === 'byo'"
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
        <el-form-item v-if="isAdmin">
          <el-checkbox v-model="enrollForm.skip_smoke_check">
            {{ t('arena.enrollments.skipSmokeCheck') }}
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
  margin-bottom: 10px;
}
.head h3 {
  margin: 0;
}
.actions {
  display: flex;
  gap: 8px;
  align-items: center;
}
.mt {
  margin-top: 22px;
}
.tiny {
  font-size: 11px;
}
.bad {
  color: var(--el-color-danger);
}
</style>
