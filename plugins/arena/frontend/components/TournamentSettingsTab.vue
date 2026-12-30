<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, h, reactive, ref, watch } from 'vue'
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
const frozen = computed(() => props.tournament?.status === 'archived')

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
  tie_breakers: ['gpu_hours', 'llm_cost_usd'],
  pin_sync_policy: 'auto_rejudge',
  // Budget
  max_gpus: 4,
  nodes_count: 1,
  cards_per_node: 4,
  gang_name: '',
  wall_clock_hours: 4,
  gpu_hours: 16 as number | null,
  llm_mode: 'fixed' as 'fixed' | 'byo',
  llm_endpoint_id: null as number | null,
  llm_tokens: 2_000_000 as number | null,
  llm_cost_usd: 10 as number | null,
  // Schedule & Rules
  schedule_mode: 'immediate' as 'immediate' | 'window' | 'wave',
  window_open: false,
  wave_open: false,
  max_concurrent_runs: undefined as number | undefined,
  max_concurrent_per_agent: undefined as number | undefined,
  hub_handoff: 'approve' as 'off' | 'approve' | 'auto',
})

const upgrading = ref(false)
const zh = computed(() => locale.value === 'zh')
const legacy = computed(() => props.tournament?.scoring_version === 1 && !upgrading.value)
const ratio = computed(() => form.normalizer === 'ratio_to_reference')
const zeroOnly = computed(() => ['sota_gap_closed', 'track_rank'].includes(form.normalizer))
function syncFromProps(row: ArenaTournament) {
  upgrading.value = false
  form.tie_breakers = [...row.scoring.tie_breakers]
  form.pin_sync_policy = row.pin_sync_policy

  form.name = row.name
  form.description = row.description || ''
  form.pool = row.pool_id
  form.normalizer = row.scoring.normalizer
  form.aggregator = row.scoring.aggregator
  form.failure_policy = row.scoring.failure_policy
  form.min_track_coverage = row.scoring.min_track_coverage ?? 1
  form.max_gpus = row.budget.max_gpus
  form.nodes_count = row.budget.nodes_count
  form.cards_per_node = row.budget.cards_per_node
  form.gang_name = row.budget.gang_name
  form.wall_clock_hours = row.budget.wall_clock_hours
  form.gpu_hours = row.budget.gpu_hours
  form.llm_mode = row.budget.llm_mode
  form.llm_endpoint_id = row.budget.llm_endpoint_id
  form.llm_tokens = row.budget.llm_tokens
  form.llm_cost_usd = row.budget.llm_cost_usd
  form.schedule_mode = row.schedule.mode
  form.window_open = row.schedule.window_open
  form.wave_open = row.schedule.wave_open
  form.max_concurrent_runs = row.schedule.max_concurrent_runs
  form.max_concurrent_per_agent = row.schedule.max_concurrent_per_agent
  form.hub_handoff = row.rules.hub_handoff
}

watch(
  () => {
    const row = props.tournament
    return row && JSON.stringify([
      row.id, row.name, row.description, row.pool_id, row.pin_sync_policy,
      row.scoring, row.scoring_version, row.budget, row.rules, row.schedule,
    ])
  },
  () => { if (props.tournament) syncFromProps(props.tournament) },
  { immediate: true },
)

function startUpgrade() {
  if (!props.tournament?.proposed_scoring) return
  Object.assign(form, props.tournament.proposed_scoring)
  form.tie_breakers = [...props.tournament.proposed_scoring.tie_breakers]
  upgrading.value = true
}

function alignScoring() {
  if (!ratio.value) form.aggregator = 'weighted_mean'
  if (zeroOnly.value) form.failure_policy = 'zero'
}

const manualOpen = computed({
  get: () => form.schedule_mode === 'window' ? form.window_open : form.wave_open,
  set: (value: boolean) => {
    if (form.schedule_mode === 'window') form.window_open = value
    else form.wave_open = value
  },
})
const legacySchedule = computed(() => {
  const schedule = props.tournament?.schedule
  if (!schedule) return ''
  return [schedule.window_cron, schedule.window_duration_hours != null
    ? schedule.window_duration_hours + ' h' : ''].filter(Boolean).join(' · ')
})

const history = ref<Awaited<ReturnType<typeof arenaApi.scoringHistory>>>([])
const historyOpen = ref(false)
async function showHistory() {
  if (!props.tournament) return
  try {
    history.value = await arenaApi.scoringHistory(props.tournament.slug)
    historyOpen.value = true
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('common.loadFailed')))
  }
}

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
  return Math.floor(60 * gpuHours / gpus)
}

