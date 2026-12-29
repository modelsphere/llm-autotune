<script setup lang="ts">
/** One run, in a drawer: its facts, how it was launched, its results, its
 *  error and its captured log — a job's run or an old campaign's alike.
 *
 *  While the run is live the drawer follows it: the run and its log refresh
 *  every few seconds, and the log stays pinned to its end unless the reader
 *  scrolled up to read something. The runs list, the Hub's entry page and the
 *  embeddable runs table all open runs here. */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import {
  api,
  downloadText,
  fetchRunLog,
  type RunDetail,
  type RunLaunch,
} from '../api/client'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { usePoll } from '../utils/poll'
import { failureLabel, isLive, runLabel, runStatus } from '../utils/status'
import { duration, exactTime, relativeTime } from '../utils/time'
import { WAITING, WAITING_HINTS } from '../utils/waiting'
import { toYaml } from '../utils/yaml'
import CopyButton from './CopyButton.vue'

const open = defineModel<boolean>({ required: true })
const props = defineProps<{
  runId: number | null
  /** Leads the downloaded log's filename. */
  name?: string
}>()
const { t } = useI18n()

const run = ref<RunDetail | null>(null)
const launch = ref<RunLaunch | null>(null)
const log = ref('')
const logBusy = ref(false)
const logError = ref('')
const loadError = ref('')
const launchTab = ref('applied')
const logBox = ref<HTMLElement | null>(null)

/** Bumped per load: on a slow network the answer for a run opened earlier
 *  must not replace the one opened since. */
let seq = 0
let logSeq = 0
let refreshing = false

async function load() {
  const id = props.runId
  if (id == null) return
  const mine = ++seq
  run.value = null
  launch.value = null
  log.value = ''
  logSeq++
  logBusy.value = false
  logError.value = ''
  loadError.value = ''
  try {
    const detail = (await api.get(`/runs/${id}`)).data as RunDetail
    if (mine !== seq) return
    // A benchmark of a policy's launch owns no engine: its launch is the
    // engine run it measured. No launch record is not an error.
    const launchOf = detail.launch_run_id ?? detail.id
    const how = await api.get(`/agent/v1/runs/${launchOf}/launch`)
      .then((r) => r.data as RunLaunch).catch(() => null)
    if (mine !== seq) return
    run.value = detail
    launch.value = how
    launchTab.value = tabs.value[0]?.name ?? 'applied'
    await reloadLog(true)
  } catch (error) {
    if (mine === seq) loadError.value = apiErrorText(error, t('runs.loadFailed'))
  }
}

/** The log grows at its end: stay there when the reader already is. */
function atEnd(): boolean {
  const el = logBox.value
  return !el || el.scrollHeight - el.scrollTop - el.clientHeight < 24
}

async function reloadLog(jump = false) {
  const r = run.value
  if (!r) return
  const mine = ++logSeq
  const follow = jump || atEnd()
  logBusy.value = true
  try {
    const text = await fetchRunLog(r.id)
    if (mine !== logSeq) return
    log.value = text
    logError.value = ''
    if (follow) {
      await nextTick()
      if (mine === logSeq && logBox.value) logBox.value.scrollTop = logBox.value.scrollHeight
    }
  } catch (error) {
    if (mine === logSeq) logError.value = apiErrorText(error, t('runs.logFailed'))
  } finally {
    if (mine === logSeq) logBusy.value = false
  }
}

/** While live: the run (its status moves) and its log, every few seconds.
 *  The tick that sees it finish fetches the final log too. */
async function follow() {
  const r = run.value
  if (!open.value || !r || !isLive(r.status) || refreshing) return
  const mine = seq
  refreshing = true
  try {
    const fresh = (await api.get(`/runs/${r.id}`)).data as RunDetail
    if (mine !== seq) return
    run.value = fresh
    loadError.value = ''
    await reloadLog()
  } catch (error) {
    if (mine === seq) loadError.value = apiErrorText(error, t('runs.loadFailed'))
  } finally {
    if (mine === seq) refreshing = false
  }
}
const poll = usePoll(follow, 5_000)
function close() {
  poll.stop()
  seq++
  logSeq++
  refreshing = false
}
onBeforeUnmount(close)
watch([open, () => props.runId], ([isOpen, id]) => {
  close()
  if (!isOpen || id == null) return
  poll.start()
  void load()
}, { immediate: true })

