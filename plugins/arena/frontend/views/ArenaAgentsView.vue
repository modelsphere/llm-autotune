<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { apiErrorText, useAuthStore, useI18n } from '@/plugins/api'

import { arenaApi } from '../api'
import RegisterAgentDialog from '../components/RegisterAgentDialog.vue'
import CancelCheckButton from '../components/CancelCheckButton.vue'
import { agentKey, checking, images, pinned, useChecks } from '../checks'
import type { ArenaTournament, RegisteredAgent, RegistrationQuota, CheckStatus } from '../types'

const { t } = useI18n()
const auth = useAuthStore()
const router = useRouter()

const loading = ref(false)
const agents = ref<RegisteredAgent[]>([])
const statuses = ref<Record<string, CheckStatus> | null>(null)
const quota = ref<RegistrationQuota>()
const usedNames = computed(() => Object.keys(quota.value?.versions_by_kind ?? {}).length)
const exhausted = computed(() => {
  const limits = quota.value
  return limits && usedNames.value >= limits.max_agent_kinds_per_user &&
    Object.values(limits.versions_by_kind).every(count => count >= limits.max_versions_per_kind)
})
const canRegister = computed(() => auth.user?.role === 'admin' ||
  (quota.value?.enabled === true && !exhausted.value))
const showRegister = ref(false)
const picker = ref<HTMLInputElement>()
const importing = ref(false)
const importedParams = ref('')

async function importFile() {
  const file = picker.value?.files?.[0]
  if (!file || !picker.value) return
  picker.value.value = ''
  importedParams.value = ''
  if (file.size > 65536) return ElMessage.error(t('arena.agents.fileLimit'))
  importing.value = true
  try {
    const agent = await arenaApi.importAgent(file)
    if (agent.params) importedParams.value = JSON.stringify(agent.params, null, 2)
    ElMessage.success(t('arena.agents.imported', { agent: `${agent.kind}@${agent.version}` }))
    await load()
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.importFailed')))
  } finally {
    importing.value = false
  }
}

async function download(row: RegisteredAgent) {
  try {
    await arenaApi.exportAgent(row.kind, row.version)
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.exportFailed')))
  }
}

const checksOpen = ref(false)
const selectedAgent = ref<RegisteredAgent | null>(null)
const triggerBusy = reactive<Record<string, boolean>>({})

const { history: checksHistory, busy: checksBusy, error: checkError, refresh: refreshChecks } =
  useChecks(() => checksOpen.value ? selectedAgent.value : null)
watch(checksHistory, history => {
  if (history?.items.length && statuses.value) {
    statuses.value[history.agent] = { status: history.items[0].status, phase: history.items[0].phase, verified: history.verified }
  }
})

function checkLabel(a: RegisteredAgent) {
  if (!statuses.value) return t('arena.agents.statusUnknown')
  const state = statuses.value[agentKey(a)]
  if (!state) return t('arena.agents.unverified')
  return t('arena.agents.' + (state.phase ?? state.status))
}

function canCheck(a: RegisteredAgent) {
  return a.status === 'active' && pinned(a) && !agents.value.some(other =>
    other.owner_id === a.owner_id && checking(statuses.value?.[agentKey(other)]?.status))
}

async function load() {
  loading.value = true
  try {
    if (!auth.user) await auth.fetchMe()
    const mine = auth.user?.role !== 'admin'
    const registry = await arenaApi.registry(mine)
    quota.value = registry.registration
    agents.value = registry.items.filter(
      (a) => a.hosting === 'hosted' && (!mine || a.owner_id === auth.user?.id),
    )
    statuses.value = null
    statuses.value = await arenaApi.checkStatuses()
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.loadFailed')))
  } finally {
    loading.value = false
  }
}

onMounted(load)

const chooseTournament = ref(false)
const tournaments = ref<ArenaTournament[]>([])
const tournamentSlug = ref('')
const selectedTournament = computed(() =>
  tournaments.value.find(row => row.slug === tournamentSlug.value))

async function chooseCheck(a: RegisteredAgent) {
  const key = agentKey(a)
  triggerBusy[key] = true
  try {
    tournaments.value = (await arenaApi.listTournaments()).filter(row =>
      row.status === 'open' || (auth.user?.role === 'admin' && row.status === 'draft'))
    selectedAgent.value = a
    tournamentSlug.value = tournaments.value.length === 1 ? tournaments.value[0].slug : ''
    chooseTournament.value = true
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.home.loadFailed')))
  } finally {
    triggerBusy[key] = false
  }
}

