<script setup lang="ts">
/** The runs of one job (or, before jobs, one campaign), embeddable: a small
 *  table, a drawer per run (RunDrawer: launch, results, error, the log as it
 *  grows) and a Stop button on anything still live.
 *
 *  Polls on its own while a run is live, so a page that mounts it needs no
 *  wiring beyond the id. */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'
import { api, fetchRunLog, type LogSource, type Run } from '../api/client'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { usePoll } from '../utils/poll'
import { isLive, runLabel, runStatus } from '../utils/status'
import { duration, exactTime, relativeTime } from '../utils/time'
import LogDialog from './LogDialog.vue'
import RunDrawer from './RunDrawer.vue'

const props = defineProps<{
  /** The job whose runs these are. */
  jobId?: number | null
  /** An old entry's campaign, read when there is no job. */
  campaignId?: number | null
  /** Used in download filenames and the log dialog's title. */
  name: string
}>()
const { t } = useI18n()

const runs = ref<Run[]>([])
const loaded = ref(false)
const openId = ref<number | null>(null)
const drawerOpen = ref(false)
const logOpen = ref(false)

/** What to ask GET /runs for: the job, else the campaign, else nothing. */
const filter = computed((): Record<string, number> | null =>
  props.jobId != null ? { job_id: props.jobId }
    : props.campaignId != null ? { campaign_id: props.campaignId } : null)

async function load() {
  const params = filter.value
  if (params == null) {
    runs.value = []
    loaded.value = true
    return
  }
  const key = JSON.stringify(params)
  try {
    const data = (await api.get('/runs', { params })).data
    // The id changed while this was in flight: its answer is stale.
    if (key === JSON.stringify(filter.value)) runs.value = data
  } catch {
    if (key === JSON.stringify(filter.value)) runs.value = []
  } finally {
    loaded.value = true
  }
}

const anyLive = computed(() => runs.value.some((r) => isLive(r.status)))

function openRun(run: Run) {
  openId.value = run.id
  drawerOpen.value = true
}

async function stopRun(run: Run) {
  try {
    await ElMessageBox.confirm(
      t('runs.stopConfirm', { id: run.id }), t('runs.stopTitle'),
      { confirmButtonText: t('runs.stopIt'), cancelButtonText: t('common.cancel'),
        type: 'warning' },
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

/** Every run's engine log, newest first, for the one-dialog view. */
const logSources = computed<LogSource[]>(() =>
  [...runs.value].sort((a, b) => b.id - a.id).map((r) => ({
    key: `run-${r.id}`,
    label: `run ${r.id} · ${runLabel(r.status)}${r.container_name ? ` · ${r.container_name}` : ''}`,
    fetch: () => fetchRunLog(r.id),
    filename: `${props.name || 'run'}-run-${r.id}.log`,
  })),
)

// What a queued run waits for, as its tag reads; the tooltip adds what the
// cluster or the queue last said.
const WAITING: Record<string, string> = {
  cards: 'runs.waitingCards', node_port: 'runs.waitingPort', image: 'runs.waitingImage',
}
function waitingLabel(run: Run): string {
  return t(WAITING[run.waiting_for || 'cards'] ?? 'runs.waitingCards')
}
function waitingHint(run: Run): string {
  const hint = run.waiting_for === 'node_port' ? t('runs.waitingPortHint')
    : run.waiting_for === 'image' ? t('runs.waitingImageHint') : t('runs.waitingCardsHint')
  return run.waiting_reason ? `${hint} ${run.waiting_reason}` : hint
}

// Poll only while something is live, or nothing has started yet (a queued
// entry's first run appears on its own); finished runs do not move.
const poll = usePoll(() => (anyLive.value || !runs.value.length ? load() : undefined), 10_000)
onMounted(async () => {
  await load()
  poll.start()
})
watch(filter, load)

defineExpose({ reload: load })
</script>

<template>
  <div class="run-list">
    <div class="runs-head">
      <span class="muted tiny">
        {{ runs.length ? t('runs.count', { n: runs.length }) : (loaded ? t('runs.none') : t('common.loading')) }}
      </span>
      <el-button v-if="runs.length" size="small" @click="logOpen = true">
        {{ t('runs.logs') }}
      </el-button>
    </div>
    <el-table v-if="runs.length" :data="runs" size="small" @row-click="openRun"
      class="clickable">
      <el-table-column prop="id" :label="t('common.id')" width="70" />
      <el-table-column :label="t('runs.status')" width="140">
        <template #default="{ row }">
          <el-tag :type="runStatus(row.status).type" size="small">{{ runLabel(row.status) }}</el-tag>
          <el-tooltip v-if="row.waiting_since && isLive(row.status)"
            :content="waitingHint(row)" placement="top">
            <el-tag size="small" type="warning" effect="plain" class="waiting">
              {{ waitingLabel(row) }}</el-tag>
          </el-tooltip>
        </template>
      </el-table-column>
      <el-table-column prop="failure_class" :label="t('runs.failure')" width="120" />
      <el-table-column :label="t('runs.gpus')" width="110">
        <template #default="{ row }">
          <!-- On a node pool the indices are slots, so the node says more. -->
          <span v-if="row.node" class="mono" :title="row.node">
            {{ row.node }} · {{ row.gpu_indices?.length ?? 0 }}</span>
          <span v-else class="mono">{{ row.gpu_indices?.length ? row.gpu_indices.join(',') : '—' }}</span>
        </template>
      </el-table-column>
      <el-table-column prop="endpoint_url" :label="t('runs.endpoint')" min-width="180"
        class-name="mono" />
      <el-table-column :label="t('runs.started')" min-width="130">
        <template #default="{ row }">
          <span :title="exactTime(row.started_at)">{{ relativeTime(row.started_at) }}</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('runs.took')" width="90">
        <template #default="{ row }">{{ duration(row.started_at, row.finished_at) }}</template>
      </el-table-column>
      <el-table-column label="" width="90">
        <template #default="{ row }">
          <el-button v-if="isLive(row.status)" size="small" type="danger" plain
            @click.stop="stopRun(row)">{{ t('runs.stop') }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <RunDrawer v-model="drawerOpen" :run-id="openId" :name="name" />
    <LogDialog v-model="logOpen" :title="`${name} — ${t('runs.logs')}`" :sources="logSources" />
  </div>
</template>

<style scoped>
.waiting {
  margin-left: 4px;
}
.runs-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}
.clickable :deep(.el-table__row) {
  cursor: pointer;
}
.mono {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
.muted {
  color: var(--el-text-color-secondary);
}
.tiny {
  font-size: 12px;
}
</style>
