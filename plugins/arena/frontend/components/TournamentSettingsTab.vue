<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, reactive, ref, watch } from 'vue'
import { apiErrorText, InfoHint, SettingsRow, useI18n, type LlmEndpoint } from '@/plugins/api'

import { arenaApi } from '../api'
import LlmBudgetFields from './LlmBudgetFields.vue'
import type { ArenaPool, ArenaTournament, EndpointLabel } from '../types'

const props = defineProps<{
  tournament?: ArenaTournament
  pools: ArenaPool[]
  endpoints: LlmEndpoint[]
  isAdmin: boolean
}>()

const emit = defineEmits<{
  cancel: []
  saved: [tournament: ArenaTournament]
}>()

const { t, locale } = useI18n()
const saving = ref(false)

const aggregatorLabels: Record<string, string> = {
  geometric_mean: 'arena.scoring.optGeoMean',
  weighted_mean: 'arena.scoring.optWeighted',
  points: 'arena.scoring.optPoints',
  pairwise_win_rate: 'arena.scoring.optPairwise',
}
const normalizerLabels: Record<string, string> = {
  ratio_to_reference: 'arena.scoring.optRatio',
  pct_gain: 'arena.scoring.optPctGain',
  sota_gap_closed: 'arena.scoring.optSotaGap',
  track_rank: 'arena.scoring.optTrackRank',
}
const failurePolicyLabels: Record<string, string> = {
  clamp_1x: 'arena.scoring.optClamp1x',
  zero: 'arena.scoring.optZero',
  exclude: 'arena.scoring.optExclude',
}
const scheduleModeLabels: Record<string, string> = {
  immediate: 'arena.settings.schedImmediate',
  window: 'arena.settings.schedWindow',
  wave: 'arena.settings.schedWave',
}
const hubHandoffLabels: Record<string, string> = {
  off: 'arena.settings.handoffOff',
  approve: 'arena.settings.handoffApprove',
  auto: 'arena.settings.handoffAuto',
}

const form = reactive({
  slug: '',
  name: '',
  description: '',
  pool: null as number | null,
  // Scoring
  normalizer: 'ratio_to_reference',
  aggregator: 'geometric_mean',
  failure_policy: 'clamp_1x',
  min_track_coverage: 1.0,
  // Budget
  max_gpus: 4,
  wall_clock_hours: 4,
  gpu_hours: 16 as number | null,
  llm_mode: 'fixed' as 'fixed' | 'byo',
  llm_endpoint_id: null as number | null,
  llm_tokens: 2_000_000 as number | null,
  llm_cost_usd: 10 as number | null,
  // Schedule & Rules
  schedule_mode: 'immediate' as 'immediate' | 'window' | 'wave',
  window_cron: '',
  max_concurrent_runs: undefined as number | undefined,
  max_concurrent_per_agent: undefined as number | undefined,
  hands_off: true,
  allow_custom_images: false,
  hub_handoff: 'approve' as 'off' | 'approve' | 'auto',
})

function syncFromProps(row: ArenaTournament) {
  form.name = row.name
  form.description = row.description || ''
  form.pool = row.pool_id
  form.normalizer = row.scoring.normalizer
  form.aggregator = row.scoring.aggregator
  form.failure_policy = row.scoring.failure_policy
  form.min_track_coverage = row.scoring.min_track_coverage ?? 1
  form.max_gpus = row.budget.max_gpus
  form.wall_clock_hours = row.budget.wall_clock_hours
  form.gpu_hours = row.budget.gpu_hours
  form.llm_mode = row.budget.llm_mode
  form.llm_endpoint_id = row.budget.llm_endpoint_id
  form.llm_tokens = row.budget.llm_tokens
  form.llm_cost_usd = row.budget.llm_cost_usd
  form.schedule_mode = row.schedule.mode
  form.window_cron = row.schedule.window_cron || ''
  form.max_concurrent_runs = row.schedule.max_concurrent_runs
  form.max_concurrent_per_agent = row.schedule.max_concurrent_per_agent
  form.hands_off = row.rules.hands_off
  form.allow_custom_images = row.rules.allow_custom_images
  form.hub_handoff = row.rules.hub_handoff
}

watch(
  () => props.tournament,
  (row) => { if (row) syncFromProps(row) },
  { immediate: true },
)