const totalCards = computed(() => form.nodes_count * form.cards_per_node)
const budgetMinutes = computed(() => limitedMinutes(totalCards.value, form.wall_clock_hours, form.gpu_hours))
const trackOverrides = computed(() => {
  const rows = []
  for (const slot of props.tournament?.tracks ?? []) {
    if (slot.status === 'removed' || slot.status === 'retired') continue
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
        Number(overrides.nodes_count ?? form.nodes_count)
          * Number(overrides.cards_per_node ?? (max_gpus != null
            ? Math.floor(Number(max_gpus) / Number(overrides.nodes_count ?? form.nodes_count))
            : form.cards_per_node)), Number(wall_clock_hours ?? form.wall_clock_hours),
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
  if (!props.isAdmin || frozen.value || saving.value) return
  if (!totalCards.value || !form.max_gpus || !form.wall_clock_hours ||
      totalCards.value > form.max_gpus || budgetMinutes.value === 0) {
    ElMessage.error(t('arena.settings.invalidBudget'))
    return
  }
  const row = props.tournament
  if (row && (!form.max_concurrent_runs || !form.max_concurrent_per_agent)) {
    ElMessage.error(t('arena.settings.requiredLimits'))
    return
  }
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
    const scoring = {
      normalizer: form.normalizer, aggregator: form.aggregator, failure_policy: form.failure_policy,
      min_track_coverage: form.min_track_coverage, tie_breakers: [...form.tie_breakers],
    }
    const changed = row && !legacy.value && (upgrading.value || Object.keys(scoring).some(
      k => JSON.stringify(scoring[k as keyof typeof scoring]) !==
        JSON.stringify(row.scoring[k as keyof typeof scoring]),
    ))
    let scoringPreviewId: string | undefined
    if (changed && row) {
      const plan = await arenaApi.previewScoring(row.slug, scoring)
      try {
        await ElMessageBox.confirm(
          h('div', { style: 'max-height:52vh;overflow:auto' }, [
            h('p', zh.value ? '保存后可在历史榜单中查看原有成绩。' : 'The previous standings will be archived.'),
            h('p', plan.reasons.map(key => t('arena.scoring.changes.' + key)).join(' · ')),
            ...plan.changes.map(item => h('p', [
              h('strong', item.agent + ' '),
              `#${item.before_rank ?? '—'} → #${item.rank ?? '—'} · ${item.before_score ?? '—'} → ${item.score ?? '—'}`,
            ])),
            ...(plan.changes.length ? [] : [h('p', zh.value ? '本次无名次或分数变化。' : 'No rank or score changes.')]),
          ]),
          zh.value ? '确认计分变化' : 'Review scoring changes',
          { type: 'warning', confirmButtonText: t('common.save'), cancelButtonText: t('common.cancel') },
        )
      } catch { return }
      scoringPreviewId = plan.preview_id
    }
    const payload = {
      ...(form.pool !== (row?.pool_id ?? null) ? { pool_id: form.pool } : {}),
      ...(!row || changed ? { scoring, scoring_preview_id: scoringPreviewId } : {}),
      pin_sync_policy: form.pin_sync_policy,
      budget: {
        max_gpus: form.max_gpus,
        nodes_count: form.nodes_count,
        cards_per_node: form.cards_per_node,
        gang_name: form.nodes_count > 1 ? form.gang_name.trim() : '',
        wall_clock_hours: form.wall_clock_hours,
        gpu_hours: form.gpu_hours ?? null,
        llm_mode: form.llm_mode,
        llm_endpoint_id: form.llm_endpoint_id ?? null,
        llm_tokens: form.llm_tokens ?? null,
        llm_cost_usd: form.llm_cost_usd ?? null,
      },
      schedule: {
        mode: form.schedule_mode,
        ...(form.schedule_mode === 'window' ? { window_open: form.window_open } : {}),
        ...(form.schedule_mode === 'wave' ? { wave_open: form.wave_open } : {}),
        max_concurrent_runs: form.max_concurrent_runs,
        max_concurrent_per_agent: form.max_concurrent_per_agent,
      },
      rules: {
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
    :disabled="!isAdmin || frozen" novalidate @submit.prevent="save">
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
      <SettingsRow :label="t('arena.settings.nodesCount')">
        <el-input-number v-if="isAdmin" v-model="form.nodes_count" :min="1" :max="64" :precision="0" />
        <span v-else>{{ form.nodes_count }}</span>
      </SettingsRow>
      <SettingsRow :label="t('arena.settings.cardsPerNode')">
        <el-input-number v-if="isAdmin" v-model="form.cards_per_node" :min="1" :max="64" :precision="0" />
        <span v-else>{{ form.cards_per_node }}</span>
        <el-tag size="small" :type="totalCards > form.max_gpus ? 'danger' : 'info'">
          {{ t('arena.settings.gpuCount', { n: totalCards }) }}
        </el-tag>
      </SettingsRow>
      <SettingsRow v-if="form.nodes_count > 1" :label="t('arena.settings.gangName')">
        <el-input v-if="isAdmin" v-model="form.gang_name" clearable />
        <span v-else>{{ form.gang_name || '—' }}</span>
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
      <el-alert v-if="legacy" :closable="false" type="warning"
        :title="zh ? '此赛事仍按旧规则计分。' : 'Legacy scoring is active.'">
        <el-button v-if="isAdmin && !frozen" link type="primary" @click="startUpgrade">
          {{ zh ? '查看建议规则，保存前核对排名' : 'Review suggested rules and compare ranks on save' }}
        </el-button>
      </el-alert>
      <el-button v-if="tournament && isAdmin" link type="primary" :disabled="false" @click="showHistory">
        {{ zh ? '历史榜单' : 'Archived standings' }}
      </el-button>
      <SettingsRow :label="zh ? '赛道版本' : 'Track revisions'">
        <el-select v-model="form.pin_sync_policy">
          <el-option v-if="tournament?.pin_sync_policy === 'auto_all'" value="auto_all" disabled
            :label="t('arena.settings.legacySync')" />
          <el-option value="manual" :label="zh ? '手动切换' : 'Manual'" />
          <el-option value="auto_rejudge" :label="zh ? '自动跟进兼容变更' : 'Follow compatible changes'" />
        </el-select>
      </SettingsRow>
      <SettingsRow :label="t('arena.scoring.aggregator')" :hint="t('arena.settings.aggregatorHint')">
        <el-select v-if="isAdmin" v-model="form.aggregator" :disabled="frozen || legacy || !ratio">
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

    <section>
      <h3>{{ t('arena.settings.budgetTitle') }}</h3>
      <SettingsRow :label="t('arena.tournament.gpuHours')" :hint="t('arena.settings.gpuHoursHint')">
        <el-input-number v-if="isAdmin" v-model="form.gpu_hours" :min="0.01" :max="2000" :step="1"
          :placeholder="t('arena.tournament.llmUnlimited')" />
        <span v-else>{{ form.gpu_hours || t('arena.settings.noBudget') }}</span>
      </SettingsRow>
      <LlmBudgetFields v-model:tokens="form.llm_tokens" v-model:cost="form.llm_cost_usd"
        :endpoint="effectiveEndpoint" :per-entry="form.llm_mode === 'byo'" :readonly="!isAdmin" />
    </section>

    <details class="advanced">
      <summary>
        {{ t('arena.settings.advanced') }}<InfoHint @click.prevent>{{ t('arena.settings.advancedHint') }}</InfoHint>
      </summary>
      <section>
        <h3>{{ t('arena.settings.scoringTitle') }}</h3>
        <SettingsRow :label="t('arena.scoring.normalizer')" :hint="t('arena.settings.normalizerHint')">
          <el-select v-if="isAdmin" v-model="form.normalizer" :disabled="frozen || legacy" @change="alignScoring">
            <el-option v-for="(label, value) in normalizerLabels" :key="value" :label="t(label)" :value="value" />
          </el-select>
          <span v-else>{{ t(normalizerLabels[form.normalizer]) }}</span>
        </SettingsRow>
        <SettingsRow :label="t('arena.scoring.failurePolicy')" :hint="t('arena.settings.failureHint')">
          <el-select v-if="isAdmin" v-model="form.failure_policy" :disabled="frozen || legacy || zeroOnly">
            <el-option v-for="(label, value) in failurePolicyLabels" :key="value" :label="t(label)" :value="value" />
          </el-select>
          <span v-else>{{ t(failurePolicyLabels[form.failure_policy] || 'arena.scoring.optExclude') }}</span>
        </SettingsRow>
        <SettingsRow :label="zh ? '同分时按成本排序' : 'Cost tie-breakers'"
          :hint="zh ? '按选择顺序比较，数值低者优先。仍相同则并列。' : 'Lower costs win in selection order. Remaining ties share a rank.'">
          <el-select v-model="form.tie_breakers" multiple clearable :disabled="!isAdmin || frozen || legacy">
            <el-option value="gpu_hours" :label="zh ? 'GPU 时长' : 'GPU hours'" />
            <el-option value="llm_cost_usd" :label="zh ? 'LLM 费用' : 'LLM cost'" />
          </el-select>
        </SettingsRow>
        <SettingsRow :label="t('arena.scoring.minCoverage')" :hint="t('arena.settings.coverageHint')">
          <el-input-number v-if="isAdmin" v-model="coveragePct" :disabled="frozen || legacy" :min="0" :max="100" :step="5" />
          <span v-if="isAdmin" class="muted">%</span>
          <span v-else>{{ coveragePct }}%</span>
        </SettingsRow>
      </section>

      <section>
        <h3>{{ t('arena.settings.scheduleRulesTitle') }}</h3>
        <SettingsRow :label="t('arena.tournament.scheduleMode')" :hint="t('arena.settings.scheduleHint')">
          <el-select v-if="isAdmin" v-model="form.schedule_mode">
            <el-option v-if="tournament?.schedule.mode === 'window'" value="window"
              :label="t(scheduleModeLabels.window)" />
            <el-option v-for="value in ['immediate', 'wave']" :key="value"
              :label="t(scheduleModeLabels[value])" :value="value" />
          </el-select>
          <span v-else>{{ t(scheduleModeLabels[form.schedule_mode]) }}</span>
        </SettingsRow>
        <SettingsRow v-if="form.schedule_mode !== 'immediate'" :label="t('arena.settings.allowLaunch')"
          :hint="t('arena.settings.manualHint')">
          <el-switch v-if="isAdmin" v-model="manualOpen" :aria-label="t('arena.settings.allowLaunch')" />
          <span>{{ t(manualOpen ? 'arena.settings.enabled' : 'arena.settings.disabled') }}</span>
        </SettingsRow>
        <el-alert v-if="legacySchedule" type="warning" :closable="false"
          :title="t('arena.settings.legacySchedule', { value: legacySchedule })" />
        <SettingsRow :label="t('arena.settings.maxConcurrent')" :hint="t('arena.settings.concurrentHint')">
          <el-input-number v-if="isAdmin" v-model="form.max_concurrent_runs" :min="1" :max="100" :precision="0"
            :placeholder="t(tournament ? 'arena.settings.requiredLimits' : 'arena.settings.inherit')" />
          <span v-else>{{ form.max_concurrent_runs }}</span>
        </SettingsRow>
        <SettingsRow :label="t('arena.settings.maxPerAgent')" :hint="t('arena.settings.perAgentHint')">
          <el-input-number v-if="isAdmin" v-model="form.max_concurrent_per_agent" :min="1" :max="50" :precision="0"
            :placeholder="t(tournament ? 'arena.settings.requiredLimits' : 'arena.settings.inherit')" />
          <span v-else>{{ form.max_concurrent_per_agent }}</span>
        </SettingsRow>
        <SettingsRow :label="t('arena.tournament.hubHandoff')" :hint="t('arena.settings.handoffHint')">
          <el-select v-if="isAdmin" v-model="form.hub_handoff">
            <el-option v-if="tournament?.rules.hub_handoff === 'auto'" value="auto" disabled
              :label="t(hubHandoffLabels.auto)" />
            <el-option v-for="value in ['off', 'approve']" :key="value"
              :label="t(hubHandoffLabels[value])" :value="value" />
          </el-select>
          <span v-else>{{ t(hubHandoffLabels[form.hub_handoff]) }}</span>
        </SettingsRow>
        <el-alert v-if="tournament?.rules.allow_custom_images" type="warning" :closable="false"
          :title="t('arena.settings.legacyImages')" />
        <el-alert v-if="tournament && tournament.rules.dataset_mode !== 'validation'" type="warning"
          :closable="false" :title="t('arena.settings.legacyDataset')" />
      </section>
    </details>

    <div v-if="isAdmin && !frozen" class="save-bar">
      <el-button v-if="tournament" @click="syncFromProps(tournament)">{{ t('arena.settings.reset') }}</el-button>
      <el-button v-else @click="emit('cancel')">{{ t('common.cancel') }}</el-button>
      <el-button type="primary" :loading="saving" :disabled="!tournament && (!form.slug.trim() || !form.name.trim())"
        native-type="submit">{{ t(tournament ? 'common.save' : 'arena.tournament.create') }}</el-button>
    </div>
  </el-form>
  <el-drawer v-model="historyOpen" :title="zh ? '历史榜单' : 'Archived standings'" size="min(640px,100vw)">
    <el-empty v-if="!history.length" />
    <section v-for="item in history" :key="item.at">
      <p>{{ item.at }} · {{ item.actor }} · {{ item.standings.scoring.aggregator }}</p>
      <el-table :data="item.standings.rows">
        <el-table-column prop="rank" label="#" width="80" />
        <el-table-column prop="agent" label="Agent" />
        <el-table-column prop="score" :label="zh ? '分数' : 'Score'" />
      </el-table>
    </section>
  </el-drawer>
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