async function triggerCheck() {
  const a = selectedAgent.value
  if (!a || !selectedTournament.value) return
  const key = agentKey(a)
  triggerBusy[key] = true
  try {
    await arenaApi.triggerSmokeCheck(a.kind, a.version, tournamentSlug.value)
    chooseTournament.value = false
    ElMessage.success(t('arena.agents.checkTriggered'))
    if (checksOpen.value) refreshChecks()
    else openChecks(a)
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.checkFailed')))
  } finally {
    triggerBusy[key] = false
  }
}

function openChecks(a: RegisteredAgent) {
  selectedAgent.value = a
  checksOpen.value = true
}
</script>

<template>
  <div class="page">
    <div class="header">
      <div>
        <h1 class="page-title">{{ t('arena.agents.title') }}</h1>
        <p class="muted small">{{ t('arena.agents.subtitle') }}</p>
      </div>
      <div class="actions">
        <el-button :loading="loading" @click="load">{{ t('common.refresh') }}</el-button>
        <input ref="picker" hidden type="file" accept=".yaml,.yml,.json" @change="importFile" />
        <el-button :loading="importing" :disabled="!canRegister" @click="picker?.click()">
          {{ t('arena.agents.importFile') }}
        </el-button>
        <el-button type="primary" :disabled="!canRegister" @click="showRegister = true">
          {{ t('arena.agents.register') }}
        </el-button>
      </div>
    </div>

    <div v-if="quota" class="quota">
      <template v-if="quota.enabled">
        <span>{{ t('arena.agents.quota', {
          used: usedNames, limit: quota.max_agent_kinds_per_user, versions: quota.max_versions_per_kind,
        }) }}</span>
        <span v-if="exhausted" class="muted">{{ t('arena.agents.quotaExhausted') }}</span>
        <span v-else-if="usedNames >= quota.max_agent_kinds_per_user" class="muted">
          {{ t('arena.agents.quotaFull') }}
        </span>
        <span v-else class="muted">{{ t('arena.agents.quotaHint') }}</span>
      </template>
      <span v-else>{{ t('arena.agents.disabled') }}</span>
    </div>

    <el-alert v-if="importedParams" :title="t('arena.agents.valuesHint')" type="info"
      @close="importedParams = ''">
      <pre>{{ importedParams }}</pre>
    </el-alert>
    <el-table v-loading="loading" :data="agents" :empty-text="t('arena.agents.empty')">
      <el-table-column :label="t('arena.agents.agent')" min-width="200">
        <template #default="{ row }">
          <div class="mono"><b>{{ row.kind }}@{{ row.version }}</b></div>
          <div v-if="row.description" class="muted small">{{ row.description }}</div>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.agents.owner')" width="130">
        <template #default="{ row }">{{ row.owner || 'platform' }}</template>
      </el-table-column>

      <el-table-column :label="t('arena.agents.image')" min-width="220" show-overflow-tooltip>
        <template #default="{ row }">
          <div v-for="(image, index) in images(row)" :key="index" class="mono small">{{ image }}</div>
          <div v-if="!pinned(row)" class="bad small">{{ t('arena.agents.digestRequired') }}</div>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.agents.verified')" width="130">
        <template #default="{ row }">
          <el-tag v-if="row.status !== 'active'" size="small" type="info">{{ row.status }}</el-tag>
          <el-tag v-else size="small" :type="statuses?.[agentKey(row)]?.verified ? 'success'
            : statuses?.[agentKey(row)]?.status === 'failed' ? 'danger' : 'info'">
            {{ checkLabel(row) }}
          </el-tag>
          <div v-if="statuses?.[agentKey(row)]?.verified && statuses?.[agentKey(row)]?.status !== 'passed'"
            class="small">{{ t('arena.agents.previousPass') }}</div>
        </template>
      </el-table-column>

      <el-table-column width="340" align="right">
        <template #default="{ row }">
          <el-button size="small" @click="download(row)">
            {{ t('arena.agents.exportTemplate') }}
          </el-button>
          <el-button size="small" @click="openChecks(row)">
            {{ t('arena.agents.checks') }}
          </el-button>
          <el-button
            size="small"
            type="primary"
            plain
            :disabled="!canCheck(row)"
            :loading="triggerBusy[agentKey(row)]"
            @click="chooseCheck(row)"
          >
            {{ t('arena.agents.runCheck') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>

    <RegisterAgentDialog v-model="showRegister" :quota="quota" @registered="load" />

    <el-dialog v-model="chooseTournament" :title="t('arena.agents.checkTitle')" width="min(460px, 92vw)" append-to-body>
      <template v-if="selectedAgent">
        <strong class="mono">{{ agentKey(selectedAgent) }}</strong>
        <p class="muted">{{ t('arena.agents.checkInfo') }}</p>
        <el-select v-model="tournamentSlug" filterable :placeholder="t('arena.agents.tournament')"
          :no-data-text="t('arena.agents.noTournaments')" :aria-label="t('arena.agents.tournament')">
          <el-option v-for="row in tournaments" :key="row.slug" :label="row.name" :value="row.slug" />
        </el-select>
        <p v-if="selectedTournament" class="muted small">
          {{ selectedTournament.pool_name || t('arena.agents.fromTracks') }}
          {{ selectedTournament.pinned_node_names.join(', ') }}
        </p>
        <p v-if="!tournaments.length">{{ t('arena.agents.noTournaments') }}</p>
      </template>
      <template #footer>
        <el-button @click="chooseTournament = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :disabled="!selectedTournament"
          :loading="!!selectedAgent && triggerBusy[agentKey(selectedAgent)]" @click="triggerCheck">
          {{ t('arena.agents.runCheck') }}
        </el-button>
      </template>
    </el-dialog>

    <el-drawer
      v-model="checksOpen"
      :title="selectedAgent ? `${selectedAgent.kind}@${selectedAgent.version} · ${t('arena.agents.checks')}` : ''"
      size="min(520px, 96vw)"
    >
      <el-alert v-if="checkError" type="error" :title="checkError" :closable="false" />
      <el-button size="small" :loading="checksBusy" @click="refreshChecks">{{ t('common.refresh') }}</el-button>
      <el-skeleton v-if="checksBusy && !checksHistory" :rows="4" animated />
      <template v-else-if="checksHistory">
        <div class="drawer-top">
          <el-tag :type="checksHistory.verified ? 'success' : 'warning'">
            {{ checksHistory.verified ? t('arena.agents.passed') : t('arena.agents.unverified') }}
          </el-tag>
          <el-button
            v-if="selectedAgent"
            size="small"
            type="primary"
            :disabled="!canCheck(selectedAgent)"
            :loading="triggerBusy[agentKey(selectedAgent)]"
            @click="chooseCheck(selectedAgent)"
          >
            {{ t('arena.agents.runCheck') }}
          </el-button>
        </div>

        <el-empty v-if="!checksHistory.items.length" :description="t('arena.agents.noChecks')" />

        <div v-else class="check-list">
          <el-card v-for="item in checksHistory.items" :key="item.id" shadow="never" class="check-card">
            <div class="check-card-head">
              <div>
                <el-tag
                  size="small"
                  :type="item.status === 'passed' ? 'success' : item.status === 'failed' ? 'danger' : 'warning'"
                >
                  {{ t('arena.agents.' + (item.phase ?? item.status)) }}
                </el-tag>
                <span class="muted small ml">#{{ item.id }}</span>
                <span v-if="item.tournament_slug" class="muted small ml">{{ item.tournament_slug }}</span>
              </div>
              <CancelCheckButton :item="item" @refresh="refreshChecks" />
              <el-button
                v-if="item.workspace_id && auth.user?.role !== 'contestant'"
                link
                type="primary"
                size="small"
                @click="router.push(`/workspaces/${item.workspace_id}`)"
              >
                Workspace #{{ item.workspace_id }}
              </el-button>
            </div>
            <p v-if="item.error" class="bad small">{{ item.error }}</p>
            <div v-for="step in item.checks" :key="step.name" class="step-row">
              <el-tag size="small" :type="step.ok ? 'success' : 'danger'">{{ step.name }}</el-tag>
              <span class="small">{{ step.detail }}</span>
            </div>
          </el-card>
        </div>
      </template>
    </el-drawer>
  </div>
</template>

<style scoped>
.page {
  padding: 22px clamp(12px, 2vw, 28px);
  max-width: 1240px;
}
.header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 16px;
}
.page-title {
  margin: 0 0 4px;
}
.quota {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 16px;
  color: var(--el-color-primary-dark-2);
  background: var(--el-color-primary-light-9);
  border-radius: 6px;
  padding: 10px 14px;
  font-size: 13px;
  margin: 0 0 16px;
}
.actions .el-button + .el-button { margin-left: 0; }
.header p { margin: 6px 0 0; }
.page :deep(.el-table .el-button + .el-button) { margin-left: 6px; }
.actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.drawer-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 14px;
}
.check-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.check-card-head {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}
.step-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}
.ml {
  margin-left: 6px;
}
.bad {
  color: var(--el-color-danger);
}
.small {
  font-size: 12px;
  line-height: 1.5;
}
</style>
