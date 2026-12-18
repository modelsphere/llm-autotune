<script setup lang="ts">
/** Pluggable multi-track Tournament Leaderboard with live scoring-function
 *  overrides, provisional/archived toggles, GPU-hours, LLM tokens/cost, and
 *  efficiency KPIs. */
import { ElMessage } from 'element-plus'
import { onMounted, reactive, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { apiErrorText, useI18n } from '@/plugins/api'

import { arenaApi } from '../api'
import type { ArenaTournament, LeaderboardResponse, LeaderboardRow } from '../types'

const props = defineProps<{
  tournament: ArenaTournament
}>()

const { t } = useI18n()
const router = useRouter()

const loading = ref(false)
const board = ref<LeaderboardResponse | null>(null)

const controls = reactive({
  normalizer: props.tournament.scoring.normalizer,
  aggregator: props.tournament.scoring.aggregator,
  failure_policy: props.tournament.scoring.failure_policy,
  include_provisional: true,
  include_archived: false,
})

async function load() {
  loading.value = true
  try {
    board.value = await arenaApi.getLeaderboard(props.tournament.slug, {
      normalizer: controls.normalizer,
      aggregator: controls.aggregator,
      failure_policy: controls.failure_policy,
      include_provisional: controls.include_provisional,
      include_archived: controls.include_archived,
    })
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.leaderboard.loadFailed')))
  } finally {
    loading.value = false
  }
}

onMounted(load)
watch(
  () => [
    controls.normalizer,
    controls.aggregator,
    controls.failure_policy,
    controls.include_provisional,
    controls.include_archived,
    props.tournament.slug,
  ],
  load,
)

function fmtScore(val: number | null | undefined, normalizer: string): string {
  if (val == null) return '—'
  if (normalizer === 'pct_gain') return `${val >= 0 ? '+' : ''}${val.toFixed(1)}%`
  if (normalizer === 'ratio_to_reference') return `${val.toFixed(3)}x`
  return val.toFixed(3)
}

function fmtTokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`
  return String(n)
}

function openWorkspace(wsId: string | null | undefined) {
  if (wsId) router.push(`/workspaces/${wsId}`)
}

defineExpose({ reload: load })
</script>

<template>
  <div class="leaderboard">
    <div class="controls">
      <div class="control-item">
        <span class="label">{{ t('arena.scoring.normalizer') }}</span>
        <el-select v-model="controls.normalizer" size="small" style="width: 170px">
          <el-option value="ratio_to_reference" label="ratio_to_reference" />
          <el-option value="pct_gain" label="pct_gain (%)" />
          <el-option value="sota_gap_closed" label="sota_gap_closed" />
          <el-option value="track_rank" label="track_rank" />
        </el-select>
      </div>
      <div class="control-item">
        <span class="label">{{ t('arena.scoring.aggregator') }}</span>
        <el-select v-model="controls.aggregator" size="small" style="width: 170px">
          <el-option value="geometric_mean" label="geometric_mean" />
          <el-option value="weighted_mean" label="weighted_mean" />
          <el-option value="points" label="points" />
          <el-option value="pairwise_win_rate" label="pairwise_win_rate" />
        </el-select>
      </div>
      <div class="control-item">
        <span class="label">{{ t('arena.scoring.failurePolicy') }}</span>
        <el-select v-model="controls.failure_policy" size="small" style="width: 130px">
          <el-option value="clamp_1x" label="clamp_1x" />
          <el-option value="zero" label="zero" />
          <el-option value="exclude" label="exclude" />
        </el-select>
      </div>
      <el-checkbox v-model="controls.include_provisional" size="small">
        {{ t('arena.leaderboard.includeProvisional') }}
      </el-checkbox>
      <el-checkbox v-model="controls.include_archived" size="small">
        {{ t('arena.leaderboard.includeArchived') }}
      </el-checkbox>
      <el-button size="small" :loading="loading" @click="load">{{ t('common.refresh') }}</el-button>
    </div>

    <el-table
      v-loading="loading"
      :data="board?.rows ?? []"
      :empty-text="t('arena.leaderboard.empty')"
      row-key="enrollment_id"
      style="width: 100%"
    >
      <el-table-column type="expand">
        <template #default="{ row }: { row: LeaderboardRow }">
          <div class="track-breakdown">
            <div
              v-for="(cell, slug) in row.tracks"
              :key="slug"
              class="track-chip"
              :class="{ clickable: Boolean(cell.workspace_id) }"
              @click="openWorkspace(cell.workspace_id)"
            >
              <div class="track-chip-head">
                <span class="mono">{{ slug }}</span>
                <el-tag
                  size="small"
                  :type="cell.status === 'completed' && cell.feasible ? 'success' : cell.status === 'running' ? 'warning' : 'info'"
                >
                  {{ cell.status }}
                </el-tag>
              </div>
              <div class="track-chip-body">
                <span>
                  {{ t('arena.leaderboard.score') }}:
                  <b>{{ fmtScore(cell.normalized_score, controls.normalizer) }}</b>
                </span>
                <span v-if="cell.raw_objective != null" class="muted">
                  ({{ cell.raw_objective.toFixed(1) }} vs ref {{ cell.reference_value?.toFixed(1) ?? '—' }})
                </span>
              </div>
            </div>
          </div>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.leaderboard.rank')" width="84" align="center">
        <template #default="{ row }">
          <el-tag v-if="row.rank === 1" type="warning" effect="dark" size="small">#1</el-tag>
          <el-tag v-else-if="row.rank != null" size="small" type="info">#{{ row.rank }}</el-tag>
          <el-tag v-else size="small" effect="plain">{{ t('arena.leaderboard.provisional') }}</el-tag>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.leaderboard.agent')" min-width="190">
        <template #default="{ row }">
          <div class="mono"><b>{{ row.agent }}</b></div>
          <div class="muted small">{{ row.owner || '—' }}</div>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.leaderboard.score')" width="120" align="right">
        <template #default="{ row }">
          <span class="score-val">{{ fmtScore(row.score, controls.normalizer) }}</span>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.leaderboard.coverage')" width="110" align="center">
        <template #default="{ row }">
          <span>{{ row.completed_tracks }}/{{ row.total_tracks }}</span>
          <div class="muted small">{{ row.feasible_tracks }} {{ t('arena.leaderboard.feasible') }}</div>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.leaderboard.gpuHours')" width="110" align="right">
        <template #default="{ row }">
          <span class="mono">{{ row.usage.gpu_hours.toFixed(2) }}h</span>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.leaderboard.llmUsage')" width="150" align="right">
        <template #default="{ row }">
          <div class="mono">{{ fmtTokens(row.usage.llm_tokens) }} tok</div>
          <div class="muted small mono">${{ row.usage.llm_cost_usd.toFixed(4) }}</div>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.leaderboard.efficiency')" min-width="160" align="right">
        <template #default="{ row }">
          <div class="small mono">
            {{
              row.efficiency.gain_per_gpu_hour != null
                ? `${row.efficiency.gain_per_gpu_hour.toFixed(2)}%/GPU-h`
                : '—'
            }}
          </div>
          <div class="muted small mono">
            {{
              row.efficiency.gain_per_usd != null
                ? `${row.efficiency.gain_per_usd.toFixed(1)}%/$`
                : '—'
            }}
          </div>
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>

<style scoped>
.controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 12px;
  margin-bottom: 14px;
}
.control-item {
  display: flex;
  align-items: center;
  gap: 6px;
}
.label {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.score-val {
  font-weight: 700;
  font-size: 14px;
  font-family: var(--el-font-family-monospace, monospace);
}
.small {
  font-size: 12px;
  line-height: 1.4;
}
.track-breakdown {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  padding: 8px 16px;
}
.track-chip {
  border: 1px solid var(--el-border-color);
  border-radius: 6px;
  padding: 8px 10px;
  min-width: 210px;
  background: var(--el-fill-color-blank);
}
.track-chip.clickable {
  cursor: pointer;
}
.track-chip.clickable:hover {
  border-color: var(--el-color-primary);
}
.track-chip-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}
.track-chip-body {
  font-size: 12px;
}
</style>
