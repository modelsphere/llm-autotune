<script setup lang="ts">
/** Tournament detail console: lifecycle actions, regulation & budget summary,
 *  and tabs for Leaderboard, Matrix & Convergence, Tracks & Pin/Sync, and
 *  Enrollments & Runs. */
import { ElMessage } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  apiErrorText,
  BackLink,
  useAuthStore,
  useI18n,
  type LlmEndpoint,
  type MachinePool,
} from '@/plugins/api'

import { arenaApi } from '../api'
import EnrollmentsRunsTab from '../components/EnrollmentsRunsTab.vue'
import LeaderboardTab from '../components/LeaderboardTab.vue'
import MatrixConvergenceTab from '../components/MatrixConvergenceTab.vue'
import TracksSyncTab from '../components/TracksSyncTab.vue'
import type { ArenaTournament, HubTrackSummary, RegisteredAgent } from '../types'

const { t } = useI18n()
const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const isAdmin = computed(() => auth.user?.role === 'admin')

const slug = computed(() => String(route.params.slug ?? ''))

type TabName = 'leaderboard' | 'matrix' | 'tracks' | 'runs' | 'rules'
const VALID_TABS: TabName[] = ['leaderboard', 'matrix', 'tracks', 'runs', 'rules']
const activeTab = ref<TabName>(
  VALID_TABS.includes(route.query.tab as TabName)
    ? (route.query.tab as TabName)
    : 'leaderboard',
)
watch(activeTab, (value) => {
  router.replace({ query: { ...route.query, tab: value === 'leaderboard' ? undefined : value } })
})

const loading = ref(false)
const acting = ref(false)
const tournament = ref<ArenaTournament | null>(null)
const hubTracks = ref<HubTrackSummary[]>([])
const pools = ref<MachinePool[]>([])
const agents = ref<RegisteredAgent[]>([])
const endpoints = ref<LlmEndpoint[]>([])

const boardRef = ref<{ reload: () => void } | null>(null)
const matrixRef = ref<{ reload: () => void } | null>(null)
const runsRef = ref<{ reload: () => void } | null>(null)

async function load() {
  if (!slug.value) return
  loading.value = true
  try {
    const [tRow, hTracks, pList, aList, epList] = await Promise.all([
      arenaApi.getTournament(slug.value),
      arenaApi.listHubTracks().catch(() => [] as HubTrackSummary[]),
      arenaApi.listPools().catch(() => [] as MachinePool[]),
      arenaApi.listAgents().catch(() => [] as RegisteredAgent[]),
      isAdmin.value ? arenaApi.listLlmEndpoints().catch(() => [] as LlmEndpoint[]) : Promise.resolve([]),
    ])
    tournament.value = tRow
    hubTracks.value = hTracks
    pools.value = pList
    agents.value = aList
    endpoints.value = epList
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.tournament.loadFailed')))
  } finally {
    loading.value = false
  }
}

onMounted(load)
watch(slug, load)

async function refreshAll() {
  await load()
  boardRef.value?.reload()
  matrixRef.value?.reload()
  runsRef.value?.reload()
}

