<script setup lang="ts">
/** Tournament detail page with 4 single-source-of-truth tabs:
 *  Leaderboard (unified with matrix), Tracks (Pin & Sync), Enrolled Agents,
 *  and Settings (scoring, budget, pool, schedule, rules). */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  apiErrorText,
  BackLink,
  useAuthStore,
  useI18n,
  type LlmEndpoint,
} from '@/plugins/api'

import { arenaApi, arenaErrorCode } from '../api'
import { revisionLabel } from '../revisions'
import EnrollmentsTab from '../components/EnrollmentsTab.vue'
import LeaderboardTab from '../components/LeaderboardTab.vue'
import TournamentSettingsTab from '../components/TournamentSettingsTab.vue'
import TracksSyncTab from '../components/TracksSyncTab.vue'
import type { ArenaPool, ArenaRun, ArenaTournament, HubTrackSummary, RegisteredAgent } from '../types'

const { t, locale } = useI18n()
const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const isAdmin = computed(() => auth.user?.role === 'admin')

const slug = computed(() => String(route.params.slug ?? ''))

type TabName = 'leaderboard' | 'tracks' | 'agents' | 'settings'
const VALID_TABS: TabName[] = ['leaderboard', 'tracks', 'agents', 'settings']
const activeTab = computed<TabName>({
  get() {
    const tab = route.query.tab as TabName
    return VALID_TABS.includes(tab) ? tab : 'leaderboard'
  },
  set(tab) {
    if (tab !== route.query.tab) {
      router.push({ query: { ...route.query, tab: tab === 'leaderboard' ? undefined : tab } })
    }
  },
})

const loading = ref(false)
const acting = ref(false)
const tournament = ref<ArenaTournament | null>(null)
const hubTracks = ref<HubTrackSummary[]>([])
const pools = ref<ArenaPool[]>([])
const agents = ref<RegisteredAgent[]>([])
const canImport = ref(false)

function updateRegistry(result: Awaited<ReturnType<typeof arenaApi.registry>> | null) {
  agents.value = result?.items ?? []
  canImport.value = isAdmin.value || result?.registration?.enabled === true
}

function addAgent(agent: RegisteredAgent) {
  agents.value = [agent, ...agents.value.filter(a => a.kind !== agent.kind || a.version !== agent.version)]
}

const endpoints = ref<LlmEndpoint[]>([])

const boardRef = ref<InstanceType<typeof LeaderboardTab> | null>(null)
const archiveBlocks = ref<ArenaRun[]>([])
const editable = computed(() => isAdmin.value && tournament.value?.status !== 'archived')
const enrollRef = ref<{ reload: () => void } | null>(null)

let requestId = 0
const loadError = ref('')
const optionErrors = ref<string[]>([])
async function load(liveOnly = false) {
  const current = slug.value
  if (!current || (liveOnly && acting.value)) return
  const id = ++requestId
  loading.value = true
  try {
    if (!auth.user) await auth.fetchMe()
    if (liveOnly && tournament.value) {
      // A manual refresh on the board or enrollment list should pick up new
      // agent versions and the registration window without resetting a draft
      // in Settings.
      const [row, roster] = await Promise.all([
        arenaApi.getTournament(current), arenaApi.registry(!isAdmin.value),
      ])
      if (id !== requestId || !tournament.value) return
      tournament.value.status = row.status
      tournament.value.enrollment_count = row.enrollment_count
      tournament.value.track_count = row.track_count
      tournament.value.tracks = row.tracks
      updateRegistry(roster)
      loadError.value = ''
      return
    }
    const [tRow, hTracks, pList, aList, epList] = await Promise.all([
      arenaApi.getTournament(current),
      isAdmin.value ? arenaApi.listHubTracks().catch(() => null) : [],
      isAdmin.value ? arenaApi.listPools().catch(() => null) : [],
      arenaApi.registry(!isAdmin.value).catch(() => null),
      isAdmin.value ? arenaApi.listLlmEndpoints().catch(() => null) : [],
    ])
    if (id !== requestId) return
    loadError.value = aList == null ? t('arena.agents.loadFailed') : ''
    tournament.value = tRow
    optionErrors.value = [
      hTracks == null && 'hubTracksUnavailable',
      pList == null && 'poolsUnavailable',
      epList == null && 'endpointsUnavailable',
    ].filter((key): key is string => !!key)
    hubTracks.value = hTracks ?? []
    pools.value = pList ?? []
    updateRegistry(aList)
    endpoints.value = epList ?? []
  } catch (error) {
    if (id === requestId) loadError.value = apiErrorText(error, t('arena.tournament.loadFailed'))
  } finally {
    if (id === requestId) loading.value = false
  }
}

