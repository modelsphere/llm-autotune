<script setup lang="ts">
/** Set up or change a replay dataset: a sample of one model's recorded traffic
 *  that LLMBench collects from the gateway's logs in VictoriaLogs.
 *
 *  The form asks for what a person knows: the model and, if it matters, the
 *  nodes, both offered from what the log store has seen; the kind (a fixed
 *  sample size spread over the hours, or a timed slice kept whole); how many
 *  requests; and how often to take a new sample. The rest of a collection profile has
 *  defaults that suit most traffic and waits under Advanced. While the model
 *  and filters change, the form counts what they match, so a typo shows up
 *  here as "no request matches" rather than later as an empty dataset.
 */
import { CircleCheckFilled, CircleCloseFilled, Loading, WarningFilled } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { computed, ref, watch } from 'vue'
import { api, type ReplayDataset, type ReplayDatasetForm } from '../api/client'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { useDatasetValues } from '../utils/datasetValues'
import InfoHint from './InfoHint.vue'

const props = defineProps<{
  /** The dataset to change; none = a new one. */
  dataset?: ReplayDataset | null
  unavailable?: boolean
}>()
const open = defineModel<boolean>({ required: true })
const emit = defineEmits<{ saved: [name: string] }>()

interface Check { matched: number; hours: number; error?: string | null }

const { t } = useI18n()
const REFRESH = computed(() => [
  { value: 6, label: t('datasets.dialog.every6') },
  { value: 12, label: t('datasets.dialog.every12') },
  { value: 24, label: t('datasets.dialog.every24') },
  { value: 168, label: t('datasets.dialog.every168') },
  { value: 0, label: t('datasets.dialog.manualOnly') },
])

function blank(): ReplayDatasetForm {
  return {
    model: '', forwarded_to: [], sample_size: 2000, window_hours: 24, refresh_hours: 24,
    display_name: '', name: '', source_url: '', statuses: ['200'],
    uris: ['/v1/chat/completions'], extra_logsql: '', max_model_len: 262144,
    min_records: 100, keep_builds: 7, subwindow_minutes: 60, max_carry_multiple: 4,
    window_timezone: 'UTC', layout: 'sampled', session_field: '', max_idle_gap_s: 5,
    include_rejected: true,
  }
}

const form = ref<ReplayDatasetForm>(blank())
const advanced = ref<string[]>([])
const busy = ref(false)
// Invalidate old choices while typing, query the new address only on change.
const source = ref('')
watch(open, (isOpen) => {
  if (!isOpen) return
  form.value = props.dataset ? pick(props.dataset) : blank()
  source.value = form.value.source_url
  defaultStore.value = null
  advanced.value = []
})
const ready = computed(() => open.value && source.value === form.value.source_url)
const readValues = async (request: unknown) => (await api.post('/datasets/values', request)).data
const readError = (error: unknown) => apiErrorText(error, t('datasets.dialog.storeReadFailed'))
const { values: models, error: storeError, loading: loadingModels, defaultStore, retry: retryModels } =
  useDatasetValues(() => ready.value
    ? { source_url: source.value, field: 'model', model: '' } : null, readValues, readError)
const { values: nodes, error: nodeError, loading: loadingNodes, retry: retryNodes } =
  useDatasetValues(
    () => ready.value && form.value.model
      ? { source_url: source.value, field: 'forwarded_to', model: form.value.model } : null,
    readValues, readError,
  )
const check = ref<Check | null>(null)
const checking = ref(false)

const editing = computed(() => Boolean(props.dataset))
const refreshOptions = computed(() =>
  REFRESH.value.some((o) => o.value === form.value.refresh_hours)
    ? REFRESH.value
    : [...REFRESH.value, { value: form.value.refresh_hours, label: t('datasets.dialog.everyN', { n: form.value.refresh_hours }) }])
const storeUrl = computed(() => form.value.source_url.trim() || defaultStore.value || '')
const canSave = computed(() => !props.unavailable && Boolean(form.value.model.trim() && storeUrl.value))

/** The ID LLMBench will know it by, as the server derives it. */
const slug = computed(() => {
  const s = (form.value.display_name || form.value.model).toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '-').replace(/^[-_]+|[-_]+$/g, '').replace(/-{2,}/g, '-')
    .slice(0, 64).replace(/[-_]+$/, '')
  return s || 'dataset'
})

/** Requests a full window would offer at the rate the check saw. */
const expected = computed(() => {
  const c = check.value
  if (!c || c.error || !c.matched) return null
  return Math.round(c.matched * (form.value.window_hours / c.hours))
})

const fmt = (n: number) => n.toLocaleString()