const coveragePct = computed({
  get: () => Number((form.min_track_coverage * 100).toFixed(8)),
  set: (v: number) => {
    form.min_track_coverage = Math.max(0, Math.min(100, v)) / 100
  },
})

const hosting = computed(() => props.tournament?.hosting_endpoint ??
  props.endpoints.find(ep => ep.used_by.includes('agent_hosting')))
const endpoints = computed<EndpointLabel[]>(() => {
  const fixed = props.tournament?.fixed_endpoint
  if (fixed && !props.endpoints.some(ep => ep.id === fixed.id)) return [...props.endpoints, fixed]
  return props.endpoints
})
function endpointName(ep: EndpointLabel) {
  return ep.name === ep.model ? ep.name : `${ep.name} (${ep.model})`
}
const defaultLabel = computed(() => hosting.value
  ? t('arena.tournament.llmDefault', { name: endpointName(hosting.value) })
  : t('arena.tournament.llmUnset'))
const endpointChoice = computed<number | 'default' | 'byo'>({
  get: () => form.llm_mode === 'byo' ? 'byo' : (form.llm_endpoint_id ?? 'default'),
  set: choice => {
    form.llm_mode = choice === 'byo' ? 'byo' : 'fixed'
    form.llm_endpoint_id = typeof choice === 'number' ? choice : null
  },
})
const effectiveEndpoint = computed(() => form.llm_mode === 'fixed'
  ? props.endpoints.find(ep => ep.id === (form.llm_endpoint_id ?? hosting.value?.id))
  : undefined)
const missingEndpoint = computed(() => endpointChoice.value === 'default' && !hosting.value)

const selectedEndpoint = computed(() => {
  if (endpointChoice.value === 'byo') return t('arena.tournament.llmByo')
  if (endpointChoice.value === 'default') return defaultLabel.value
  const ep = endpoints.value.find(item => item.id === endpointChoice.value)
  return ep ? endpointName(ep) : t('arena.settings.endpointUnavailable')
})

// Arena applies the GPU-hour budget before Core allocates whole minutes.
function limitedMinutes(gpus: number, hours: number, gpuHours: number | null) {
  if (!gpuHours || !gpus || !hours || gpuHours / gpus >= hours) return null
  return Math.floor(60 * Math.max(0.05, gpuHours / gpus))
}

const budgetMinutes = computed(() => limitedMinutes(form.max_gpus, form.wall_clock_hours, form.gpu_hours))
const trackOverrides = computed(() => {
  const rows = []
  for (const slot of props.tournament?.tracks ?? []) {
    if (slot.status === 'removed') continue
    const overrides = slot.budget_override
    const values: string[] = []
    const unlimited = t('arena.tournament.llmUnlimited')
    const { max_gpus, wall_clock_hours, gpu_hours, llm_tokens, llm_cost_usd } = overrides
    if (typeof max_gpus === 'number') values.push(t('arena.settings.gpuCount', { n: max_gpus }))
    if (typeof wall_clock_hours === 'number') values.push(t('arena.settings.duration', { n: wall_clock_hours }))
    if ('gpu_hours' in overrides) {
      values.push(gpu_hours ? t('arena.settings.gpuBudget', { n: gpu_hours }) : t('arena.settings.noGpuBudget'))
    }
    if (values.length) {
      const minutes = limitedMinutes(
        Number(max_gpus ?? form.max_gpus), Number(wall_clock_hours ?? form.wall_clock_hours),
        'gpu_hours' in overrides ? Number(gpu_hours) : form.gpu_hours,
      )
      if (minutes != null) values.push(t('arena.settings.timeAfterBudget', { minutes }))
    }
    if ('llm_tokens' in overrides) {
      const n = typeof llm_tokens === 'number' ? llm_tokens.toLocaleString(locale.value) : unlimited
      values.push(t('arena.settings.tokenCount', { n }))
    }
    if ('llm_cost_usd' in overrides) {
      values.push(t('arena.settings.trackCost', { n: llm_cost_usd ?? unlimited }))
    }
    if (values.length) rows.push({ id: slot.id, name: slot.track_name || slot.track_slug, values })
  }
  return rows
})

