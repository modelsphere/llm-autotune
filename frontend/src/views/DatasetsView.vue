<script setup lang="ts">
/** Replay datasets: samples of one model's recorded production traffic that a
 *  campaign's Replay workload sends again. LLMBench collects each sample from
 *  the gateway's request logs in VictoriaLogs; this page explains how, sets
 *  datasets up, shows what each sample holds, and takes new ones. */
import { Coin, DataAnalysis, Files, Loading, Lock, Plus, VideoPlay } from '@element-plus/icons-vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref, shallowReactive } from 'vue'
import { useRoute } from 'vue-router'
import {
  api,
  type DatasetBuildState,
  type DatasetList,
  type FrozenDataset,
  type ReplayDataset,
} from '../api/client'
import CampaignChips from '../components/CampaignChips.vue'
import DatasetCard from '../components/DatasetCard.vue'
import DatasetDialog from '../components/DatasetDialog.vue'
import DatasetPipeline from '../components/DatasetPipeline.vue'
import InfoHint from '../components/InfoHint.vue'
import PageLoading from '../components/PageLoading.vue'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { useFirstLoad } from '../utils/load'
import { usePoll } from '../utils/poll'
import { exactTime, relativeTime } from '../utils/time'

const DOCS = 'https://github.com/modelsphere/llm-autotune/blob/main/docs/guide/datasets.md'
const PIPELINE_KEY = 'autotune.datasets.pipelineHidden'

const { t } = useI18n()
const route = useRoute()
const list = ref<DatasetList | null>(null)
const loadError = ref('')
const dialogOpen = ref(false)
const editing = ref<ReplayDataset | null>(null)
const refreshing = ref(false)
const pending = ref(new Set<number>())
interface History { mark: string; rows?: DatasetBuildState[]; error?: string }
const histories = shallowReactive(new Map<number, History>())

const datasets = computed(() => list.value?.datasets ?? [])
const collecting = computed(() => datasets.value.filter(inFlight))

/** Frozen datasets: files on LLMBench that never change, frozen there from
 *  a sample or imported from another installation. Read separately, so an
 *  LLMBench that does not share them still shows the rolling ones. */
const frozen = ref<FrozenDataset[]>([])
const frozenError = ref('')
const frozenUrl = ref('')
const llmbenchUrl = computed(() => list.value?.llmbench_url || frozenUrl.value)

/** The explainer folds away once someone has read it; a browser without
 *  storage simply shows it every time. */
function readHidden(): boolean {
  try { return localStorage.getItem(PIPELINE_KEY) === '1' } catch { return false }
}
const pipelineHidden = ref(readHidden())
function togglePipeline() {
  pipelineHidden.value = !pipelineHidden.value
  try { localStorage.setItem(PIPELINE_KEY, pipelineHidden.value ? '1' : '0') } catch { /* not kept */ }
}

let generation = 0
async function load() {
  const request = ++generation
  refreshing.value = true
  try {
    await Promise.all([loadList(request), loadFrozen(request)])
  } finally {
    if (request === generation) refreshing.value = false
  }
}
async function loadList(request: number) {
  try {
    const { data } = await api.get<DatasetList>('/datasets')
    if (request !== generation) return
    list.value = data
    loadError.value = ''
    const present = new Set(data.datasets.map(d => d.id))
    for (const id of histories.keys()) if (!present.has(id)) histories.delete(id)
    for (const d of data.datasets) void loadBuilds(d)
  } catch (error) {
    if (request === generation) loadError.value = apiErrorText(error, t('datasets.unreachable'))
  }
}
/** Recent collections for every card, re-read only when a dataset's last
 *  build has moved on since. */
async function loadBuilds(d: ReplayDataset) {
  const mark = `${d.name}:${d.last_build?.id ?? ''}:${d.last_build?.status ?? ''}`
  const last = histories.get(d.id)
  if (last?.mark === mark && !last.error) return
  const loading = { mark }
  histories.set(d.id, loading)
  try {
    const { data } = await api.get<DatasetBuildState[]>(`/datasets/${encodeURIComponent(d.name)}/builds`)
    if (histories.get(d.id) === loading) histories.set(d.id, { mark, rows: data })
  } catch (error) {
    if (histories.get(d.id) === loading) {
      histories.set(d.id, { mark, error: apiErrorText(error, t('datasets.historyFailed')) })
    }
  }
}
async function loadFrozen(request: number) {
  try {
    const { data } = await api.get('/datasets/frozen')
    if (request !== generation) return
    frozen.value = data.frozen
    frozenUrl.value = data.llmbench_url
    frozenError.value = ''
  } catch (error) {
    if (request === generation) frozenError.value = apiErrorText(error, t('datasets.frozenReadFailed'))
  }
}
const first = useFirstLoad(load)