watch(slug, () => {
  tournament.value = null
  archiveBlocks.value = []
  loadError.value = ''
  optionErrors.value = []
  void load()
}, { immediate: true })

async function refreshAll(liveOnly = false) {
  await load(liveOnly)
  boardRef.value?.reload()
  enrollRef.value?.reload()
}

function onSettingsSaved(updated: ArenaTournament) {
  tournament.value = updated
  boardRef.value?.reload()
}

async function reviewPending(slugAtRequest: string) {
  // A previous track revision can still be finishing outside the current board.
  const rows = await arenaApi.listRuns(slugAtRequest, { status: 'running' }).catch(() => null)
  if (slug.value !== slugAtRequest || !editable.value) return
  archiveBlocks.value = rows ?? []
  if (!rows) ElMessage.warning(t('arena.tournament.archivePending'))
  else if (!rows.length) ElMessage.info(t('arena.tournament.archiveRetry'))
  boardRef.value?.reload()
}

async function cancelPending(run: ArenaRun) {
  const current = slug.value
  await boardRef.value?.cancelRun(run)
  if (slug.value === current) await reviewPending(current)
}

async function lifecycle(action: 'open' | 'pause' | 'close' | 'archive') {
  if (!tournament.value) return
  const current = tournament.value.slug
  if (action !== 'open') {
    const title = t(`arena.tournament.${action}`)
    const msg = t(`arena.tournament.${action}Confirm`, { name: tournament.value.name })
    try {
      await ElMessageBox.confirm(msg, title, {
        type: action === 'archive' ? 'error' : 'warning',
        confirmButtonText: title,
        cancelButtonText: t('common.cancel'),
      })
    } catch {
      return
    }
  }
  acting.value = true
  try {
    if (slug.value !== current || loading.value) return
    const updated = await arenaApi.transitionTournament(current, action)
    if (slug.value !== current) return
    tournament.value = updated
    archiveBlocks.value = []
    ElMessage.success(t('arena.tournament.statusUpdated'))
  } catch (error) {
    if (slug.value !== current) return
    if (arenaErrorCode(error) === 'archive_pending') await reviewPending(current)
    else if (arenaErrorCode(error) === 'tournament_archived') await refreshAll()
    else ElMessage.error(apiErrorText(error, t('arena.tournament.actionFailed')))
  } finally {
    acting.value = false
  }
}
</script>

