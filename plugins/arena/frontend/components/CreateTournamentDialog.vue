<script setup lang="ts">
/** Admin dialog to create a new Arena Tournament with configurable budget,
 *  regulation, pluggable 3-stage scoring, schedule, and machine pool. */
import { ElMessage } from 'element-plus'
import { reactive, ref, watch } from 'vue'
import { apiErrorText, useI18n, type LlmEndpoint, type MachinePool } from '@/plugins/api'

import { arenaApi } from '../api'
import type { ArenaTournament } from '../types'

const props = defineProps<{
  modelValue: boolean
  pools: MachinePool[]
  endpoints: LlmEndpoint[]
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  created: [tournament: ArenaTournament]
}>()

const { t } = useI18n()
const saving = ref(false)

const form = reactive({
  slug: '',
  name: '',
  description: '',
  machine_pool: '',
  max_gpus: 4,
  wall_clock_hours: 4,
  gpu_hours: 16 as number | null,
  llm_tokens: 2_000_000 as number | null,
  llm_cost_usd: 10 as number | null,
  llm_mode: 'fixed' as 'fixed' | 'byo',
  llm_endpoint_id: null as number | null,
  hands_off: true,
  allow_custom_images: false,
  hub_handoff: 'approve' as 'off' | 'approve' | 'auto',
  schedule_mode: 'immediate' as 'immediate' | 'window' | 'wave',
  max_concurrent_runs: 4,
  max_concurrent_per_agent: 2,
  normalizer: 'ratio_to_reference',
  aggregator: 'geometric_mean',
  failure_policy: 'clamp_1x',
  min_track_coverage: 1.0,
  pin_sync_policy: 'manual',
})

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      form.slug = ''
      form.name = ''
      form.description = ''
    }
  },
)