function openOnLlmbench() {
  if (llmbenchUrl.value) {
    window.open(`${llmbenchUrl.value}/admin/replay-datasets`, '_blank', 'noopener')
  }
}

function size(bytes: number | null): string {
  if (bytes == null) return '—'
  const mb = bytes / (1 << 20)
  return mb >= 1024 ? `${(mb / 1024).toFixed(1)} GB` : `${mb.toFixed(mb < 10 ? 1 : 0)} MB`
}

// Every few seconds while a sample is being collected, otherwise every minute.
const refresh = () => refreshing.value ? undefined : load()
const fast = usePoll(() => collecting.value.length ? refresh() : undefined, 5_000)
const slow = usePoll(refresh, 60_000)

onMounted(async () => {
  await first.run()
  fast.start()
  slow.start()
  if (route.query.new) openNew()
})

function inFlight(d: ReplayDataset): boolean {
  return d.last_build?.status === 'pending' || d.last_build?.status === 'running'
}

const fmt = (n: number | null | undefined) => (n == null ? '—' : n.toLocaleString())

/** The page at a glance: how many datasets, what is happening to them, and
 *  how much of the tuning leans on them. */
const tiles = computed(() => {
  const ds = datasets.value
  const replaying = new Set(ds.flatMap((d) => [...d.used_by, ...d.held_by].map((c) => c.id)))
  const held = ds.filter((d) => d.held_by.length).length
  return [
    { icon: Coin, label: t('datasets.tiles.datasets'), value: String(ds.length), sub: t('datasets.tiles.withSample', { n: ds.filter((d) => d.current).length }) },
    { icon: DataAnalysis, label: t('datasets.tiles.requests'), value: fmt(ds.reduce((n, d) => n + (d.current?.records ?? 0), 0)), sub: t('datasets.tiles.acrossAll') },
    { icon: collecting.value.length ? Loading : Lock, spin: collecting.value.length > 0, label: collecting.value.length ? t('datasets.tiles.collecting') : t('datasets.tiles.held'),
      value: String(collecting.value.length || held), sub: collecting.value.length ? t('datasets.tiles.onTheirWay') : t('datasets.tiles.heldSub') },
    { icon: VideoPlay, label: t('datasets.tiles.replaying'), value: String(replaying.size),
      sub: frozenError.value ? t('datasets.frozenReadFailed')
        : frozen.value.length === 1 ? t('datasets.tiles.frozenTooOne') : t('datasets.tiles.frozenToo', { n: frozen.value.length }) },
  ]
})

function openNew() {
  editing.value = null
  dialogOpen.value = true
}

function openEdit(d: ReplayDataset) {
  editing.value = d
  dialogOpen.value = true
}

function current(d: ReplayDataset) {
  if (!loadError.value) return datasets.value.find(row => row.id === d.id && row.name === d.name)
}

async function collect(d: ReplayDataset) {
  let force = false
  if (d.held_by.length) {
    const names = d.held_by.map((c) => c.name).join(', ')
    try {
      await ElMessageBox.confirm(
        t('datasets.collectConfirm', { names }),
        t('datasets.collectTitle'),
        { confirmButtonText: t('datasets.collect'), cancelButtonText: t('datasets.dialog.cancel'), type: 'warning' },
      )
    } catch {
      return
    }
    force = true
  }
  if (pending.value.has(d.id)) return
  const latest = current(d)
  if (!latest || !list.value?.collector || inFlight(latest) || (force && (
    latest.current?.build_id !== d.current?.build_id ||
    latest.held_by.some(c => !d.held_by.some(prior => prior.id === c.id))
  ))) {
    ElMessage.warning(t('datasets.changed'))
    return
  }
  pending.value.add(d.id)
  try {
    await api.post(`/datasets/${encodeURIComponent(d.name)}/collect`, null, { params: { force } })
    ElMessage.success(t('datasets.collecting', { name: d.display_name || d.name }))
    await load()
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('datasets.collectFailed')))
  } finally {
    pending.value.delete(d.id)
  }
}

