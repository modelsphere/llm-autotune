<script setup lang="ts">
/** Adopt shared Hub tracks, preview publication and revision changes, and check placement. */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, reactive, ref, watch } from 'vue'
import {
  apiErrorText,
  useAuthStore,
  useI18n,
} from '@/plugins/api'
import type { ArenaPool, ArenaPoolPreflight } from '../types'

import { arenaApi } from '../api'
import { previousBindings, revisionLabel } from '../revisions'
import { TrackPreview } from '../trackPreview'
import type { ArenaTournament, ArenaTrackSlot, HubTrackSummary, SyncPreview } from '../types'

const props = defineProps<{
  tournament: ArenaTournament
  hubTracks: HubTrackSummary[]
  pools: ArenaPool[]
  isAdmin: boolean
  loading: boolean
}>()

const emit = defineEmits<{
  changed: []
  refresh: []
}>()

const { t, locale } = useI18n()
const zh = computed(() => locale.value === 'zh')
const auth = useAuthStore()
const canPreflight = computed(() => auth.user?.role === 'admin' || auth.user?.role === 'user')
const publishing = ref(false)

function closeUnlessSaving(done: () => void) {
  if (!publishing.value && !adoptBusy.value) done()
}

function pinnedLabel(row: ArenaTrackSlot, key: string) {
  const item = row.metric_displays?.[key]
  // Without a pinned definition even a familiar suffix can have a different unit.
  if (!item) return key
  const labels: Record<string, string> = {
    ttft: '首 token 延迟', accuracy: '准确率', 'guidellm.uptime': 'GuideLLM 可用率',
    output_token_rate: '输出吞吐量', input_token_rate: '输入吞吐量', total_token_rate: '总吞吐量',
    output_token_rate_per_slot: '每并发槽位输出速度', request_output_token_rate: '单请求输出速度',
  }
  const dims = Object.entries(item.ref.dimensions ?? {}).map(([k, v]) => `${k}=${v}`)
  const title = [(zh.value && labels[item.ref.id]) || item.name, item.ref.stat, ...dims].filter(Boolean).join(' ')
  return [title, item.unit].filter(Boolean).join(' · ')
}

function statusLabel(key: string) {
  const names: Record<string, string> = {
    active: '可用', initializing: '初始化中', paused: '已暂停', retired: '已退役', removed: '已移除',
  }
  return zh.value ? names[key] ?? key : key
}

function fieldLabel(key: string) {
  const labels: Record<string, string> = {
    measurement_batch: '测量批次', slo: 'SLO', benchmark: '评测参数', reference: '参考测量',
    metrics: '指标规则', model_path: '权重路径', model_name: '模型', precision: '精度',
    gpu_type: '卡型', ranking_metric: '排名指标', quality_floors: '质量底线',
    benchmark_slug: '评测绑定', benchmark_id: '评测 ID', benchmark_digest: '封存摘要',
    benchmark_config_hash: '评测配置摘要',
  }
  return zh.value ? labels[key] ?? key : key.replace(/_/g, ' ')
}

function impactLabel(key: string) {
  const names: Record<string, string> = { breaking: '需单独确认', rejudge: '重判', metadata: '仅更新信息' }
  return zh.value ? names[key] ?? key : key.toUpperCase()
}

function referenceHint(slot: ArenaTrackSlot | null) {
  const waiting = slot?.status === 'initializing' && slot.init_submission_id && !slot.init_error
  return t(waiting ? 'arena.tracks.awaitReference' : 'arena.tracks.referenceRequired')
}

// -- Adopt Track dialog ------------------------------------------------------
const showAdopt = ref(false)
const adoptBusy = ref(false)
const adoptDefaults = {
  track_slug: '',
  weight: 1.0,
  baseline_config: '',
  pool: '',
}
const adoptForm = reactive({ ...adoptDefaults })

function openAdopt() {
  Object.assign(adoptForm, adoptDefaults)
  showAdopt.value = true
}

