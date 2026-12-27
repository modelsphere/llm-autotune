<script setup lang="ts">
/** Tournament Track management: adopt existing Hub tracks (with optional fresh
 *  baseline init), create Tournament-native tracks, edit Track gates/floors
 *  with dry-run preview, Pin & Sync evolution, and Resource Pool Preflight. */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, reactive, ref, watch } from 'vue'
import {
  apiErrorText,
  useAuthStore,
  useI18n,
} from '@/plugins/api'
import type { ArenaPool, ArenaPoolPreflight } from '../types'

import { arenaApi } from '../api'
import type { ArenaTournament, ArenaTrackSlot, HubTrackSummary, SyncPreview } from '../types'

const props = defineProps<{
  tournament: ArenaTournament
  hubTracks: HubTrackSummary[]
  pools: ArenaPool[]
  isAdmin: boolean
}>()

const emit = defineEmits<{
  changed: []
}>()

const { t, locale } = useI18n()
const zh = computed(() => locale.value === 'zh')
const auth = useAuthStore()
const canPreflight = computed(() => auth.user?.role === 'admin' || auth.user?.role === 'user')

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

// -- Adopt Track dialog ------------------------------------------------------
const showAdopt = ref(false)
const adoptBusy = ref(false)
const adoptForm = reactive({
  track_slug: '',
  weight: 1.0,
  baseline_config: '',
  pool: '',
})