async function remove(d: ReplayDataset) {
  try {
    await ElMessageBox.confirm(
      t('datasets.deleteConfirm', { name: d.display_name || d.name }),
      t('datasets.deleteTitle'),
      { confirmButtonText: t('datasets.card.delete'), cancelButtonText: t('datasets.dialog.cancel'), type: 'warning' },
    )
  } catch {
    return
  }
  if (pending.value.has(d.id)) return
  const latest = current(d)
  if (!latest || !latest.can_edit) {
    ElMessage.warning(t('datasets.changed'))
    return
  }
  pending.value.add(d.id)
  try {
    await api.delete(`/datasets/${encodeURIComponent(d.name)}`)
    ElMessage.success(t('datasets.deleted'))
    await load()
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('datasets.deleteFailed')))
  } finally {
    pending.value.delete(d.id)
  }
}
</script>

<template>
  <div class="page">
    <div class="header-row">
      <div>
        <h1 class="page-title">{{ t('datasets.title') }}
          <InfoHint :width="400">
            <span v-html="t('datasets.hint')" />
            <a :href="DOCS" target="_blank" rel="noopener">{{ t('datasets.guide') }}</a>
          </InfoHint>
        </h1>
        <p class="lede">{{ t('datasets.lede') }}</p>
      </div>
      <div class="controls">
        <el-button type="primary" :icon="Plus" @click="openNew">{{ t('datasets.newDataset') }}</el-button>
        <el-button :loading="refreshing" @click="refresh">{{ t('common.refresh') }}</el-button>
      </div>
    </div>

    <el-alert v-if="loadError" type="error" :closable="false" show-icon class="banner"
      :title="loadError">
      {{ list ? t('datasets.stale') : '' }}
      <el-button link type="primary" :loading="refreshing" @click="refresh">{{ t('common.retry') }}</el-button>
    </el-alert>
    <el-alert v-else-if="list && !list.collector" type="warning" :closable="false" show-icon
      class="banner" :title="t('datasets.noCollector')">
      <span v-html="t('datasets.noCollectorBody')" />
      <a :href="DOCS" target="_blank" rel="noopener">{{ t('datasets.seeGuide') }}</a>
    </el-alert>

    <PageLoading v-if="first.loading && !list" />
    <template v-else>
      <div v-if="datasets.length" class="tiles">
        <div v-for="tile in tiles" :key="tile.label" class="tile">
          <span class="tile-icon"><el-icon :size="18" :class="{ 'is-loading': tile.spin }"><component :is="tile.icon" /></el-icon></span>
          <div>
            <div class="tile-label">{{ tile.label }}</div>
            <div class="tile-value">{{ tile.value }}</div>
            <div class="tile-sub">{{ tile.sub }}</div>
          </div>
        </div>
      </div>

      <DatasetPipeline :collapsed="pipelineHidden && datasets.length > 0" @toggle="togglePipeline" />

      <div v-if="datasets.length" class="cards">
        <DatasetCard v-for="d in datasets" :key="d.id" :dataset="d" :builds="histories.get(d.id)?.rows ?? null"
          :build-error="histories.get(d.id)?.error" :disabled="!!loadError || pending.has(d.id)"
          :collector="!!list?.collector" :llmbench-url="llmbenchUrl" @retry="loadBuilds(d)"
          @collect="collect(d)" @edit="openEdit(d)" @remove="remove(d)" @llmbench="openOnLlmbench" />
      </div>
      <div v-else-if="!loadError" class="empty-card">
        <span class="empty-icon"><el-icon :size="26"><Coin /></el-icon></span>
        <div class="empty-title">{{ t('datasets.emptyTitle') }}</div>
        <div class="empty-text">{{ t('datasets.emptyText') }}</div>
        <el-button type="primary" :icon="Plus" @click="openNew">{{ t('datasets.newDataset') }}</el-button>
      </div>
    </template>

    <div class="header-row frozen-head">
      <h2 class="section-title"><el-icon class="section-icon"><Files /></el-icon> {{ t('datasets.frozenTitle') }}
        <InfoHint :width="400"><span v-html="t('datasets.frozenHint')" /></InfoHint>
      </h2>
      <el-button v-if="llmbenchUrl" link type="primary"
        @click="openOnLlmbench">{{ t('datasets.importOnLlmbench') }}</el-button>
    </div>
    <el-alert v-if="frozenError" type="warning" :closable="false" show-icon class="banner"
      :title="frozenError">
      {{ frozen.length ? t('datasets.stale') : '' }}
      <el-button link type="primary" :loading="refreshing" @click="refresh">{{ t('common.retry') }}</el-button>
    </el-alert>
    <div v-if="frozen.length" class="frozen-grid">
      <article v-for="f in frozen" :key="f.name" class="frozen">
        <div class="frozen-top">
          <span class="mono frozen-name" :title="f.name">{{ f.name }}</span>
          <el-tag v-if="f.origin === 'upload'" size="small" effect="plain">{{ t('datasets.imported') }}</el-tag>
        </div>
        <div class="frozen-facts">
          <span v-html="t('datasets.requestsN', { n: fmt(f.records) })" />
          <span><b>{{ size(f.bytes) }}</b></span>
          <span :title="exactTime(f.frozen_at)">{{ t('datasets.frozenAgo', { ago: relativeTime(f.frozen_at) }) }}</span>
        </div>
        <div v-if="f.source_profile || f.source_build_id" class="frozen-from tiny">
          {{ t('datasets.from') }} <span class="mono">{{ f.source_profile }}<template v-if="f.source_build_id"> / {{ f.source_build_id }}</template></span>
        </div>
        <CampaignChips v-if="f.campaigns.length" :campaigns="f.campaigns" :max="3" class="frozen-chips" />
        <div v-else class="tiny muted frozen-chips">{{ t('datasets.noCampaign') }}</div>
      </article>
    </div>
    <div v-else-if="!first.loading && !frozenError" class="empty muted">
      {{ t('datasets.noFrozen') }}
    </div>

    <DatasetDialog v-model="dialogOpen" :dataset="editing"
      :unavailable="!!editing && !current(editing)?.can_edit" @saved="load" />
  </div>
