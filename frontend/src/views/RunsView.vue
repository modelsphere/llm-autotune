<script setup lang="ts">
import { apiErrorText } from '../utils/apiError'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api, type Run } from '../api/client'
import ListFilters from '../components/ListFilters.vue'
import RunDrawer from '../components/RunDrawer.vue'
import { useI18n } from '../i18n'
import { useFirstLoad } from '../utils/load'
import { usePoll } from '../utils/poll'
import { useQueryFilters } from '../utils/queryFilters'
import { failureLabel, isLive, runLabel, runStatus } from '../utils/status'
import { WAITING, WAITING_HINTS } from '../utils/waiting'
import { duration, exactTime, relativeTime } from '../utils/time'

const { t } = useI18n()
const route = useRoute()
const router = useRouter()
const runs = ref<Run[]>([])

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
const scope = computed(() => {
  const job = selected.value.job?.[0]
  if (job) return { key: 'job', label: t('runs.job', { id: job }) }
  const campaign = selected.value.campaign?.[0]
  if (campaign) return { key: 'campaign', label: t('runs.campaignN', { id: campaign }) }
  return null
})
function showJob(id: number) {
  selected.value = { ...selected.value, job: [String(id)], campaign: [] }
}
function clearScope() {
  selected.value = { ...selected.value, job: [], campaign: [] }
}

async function load() {
  const params = new URLSearchParams()
  for (const s of selected.value.status ?? []) params.append('status', s)
  for (const j of selected.value.job ?? []) params.append('job_id', j)
  for (const c of selected.value.campaign ?? []) params.append('campaign_id', c)
  runs.value = (await api.get('/runs', { params })).data
}

// -- one run, in a drawer; ?run=<id> opens it, so a run can be linked to -----
const openId = ref<number | null>(null)
const drawerOpen = ref(false)
function queryRun(): number | null {
  const id = Number(route.query.run)
  return Number.isInteger(id) && id > 0 ? id : null
}
function openRun(run: Pick<Run, 'id'>) {
  openId.value = run.id
  drawerOpen.value = true
  if (queryRun() !== run.id) void router.replace({ query: { ...route.query, run: String(run.id) } })
}
watch(drawerOpen, (isOpen) => {
  if (isOpen || queryRun() == null) return
  const { run: _closed, ...rest } = route.query
  void router.replace({ query: rest })
})
watch(() => route.query.run, () => {
  const id = queryRun()
  if (id != null && (id !== openId.value || !drawerOpen.value)) openRun({ id })
})

const first = useFirstLoad(load)
watch(selected, () => { page.value = 1; void load() }, { deep: true })

/** A page at a time: 200 rows in one table was a page you scroll for a minute. */
const PAGE = 50
const page = ref(1)
const pageRows = computed(() => runs.value.slice((page.value - 1) * PAGE, page.value * PAGE))

const STATUSES = ['live', 'succeeded', 'failed', 'killed']
const filterFields = computed(() => [
  {
    key: 'status', label: t('common.status'),
    options: STATUSES.map((s) => ({
      value: s, label: s === 'live' ? t('filters.live') : runLabel(s),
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

async function stopRun(run: Run) {
  try {
    await ElMessageBox.confirm(
      t('runs.stopConfirm', { id: run.id }),
      t('runs.stopTitle'),
      {
        confirmButtonText: t('runs.stopIt'),
        cancelButtonText: t('common.cancel'),
        type: 'warning',
      },
    )
  } catch {
    return
  }
  try {
    await api.post(`/runs/${run.id}/stop`)
    ElMessage.success(t('runs.stopRequested'))
    await load()
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('runs.stopFailed')))
  }
}

const poll = usePoll(load, 10000)
onMounted(() => {
  void first.run()
  poll.start()
  const linked = queryRun()
  if (linked != null) openRun({ id: linked })
})
</script>

<template>
  <div class="page">
    <h1 class="page-title">{{ t('runs.title') }}</h1>
    <div class="filters-row">
      <el-tag v-if="scope" closable class="scope" @close="clearScope">{{ scope.label }}</el-tag>
      <ListFilters v-model="statusFilter" :fields="filterFields" class="grow" />
    </div>
    <el-table :data="pageRows" class="clickable" @row-click="openRun"
      v-loading="first.loading" :empty-text="first.emptyText()">
      <el-table-column prop="id" :label="t('common.id')" width="70" />
      <el-table-column :label="t('runs.of')" min-width="200">
        <template #default="{ row }">
          <a v-if="row.job_id" href="#" class="nav-link" :title="t('runs.onlyThisJob')"
            @click.stop.prevent="showJob(row.job_id)">{{ t('runs.job', { id: row.job_id }) }}</a>
          <span v-else class="muted">{{ row.campaign_name || '—' }}</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('common.status')" min-width="190">
        <template #default="{ row }">
          <el-tag :type="runStatus(row.status).type" size="small">
            {{ runLabel(row.status) }}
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
        <template #default="{ row }">{{ duration(row.started_at, row.finished_at) }}</template>
      </el-table-column>
      <el-table-column label="" width="90">
        <template #default="{ row }">
          <el-button v-if="isLive(row.status)" size="small" type="danger" plain
            @click.stop="stopRun(row)">
            {{ t('common.stop') }}
          </el-button>
        </template>
      </el-table-column>
      <template #empty>
        <span class="muted">{{ first.emptyText(t('runs.noneMatch')) }}</span>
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