async function lifecycle(action: 'open' | 'pause' | 'close' | 'archive') {
  if (!tournament.value) return
  acting.value = true
  try {
    tournament.value = await arenaApi.transitionTournament(tournament.value.slug, action)
    ElMessage.success(t('arena.tournament.statusUpdated'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.tournament.actionFailed')))
  } finally {
    acting.value = false
  }
}

const poolName = computed(() => {
  if (!tournament.value?.machine_pool_id) return '—'
  const found = pools.value.find((p) => Number(p.id) === tournament.value?.machine_pool_id)
  return found ? found.name : `#${tournament.value.machine_pool_id}`
})
</script>

<template>
  <div class="page">
    <BackLink to="/arena" :label="t('arena.home.title')" />

    <el-skeleton v-if="loading && !tournament" :rows="6" animated class="mt" />

    <template v-else-if="tournament">
      <div class="header">
        <div>
          <div class="title-row">
            <h1 class="page-title">{{ tournament.name }}</h1>
            <el-tag
              :type="tournament.status === 'open' ? 'success' : tournament.status === 'paused' ? 'warning' : 'info'"
            >
              {{ tournament.status }}
            </el-tag>
          </div>
          <div class="mono muted small">{{ tournament.slug }}</div>
          <p v-if="tournament.description" class="muted small desc">{{ tournament.description }}</p>
        </div>

        <div v-if="isAdmin" class="actions">
          <el-button
            v-if="['draft', 'paused'].includes(tournament.status)"
            type="success"
            size="small"
            :loading="acting"
            @click="lifecycle('open')"
          >
            {{ t('arena.tournament.open') }}
          </el-button>
          <el-button
            v-if="tournament.status === 'open'"
            type="warning"
            size="small"
            :loading="acting"
            @click="lifecycle('pause')"
          >
            {{ t('arena.tournament.pause') }}
          </el-button>
          <el-button
            v-if="['open', 'paused'].includes(tournament.status)"
            size="small"
            :loading="acting"
            @click="lifecycle('close')"
          >
            {{ t('arena.tournament.close') }}
          </el-button>
          <el-button
            v-if="tournament.status !== 'archived'"
            type="danger"
            plain
            size="small"
            :loading="acting"
            @click="lifecycle('archive')"
          >
            {{ t('arena.tournament.archive') }}
          </el-button>
        </div>
      </div>

      <div class="kpi-strip">
        <div class="kpi">
          <span class="kpi-label">{{ t('arena.home.tracks') }}</span>
          <span class="kpi-val">{{ tournament.track_count }}</span>
        </div>
        <div class="kpi">
          <span class="kpi-label">{{ t('arena.home.agents') }}</span>
          <span class="kpi-val">{{ tournament.enrollment_count }}</span>
        </div>
        <div class="kpi">
          <span class="kpi-label">{{ t('arena.tournament.budgetSection') }}</span>
          <span class="kpi-val mono">
            {{ tournament.budget.max_gpus }} GPU · {{ tournament.budget.wall_clock_hours }}h
            <template v-if="tournament.budget.gpu_hours"> · {{ tournament.budget.gpu_hours }} GPU-h</template>
          </span>
        </div>
        <div class="kpi">
          <span class="kpi-label">{{ t('arena.tournament.machinePool') }}</span>
          <span class="kpi-val mono">{{ poolName }}</span>
        </div>
        <div class="kpi">
          <span class="kpi-label">{{ t('arena.tournament.llmMode') }}</span>
          <span class="kpi-val">{{ tournament.budget.llm_mode.toUpperCase() }}</span>
        </div>
      </div>

      <el-tabs v-model="activeTab">
        <el-tab-pane :label="t('arena.tabs.leaderboard')" name="leaderboard">
          <LeaderboardTab ref="boardRef" :tournament="tournament" />
        </el-tab-pane>

        <el-tab-pane :label="t('arena.tabs.matrix')" name="matrix">
          <MatrixConvergenceTab ref="matrixRef" :tournament="tournament" />
        </el-tab-pane>

        <el-tab-pane :label="`${t('arena.tabs.tracks')} (${tournament.track_count})`" name="tracks">
          <TracksSyncTab
            :tournament="tournament"
            :hub-tracks="hubTracks"
            :pools="pools"
            :is-admin="isAdmin"
            @changed="refreshAll"
          />
        </el-tab-pane>

        <el-tab-pane :label="t('arena.tabs.runs')" name="runs">
          <EnrollmentsRunsTab
            ref="runsRef"
            :tournament="tournament"
            :agents="agents"
            :endpoints="endpoints"
            :is-admin="isAdmin"
            @changed="refreshAll"
          />
        </el-tab-pane>

        <el-tab-pane :label="t('arena.tabs.rules')" name="rules">
          <div class="rules-grid">
            <el-card shadow="never">
              <h4>{{ t('arena.tournament.budgetSection') }}</h4>
              <pre class="json-box">{{ JSON.stringify(tournament.budget, null, 2) }}</pre>
            </el-card>
            <el-card shadow="never">
              <h4>{{ t('arena.tournament.scoringSection') }}</h4>
              <pre class="json-box">{{ JSON.stringify(tournament.scoring, null, 2) }}</pre>
            </el-card>
            <el-card shadow="never">
              <h4>{{ t('arena.tournament.rulesScheduleSection') }}</h4>
              <pre class="json-box">{{ JSON.stringify({ rules: tournament.rules, schedule: tournament.schedule }, null, 2) }}</pre>
            </el-card>
          </div>
        </el-tab-pane>
      </el-tabs>
    </template>
  </div>
</template>

<style scoped>
.page {
  padding: 20px 28px;
  max-width: 1320px;
}
.header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  margin: 10px 0 14px;
  flex-wrap: wrap;
}
.title-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.page-title {
  margin: 0;
}
.desc {
  margin: 6px 0 0;
}
.actions {
  display: flex;
  gap: 8px;
}
.kpi-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-bottom: 16px;
}
.kpi {
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  padding: 8px 14px;
  background: var(--el-fill-color-blank);
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.kpi-label {
  font-size: 11px;
  color: var(--el-text-color-secondary);
}
.kpi-val {
  font-size: 14px;
  font-weight: 600;
}
.rules-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: 14px;
}
.json-box {
  font-size: 12px;
  margin: 0;
  white-space: pre-wrap;
}
.mt {
  margin-top: 16px;
}
.small {
  font-size: 12px;
  line-height: 1.5;
}
</style>
