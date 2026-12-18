<script setup lang="ts">
/** Agent x Track score matrix (clickable into Workspaces) + ECharts
 *  convergence curve across completed Arena runs. */
import * as echarts from 'echarts'
import { ElMessage } from 'element-plus'
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { apiErrorText, useI18n } from '@/plugins/api'

import { arenaApi } from '../api'
import type { ArenaTournament, ConvergenceResponse, LeaderboardTrackCell, MatrixResponse } from '../types'

const props = defineProps<{
  tournament: ArenaTournament
}>()

const { t } = useI18n()
const router = useRouter()

const loading = ref(false)
const matrix = ref<MatrixResponse | null>(null)
const convergence = ref<ConvergenceResponse | null>(null)
const selectedTrack = ref('')

const chartEl = ref<HTMLElement | null>(null)
let chart: echarts.ECharts | null = null

async function load() {
  loading.value = true
  try {
    const [m, c] = await Promise.all([
      arenaApi.getMatrix(props.tournament.slug),
      arenaApi.getConvergence(props.tournament.slug, selectedTrack.value || undefined),
    ])
    matrix.value = m
    convergence.value = c
    await nextTick()
    renderChart()
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.matrix.loadFailed')))
  } finally {
    loading.value = false
  }
}

function renderChart() {
  if (!chartEl.value || !convergence.value) return
  if (!chart) chart = echarts.init(chartEl.value)
  const seriesObj = convergence.value.series || {}
  const series = Object.entries(seriesObj).map(([agent, pts]) => {
    let cumGpu = 0
    const data = pts.map((p, idx) => {
      cumGpu += p.gpu_hours || 0
      return {
        value: [cumGpu > 0 ? Number(cumGpu.toFixed(3)) : idx + 1, p.normalized_score ?? 0],
        track: p.track_slug,
        runId: p.run_id,
      }
    })
    return {
      name: agent,
      type: 'line',
      smooth: false,
      symbolSize: 8,
      data,
    }
  })

  chart.setOption(
    {
      tooltip: {
        trigger: 'item',
        formatter: (params: any) => {
          const d = params.data || {}
          return `<b>${params.seriesName}</b><br/>Track: ${d.track ?? '—'}<br/>Score: ${params.value?.[1] ?? '—'}<br/>X: ${params.value?.[0] ?? '—'}`
        },
      },
      legend: { bottom: 0, type: 'scroll' },
      grid: { top: 24, left: 56, right: 24, bottom: 48 },
      xAxis: {
        type: 'value',
        name: t('arena.matrix.xAxis'),
        nameLocation: 'middle',
        nameGap: 26,
      },
      yAxis: {
        type: 'value',
        name: t('arena.matrix.yAxis'),
      },
      series,
    },
    true,
  )
}

function cellClass(cell: LeaderboardTrackCell | undefined): string {
  if (!cell || cell.status === 'missing') return 'cell-missing'
  if (cell.status === 'running' || cell.status === 'scheduled') return 'cell-running'
  if (!cell.feasible) return 'cell-fail'
  const r = cell.ratio ?? cell.normalized_score ?? 1
  if (r >= 1.3) return 'cell-great'
  if (r >= 1.1) return 'cell-good'
  return 'cell-base'
}

function openCell(cell: LeaderboardTrackCell | undefined) {
  if (cell?.workspace_id) router.push(`/workspaces/${cell.workspace_id}`)
}

function onResize() {
  chart?.resize()
}

onMounted(() => {
  load()
  window.addEventListener('resize', onResize)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', onResize)
  chart?.dispose()
  chart = null
})

watch(() => [props.tournament.slug, selectedTrack.value], load)

defineExpose({ reload: load })
</script>

<template>
  <div class="matrix-conv">
    <div class="section-head">
      <h3>{{ t('arena.matrix.title') }}</h3>
      <el-button size="small" :loading="loading" @click="load">{{ t('common.refresh') }}</el-button>
    </div>

    <div v-if="matrix && matrix.rows.length" class="matrix-wrap">
      <table class="matrix-table">
        <thead>
          <tr>
            <th>{{ t('arena.leaderboard.agent') }}</th>
            <th>{{ t('arena.leaderboard.score') }}</th>
            <th v-for="tr in matrix.tracks" :key="tr.slug" class="mono">
              <div>{{ tr.slug }}</div>
              <div class="muted tiny">w={{ tr.weight }}</div>
            </th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in matrix.rows" :key="row.agent">
            <td class="mono">
              <b>{{ row.agent }}</b>
              <div class="muted tiny">{{ row.owner }}</div>
            </td>
            <td class="mono">
              <b>{{ row.score != null ? row.score.toFixed(3) : '—' }}</b>
            </td>
            <td
              v-for="tr in matrix.tracks"
              :key="tr.slug"
              class="matrix-cell"
              :class="[cellClass(row.cells[tr.slug]), { clickable: Boolean(row.cells[tr.slug]?.workspace_id) }]"
              @click="openCell(row.cells[tr.slug])"
            >
              <template v-if="row.cells[tr.slug] && row.cells[tr.slug].status !== 'missing'">
                <div class="mono">
                  {{
                    row.cells[tr.slug].normalized_score != null
                      ? row.cells[tr.slug].normalized_score?.toFixed(3)
                      : row.cells[tr.slug].status
                  }}
                </div>
                <div v-if="row.cells[tr.slug].raw_objective != null" class="tiny muted">
                  {{ row.cells[tr.slug].raw_objective?.toFixed(1) }}
                </div>
              </template>
              <span v-else class="muted">—</span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <el-empty v-else :description="t('arena.matrix.empty')" />

    <div class="section-head mt">
      <h3>{{ t('arena.matrix.convergenceTitle') }}</h3>
      <el-select
        v-model="selectedTrack"
        size="small"
        clearable
        :placeholder="t('arena.matrix.allTracks')"
        style="width: 220px"
      >
        <el-option v-for="tr in matrix?.tracks ?? []" :key="tr.slug" :label="tr.slug" :value="tr.slug" />
      </el-select>
    </div>

    <el-card shadow="never">
      <div
        v-if="convergence && Object.keys(convergence.series || {}).length"
        ref="chartEl"
        class="chart-box"
      />
      <el-empty v-else :description="t('arena.matrix.noConvergence')" />
    </el-card>
  </div>
</template>

<style scoped>
.section-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 10px;
}
.section-head h3 {
  margin: 0;
}
.mt {
  margin-top: 22px;
}
.matrix-wrap {
  overflow-x: auto;
}
.matrix-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
.matrix-table th,
.matrix-table td {
  border: 1px solid var(--el-border-color-lighter);
  padding: 8px 10px;
  text-align: left;
}
.matrix-table th {
  background: var(--el-fill-color-light);
}
.matrix-cell {
  text-align: center !important;
  min-width: 110px;
}
.matrix-cell.clickable {
  cursor: pointer;
}
.cell-great {
  background: rgba(16, 185, 129, 0.22);
}
.cell-good {
  background: rgba(59, 130, 246, 0.16);
}
.cell-base {
  background: rgba(148, 163, 184, 0.12);
}
.cell-running {
  background: rgba(245, 158, 11, 0.14);
}
.cell-fail {
  background: rgba(239, 68, 68, 0.14);
}
.cell-missing {
  background: transparent;
}
.tiny {
  font-size: 11px;
}
.chart-box {
  width: 100%;
  height: 320px;
}
</style>