</template>

<style scoped>
.controls { display: flex; flex-wrap: wrap; gap: 8px; }
.controls .el-button { margin-left: 0; }
.header-row {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 24px;
  margin-bottom: 16px;
}
.lede { margin: 4px 0 0; font-size: 13.5px; color: var(--autotune-muted); max-width: 680px; }
.banner { margin-bottom: 12px; }
.tiles { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; margin-bottom: 16px; }
.tile {
  display: flex; gap: 12px; align-items: flex-start; padding: 12px 14px;
  background: var(--autotune-surface); border: 1px solid var(--autotune-border); border-radius: 10px;
}
.tile-icon {
  flex: none; width: 34px; height: 34px; border-radius: 8px; display: inline-flex; align-items: center;
  justify-content: center; color: var(--el-color-primary); background: var(--el-color-primary-light-9);
}
.tile-label { font-size: 12px; color: var(--autotune-muted); }
.tile-value { font-size: 20px; font-weight: 600; color: var(--autotune-text); line-height: 1.25; font-variant-numeric: tabular-nums; }
.tile-sub { font-size: 11.5px; color: var(--el-text-color-placeholder); }
.cards { display: flex; flex-direction: column; gap: 16px; }
.empty-card {
  display: flex; flex-direction: column; align-items: center; gap: 8px; padding: 36px 24px; text-align: center;
  background: var(--autotune-surface); border: 1px dashed var(--el-border-color); border-radius: 10px;
}
.empty-icon {
  width: 52px; height: 52px; border-radius: 50%; display: inline-flex; align-items: center; justify-content: center;
  color: var(--el-color-primary); background: var(--el-color-primary-light-9);
}
.empty-title { font-size: 15px; font-weight: 600; }
.empty-text { font-size: 13px; color: var(--autotune-muted); max-width: 440px; line-height: 1.5; margin-bottom: 6px; }
.frozen-head { margin-top: 36px; align-items: center; margin-bottom: 12px; }
.section-title { font-size: 16px; font-weight: 600; margin: 0; display: flex; align-items: center; gap: 6px; }
.section-icon { color: var(--el-color-primary); }
.frozen-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 12px; }
.frozen {
  display: flex; flex-direction: column; gap: 6px; padding: 12px 14px;
  background: var(--autotune-surface); border: 1px solid var(--autotune-border); border-radius: 10px;
}
.frozen-top { display: flex; align-items: center; gap: 8px; min-width: 0; }
.frozen-name { font-size: 13px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.frozen-facts { display: flex; flex-wrap: wrap; gap: 4px 14px; font-size: 12.5px; color: var(--autotune-muted); }
.frozen-facts b { color: var(--autotune-text); font-weight: 600; }
.frozen-from { color: var(--el-text-color-placeholder); }
.frozen-chips { margin-top: 4px; }
.empty { padding: 16px 4px; line-height: 1.6; }
@media (max-width: 900px) {
  .tiles { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