async function submit() {
  saving.value = true
  try {
    const created = await arenaApi.createTournament({
      slug: form.slug.trim(),
      name: form.name.trim(),
      description: form.description.trim(),
      machine_pool: form.machine_pool || null,
      pin_sync_policy: form.pin_sync_policy,
      budget: {
        max_gpus: form.max_gpus,
        wall_clock_hours: form.wall_clock_hours,
        gpu_hours: form.gpu_hours,
        llm_tokens: form.llm_tokens,
        llm_cost_usd: form.llm_cost_usd,
        llm_mode: form.llm_mode,
        llm_endpoint_id: form.llm_mode === 'fixed' ? form.llm_endpoint_id : null,
      },
      rules: {
        hands_off: form.hands_off,
        allow_custom_images: form.allow_custom_images,
        hub_handoff: form.hub_handoff,
      },
      schedule: {
        mode: form.schedule_mode,
        max_concurrent_runs: form.max_concurrent_runs,
        max_concurrent_per_agent: form.max_concurrent_per_agent,
      },
      scoring: {
        normalizer: form.normalizer,
        aggregator: form.aggregator,
        failure_policy: form.failure_policy,
        min_track_coverage: form.min_track_coverage,
      },
    })
    emit('created', created)
    emit('update:modelValue', false)
    ElMessage.success(t('arena.tournament.created'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.tournament.createFailed')))
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="t('arena.tournament.createTitle')"
    width="680px"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <el-form label-position="top" @submit.prevent="submit">
      <div class="grid-2">
        <el-form-item :label="t('arena.tournament.slug')">
          <el-input v-model="form.slug" class="mono" placeholder="spring-2026-h100" />
        </el-form-item>
        <el-form-item :label="t('arena.tournament.name')">
          <el-input v-model="form.name" placeholder="Spring 2026 H100 Open" />
        </el-form-item>
      </div>
      <el-form-item :label="t('arena.tournament.description')">
        <el-input v-model="form.description" type="textarea" :rows="2" />
      </el-form-item>

      <el-divider content-position="left">{{ t('arena.tournament.budgetSection') }}</el-divider>
      <div class="grid-3">
        <el-form-item :label="t('arena.tournament.maxGpus')">
          <el-input-number v-model="form.max_gpus" :min="1" :max="64" style="width: 100%" />
        </el-form-item>
        <el-form-item :label="t('arena.tournament.wallClockHours')">
          <el-input-number v-model="form.wall_clock_hours" :min="0.25" :max="168" :step="0.5" style="width: 100%" />
        </el-form-item>
        <el-form-item :label="t('arena.tournament.gpuHours')">
          <el-input-number v-model="form.gpu_hours" :min="0" :max="2000" :step="1" style="width: 100%" />
        </el-form-item>
        <el-form-item :label="t('arena.tournament.llmTokens')">
          <el-input-number v-model="form.llm_tokens" :min="0" :step="100000" style="width: 100%" />
        </el-form-item>
        <el-form-item :label="t('arena.tournament.llmCostUsd')">
          <el-input-number v-model="form.llm_cost_usd" :min="0" :precision="2" :step="1" style="width: 100%" />
        </el-form-item>
        <el-form-item :label="t('arena.tournament.machinePool')">
          <el-select v-model="form.machine_pool" clearable filterable style="width: 100%">
            <el-option
              v-for="p in pools"
              :key="p.id"
              :label="`${p.name} (${p.ready_count}/${p.machine_count} ${p.gpu_type})`"
              :value="p.name"
            />
          </el-select>
        </el-form-item>
      </div>
      <div class="grid-2">
        <el-form-item :label="t('arena.tournament.llmMode')">
          <el-radio-group v-model="form.llm_mode">
            <el-radio-button value="fixed">{{ t('arena.tournament.llmFixed') }}</el-radio-button>
            <el-radio-button value="byo">{{ t('arena.tournament.llmByo') }}</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="form.llm_mode === 'fixed'" :label="t('arena.tournament.llmEndpoint')">
          <el-select v-model="form.llm_endpoint_id" clearable style="width: 100%">
            <el-option v-for="e in endpoints" :key="e.id" :label="`${e.name} (${e.model})`" :value="e.id" />
          </el-select>
        </el-form-item>
      </div>

      <el-divider content-position="left">{{ t('arena.tournament.scoringSection') }}</el-divider>
      <div class="grid-3">
        <el-form-item :label="t('arena.scoring.normalizer')">
          <el-select v-model="form.normalizer" style="width: 100%">
            <el-option value="ratio_to_reference" label="ratio_to_reference" />
            <el-option value="pct_gain" label="pct_gain (%)" />
            <el-option value="sota_gap_closed" label="sota_gap_closed" />
            <el-option value="track_rank" label="track_rank" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('arena.scoring.aggregator')">
          <el-select v-model="form.aggregator" style="width: 100%">
            <el-option value="geometric_mean" label="geometric_mean" />
            <el-option value="weighted_mean" label="weighted_mean" />
            <el-option value="points" label="points (F1)" />
            <el-option value="pairwise_win_rate" label="pairwise_win_rate" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('arena.scoring.failurePolicy')">
          <el-select v-model="form.failure_policy" style="width: 100%">
            <el-option value="clamp_1x" label="clamp_1x" />
            <el-option value="zero" label="zero" />
            <el-option value="exclude" label="exclude" />
          </el-select>
        </el-form-item>
      </div>

      <el-divider content-position="left">{{ t('arena.tournament.rulesScheduleSection') }}</el-divider>
      <div class="grid-3">
        <el-form-item :label="t('arena.tournament.scheduleMode')">
          <el-select v-model="form.schedule_mode" style="width: 100%">
            <el-option value="immediate" label="immediate" />
            <el-option value="window" label="window" />
            <el-option value="wave" label="wave" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('arena.tournament.hubHandoff')">
          <el-select v-model="form.hub_handoff" style="width: 100%">
            <el-option value="off" label="off" />
            <el-option value="approve" label="approve" />
            <el-option value="auto" label="auto" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('arena.tournament.handsOff')">
          <el-switch v-model="form.hands_off" />
        </el-form-item>
      </div>
    </el-form>
    <template #footer>
      <el-button @click="emit('update:modelValue', false)">{{ t('common.cancel') }}</el-button>
      <el-button
        type="primary"
        :loading="saving"
        :disabled="!form.slug.trim() || !form.name.trim()"
        @click="submit"
      >
        {{ t('arena.tournament.create') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 8px 16px;
}
.grid-3 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 8px 12px;
}
</style>