function pick(d: ReplayDataset): ReplayDatasetForm {
  const out = blank()
  for (const key of Object.keys(out) as (keyof ReplayDatasetForm)[]) {
    const value = d[key]
    ;(out as any)[key] = Array.isArray(value) ? [...value] : value
  }
  return out
}

function onSource() {
  source.value = form.value.source_url
  form.value.forwarded_to = []
}

// Count what the filters match, a moment after they stop changing.
watch(
  () => JSON.stringify([ready.value, source.value, form.value.model, form.value.forwarded_to, form.value.window_hours,
    form.value.statuses, form.value.uris, form.value.extra_logsql, storeUrl.value]),
  (_value, _old, cleanup) => {
    check.value = null
    checking.value = false
    if (!ready.value || !form.value.model.trim() || !storeUrl.value) return
    let active = true
    const timer = window.setTimeout(async () => {
      checking.value = true
      try {
        const { data } = await api.post('/datasets/check', form.value)
        if (active) check.value = data
      } catch (error) {
        if (active) check.value = { matched: 0, hours: 24, error: apiErrorText(error, t('datasets.dialog.checkFailed')) }
      } finally {
        if (active) checking.value = false
      }
    }, 600)
    cleanup(() => { active = false; window.clearTimeout(timer) })
  },
)