async function save() {
  if (!props.isAdmin || saving.value) return
  const row = props.tournament
  if (row) {
    try {
      await ElMessageBox.confirm(
        t('arena.settings.saveConfirm', { name: row.name }), t('common.save'),
        { type: 'warning', confirmButtonText: t('common.save'), cancelButtonText: t('common.cancel') },
      )
    } catch {
      return
    }
  } else if (!form.slug.trim() || !form.name.trim()) return
  saving.value = true
  try {
    const payload = {
      ...(form.pool !== (row?.pool_id ?? null) ? { pool_id: form.pool } : {}),
      scoring: {
        normalizer: form.normalizer,
        aggregator: form.aggregator,
        failure_policy: form.failure_policy,
        min_track_coverage: form.min_track_coverage,
      },
      budget: {
        max_gpus: form.max_gpus,
        wall_clock_hours: form.wall_clock_hours,
        gpu_hours: form.gpu_hours ?? null,
        llm_mode: form.llm_mode,
        llm_endpoint_id: form.llm_mode === 'fixed' ? form.llm_endpoint_id ?? null : null,
        llm_tokens: form.llm_tokens ?? null,
        llm_cost_usd: form.llm_cost_usd ?? null,
      },
      schedule: {
        mode: form.schedule_mode,
        window_cron: form.window_cron.trim(),
        max_concurrent_runs: form.max_concurrent_runs,
        max_concurrent_per_agent: form.max_concurrent_per_agent,
      },
      rules: {
        hands_off: form.hands_off,
        allow_custom_images: form.allow_custom_images,
        hub_handoff: form.hub_handoff,
      },
    }
    const result = row
      ? await arenaApi.updateTournament(row.slug, payload)
      : await arenaApi.createTournament({
          slug: form.slug.trim(), name: form.name.trim(), description: form.description.trim(), ...payload,
        })
    emit('saved', result)
    ElMessage.success(t(row ? 'arena.settings.saved' : 'arena.tournament.created'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t(row ? 'arena.settings.saveFailed' : 'arena.tournament.createFailed')))
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <el-form class="settings-tab" :class="{ creating: !tournament }"
    :disabled="!isAdmin" novalidate @submit.prevent="save">
    <section v-if="!tournament">
      <SettingsRow :label="t('arena.tournament.name')" :hint="t('arena.settings.nameHint')">
        <el-input v-model="form.name" placeholder="Open Inference" />
      </SettingsRow>
      <SettingsRow :label="t('arena.tournament.slug')" :hint="t('arena.settings.slugHint')">
        <el-input v-model="form.slug" class="mono" placeholder="open-inference" />
      </SettingsRow>
      <SettingsRow :label="t('arena.tournament.description')" :hint="t('arena.settings.descriptionHint')">
        <el-input v-model="form.description" type="textarea" :rows="2" />
      </SettingsRow>
    </section>

    <section>
      <h3>{{ t('arena.settings.compute') }}<InfoHint>{{ t('arena.settings.computeHint') }}</InfoHint></h3>
      <SettingsRow :label="t('arena.tournament.resourcePool')" :hint="t('arena.settings.resourcePoolHint')">
        <el-select v-if="isAdmin" v-model="form.pool" clearable filterable :value-on-clear="null"
          :placeholder="t('arena.settings.trackPool')">
          <el-option v-if="tournament?.pool_id && !pools.some(p => Number(p.id) === tournament?.pool_id)"
            :value="tournament.pool_id" :label="tournament.pool_name" />
          <el-option v-for="p in pools" :key="p.id" :value="Number(p.id)"
            :label="`${p.name} (${p.ready_count}/${p.node_count} ${p.gpu_type})`" />
        </el-select>
        <span v-else>{{ tournament?.pool_name || t('arena.settings.trackPool') }}</span>
      </SettingsRow>
      <SettingsRow :label="t('arena.tournament.maxGpus')" :hint="t('arena.settings.maxGpusHint')">
        <el-input-number v-if="isAdmin" v-model="form.max_gpus" :min="1" :max="64" :precision="0" />
        <span v-else>{{ form.max_gpus }}</span>
      </SettingsRow>
      <SettingsRow :label="t('arena.tournament.wallClockHours')" :hint="t('arena.settings.wallClockHint')">
        <el-input-number v-if="isAdmin" v-model="form.wall_clock_hours" :min="0.25" :max="168" :step="0.5" />
        <span v-else>{{ form.wall_clock_hours }}</span>
        <el-tag v-if="budgetMinutes != null" size="small" type="info">
          {{ t('arena.settings.timeAfterBudget', { minutes: budgetMinutes }) }}
        </el-tag>
      </SettingsRow>
    </section>

    <section v-if="trackOverrides.length">
      <h3>{{ t('arena.settings.trackOverrides') }}<InfoHint>{{ t('arena.settings.overridesHint') }}</InfoHint></h3>
      <SettingsRow v-for="row in trackOverrides" :key="row.id" :label="row.name">
        {{ row.values.join(' · ') }}
      </SettingsRow>
    </section>

    <section>
      <h3>{{ t('arena.settings.evaluation') }}</h3>
      <SettingsRow :label="t('arena.scoring.aggregator')" :hint="t('arena.settings.aggregatorHint')">
        <el-select v-if="isAdmin" v-model="form.aggregator">
          <el-option v-for="(label, value) in aggregatorLabels" :key="value" :label="t(label)" :value="value" />
        </el-select>
        <span v-else>{{ t(aggregatorLabels[form.aggregator]) }}</span>
      </SettingsRow>
      <SettingsRow :label="t('arena.tournament.llmEndpoint')" :hint="t('arena.settings.endpointHint')">
        <el-select v-if="isAdmin" v-model="endpointChoice" class="endpoint">
          <el-option value="default" :label="defaultLabel" />
          <el-option v-for="ep in endpoints" :key="ep.id" :label="endpointName(ep)" :value="ep.id" />
          <el-option value="byo" :label="t('arena.tournament.llmByo')" />
        </el-select>
        <span v-else class="endpoint">{{ selectedEndpoint }}</span>
        <RouterLink v-if="isAdmin && missingEndpoint" class="configure" to="/settings?tab=agent_hosting">
          {{ t('arena.tournament.configureDefault') }}
        </RouterLink>
      </SettingsRow>
    </section>

    <details class="advanced">
      <summary>
        {{ t('arena.settings.advanced') }}<InfoHint @click.prevent>{{ t('arena.settings.advancedHint') }}</InfoHint>
      </summary>
      <section>
        <h3>{{ t('arena.settings.scoringTitle') }}</h3>
        <SettingsRow :label="t('arena.scoring.normalizer')" :hint="t('arena.settings.normalizerHint')">
          <el-select v-if="isAdmin" v-model="form.normalizer">
            <el-option v-for="(label, value) in normalizerLabels" :key="value" :label="t(label)" :value="value" />
          </el-select>
          <span v-else>{{ t(normalizerLabels[form.normalizer]) }}</span>
        </SettingsRow>
        <SettingsRow :label="t('arena.scoring.failurePolicy')" :hint="t('arena.settings.failureHint')">
          <el-select v-if="isAdmin" v-model="form.failure_policy">
            <el-option v-for="(label, value) in failurePolicyLabels" :key="value" :label="t(label)" :value="value" />
          </el-select>
          <span v-else>{{ t(failurePolicyLabels[form.failure_policy]) }}</span>
        </SettingsRow>
        <SettingsRow :label="t('arena.scoring.minCoverage')" :hint="t('arena.settings.coverageHint')">
          <el-input-number v-if="isAdmin" v-model="coveragePct" :min="0" :max="100" :step="5" />
          <span v-if="isAdmin" class="muted">%</span>
          <span v-else>{{ coveragePct }}%</span>
        </SettingsRow>
      </section>

      <section>
        <h3>{{ t('arena.settings.budgetTitle') }}</h3>
        <SettingsRow :label="t('arena.tournament.gpuHours')" :hint="t('arena.settings.gpuHoursHint')">
          <el-input-number v-if="isAdmin" v-model="form.gpu_hours" :min="0" :max="2000" :step="1"
            :placeholder="t('arena.tournament.llmUnlimited')" />
          <span v-else>{{ form.gpu_hours || t('arena.settings.noBudget') }}</span>
        </SettingsRow>
        <LlmBudgetFields v-model:tokens="form.llm_tokens" v-model:cost="form.llm_cost_usd"
          :endpoint="effectiveEndpoint" :readonly="!isAdmin" />
      </section>

      <section>
        <h3>{{ t('arena.settings.scheduleRulesTitle') }}</h3>
        <SettingsRow :label="t('arena.tournament.scheduleMode')" :hint="t('arena.settings.scheduleHint')">
          <el-select v-if="isAdmin" v-model="form.schedule_mode">
            <el-option v-for="(label, value) in scheduleModeLabels" :key="value" :label="t(label)" :value="value" />
          </el-select>
          <span v-else>{{ t(scheduleModeLabels[form.schedule_mode]) }}</span>
        </SettingsRow>
        <SettingsRow v-if="form.schedule_mode === 'window'" :label="t('arena.settings.windowCron')"
          :hint="t('arena.settings.windowHint')">
          <el-input v-if="isAdmin" v-model="form.window_cron" class="mono" placeholder="0 22 * * *" />
          <span v-else>{{ form.window_cron || t('arena.settings.noSelection') }}</span>
        </SettingsRow>
        <SettingsRow :label="t('arena.settings.maxConcurrent')" :hint="t('arena.settings.concurrentHint')">
          <el-input-number v-if="isAdmin" v-model="form.max_concurrent_runs" :min="1" :max="100" :precision="0"
            :placeholder="t('arena.settings.inherit')" />
          <span v-else>{{ form.max_concurrent_runs }}</span>
        </SettingsRow>
        <SettingsRow :label="t('arena.settings.maxPerAgent')" :hint="t('arena.settings.perAgentHint')">
          <el-input-number v-if="isAdmin" v-model="form.max_concurrent_per_agent" :min="1" :max="50" :precision="0"
            :placeholder="t('arena.settings.inherit')" />
          <span v-else>{{ form.max_concurrent_per_agent }}</span>
        </SettingsRow>
        <SettingsRow :label="t('arena.tournament.hubHandoff')" :hint="t('arena.settings.handoffHint')">
          <el-select v-if="isAdmin" v-model="form.hub_handoff">
            <el-option v-for="(label, value) in hubHandoffLabels" :key="value" :label="t(label)" :value="value" />
          </el-select>
          <span v-else>{{ t(hubHandoffLabels[form.hub_handoff]) }}</span>
        </SettingsRow>
        <SettingsRow :label="t('arena.settings.allowCustomImages')" :hint="t('arena.settings.imagesHint')">
          <el-switch v-if="isAdmin" v-model="form.allow_custom_images" />
          <span v-else>{{ t(form.allow_custom_images ? 'arena.settings.enabled' : 'arena.settings.disabled') }}</span>
        </SettingsRow>
      </section>
    </details>

    <div v-if="isAdmin" class="save-bar">
      <el-button v-if="tournament" @click="syncFromProps(tournament)">{{ t('arena.settings.reset') }}</el-button>
      <el-button v-else @click="emit('cancel')">{{ t('common.cancel') }}</el-button>
      <el-button type="primary" :loading="saving" :disabled="!tournament && (!form.slug.trim() || !form.name.trim())"
        native-type="submit">{{ t(tournament ? 'common.save' : 'arena.tournament.create') }}</el-button>
    </div>
  </el-form>
</template>

<style scoped>
.settings-tab:not(.creating) {
  padding: 20px;
  border: 1px solid var(--autotune-border);
  border-radius: var(--el-border-radius-base);
  background: var(--autotune-surface);
}
.settings-tab :deep(.el-form-item__content) {
  color: var(--autotune-text);
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}
.creating { --settings-label-width: 270px; }
.creating .settings-row { padding: 9px 0; }
section + section { margin-top: 22px; }
h3 {
  margin: 0 0 12px;
  color: var(--autotune-text);
  font-size: 16px;
  font-weight: 600;
  line-height: 32px;
}
.endpoint :deep(.el-select__selection) {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
}
.endpoint :deep(.el-select__selected-item) { grid-area: 1 / 1; }
.endpoint :deep(.el-select__placeholder) {
  position: static;
  transform: none;
  white-space: normal;
  overflow-wrap: anywhere;
}
.configure {
  color: var(--el-color-primary);
  text-decoration: none;
}
.configure:hover { text-decoration: underline; }
.advanced, .save-bar { border-top: 1px solid var(--el-border-color-lighter); }
.advanced summary {
  padding: 16px 0;
  color: var(--el-color-primary);
  font-weight: 500;
  cursor: pointer;
}
.save-bar {
  display: flex;
  justify-content: flex-end;
  padding-top: 16px;
}
.save-bar .el-button { min-width: 90px; }
@media (max-width: 720px) {
  .settings-tab:not(.creating) { padding: 14px; }
}
</style>