function downloadLog() {
  const r = run.value
  if (r) downloadText(`${props.name || 'run'}-run-${r.id}.log`, log.value)
}

// -- how it was launched, each view copyable as-is ----------------------------
const serveCommand = computed(() =>
  launch.value?.rendered.serve_command || run.value?.serve_command || '')
const fullConfig = computed(() =>
  !!run.value?.job_id && !Object.keys(launch.value?.config.engine_args ?? {}).length)
const engineArgsJson = computed(() => {
  const args = launch.value?.config.engine_args
  return JSON.stringify(args && Object.keys(args).length ? args : run.value?.config ?? {}, null, 2)
})
const launchYaml = computed(() => {
  const l = launch.value
  if (!l?.config.engine) return ''
  const c = l.config
  return toYaml({
    engine: c.engine, image: c.image, model_path: c.model_path,
    served_model_name: c.served_model_name, gpu_type: c.gpu_type || undefined, cards: l.cards,
    engine_args: c.engine_args,
    ...(Object.keys(c.extra_env ?? {}).length ? { extra_env: c.extra_env } : {}),
    ...(Object.keys(c.extra_volumes ?? {}).length ? { extra_volumes: c.extra_volumes } : {}),
  })
})
const applied = computed(() =>
  launch.value?.rendered.docker_command || run.value?.launch_command || '')
const image = computed(() => launch.value?.config.image || run.value?.image || '')
const weights = computed(() => launch.value?.config.model_path || run.value?.model_path || '')

/** Only the views this run has something for; Applied always, as it says
 *  when the run has not launched yet. */
const tabs = computed(() => [
  ...(serveCommand.value ? [{ name: 'serve', label: t('runs.serveTab') }] : []),
  { name: 'applied', label: t('runs.appliedTab') },
  { name: 'args', label: t(fullConfig.value ? 'runs.config' : 'runs.engineArgsTab') },
  ...(launchYaml.value ? [{ name: 'yaml', label: t('runs.launchConfigTab') }] : []),
])

// What it waits for, as the tag and the hint beside it read.
const waitingKind = computed(() => run.value?.waiting_for || 'cards')
const waitingLabel = computed(() => t(WAITING[waitingKind.value] ?? 'runs.waitingCards'))
const waitingHint = computed(() =>
  t(WAITING_HINTS[waitingKind.value] ?? 'runs.waitingCardsHint'))

function metricCount(metrics: Record<string, unknown> | undefined): number {
  return Object.keys(metrics ?? {}).length
}
</script>