<template>
  <div class="page">
    <BackLink to="/arena" :label="t('arena.home.title')" />

    <el-alert v-if="loadError" type="error" :title="loadError" :closable="false">
      <el-button size="small" :loading="loading" @click="load(!!tournament)">{{ t('common.refresh') }}</el-button>
    </el-alert>
    <el-alert v-if="optionErrors.length" type="warning" :closable="false"
      :title="optionErrors.map(key => t('arena.tournament.' + key)).join(' · ')">
      <el-button size="small" :loading="loading" @click="load()">{{ t('common.retry') }}</el-button>
    </el-alert>
    <el-skeleton v-if="loading && !tournament" :rows="6" animated class="mt" />

    <template v-else-if="tournament">
      <div class="header">
        <div>
          <div class="title-row">
            <h1 class="page-title">{{ tournament.name }}</h1>
            <el-tag
              :type="tournament.status === 'open' ? 'success' : tournament.status === 'paused' ? 'warning' : 'info'"
              size="small"
            >
              {{ t(`arena.status.${tournament.status}`) }}
            </el-tag>
          </div>
          <p v-if="tournament.description" class="desc">{{ tournament.description }}</p>
        </div>

        <div v-if="editable" class="actions">
          <el-button
            v-if="['draft', 'paused', 'closed'].includes(tournament.status)"
            type="success"
            size="small"
            :loading="acting" :disabled="loading"
            @click="lifecycle('open')"
          >
            {{ t('arena.tournament.open') }}
          </el-button>
          <el-button
            v-if="tournament.status === 'open'"
            type="warning"
            size="small"
            :loading="acting" :disabled="loading"
            @click="lifecycle('pause')"
          >
            {{ t('arena.tournament.pause') }}
          </el-button>
          <el-button
            v-if="['open', 'paused'].includes(tournament.status)"
            size="small"
            :loading="acting" :disabled="loading"
            @click="lifecycle('close')"
          >
            {{ t('arena.tournament.close') }}
          </el-button>
          <el-button
            type="danger"
            plain
            size="small"
            :loading="acting" :disabled="loading"
            @click="lifecycle('archive')"
          >
            {{ t('arena.tournament.archive') }}
          </el-button>
        </div>
      </div>

      <el-alert v-if="tournament.status === 'archived'" type="info" :closable="false"
        :title="t('arena.tournament.frozen')" />
      <el-alert v-else-if="editable && archiveBlocks.length" type="warning"
        :title="t('arena.tournament.archivePending')" @close="archiveBlocks = []">
        <div v-for="run in archiveBlocks" :key="run.id" class="pending-run">
          {{ run.agent }} · {{ run.track_slug }} ·
          <span :title="run.pinned_revision_id">
            {{ revisionLabel(tournament.tracks?.find(s => s.id === run.track_slot_id),
              run.pinned_revision_id, locale === 'zh') }}
          </span>
          <RouterLink v-if="run.workspace_id" :to="`/workspaces/${run.workspace_id}`">
            {{ t('arena.runs.openWorkspace') }}
          </RouterLink>
          <el-button size="small" plain type="danger" @click="cancelPending(run)">
            {{ t('arena.runs.cancel') }}
          </el-button>
        </div>
      </el-alert>
      <el-tabs v-model="activeTab" class="main-tabs">
        <el-tab-pane :label="t('arena.tabs.leaderboard')" name="leaderboard">
          <LeaderboardTab
            ref="boardRef"
            :tournament="tournament"
            :agents="agents"
            :is-admin="editable"
            :visible="activeTab === 'leaderboard'"
            :context-busy="loading || !!loadError"
            @refresh="load(true)"
          />
        </el-tab-pane>

        <el-tab-pane :label="`${t('arena.tabs.tracks')} (${tournament.track_count})`" name="tracks">
          <TracksSyncTab
            :tournament="tournament"
            :hub-tracks="hubTracks"
            :pools="pools"
            :is-admin="editable"
            :loading="loading || acting"
            @refresh="load()"
            @changed="refreshAll"
          />
        </el-tab-pane>

        <el-tab-pane :label="`${t('arena.tabs.agents')} (${tournament.enrollment_count})`" name="agents">
          <EnrollmentsTab
            ref="enrollRef"
            :tournament="tournament"
            :agents="agents"
            :endpoints="endpoints"
            :can-import="canImport"
            :is-admin="isAdmin"
            @registered="addAgent"
            :context-busy="loading || !!loadError"
            @refresh="load(true)"
            @changed="refreshAll(true)"
          />
        </el-tab-pane>

        <el-tab-pane :label="t('arena.tabs.settings')" name="settings">
          <TournamentSettingsTab
            :tournament="tournament"
            :pools="pools"
            :endpoints="endpoints"
            :is-admin="isAdmin"
            @saved="onSettingsSaved"
          />
        </el-tab-pane>
      </el-tabs>
    </template>
  </div>
</template>

<style scoped>
.page {
  padding: 20px 28px;
  max-width: 1400px;
}
.header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  margin: 10px 0 12px;
  flex-wrap: wrap;
}
.title-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.page-title {
  margin: 0;
  font-size: 24px;
}
.desc {
  margin: 6px 0 0;
  font-size: 13px;
  color: #64748b;
  max-width: 820px;
}
.actions {
  display: flex;
  gap: 8px;
}
.pending-run {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin: 6px 0;
}
.main-tabs {
  margin-top: 4px;
}
.mt {
  margin-top: 16px;
}
</style>