async function save() {
  busy.value = true
  try {
    if (props.dataset) {
      await api.put(`/datasets/${props.dataset.name}`, form.value)
      ElMessage.success(t('datasets.dialog.saved'))
      emit('saved', props.dataset.name)
    } else {
      const { data } = await api.post('/datasets', form.value)
      if (data.collect_error) {
        ElMessage.warning(t('datasets.dialog.firstFailed', { name: data.display_name, error: data.collect_error }))
      } else {
        ElMessage.success(t('datasets.dialog.firstCollecting', { name: data.display_name }))
      }
      emit('saved', data.name)
    }
    open.value = false
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('datasets.dialog.saveFailed')))
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <el-dialog v-model="open" :title="dataset ? t('datasets.dialog.edit', { name: dataset.display_name || dataset.name }) : t('datasets.newDataset')"
    width="580px" append-to-body :show-close="!busy" :close-on-click-modal="!busy" :close-on-press-escape="!busy">
    <el-form label-position="top" @submit.prevent>
      <el-form-item v-if="defaultStore === ''" required>
        <template #label>
          {{ t('datasets.dialog.store') }}
          <InfoHint :width="340"><span v-html="t('datasets.dialog.storeHint')" /></InfoHint>
        </template>
        <el-input v-model="form.source_url" class="mono" placeholder="http://victorialogs:9428"
          @change="onSource" />
      </el-form-item>

      <el-form-item required>
        <template #label>
          {{ t('datasets.dialog.model') }}
          <InfoHint :width="320">{{ t('datasets.dialog.modelHint') }}</InfoHint>
        </template>
        <el-select v-model="form.model" filterable allow-create default-first-option
          :loading="loadingModels" :placeholder="t('datasets.dialog.modelPlaceholder')" @change="form.forwarded_to = []">
          <el-option v-for="m in models" :key="m.value" :value="m.value" :label="m.value">
            <span>{{ m.value }}</span>
            <span class="muted opt-help">{{ t('datasets.dialog.perDay', { n: fmt(m.count) }) }}</span>
          </el-option>
        </el-select>
        <div v-if="storeError" class="tiny error-text">
          {{ t('datasets.dialog.storeError', { error: storeError }) }}
          <el-button link type="primary" @click="retryModels">{{ t('common.retry') }}</el-button>
        </div>
      </el-form-item>

      <el-form-item>
        <template #label>
          {{ t('datasets.dialog.nodes') }}
          <InfoHint :width="320">{{ t('datasets.dialog.nodesHint') }}</InfoHint>
        </template>
        <el-select v-model="form.forwarded_to" multiple filterable allow-create default-first-option
          :loading="loadingNodes" :disabled="!form.model" :placeholder="t('datasets.dialog.nodesPlaceholder')">
          <el-option v-for="n in nodes" :key="n.value" :value="n.value" :label="n.value">
            <span class="mono">{{ n.value }}</span>
            <span class="muted opt-help">{{ t('datasets.dialog.perDay', { n: fmt(n.count) }) }}</span>
          </el-option>
        </el-select>
        <div v-if="nodeError" class="tiny error-text">
          {{ t('datasets.dialog.storeError', { error: nodeError }) }}
          <el-button link type="primary" @click="retryNodes">{{ t('common.retry') }}</el-button>
        </div>
      </el-form-item>

      <el-form-item>
        <template #label>
          {{ t('datasets.dialog.layout') }}
          <InfoHint :width="360">{{ t('datasets.dialog.layoutHint') }}</InfoHint>
        </template>
        <el-radio-group v-model="form.layout">
          <el-radio-button value="sampled">{{ t('datasets.dialog.layoutSampled') }}</el-radio-button>
          <el-radio-button value="timed">{{ t('datasets.dialog.layoutTimed') }}</el-radio-button>
        </el-radio-group>
      </el-form-item>

      <template v-if="form.layout === 'timed'">
        <el-form-item>
          <template #label>
            {{ t('datasets.dialog.sessionField') }}
            <InfoHint :width="320">{{ t('datasets.dialog.sessionFieldHint') }}</InfoHint>
          </template>
          <el-input v-model="form.session_field" placeholder="req_headers.x-session-id" class="mono" />
        </el-form-item>
        <el-form-item class="rejected">
          <el-checkbox v-model="form.include_rejected">{{ t('datasets.dialog.rejected') }}</el-checkbox>
          <InfoHint :width="360">{{ t('datasets.dialog.rejectedHint') }}</InfoHint>
        </el-form-item>
      </template>

      <el-form-item :label="form.layout === 'timed' ? t('datasets.dialog.sampleTimed') : t('datasets.dialog.sample')">
        <div class="inline">
          <el-input-number v-model="form.sample_size" :min="1" :max="1000000" :step="500"
            controls-position="right" class="num" />
          <span>{{ t('datasets.dialog.fromTheLast') }}</span>
          <el-input-number v-model="form.window_hours" :min="1" :max="720"
            controls-position="right" class="num-sm" />
          <span>{{ t('datasets.dialog.hours') }}</span>
        </div>
      </el-form-item>

      <div class="grid-2">
        <el-form-item>
          <template #label>
            {{ t('datasets.dialog.frequency') }}
            <InfoHint :width="360">{{ t('datasets.dialog.frequencyHint') }}</InfoHint>
          </template>
          <el-select v-model="form.refresh_hours">
            <el-option v-for="o in refreshOptions" :key="o.value" :value="o.value" :label="o.label" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('datasets.dialog.name')">
          <el-input v-model="form.display_name" :placeholder="form.model || 'Qwen3-8B production'" />
        </el-form-item>
      </div>

      <div v-if="form.model && storeUrl" class="check" :class="{
        ok: check && !check.error && check.matched > 0,
        warn: check && !check.error && !check.matched,
        bad: check?.error }">
        <template v-if="checking || !check">
          <el-icon class="is-loading"><Loading /></el-icon> {{ t('datasets.dialog.checking') }}
        </template>
        <template v-else-if="check.error">
          <el-icon><CircleCloseFilled /></el-icon> {{ check.error }}
        </template>
        <template v-else-if="check.matched > 0">
          <el-icon><CircleCheckFilled /></el-icon>
          {{ t('datasets.dialog.matched', { n: fmt(check.matched), h: check.hours }) }}
          <span v-if="expected !== null && expected < form.sample_size" class="muted">
            {{ t('datasets.dialog.fewer', { w: form.window_hours, n: fmt(expected) }) }}
          </span>
        </template>
        <template v-else>
          <el-icon><WarningFilled /></el-icon>
          {{ t('datasets.dialog.noMatch', { h: check.hours }) }}
        </template>
      </div>

      <el-collapse v-model="advanced" class="advanced">
        <el-collapse-item name="advanced" :title="t('datasets.dialog.advanced')">
          <div class="grid-2">
            <el-form-item v-if="defaultStore" class="span-2">
              <template #label>
                {{ t('datasets.dialog.store') }}
                <InfoHint>{{ t('datasets.dialog.storeAdvHint') }}</InfoHint>
              </template>
              <el-input v-model="form.source_url" class="mono" :placeholder="defaultStore"
                @change="onSource" />
            </el-form-item>
            <el-form-item>
              <template #label>
                {{ t('datasets.dialog.statuses') }}
                <InfoHint>{{ t('datasets.dialog.statusesHint') }}</InfoHint>
              </template>
              <el-select v-model="form.statuses" multiple filterable allow-create
                default-first-option :placeholder="t('datasets.dialog.any')" />
            </el-form-item>
            <el-form-item>
              <template #label>
                {{ t('datasets.dialog.paths') }}
                <InfoHint>{{ t('datasets.dialog.pathsHint') }}</InfoHint>
              </template>
              <el-select v-model="form.uris" multiple filterable allow-create
                default-first-option :placeholder="t('datasets.dialog.any')" />
            </el-form-item>
            <el-form-item class="span-2">
              <template #label>
                {{ t('datasets.dialog.logsql') }}
                <InfoHint :width="320"><span v-html="t('datasets.dialog.logsqlHint')" /></InfoHint>
              </template>
              <el-input v-model="form.extra_logsql" class="mono" :placeholder="t('datasets.dialog.none')" />
            </el-form-item>
            <el-form-item>
              <template #label>
                {{ t('datasets.dialog.maxLen') }}
                <InfoHint :width="300">{{ t('datasets.dialog.maxLenHint') }}</InfoHint>
              </template>
              <el-input-number v-model="form.max_model_len" :min="2048" :step="8192"
                controls-position="right" />
            </el-form-item>
            <el-form-item>
              <template #label>
                {{ t('datasets.dialog.minRecords') }}
                <InfoHint :width="300">{{ t('datasets.dialog.minRecordsHint') }}</InfoHint>
              </template>
              <el-input-number v-model="form.min_records" :min="1" controls-position="right" />
            </el-form-item>
            <el-form-item v-if="form.layout === 'timed'">
              <template #label>
                {{ t('datasets.dialog.idleGap') }}
                <InfoHint :width="320">{{ t('datasets.dialog.idleGapHint') }}</InfoHint>
              </template>
              <el-input-number v-model="form.max_idle_gap_s" :min="0" :max="3600" controls-position="right" />
            </el-form-item>
            <el-form-item v-if="form.layout !== 'timed'">
              <template #label>
                {{ t('datasets.dialog.slice') }}
                <InfoHint :width="340">{{ t('datasets.dialog.sliceHint') }}</InfoHint>
              </template>
              <el-input-number v-model="form.subwindow_minutes" :min="1" :max="1440"
                controls-position="right" />
            </el-form-item>
            <el-form-item v-if="form.layout !== 'timed'">
              <template #label>
                {{ t('datasets.dialog.carry') }}
                <InfoHint :width="340">{{ t('datasets.dialog.carryHint') }}</InfoHint>
              </template>
              <el-input-number v-model="form.max_carry_multiple" :min="1" controls-position="right" />
            </el-form-item>
            <el-form-item>
              <template #label>
                {{ t('datasets.dialog.keep') }}
                <InfoHint>{{ t('datasets.dialog.keepHint') }}</InfoHint>
              </template>
              <el-input-number v-model="form.keep_builds" :min="1" :max="100"
                controls-position="right" />
            </el-form-item>
            <el-form-item>
              <template #label>
                {{ t('datasets.dialog.timezone') }}
                <InfoHint>{{ t('datasets.dialog.timezoneHint') }}</InfoHint>
              </template>
              <el-input v-model="form.window_timezone" />
            </el-form-item>
            <el-form-item v-if="!editing" class="span-2">
              <template #label>
                {{ t('datasets.dialog.id') }}
                <InfoHint>{{ t('datasets.dialog.idHint') }}</InfoHint>
              </template>
              <el-input v-model="form.name" class="mono" :placeholder="slug" />
            </el-form-item>
          </div>
        </el-collapse-item>
      </el-collapse>
    </el-form>
    <template #footer>
      <div v-if="unavailable" class="tiny error-text">{{ t('datasets.changed') }}</div>
      <el-button :disabled="busy" @click="open = false">{{ t('datasets.dialog.cancel') }}</el-button>
      <el-button type="primary" :loading="busy" :disabled="!canSave" @click="save">
        {{ editing ? t('datasets.dialog.save') : t('datasets.dialog.create') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.inline { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.num { width: 130px; }
.num-sm { width: 100px; }
.grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 0 16px; }
.grid-2 :deep(.el-input-number), .grid-2 :deep(.el-select) { width: 100%; }
.span-2 { grid-column: span 2; }
.opt-help { margin-left: 8px; font-size: 12px; float: right; }
.check {
  display: flex; align-items: baseline; gap: 6px; flex-wrap: wrap;
  font-size: 13px; padding: 8px 10px; margin-bottom: 12px; border-radius: 4px;
  background: var(--el-fill-color-light); color: var(--el-text-color-regular);
}
.check .el-icon { position: relative; top: 2px; }
.check.ok .el-icon { color: var(--el-color-success); }
.check.warn .el-icon { color: var(--el-color-warning); }
.check.bad { color: var(--el-color-danger); }
.error-text { color: var(--el-color-danger); margin-top: 4px; line-height: 1.4; }
.advanced { border-top: none; }
.rejected :deep(.el-form-item__content) { gap: 6px; }
</style>