<template>
  <el-drawer v-model="open" :title="`${t('runs.run')} ${runId ?? ''}`" size="50%"
    :with-header="true" class="run-drawer">
    <el-alert v-if="loadError" :title="loadError" type="error" :closable="false">
      <el-button size="small" @click="run ? follow() : load()">{{ t('common.retry') }}</el-button>
    </el-alert>
    <div v-if="!run && !loadError" v-loading="true" class="loading" />
    <template v-if="run">
      <div class="facts">
        <div><span class="muted">{{ t('runs.status') }}</span>
          <el-tag :type="runStatus(run.status).type" size="small">{{ run.status === 'health_check' ? t('workspaces.jobStatus.gating') : runLabel(run.status) }}</el-tag>
          <span v-if="run.failure_class" class="mono muted"> · {{ failureLabel(run.failure_class) }}</span>
        </div>
        <div v-if="run.job_id"><span class="muted">{{ t('runs.of') }}</span>
          <router-link :to="{ path: '/runs', query: { job: run.job_id } }">
            {{ t('runs.job', { id: run.job_id }) }}
          </router-link></div>
        <div v-else-if="run.campaign_id"><span class="muted">{{ t('runs.of') }}</span>
          {{ run.campaign_name || t('runs.campaignN', { id: run.campaign_id }) }}</div>
        <div v-if="run.endpoint_url"><span class="muted">{{ t('runs.endpoint') }}</span>
          <span class="mono">{{ run.endpoint_url }}</span></div>
        <div v-if="run.container_name"><span class="muted">{{ t('runs.container') }}</span>
          <span class="mono">{{ run.container_name }}</span></div>
        <div v-if="run.node || run.node_id"><span class="muted">{{ t('runs.node') }}</span>
          <span class="mono">{{ run.node || '#' + run.node_id }}</span>
          <span v-if="run.gpu_indices?.length" class="muted"> · {{ t('runs.cards', { n: run.gpu_indices.length }) }}</span></div>
        <div v-if="!run.node && run.gpu_indices?.length"><span class="muted">{{ t('runs.gpus') }}</span>
          <span class="mono">{{ run.gpu_indices.join(',') }}</span></div>
        <div><span class="muted">{{ t('runs.started') }}</span>
          <span :title="exactTime(run.started_at)">{{ relativeTime(run.started_at) }}</span>
          <span class="muted"> · {{ t('runs.took') }} </span>
          {{ duration(run.started_at, run.finished_at ?? (isLive(run.status) ? new Date().toISOString() : null)) }}
        </div>
        <div v-if="run.llmbench_submission_id"><span class="muted">LLMBench</span>
          <span class="mono">#{{ run.llmbench_submission_id }}</span></div>
        <div v-if="run.status === 'health_check'" class="wide muted">{{ t('runs.gateHint') }}</div>
        <div v-if="run.waiting_since && isLive(run.status)" class="wide waiting">
          <div>
            <el-tag size="small" type="warning" effect="plain">{{ waitingLabel }}</el-tag>
            <span class="muted tiny"> {{ relativeTime(run.waiting_since) }}</span>
          </div>
          <div class="muted tiny">{{ waitingHint }}</div>
          <!-- The cluster's own words: which label does not match, and what
               the nodes carry instead. That is the substance, so it gets a
               line of its own rather than a tooltip nobody hovers. -->
          <pre v-if="run.waiting_reason" class="mono block waiting-reason">{{ run.waiting_reason }}</pre>
        </div>
      </div>

      <el-alert v-if="run.error && run.status !== 'succeeded'"
        :type="run.status === 'failed' ? 'error' : 'info'" :closable="false"
        show-icon class="run-error" :title="t('runs.error')">
        <pre class="mono run-error-text">{{ run.error }}</pre>
      </el-alert>

      <div class="log-head">
        <h3>{{ t('runs.capturedLog') }}</h3>
        <span>
          <el-button size="small" :loading="logBusy" @click="reloadLog()">
            {{ t('common.refresh') }}</el-button>
          <el-button v-if="log" size="small" @click="downloadLog">
            {{ t('common.download') }}</el-button>
        </span>
      </div>
      <el-alert v-if="logError" :title="logError" type="warning" :closable="false" />
      <p v-else-if="isLive(run.status) && !loadError" class="muted tiny">{{ t('runs.logWhileLive') }}</p>
      <pre v-if="log || !logError" ref="logBox" class="mono block log">{{ log || (logBusy ? t('common.loading') : t('runs.logEmpty')) }}</pre>

      <h3>{{ t('runs.launchConfig') }}</h3>
      <el-tabs v-model="launchTab" type="border-card" class="launch-tabs">
        <el-tab-pane v-for="tab in tabs" :key="tab.name" :label="tab.label" :name="tab.name">
          <template v-if="tab.name === 'serve'">
            <div class="tab-head">
              <span class="muted tiny">{{ t('runs.serveNote') }}</span>
              <CopyButton :value="serveCommand" :label="t('runs.engineCommandCopied')" />
            </div>
            <pre class="mono block">{{ serveCommand }}</pre>
          </template>
          <template v-else-if="tab.name === 'applied'">
            <div class="tab-head">
              <span class="muted tiny">{{ t('runs.appliedNote') }}</span>
              <CopyButton v-if="applied" :value="applied" :label="t('runs.appliedCopied')" />
            </div>
            <pre class="mono block">{{ applied || t('runs.notLaunched') }}</pre>
            <dl v-if="image || weights" class="run-image">
              <template v-if="image"><dt>Image</dt><dd class="mono">{{ image }}</dd></template>
              <template v-if="weights"><dt>Weights</dt><dd class="mono">{{ weights }}</dd></template>
            </dl>
          </template>
          <template v-else-if="tab.name === 'args'">
            <div class="tab-head">
              <span class="muted tiny">{{ t('runs.engineArgsNote') }}</span>
              <CopyButton :value="engineArgsJson" :label="t(fullConfig ? 'runs.launchConfigCopied' : 'runs.engineArgsCopied')" />
            </div>
            <pre class="mono block">{{ engineArgsJson }}</pre>
          </template>
          <template v-else>
            <div class="tab-head">
              <span class="muted tiny">{{ t('runs.launchConfigNote') }}</span>
              <CopyButton :value="launchYaml" :label="t('runs.launchConfigCopied')" />
            </div>
            <pre class="mono block">{{ launchYaml }}</pre>
          </template>
        </el-tab-pane>
      </el-tabs>

      <h3>{{ t('runs.results') }}</h3>
      <p v-if="run.job_id && run.results.length" class="muted tiny">{{ t('runs.jobResultNote') }}</p>
      <el-table v-if="run.results.length" :data="run.results" size="small">
        <el-table-column prop="source" :label="t('runs.source')" width="110" />
        <el-table-column :label="t('runs.passed')" width="90">
          <template #default="{ row }">{{ row.passed ? t('runs.yes') : t('runs.no') }}</template>
        </el-table-column>
        <el-table-column :label="t('runs.metrics')" min-width="260">
          <template #default="{ row }">
            <el-collapse v-if="metricCount(row.metrics)">
              <el-collapse-item :title="t('runs.metricCount', { n: metricCount(row.metrics) })">
                <pre class="mono block small">{{ JSON.stringify(row.metrics, null, 2) }}</pre>
              </el-collapse-item>
            </el-collapse>
            <span v-else class="muted tiny">{{ t('runs.noMetrics') }}</span>
          </template>
        </el-table-column>
      </el-table>
      <p v-else class="muted tiny">{{ t('runs.noResults') }}</p>
    </template>
  </el-drawer>
</template>

<style scoped>
.loading {
  min-height: 120px;
}
.facts {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 6px 18px;
  margin-bottom: 10px;
}
.facts .wide {
  grid-column: 1 / -1;
}
.waiting {
  display: grid;
  gap: 4px;
}
.waiting-reason {
  max-height: 140px;
  font-size: 11px;
}
.facts .muted {
  margin-right: 6px;
}
.run-error {
  margin-bottom: 8px;
}
.run-error-text {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
}
h3 {
  font-size: 13px;
  margin: 14px 0 6px;
}
.block {
  background: var(--el-fill-color-light);
  padding: 8px 10px;
  border-radius: 4px;
  white-space: pre-wrap;
  word-break: break-all;
  font-size: 12px;
  max-height: 320px;
  overflow: auto;
  margin: 0;
}
.block.small {
  max-height: 240px;
}
.block.log {
  max-height: 55vh;
}
.log-head,
.tab-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.tab-head {
  margin-bottom: 6px;
}
.run-image {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 4px 12px;
  margin: 8px 0 0;
  font-size: 12px;
}
.run-image dt {
  color: var(--el-text-color-secondary);
}
.run-image dd {
  margin: 0;
  word-break: break-all;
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
