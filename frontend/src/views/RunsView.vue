<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import type { Run } from '../api/client'
import ListFilters from '../components/ListFilters.vue'
import JobSummary from '../components/JobSummary.vue'
import RunDrawer from '../components/RunDrawer.vue'
import { useI18n } from '../i18n'
import { useJobDetail, useRunList } from '../utils/runList'
import { useQueryFilters } from '../utils/queryFilters'
import { failureLabel, isLive, runLabel, runStatus } from '../utils/status'
import { WAITING, WAITING_HINTS } from '../utils/waiting'
import { duration, exactTime, relativeTime } from '../utils/time'

const { t } = useI18n()
const route = useRoute()
const router = useRouter()

// The server filters: the list is the newest 200 runs, and a filter has to
// reach past them to the runs it asks for. `job` and `campaign` narrow it to
// one job's (or one old campaign's) runs: links arrive with them, and an old
// /campaigns/:id link lands here as ?campaign=.
const { selected } = useQueryFilters(['status', 'job', 'campaign'])

/** The filter menu offers status only; job and campaign show as a tag. */
const statusFilter = computed({
  get: () => ({ status: selected.value.status ?? [] }),
  set: (v: Record<string, string[]>) => { selected.value = { ...selected.value, status: v.status ?? [] } },
})
const scope = computed(() => [
  ...(selected.value.job ?? []).map(id => t('runs.job', { id })),
  ...(selected.value.campaign ?? []).map(id => t('runs.campaignN', { id })),
].join(' · '))
function clearScope() {
  selected.value = { ...selected.value, job: [], campaign: [] }
}

const filter = computed(() => {
  const params = new URLSearchParams()
  for (const s of selected.value.status ?? []) params.append('status', s)
  for (const j of selected.value.job ?? []) params.append('job_id', j)
  for (const c of selected.value.campaign ?? []) params.append('campaign_id', c)
  return params
})
const { runs, error, loading, load, canStop, stopping, stopRun } = useRunList(filter, true)
const { job, error: jobError, load: loadJob } = useJobDetail(filter)
function refresh() {
  void load()
  void loadJob()
}

// -- one run, in a drawer; ?run=<id> opens it, so a run can be linked to -----
const openId = computed(() => {
  const id = Number(route.query.run)
  return Number.isSafeInteger(id) && id > 0 ? id : null
})
const drawerOpen = computed({
  get: () => openId.value != null,
  set(show) {
    if (!show && openId.value != null) void router.replace({ query: { ...route.query, run: undefined } })
  },
})
function openRun(run: Pick<Run, 'id'>) {
  void router.replace({ query: { ...route.query, run: String(run.id) } })
}

/** A page at a time: 200 rows in one table was a page you scroll for a minute. */
const PAGE = 50
const page = ref(1)
watch(filter, () => { page.value = 1 })
watch(() => runs.value.length, count => {
  page.value = Math.min(page.value, Math.max(1, Math.ceil(count / PAGE)))
})
const pageRows = computed(() => runs.value.slice((page.value - 1) * PAGE, page.value * PAGE))

const STATUSES = ['live', 'succeeded', 'failed', 'killed']
const filterFields = computed(() => [
  {
    key: 'status', label: t('common.status'),
    options: STATUSES.map((s) => ({
      value: s, label: s === 'live' ? t('filters.live')
        : s === 'health_check' ? t('workspaces.jobStatus.gating') : runLabel(s),
    })),
  },
])

// Why a live run has not started, on the row itself: a run queued for cards
// clears on its own, a pod no node matches does not, and the list is where
// someone notices either.
function waitingLabel(run: Run): string {
  return t(WAITING[run.waiting_for || 'cards'] ?? 'runs.waitingCards')
}
function waitingHint(run: Run): string {
  const hint = t(WAITING_HINTS[run.waiting_for || 'cards'] ?? 'runs.waitingCardsHint')
  return run.waiting_reason ? `${hint} ${run.waiting_reason}` : hint
}

</script>