async function adoptTrack() {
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
    adoptForm.track_slug = ''
    adoptForm.baseline_config = ''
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
const syncBusy = ref(false)
const syncSlot = ref<ArenaTrackSlot | null>(null)
const syncPreview = ref<SyncPreview | null>(null)

const selectedRevision = ref('')
const versions = computed(() => [...new Set((syncSlot.value?.binding_history ?? [])
  .map(row => row.revision_id).filter(key => key && key !== syncSlot.value?.live_revision_id))])

async function openSync(slot: ArenaTrackSlot, revision = '') {
  selectedRevision.value = revision
  syncSlot.value = slot
  syncPreview.value = null
  syncOpen.value = true
  syncBusy.value = true
  try {
    syncPreview.value = await arenaApi.syncTrack(props.tournament.slug, slot.track_slug, true, revision || undefined)
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.tracks.syncFailed')))
  } finally {
    syncBusy.value = false
  }
}

async function applySync() {
  if (!syncSlot.value || !syncPreview.value) return
  try {
    await ElMessageBox.confirm(
      t('arena.tracks.applySyncConfirm', {
        track: syncSlot.value.track_slug,
        impact: impactLabel(syncPreview.value.impact),
        affected: syncPreview.value.affected_runs,
        reruns: syncPreview.value.scheduled_reruns,
      }),
      t('arena.tracks.applySync'),
      {
        type: syncPreview.value.impact === 'breaking' ? 'error' : 'warning',
        confirmButtonText: t('arena.tracks.applySync'),
        cancelButtonText: t('common.cancel'),
      },
    )
  } catch {
    return
  }
  syncBusy.value = true
  try {
    await arenaApi.syncTrack(props.tournament.slug, syncSlot.value.track_slug, false,
      selectedRevision.value || undefined, syncPreview.value.preview_id)
    syncOpen.value = false
    emit('changed')
    ElMessage.success(t('arena.tracks.synced'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.tracks.syncFailed')))
  } finally {
    syncBusy.value = false
  }
}

// -- Tournament-Native Edit Track dialog -------------------------------------
const editOpen = ref(false)
const editBusy = ref(false)
const editSlot = ref<ArenaTrackSlot | null>(null)
const editPreview = ref<SyncPreview | null>(null)
const editForm = reactive({
  name: '',
  ttft_ms: 0,
  ttft_percentile: 'p50',
  min_request_output_tps: 0,
  quality_floors_json: '',
})

watch(editForm, () => { editPreview.value = null })

function openEdit(slot: ArenaTrackSlot) {
  editSlot.value = slot
  editPreview.value = null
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

async function runEditPreview(dryRun: boolean) {
  if (!editSlot.value) return
  if (!dryRun) {
    try {
      await ElMessageBox.confirm(
        t('arena.tracks.applyEditConfirm', { track: editSlot.value.track_slug }),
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
  }
  editBusy.value = true
  try {
    const body = buildEditBody()
    if (!dryRun) body.preview_id = editPreview.value?.preview_id
    const res = await arenaApi.editHubTrack(
      props.tournament.slug,
      editSlot.value.track_slug,
      body,
      dryRun,
    )
    if (dryRun) {
      editPreview.value = res
    } else {
      editOpen.value = false
      emit('changed')
      if (res.reference_required) ElMessage.warning(t('arena.tracks.referenceRequired'))
      else if (!res.applied && !res.in_sync) {
        ElMessage.success(zh.value ? '已发布共享赛道，本场仍使用原版本。' : 'Track published. This tournament kept its previous revision.')
      } else ElMessage.success(t('arena.tracks.edited'))
    }
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.tracks.editFailed')))
  } finally {
    editBusy.value = false
  }
}

// -- Preflight dialog --------------------------------------------------------
const preflightOpen = ref(false)
const preflightBusy = ref(false)
const preflightSlug = ref('')
const preflightData = ref<ArenaPoolPreflight | null>(null)

async function runPreflight(slot: ArenaTrackSlot) {
  preflightSlug.value = slot.track_slug
  preflightData.value = null
  preflightOpen.value = true
  preflightBusy.value = true
  try {
    preflightData.value = await arenaApi.preflightTrack(props.tournament.slug, slot.track_slug)
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.tracks.preflightFailed')))
  } finally {
    preflightBusy.value = false
  }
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
      <el-button v-if="isAdmin" type="primary" size="small" @click="showAdopt = true">
        {{ t('arena.tracks.adopt') }}
      </el-button>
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
          <el-tag v-if="row.sync_required" type="warning">{{ t('arena.tracks.syncRequired') }}</el-tag>
          <el-tag v-else-if="row.live_revision_id !== row.pinned_revision_id" type="info">
            {{ t('arena.tracks.updateAvailable') }}
          </el-tag>
          <div class="mono small">{{ row.pinned_revision_id || '—' }}</div>
          <div v-if="row.target_id" class="muted small">Target #{{ row.target_id }} · r{{ row.target_revision }}</div>
        </template>
      </el-table-column>

      <el-table-column v-if="canPreflight" :width="isAdmin ? 280 : 120" align="right">
        <template #default="{ row }">
          <el-button size="small" @click="runPreflight(row)">
            {{ t('arena.tracks.preflight') }}
          </el-button>
          <el-button v-if="isAdmin" size="small" @click="openSync(row)">
            {{ t('arena.tracks.sync') }}
          </el-button>
          <el-button v-if="isAdmin" size="small" @click="openEdit(row)">
            {{ t('arena.tracks.edit') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>

    <!-- Adopt Existing Track Dialog -->
    <el-dialog v-model="showAdopt" :title="t('arena.tracks.adoptTitle')" width="520px">
      <el-form label-position="top" @submit.prevent="adoptTrack">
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
          <el-form-item :label="t('arena.tournament.resourcePool')">
            <el-select v-model="adoptForm.pool" clearable style="width: 100%">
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
        <el-button @click="showAdopt = false">{{ t('common.cancel') }}</el-button>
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
      :title="`${t('arena.tracks.syncTitle')} · ${syncSlot?.track_slug ?? ''}`"
      width="580px"
    >
      <el-select v-if="syncSlot && versions.length" v-model="selectedRevision" class="mb"
        :disabled="syncBusy" @change="(id: string) => syncSlot && openSync(syncSlot, id)">
        <el-option value="" :label="(zh ? '当前发布版本' : 'Current publication') + ' · ' + syncSlot.live_revision_id" />
        <el-option v-for="rev in versions" :key="rev" :value="rev" :label="(zh ? '历史版本' : 'Previous') + ' · ' + rev" />
      </el-select>
      <el-skeleton v-if="syncBusy && !syncPreview" :rows="4" animated />
      <template v-else-if="syncPreview">
        <div class="sync-summary">
          <el-tag :type="impactTag(syncPreview.impact)" size="large">
            {{ impactLabel(syncPreview.impact) }}
          </el-tag>
          <span v-if="syncPreview.in_sync" class="muted small">{{ t('arena.tracks.inSync') }}</span>
          <span v-else class="mono small">
            {{ syncPreview.from_revision }} → {{ syncPreview.to_revision }}
          </span>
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
          <p v-if="syncPreview.remeasure_config_ids.length">
            {{ zh ? '可另行复测的 Config' : 'Configs available for separate remeasurement' }}
            {{ syncPreview.remeasure_config_ids.join(', ') }}
          </p>
        </div>
        <el-alert v-if="syncPreview.reference_required" type="warning" :closable="false"
          :title="t('arena.tracks.referenceRequired')" />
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
        <el-button @click="syncOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button
          type="primary"
          :loading="syncBusy"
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
      :title="`${t('arena.tracks.editTitle')} · ${editSlot?.track_slug ?? ''}`"
      width="560px"
    >
      <el-alert v-if="editSlot" :closable="false" type="info" class="mb">
        {{ zh ? '正在编辑 Hub 当前版本' : 'Editing the current Hub revision' }}
        {{ editSlot.live_revision_id }} · {{ zh ? '本场锁定' : 'Tournament pin' }}
        {{ editSlot.pinned_revision_id }}
      </el-alert>
      <el-form label-position="top">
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
      <el-alert
        v-if="editPreview"
        :type="impactTag(editPreview.impact)"
        :closable="false"
        class="mb"
        :title="(zh ? '本场' : 'This tournament') + ' · ' + impactLabel(editPreview.impact)"
      >
        <p>Hub {{ editPreview.hub?.from_revision }} · {{ editPreview.hub && impactLabel(editPreview.hub.impact) }}</p>
        <div v-for="item in editPreview.hub?.tournaments" :key="item.tournament">
          {{ item.tournament }} · {{ item.from_revision }} · {{ impactLabel(item.impact) }}
        </div>
        <p>{{ editPreview.changed_fields.map(fieldLabel).join(' · ') }}</p>
        <p>{{ zh ? '影响任务' : 'Affected runs' }} {{ editPreview.affected_runs }} ·
          {{ zh ? '重新调优' : 'Retune' }} {{ editPreview.scheduled_reruns }}</p>
        <span v-if="editPreview.impact === 'breaking'">{{ zh ? '发布后需单独确认本场切换。' : 'Confirm the switch separately after publication.' }}</span>
      </el-alert>
      <template #footer>
        <el-button @click="editOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button :loading="editBusy" @click="runEditPreview(true)">
          {{ t('arena.tracks.previewImpact') }}
        </el-button>
        <el-button type="primary" :disabled="!editPreview" :loading="editBusy" @click="runEditPreview(false)">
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
      <el-skeleton v-if="preflightBusy && !preflightData" :rows="4" animated />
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
  justify-content: space-between;
  align-items: flex-start;
  margin-bottom: 12px;
}
.head h3 {
  margin: 0 0 4px;
}
.grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 8px 16px;
}
.sync-summary {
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