async function adoptTrack() {
  if (!props.isAdmin || adoptBusy.value || !adoptForm.track_slug.trim()) return
  adoptBusy.value = true
  try {
    const body: Record<string, unknown> = {
      track_slug: adoptForm.track_slug.trim(),
      weight: adoptForm.weight,
    }
    if (adoptForm.baseline_config.trim()) {
      body.baseline_config = adoptForm.baseline_config.trim()
    }
    if (adoptForm.pool) {
      body.pool = adoptForm.pool
    }
    await arenaApi.addTrack(props.tournament.slug, body)
    showAdopt.value = false
    emit('changed')
    ElMessage.success(t('arena.tracks.adopted'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.tracks.adoptFailed')))
  } finally {
    adoptBusy.value = false
  }
}

// -- Pin & Sync Dry-Run Preview drawer ---------------------------------------
const syncOpen = ref(false)
const syncSlot = ref<ArenaTrackSlot | null>(null)
const sync = reactive(new TrackPreview<SyncPreview>())
const syncPreview = computed(() => sync.data)

const selectedRevision = ref('')
const versions = computed(() => previousBindings(syncSlot.value))

function bindingLabel(item: ArenaTrackSlot['binding_history'][number]) {
  const label = revisionLabel(syncSlot.value, item.revision_id, zh.value)
  const archived = Date.parse(item.archived_at)
  return Number.isFinite(archived)
    ? label + (zh.value ? ' · 停用时间 ' : ' · Unpinned ') + new Date(archived).toLocaleString(zh.value ? 'zh-CN' : 'en')
    : label
}

function openSync(slot: ArenaTrackSlot, revision = '') {
  selectedRevision.value = revision
  syncSlot.value = slot
  syncOpen.value = true
  void sync.load(
    () => arenaApi.syncTrack(props.tournament.slug, slot.track_slug, true, revision || undefined),
    error => apiErrorText(error, t('arena.tracks.syncFailed')),
  )
}

async function applySync() {
  const slot = syncSlot.value
  const preview = syncPreview.value
  if (!slot || !preview || preview.in_sync || preview.reference_required || publishing.value) return
  try {
    await ElMessageBox.confirm(
      t('arena.tracks.applySyncConfirm', {
        track: slot.track_slug,
        impact: impactLabel(preview.impact),
        affected: preview.affected_runs,
        reruns: preview.scheduled_reruns,
      }),
      t('arena.tracks.applySync'),
      {
        type: preview.impact === 'breaking' ? 'error' : 'warning',
        confirmButtonText: t('arena.tracks.applySync'),
        cancelButtonText: t('common.cancel'),
      },
    )
  } catch {
    return
  }
  if (!props.isAdmin || !syncOpen.value || preview !== syncPreview.value) return
  publishing.value = true
  try {
    await arenaApi.syncTrack(props.tournament.slug, slot.track_slug, false,
      selectedRevision.value || undefined, preview.preview_id)
    syncOpen.value = false
    emit('changed')
    ElMessage.success(t('arena.tracks.synced'))
  } catch (error) {
    sync.clear()
    sync.error = apiErrorText(error, t('arena.tracks.syncFailed'))
  } finally {
    publishing.value = false
  }
}

// -- Tournament-Native Edit Track dialog -------------------------------------
const editOpen = ref(false)
const editSlot = ref<ArenaTrackSlot | null>(null)
const edit = reactive(new TrackPreview<SyncPreview>())
const editPreview = computed(() => edit.data)
const editForm = reactive({
  name: '',
  ttft_ms: 0,
  ttft_percentile: 'p50',
  min_request_output_tps: 0,
  quality_floors_json: '',
})

watch(editForm, () => edit.clear(), { flush: 'sync' })

function openEdit(slot: ArenaTrackSlot) {
  editSlot.value = slot
  edit.clear()
  editForm.name = slot.track_name || ''
  editForm.ttft_ms = slot.live_slo?.ttft_ms ?? 0
  editForm.ttft_percentile = slot.live_slo?.ttft_percentile ?? 'p50'
  editForm.min_request_output_tps = slot.live_slo?.min_request_output_tps ?? 0
  editForm.quality_floors_json = ''
  editOpen.value = true
}

function buildEditBody(): Record<string, unknown> {
  const body: Record<string, unknown> = { expected_sequence: editSlot.value?.live_write_sequence }
  if (editForm.name.trim() && editForm.name.trim() !== editSlot.value?.track_name) {
    body.update = { name: editForm.name.trim() }
  }
  const current = editSlot.value?.live_slo
  const { ttft_ms, ttft_percentile, min_request_output_tps } = editForm
  if (ttft_ms !== (current?.ttft_ms ?? 0) ||
      ttft_percentile !== (current?.ttft_percentile ?? 'p50') ||
      min_request_output_tps !== (current?.min_request_output_tps ?? 0)) {
    body.gate = { gate: { ttft_ms, ttft_percentile, min_request_output_tps }, confirm: true }
  }
  if (editForm.quality_floors_json.trim()) {
    body.redlines = { floors: JSON.parse(editForm.quality_floors_json) }
  }
  return body
}

function runEditPreview() {
  const slot = editSlot.value
  if (!slot || !props.isAdmin || publishing.value) return
  void edit.load(
    () => arenaApi.editHubTrack(props.tournament.slug, slot.track_slug, buildEditBody(), true),
    error => error instanceof SyntaxError
      ? t('arena.tracks.invalidFloors')
      : apiErrorText(error, t('arena.tracks.editFailed')),
  )
}

async function publishEdit() {
  const slot = editSlot.value
  const preview = editPreview.value
  if (!slot || !preview || publishing.value) return
  try {
    await ElMessageBox.confirm(
      t('arena.tracks.applyEditConfirm', { track: slot.track_slug }),
      t('arena.tracks.applyEdit'),
      {
        type: 'warning',
        confirmButtonText: t('arena.tracks.applyEdit'),
        cancelButtonText: t('common.cancel'),
      },
    )
  } catch {
    return
  }
  if (!props.isAdmin || !editOpen.value || preview !== editPreview.value) return
  publishing.value = true
  try {
    const body = { ...buildEditBody(), preview_id: preview.preview_id }
    const res = await arenaApi.editHubTrack(props.tournament.slug, slot.track_slug, body, false)
    editOpen.value = false
    emit('changed')
    if (res.reference_required) ElMessage.warning(t('arena.tracks.referenceRequired'))
    else if (!res.applied && !res.in_sync) {
      ElMessage.success(zh.value ? '已发布共享赛道，本场仍使用原版本。' : 'Track published. This tournament kept its previous revision.')
    } else ElMessage.success(t('arena.tracks.edited'))
  } catch (error) {
    edit.clear()
    edit.error = apiErrorText(error, t('arena.tracks.editFailed'))
  } finally {
    publishing.value = false
  }
}

// -- Preflight dialog --------------------------------------------------------
const preflightOpen = ref(false)
const preflightSlug = ref('')
const preflight = reactive(new TrackPreview<ArenaPoolPreflight>())
const preflightData = computed(() => preflight.data)

function runPreflight(slug: string) {
  preflightSlug.value = slug
  preflightOpen.value = true
  void preflight.load(
    () => arenaApi.preflightTrack(props.tournament.slug, slug),
    error => apiErrorText(error, t('arena.tracks.preflightFailed')),
  )
}

function impactTag(impact: string): 'success' | 'warning' | 'danger' {
  if (impact === 'breaking') return 'danger'
  if (impact === 'rejudge') return 'warning'
  return 'success'
}
</script>

<template>
  <div class="tracks-tab">
    <div class="head">
      <div>
        <h3>{{ t('arena.tracks.title') }}</h3>
        <p class="muted small">{{ t('arena.tracks.about') }}</p>
      </div>
      <div class="actions">
        <el-button size="small" :loading="loading" @click="emit('refresh')">
          {{ t('common.refresh') }}
        </el-button>
        <el-button v-if="isAdmin" type="primary" size="small" :disabled="loading" @click="openAdopt">
          {{ t('arena.tracks.adopt') }}
        </el-button>
      </div>
    </div>

    <el-table :data="tournament.tracks ?? []" :empty-text="t('arena.tracks.empty')">
      <el-table-column :label="t('arena.tracks.track')" min-width="200">
        <template #default="{ row }">
          <div class="mono"><b>{{ row.track_slug }}</b></div>
          <div class="muted small">{{ row.track_name }}</div>
          <div v-if="row.ranking_metric" class="small" :title="row.ranking_metric">
            <b>{{ pinnedLabel(row, row.ranking_metric) }}</b>
            <el-tag v-if="row.metric_categories?.[row.ranking_metric]" size="small">
              {{ t(`arena.tracks.${row.metric_categories[row.ranking_metric]}`) }}
            </el-tag>
          </div>
          <div v-for="(rule, key) in row.metric_rules" :key="key" class="muted small">
            <template v-if="rule.min != null || rule.max != null">
              <span :title="String(key)">{{ pinnedLabel(row, String(key)) }}</span>
              <span v-if="rule.min != null"> ≥ {{ rule.min }}</span>
              <span v-if="rule.max != null"> ≤ {{ rule.max }}</span>
            </template>
          </div>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.tracks.status')" width="130">
        <template #default="{ row }">
          <el-tag
            size="small"
            :type="row.status === 'active' ? 'success' : row.status === 'initializing' ? 'warning' : 'info'"
          >
            {{ statusLabel(row.status) }}
          </el-tag>
          <div v-if="row.init_error" class="bad small">{{ row.init_error }}</div>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.tracks.weight')" width="80" align="right">
        <template #default="{ row }">{{ row.weight }}</template>
      </el-table-column>

      <el-table-column :label="t('arena.tracks.reference')" width="130" align="right">
        <template #default="{ row }">
          <span class="mono">
            {{ row.pinned_reference_value != null ? row.pinned_reference_value.toFixed(2) : '—' }}
          </span>
          <div v-if="row.pinned_reference_measurement_id" class="small muted">
            {{ zh ? '测量' : 'Measurement' }} #{{ row.pinned_reference_measurement_id }}
          </div>
          <div v-if="row.pinned_start_config_id" class="small muted">Config #{{ row.pinned_start_config_id }}</div>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.tracks.pinnedRevision')" min-width="150">
        <template #default="{ row }">
          <template v-if="row.status === 'initializing'">
            <div v-if="row.init_submission_id" class="small">Hub Entry #{{ row.init_submission_id }}</div>
            <div class="muted small">{{ referenceHint(row) }}</div>
          </template>
          <el-tag v-else-if="row.sync_required" type="warning">{{ t('arena.tracks.syncRequired') }}</el-tag>
          <el-tag v-else-if="row.live_revision_id !== row.pinned_revision_id" type="info">
            {{ t('arena.tracks.updateAvailable') }}
          </el-tag>
          <details class="small">
            <summary>
              {{ revisionLabel(row, row.pinned_revision_id, zh) }}
              <template v-if="row.live_revision_id && row.live_revision_id !== row.pinned_revision_id">
                · Hub {{ revisionLabel(row, row.live_revision_id, zh) }}
              </template>
            </summary>
            <div>{{ zh ? '本场' : 'Tournament' }} · <code>{{ row.pinned_revision_id || '—' }}</code></div>
            <div v-if="row.live_revision_id && row.live_revision_id !== row.pinned_revision_id">
              Hub · <code>{{ row.live_revision_id }}</code>
            </div>
            <div v-if="row.target_id">Target #{{ row.target_id }} · r{{ row.target_revision }}</div>
            <div v-if="row.measurement_batch != null">
              {{ zh ? '测量批次' : 'Measurement batch' }} {{ row.measurement_batch }}
            </div>
          </details>
        </template>
      </el-table-column>

      <el-table-column v-if="canPreflight" :width="isAdmin ? 280 : 120" align="right">
        <template #default="{ row }">
          <el-button size="small" :disabled="loading" @click="runPreflight(row.track_slug)">
            {{ t('arena.tracks.preflight') }}
          </el-button>
          <el-button v-if="isAdmin" size="small" :disabled="loading" @click="openSync(row)">
            {{ t('arena.tracks.sync') }}
          </el-button>
          <el-button v-if="isAdmin" size="small" :disabled="loading" @click="openEdit(row)">
            {{ t('arena.tracks.edit') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>

    <!-- Adopt Existing Track Dialog -->
    <el-dialog v-model="showAdopt" :title="t('arena.tracks.adoptTitle')" width="520px"
      :before-close="closeUnlessSaving">
      <el-form label-position="top" :disabled="adoptBusy" @submit.prevent="adoptTrack">
        <el-form-item :label="t('arena.tracks.track')">
          <el-select
            v-model="adoptForm.track_slug"
            filterable
            allow-create
            style="width: 100%"
            :placeholder="t('arena.tracks.selectTrack')"
          >
            <el-option
              v-for="tr in hubTracks"
              :key="tr.slug"
              :label="`${tr.slug} (${tr.title || tr.name || tr.status})`"
              :value="tr.slug"
            />
          </el-select>
        </el-form-item>
        <div class="grid-2">
          <el-form-item :label="t('arena.tracks.weight')">
            <el-input-number v-model="adoptForm.weight" :min="0.1" :max="100" :step="0.5" style="width: 100%" />
          </el-form-item>
          <el-form-item :label="t('arena.tracks.poolOverride')">
            <el-select v-model="adoptForm.pool" clearable style="width: 100%"
              :placeholder="tournament.pool_name || t('arena.settings.trackPool')">
              <el-option v-for="p in pools" :key="p.id" :label="p.name" :value="p.name" />
            </el-select>
          </el-form-item>
        </div>
        <el-form-item :label="t('arena.tracks.baselineConfig')">
          <el-input
            v-model="adoptForm.baseline_config"
            class="mono"
            :placeholder="t('arena.tracks.baselineConfigHint')"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="adoptBusy" @click="showAdopt = false">{{ t('common.cancel') }}</el-button>
        <el-button
          type="primary"
          :loading="adoptBusy"
          :disabled="!adoptForm.track_slug.trim()"
          @click="adoptTrack"
        >
          {{ t('arena.tracks.adopt') }}
        </el-button>
      </template>
    </el-dialog>

    <!-- Pin & Sync Dry-Run Preview Dialog -->
    <el-dialog
      v-model="syncOpen"
      :before-close="closeUnlessSaving"
      :title="`${t('arena.tracks.syncTitle')} · ${syncSlot?.track_slug ?? ''}`"
      width="580px"
    >
      <el-select v-if="syncSlot && versions.length" v-model="selectedRevision" class="mb"
        :disabled="sync.pending || publishing" @change="(id: string) => syncSlot && openSync(syncSlot, id)">
        <el-option value="" :label="(zh ? '当前发布版本' : 'Current publication') + ' · ' +
          revisionLabel(syncSlot, syncSlot.live_revision_id, zh)" />
        <el-option v-for="item in versions" :key="item.revision_id" :value="item.revision_id"
          :label="bindingLabel(item)" />
      </el-select>
      <el-skeleton v-if="sync.pending" :rows="4" animated />
      <el-alert v-else-if="sync.error" type="error" :closable="false" :title="sync.error">
        <el-button size="small" @click="syncSlot && openSync(syncSlot, selectedRevision)">
          {{ t('arena.tracks.previewImpact') }}
        </el-button>
      </el-alert>
      <template v-else-if="syncPreview">
        <div class="sync-summary">
          <el-tag :type="impactTag(syncPreview.impact)" size="large">
            {{ impactLabel(syncPreview.impact) }}
          </el-tag>
          <span v-if="syncPreview.in_sync" class="muted small">{{ t('arena.tracks.inSync') }}</span>
          <details class="small">
            <summary>
              {{ revisionLabel(syncSlot, syncPreview.from_revision, zh) }}
              <template v-if="!syncPreview.in_sync">
                → {{ revisionLabel(syncSlot, syncPreview.to_revision, zh) }}
              </template>
            </summary>
            <code>{{ syncPreview.from_revision || '—' }}</code>
            <template v-if="!syncPreview.in_sync"> → <code>{{ syncPreview.to_revision || '—' }}</code></template>
          </details>
        </div>
        <p v-if="syncPreview.reference?.measurement_id" class="small">
          {{ zh ? '切换后参考测量' : 'Destination reference' }} #{{ syncPreview.reference.measurement_id }}
          <span v-if="syncPreview.start_config_id"> · {{ zh ? '起点' : 'Start' }} Config #{{ syncPreview.start_config_id }}</span>
        </p>
        <p class="small">
          {{ t('arena.tracks.affectedRuns', { n: syncPreview.affected_runs }) }} ·
          {{ t('arena.tracks.scheduledReruns', { n: syncPreview.scheduled_reruns }) }}
        </p>
        <div class="small mb">
          {{ zh ? '重判' : 'Rejudge' }} {{ syncPreview.rejudge_ids.length }} ·
          {{ zh ? '证据不足' : 'Missing evidence' }} {{ syncPreview.missing_evidence_ids.length }} ·
          {{ zh ? '保留原成绩和任务' : 'Keep previous results and runs' }} {{ syncPreview.retain_ids.length }} ·
          {{ zh ? '调整未启动预约' : 'Reassign reservations' }} {{ syncPreview.reassign_ids.length }}
          <details v-if="syncPreview.restore_ids?.length">
            <summary>
              {{ zh ? '恢复目标版本的历史记录' : 'Restore attempts from the selected revision' }}
              ({{ syncPreview.restore_ids.length }})
            </summary>
            <p>Run #{{ syncPreview.restore_ids.join(', #') }}</p>
            <p>{{ zh
              ? '已完成的记录已计入上方重判数，失败的尝试保留失败状态。每条赛道按最后一次有效尝试计分。'
              : 'Completed runs are included in the rejudge count. Failed attempts stay failed. The last valid attempt counts for each track.' }}</p>
          </details>
          <p v-if="syncPreview.remeasure_config_ids.length">
            {{ zh ? '可另行复测的 Config' : 'Configs available for separate remeasurement' }}
            {{ syncPreview.remeasure_config_ids.join(', ') }}
          </p>
        </div>
        <el-alert v-if="syncPreview.reference_required" type="warning" :closable="false"
          :title="referenceHint(syncSlot)" />
        <p v-if="syncPreview.changed_fields.length" class="small">
          {{ zh ? '变更项' : 'Changed fields' }} · {{ syncPreview.changed_fields.map(fieldLabel).join(' · ') }}
        </p>
        <details v-if="syncPreview.reasons.length">
          <summary class="small">{{ zh ? '查看具体原因' : 'Detailed reasons' }}</summary>
          <ul class="reasons">
            <li v-for="(r, idx) in syncPreview.reasons" :key="idx" class="small">{{ r }}</li>
          </ul>
        </details>
      </template>
      <template #footer>
        <el-button :disabled="publishing" @click="syncOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button
          type="primary"
          :loading="publishing"
          :disabled="!syncPreview || syncPreview.in_sync || syncPreview.reference_required"
          @click="applySync"
        >
          {{ t('arena.tracks.applySync') }}
        </el-button>
      </template>
    </el-dialog>

    <!-- Tournament-Native Edit Track Dialog -->
    <el-dialog
      v-model="editOpen"
      :before-close="closeUnlessSaving"
      :title="`${t('arena.tracks.editTitle')} · ${editSlot?.track_slug ?? ''}`"
      width="560px"
    >
      <el-alert v-if="editSlot" :closable="false" type="info" class="mb">
        {{ zh ? '正在编辑 Hub 当前版本' : 'Editing the current Hub revision' }}
        {{ revisionLabel(editSlot, editSlot.live_revision_id, zh) }}
        <template v-if="editSlot.live_revision_id !== editSlot.pinned_revision_id">
          · {{ zh ? '本场锁定' : 'Tournament pin' }}
          {{ revisionLabel(editSlot, editSlot.pinned_revision_id, zh) }}
        </template>
      </el-alert>
      <el-form label-position="top" :disabled="publishing" @submit.prevent="runEditPreview">
        <el-form-item :label="t('arena.tournament.name')">
          <el-input v-model="editForm.name" />
        </el-form-item>
        <div class="grid-2">
          <el-form-item :label="zh ? 'TTFT 统计口径' : 'TTFT statistic'">
            <el-select v-model="editForm.ttft_percentile">
              <el-option v-for="opt in ['mean', 'p50', 'p90', 'p99']" :key="opt" :value="opt" :label="opt" />
            </el-select>
          </el-form-item>
          <el-form-item label="TTFT Gate (ms)">
            <el-input-number v-model="editForm.ttft_ms" :min="0" style="width: 100%" />
          </el-form-item>
          <el-form-item :label="zh ? '最低输出速度（tok/s，按模块口径）' : 'Minimum output (tok/s, per module definition)'">
            <el-input-number v-model="editForm.min_request_output_tps" :min="0" style="width: 100%" />
          </el-form-item>
        </div>
        <el-form-item :label="t('arena.tracks.qualityFloorsJson')">
          <el-input
            v-model="editForm.quality_floors_json"
            class="mono"
            placeholder='{"gpqa": 0.65}'
          />
        </el-form-item>
      </el-form>
      <el-alert v-if="edit.error" type="error" :closable="false" :title="edit.error" />
      <el-alert
        v-else-if="editPreview"
        :type="impactTag(editPreview.impact)"
        :closable="false"
        class="mb"
        :title="(zh ? '本场' : 'This tournament') + ' · ' + impactLabel(editPreview.impact)"
      >
        <p v-if="editPreview.hub" :title="editPreview.hub.from_revision">
          Hub {{ revisionLabel(editPreview, editPreview.hub.from_revision, zh) }} ·
          {{ impactLabel(editPreview.hub.impact) }}
        </p>
        <div v-for="item in editPreview.hub?.tournaments" :key="item.tournament">
          {{ item.tournament }} ·
          <span :title="item.from_revision">{{ revisionLabel(editPreview, item.from_revision, zh) }}</span> ·
          {{ impactLabel(item.impact) }}
        </div>
        <p>{{ editPreview.changed_fields.map(fieldLabel).join(' · ') }}</p>
        <p>{{ zh ? '影响任务' : 'Affected runs' }} {{ editPreview.affected_runs }} ·
          {{ zh ? '重判' : 'Rejudge' }} {{ editPreview.rejudge_ids.length }} ·
          {{ zh ? '证据不足' : 'Missing evidence' }} {{ editPreview.missing_evidence_ids.length }} ·
          {{ zh ? '可复测配置' : 'Configs for remeasurement' }} {{ editPreview.remeasure_config_ids.length }} ·
          {{ zh ? '重新调优' : 'Retune' }} {{ editPreview.scheduled_reruns }}</p>
        <span v-if="editPreview.impact === 'breaking'">{{ zh ? '发布后需单独确认本场切换。' : 'Confirm the switch separately after publication.' }}</span>
      </el-alert>
      <template #footer>
        <el-button :disabled="publishing" @click="editOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button :loading="edit.pending" :disabled="publishing" @click="runEditPreview">
          {{ t('arena.tracks.previewImpact') }}
        </el-button>
        <el-button type="primary" :disabled="!editPreview" :loading="publishing" @click="publishEdit">
          {{ t('arena.tracks.applyEdit') }}
        </el-button>
      </template>
    </el-dialog>

    <!-- Preflight Dialog -->
    <el-dialog
      v-model="preflightOpen"
      :title="`${t('arena.tracks.preflight')} · ${preflightSlug}`"
      width="620px"
    >
      <el-skeleton v-if="preflight.pending" :rows="4" animated />
      <el-alert v-else-if="preflight.error" type="error" :closable="false" :title="preflight.error">
        <el-button size="small" @click="runPreflight(preflightSlug)">{{ t('common.retry') }}</el-button>
      </el-alert>
      <template v-else-if="preflightData">
        <el-alert
          :type="preflightData.ok ? 'success' : 'error'"
          :closable="false"
          class="mb"
          :title="preflightData.ok ? t('arena.tracks.preflightOk') : preflightData.homogeneity_error || t('arena.tracks.preflightFailed')"
        />
        <el-table :data="preflightData.nodes" size="small">
          <el-table-column prop="node" label="Node" width="140" />
          <el-table-column label="Status" width="80">
            <template #default="{ row }">
              <el-tag size="small" :type="row.ok ? 'success' : 'danger'">
                {{ row.ok ? 'OK' : 'FAIL' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="Checks">
            <template #default="{ row }">
              <div v-for="c in row.checks" :key="c.key" class="small">
                <b>{{ c.key }}:</b> {{ c.detail }}
              </div>
            </template>
          </el-table-column>
        </el-table>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.head {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  justify-content: space-between;
  align-items: flex-start;
  margin-bottom: 12px;
}
.actions { display: flex; }
.head h3 {
  margin: 0 0 4px;
}
.grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 8px 16px;
}
details { overflow-wrap: anywhere; }
summary { cursor: pointer; }
.sync-summary {
  flex-wrap: wrap;
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 10px;
}
.reasons {
  padding-left: 18px;
  margin: 8px 0;
}
.bad {
  color: var(--el-color-danger);
}
.mb {
  margin-bottom: 12px;
}
.small {
  font-size: 12px;
  line-height: 1.5;
}
</style>