<template>
  <div class="page">
    <h1 class="page-title">{{ t('runs.title') }}</h1>
    <div class="filters-row">
      <el-tag v-if="scope" closable class="scope" @close="clearScope">{{ scope }}</el-tag>
      <ListFilters v-model="statusFilter" :fields="filterFields" class="grow" />
      <el-button :loading="loading" @click="refresh">{{ t('common.refresh') }}</el-button>
    </div>
    <el-alert v-if="jobError" class="job-context" :closable="false" type="warning"
      :title="t('runs.jobLoadFailed')">
      <span v-if="jobError !== t('runs.jobLoadFailed')">{{ jobError }}</span>
      <el-button link type="primary" @click="loadJob">{{ t('common.retry') }}</el-button>
    </el-alert>
    <JobSummary v-else-if="job" :job="job" />
    <el-alert v-if="error" :closable="false" type="error" :title="error">
      <el-button size="small" :loading="loading" @click="load">{{ t('common.retry') }}</el-button>
    </el-alert>
    <el-table v-if="!error || runs.length" :data="pageRows" class="clickable" @row-click="openRun"
      v-loading="loading">
      <el-table-column prop="id" :label="t('common.id')" width="70" />
      <el-table-column :label="t('runs.of')" min-width="200">
        <template #default="{ row }">
          <router-link v-if="row.job_id" class="nav-link" :title="t('runs.onlyThisJob')"
            :to="{ path: '/runs', query: { ...route.query, job: row.job_id, campaign: undefined, run: undefined } }"
            @click.stop>{{ t('runs.job', { id: row.job_id }) }}</router-link>
          <span v-else class="muted">{{ row.campaign_name || '—' }}</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('common.status')" min-width="190">
        <template #default="{ row }">
          <el-tag :type="runStatus(row.status).type" size="small">
            {{ row.status === 'health_check' ? t('workspaces.jobStatus.gating') : runLabel(row.status) }}
          </el-tag>
          <el-tooltip v-if="row.waiting_since && isLive(row.status)"
            :content="waitingHint(row)" placement="top">
            <el-tag size="small" type="warning" effect="plain" class="waiting">
              {{ waitingLabel(row) }}</el-tag>
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column :label="t('runs.failure')" width="130">
        <template #default="{ row }">{{ failureLabel(row.failure_class || '') }}</template>
      </el-table-column>
      <el-table-column :label="t('filters.owner')" width="110">
        <template #default="{ row }"><span class="muted">{{ row.owner_name || '—' }}</span></template>
      </el-table-column>
      <el-table-column :label="t('runs.container')" min-width="160">
        <template #default="{ row }"><span class="mono">{{ row.container_name }}</span></template>
      </el-table-column>
      <el-table-column :label="t('common.started')" min-width="120">
        <template #default="{ row }">
          <span :title="exactTime(row.started_at ?? row.created_at)">
            {{ relativeTime(row.started_at ?? row.created_at) }}
          </span>
        </template>
      </el-table-column>
      <el-table-column :label="t('common.took')" width="90">
        <template #default="{ row }">{{ duration(row.started_at, row.finished_at ?? (isLive(row.status) ? new Date().toISOString() : null)) }}</template>
      </el-table-column>
      <el-table-column label="" width="90">
        <template #default="{ row }">
          <el-button v-if="isLive(row.status)" size="small" type="danger" plain
            :disabled="!canStop(row) || stopping != null" :loading="stopping === row.id"
            :title="row.can_stop === false ? t('runs.stopUnavailable') : undefined"
            @click.stop="stopRun(row)">
            {{ t('common.stop') }}
          </el-button>
        </template>
      </el-table-column>
      <template #empty>
        <span class="muted">{{ loading ? t('common.loading') :
          job?.runs?.length === 0 ? t('runs.noAttempts') : t('runs.noneMatch') }}</span>
      </template>
    </el-table>
    <el-pagination v-if="runs.length > PAGE" v-model:current-page="page" :page-size="PAGE"
      :total="runs.length" layout="total, prev, pager, next" class="pager" />
    <RunDrawer v-model="drawerOpen" :run-id="openId" />
  </div>
</template>

<style scoped>
.pager { margin-top: 12px; justify-content: flex-end; }
.filters-row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.filters-row .grow { flex: 1; }
.clickable :deep(.el-table__row) { cursor: pointer; }
.waiting { margin-left: 4px; }
</style>
