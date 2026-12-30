<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { apiErrorText, InfoHint, useAuthStore, useI18n } from '@/plugins/api'

import { arenaApi, arenaErrorCode } from '../api'
import { resultLabel, revisionLabel } from '../revisions'
import { configurationMatch, formatScore, showWorkspaceLink, tieCosts } from '../standings'
import type {
  ArenaRun,
  ArenaTournament,
  LeaderboardResponse,
  LeaderboardTrackCell,
  RegisteredAgent,
} from '../types'

const props = defineProps<{
  tournament: ArenaTournament
  agents: RegisteredAgent[]
  isAdmin: boolean
  visible: boolean
  contextBusy: boolean
}>()
const emit = defineEmits<{ refresh: [] }>()

const auth = useAuthStore()

const { t, locale } = useI18n()
const router = useRouter()

const loading = ref(false)
const board = ref<LeaderboardResponse | null>(null)
const sortBy = ref<'score' | 'gain_per_gpu_hour' | 'gain_per_usd'>('score')
const showArchived = ref(false)

const loadError = ref('')
let requestId = 0
let refresh: ReturnType<typeof setTimeout> | undefined
function stopRefresh() {
  clearTimeout(refresh)
  requestId++
  loading.value = false
}
onBeforeUnmount(stopRefresh)

async function load(background = false) {
  clearTimeout(refresh)
  const id = ++requestId
  loading.value = !background
  try {
    const data = await arenaApi.getLeaderboard(props.tournament.slug, {
      include_provisional: true,
      include_archived: showArchived.value,
    })
    if (id !== requestId) return
    board.value = data
    loadError.value = ''
  } catch (error) {
    if (id === requestId) loadError.value = apiErrorText(error, t('arena.leaderboard.loadFailed'))
  } finally {
    if (id === requestId) {
      loading.value = false
      // Keep trying after a transient read failure, even on an initially empty board.
      const active = board.value?.rows.some(row => Object.values(row.tracks)
        .some(cell => cell.status === 'scheduled' || cell.status === 'running'))
      if (props.visible && (props.tournament.status === 'open' || active || loadError.value)) {
        refresh = setTimeout(() => { void load(true) }, 15000)
      }
    }
  }
}

watch([showArchived, () => props.tournament.slug, () => props.visible, () => props.tournament.status],
  ([archived, slug, visible], [previousArchived, previousSlug]) => {
    stopRefresh()
    if (slug !== previousSlug || archived !== previousArchived) {
      board.value = null
      loadError.value = ''
    }
    if (visible) void load()
  }, { immediate: true })

const hostingMap = computed(() => {
  const m = new Map<string, string>()
  for (const a of props.agents) {
    m.set(`${a.kind}@${a.version}`, a.hosting)
  }
  return m
})

// The API owns the official rank, eligibility and tie-breakers. Changing the
// display order never changes the rank shown next to an agent.
const displayRows = computed(() => {
  const rows = board.value?.rows ?? []
  const metric = sortBy.value
  if (metric === 'score') return rows
  return [...rows].sort((a, b) => {
    const left = a.efficiency[metric]
    const right = b.efficiency[metric]
    if (left == null) return right == null ? 0 : 1
    if (right == null) return -1
    return right - left
  })
})

function fmtGain(value: number | null, digits: number, unit = ''): string {
  if (value == null) return '—'
  const rounded = value.toFixed(digits)
  const display = value !== 0 && Number(rounded) === 0 ? Number(value.toPrecision(2)) : rounded
  return `${value > 0 ? '+' : ''}${display}%${unit}`
}

// Standings refresh independently. A tournament edit in another tab can change
// both the units of the score and the order of cost comparisons mid-session.
const scoring = computed(() => board.value?.scoring ?? props.tournament.scoring)
const costs = computed(() => tieCosts(board.value?.rows ?? [], scoring.value))
const units = computed(() => {
  const slots = new Map(props.tournament.tracks?.map(slot => [slot.track_slug, slot]))
  return new Map(board.value?.active_tracks.map(tr => {
    const slot = slots.get(tr.slug)
    const unit = slot && slot.pinned_revision_id === tr.pinned_revision_id ? slot.objective?.unit : ''
    return [tr.slug, unit]
  }))
})

function fmtCell(cell: LeaderboardTrackCell | undefined, rowStatus: string): string {
  if (!cell || cell.status === 'missing') {
    return rowStatus === 'active' ? '—' : t('arena.leaderboard.skipped')
  }
  if (cell.status === 'scheduled') return t('arena.leaderboard.queued')
  if (cell.status === 'running') return t('arena.leaderboard.running')
  if (cell.status === 'cancelled') return t('arena.leaderboard.cancelled')
  if (cell.status === 'invalid') return t('arena.leaderboard.invalid')
  if (cell.status === 'failed') return t('arena.leaderboard.executionFailed')
  if (!cell.feasible) return t('arena.leaderboard.failQual')
  const ratio = cell.measured_ratio ?? cell.ratio
  if (ratio != null) return fmtGain((ratio - 1) * 100, 1)
  return cell.normalized_score != null ? cell.normalized_score.toFixed(2) : '—'
}

function configLabel(cell: LeaderboardTrackCell) {
  const match = configurationMatch(cell)
  if (!match) return ''
  return t(match === 'reference' ? 'arena.leaderboard.repeatedReference' : 'arena.leaderboard.retainedStart')
}

// One scale across the visible tracks. The two sides meet at the baseline.
const gainColors = ['#fce1ca', '#fceabd', '#e6edc2', '#a5ddc2', '#5cb59f']
const lossColors = ['#e89c99', '#fce6e4']

function trackGain(cell?: LeaderboardTrackCell): number {
  if (cell?.status !== 'completed' || !cell.feasible || cell.ratio == null || !Number.isFinite(cell.ratio)) return 0
  return (cell.measured_ratio ?? cell.ratio) - 1
}

const heatRange = computed(() => {
  let min = 0
  let max = 0
  const data = board.value
  if (data) {
    for (const row of data.rows) {
      for (const track of data.active_tracks) {
        const gain = trackGain(row.tracks[track.slug])
        min = Math.min(min, gain)
        max = Math.max(max, gain)
      }
    }
  }
  return { min, max }
})

function cellTint(cell?: LeaderboardTrackCell): string | undefined {
  const gain = trackGain(cell)
  if (!gain) return
  const colors = gain > 0 ? gainColors : lossColors
  const { min, max } = heatRange.value
  const position = (gain > 0 ? gain / max : 1 - gain / min) * (colors.length - 1)
  const i = Math.min(Math.floor(position), colors.length - 2)
  return `color-mix(in srgb, ${colors[i]}, ${colors[i + 1]} ${(position - i) * 100}%)`
}

function cellClass(cell: LeaderboardTrackCell): string {
  if (cell.status === 'failed' || (cell.status === 'completed' && !cell.feasible)) return 'failed'
  if (cell.status !== 'completed') return 'state'
  return cell.track_rank === 1 ? 'best' : ''
}

function statusLabel(status: string): string {
  if (status === 'withdrawn') return t('arena.enrollments.statusWithdrawn')
  if (status === 'archived') return t('arena.enrollments.statusArchived')
  if (status === 'superseded') return t('arena.enrollments.statusSuperseded')
  return status
}

const formula = computed(() => {
  const aggMap: Record<string, string> = {
    geometric_mean: t('arena.scoring.shortGeoMean'),
    weighted_mean: t('arena.scoring.shortWeighted'),
    points: t('arena.scoring.shortPoints'),
    pairwise_win_rate: t('arena.scoring.shortPairwise'),
  }
  const normMap: Record<string, string> = {
    ratio_to_reference: t('arena.scoring.shortRatio'),
    pct_gain: t('arena.scoring.shortPctGain'),
    sota_gap_closed: t('arena.scoring.shortSotaGap'),
    track_rank: t('arena.scoring.shortTrackRank'),
  }
  const { aggregator, normalizer } = scoring.value
  return `${aggMap[aggregator] ?? aggregator} · ${normMap[normalizer] ?? normalizer}`
})

function openWorkspace(wsId: string | null | undefined) {
  if (wsId) router.push(`/workspaces/${wsId}`)
}

const acting = ref<number | null>(null)
async function act(cell: LeaderboardTrackCell, action: 'approveHandoff' | 'cancel' | 'retry',
  agent: string, track: string) {
  if (!cell.run_id || acting.value) return
  const slug = props.tournament.slug
  acting.value = cell.run_id
  try {
    if (action !== 'retry') {
      const title = t('arena.runs.' + action)
      try {
        await ElMessageBox.confirm(t('arena.runs.' + action + 'Confirm', { agent, track }), title,
          { type: 'warning', confirmButtonText: title, cancelButtonText: t('common.cancel') })
      } catch { return }
    }
    if (slug !== props.tournament.slug || !props.isAdmin) return
    if (action === 'approveHandoff') {
      await arenaApi.approveHandoff(slug, cell.run_id)
      ElMessage.success(t('arena.runs.handoffSubmitted'))
    } else if (action === 'cancel') {
      await arenaApi.cancelRun(slug, cell.run_id)
    } else {
      await arenaApi.retryRun(slug, cell.run_id)
    }
    if (slug === props.tournament.slug) await load()
  } catch (error) {
    if (slug !== props.tournament.slug) return
    if (arenaErrorCode(error) === 'run_finishing') {
      ElMessage.info(t('arena.runs.finishing'))
      await load()
    } else {
      // Approval may have committed before the connection dropped. Re-read its
      // receipt without repeating the write.
      if (action === 'approveHandoff') {
        await load(true)
        if (slug !== props.tournament.slug) return
        if (!loadError.value && board.value?.rows.some(({ tracks }) =>
          tracks[track]?.run_id === cell.run_id && tracks[track].hub_handoff_status === 'submitted')) {
          ElMessage.success(t('arena.runs.handoffSubmitted'))
          return
        }
      }
      ElMessage.error(apiErrorText(error, t('arena.runs.actionFailed')))
    }
  } finally {
    acting.value = null
  }
}

function cancelRun(run: ArenaRun) {
  return act({ status: run.status, run_id: run.id }, 'cancel', run.agent, run.track_slug)
}

defineExpose({ reload: load, cancelRun })
</script>

<template>
  <div class="board-wrap">
    <div class="toolbar">
      <el-select v-model="sortBy" class="sort" :aria-label="t('arena.leaderboard.sortBy')">
        <el-option value="score" :label="t('arena.leaderboard.sortScore')" />
        <el-option value="gain_per_gpu_hour" :label="t('arena.leaderboard.sortGpu')" />
        <el-option value="gain_per_usd" :label="t('arena.leaderboard.sortUsd')" />
      </el-select>
      <div v-if="heatRange.min || heatRange.max" class="heat-legend">
        <template v-if="heatRange.min">
          {{ fmtGain(heatRange.min * 100, 1) }}
          <span class="scale loss" :style="{ background: `linear-gradient(to right, ${lossColors})` }" />
        </template>
        0%
        <template v-if="heatRange.max">
          <span class="scale" :style="{ background: `linear-gradient(to right, ${gainColors})` }" />
          {{ fmtGain(heatRange.max * 100, 1) }}
        </template>
      </div>
      <div class="toolbar-right">
        <el-checkbox v-model="showArchived">{{ t('arena.leaderboard.includeArchived') }}</el-checkbox>
        <el-button :loading="loading" @click="emit('refresh'); load()">{{ t('common.refresh') }}</el-button>
      </div>
    </div>

    <el-alert v-if="loadError" type="error" :title="loadError" :closable="false" />
    <div v-loading="loading" class="board-card">
      <el-empty v-if="!loading && !loadError && !displayRows.length" :description="t('arena.leaderboard.empty')" />
      <div v-else class="table-scroll">
        <table class="matrix" :aria-label="t('arena.tabs.leaderboard')">
          <thead>
            <tr>
              <th scope="col" class="col-rank">
                {{ t('arena.leaderboard.rank') }}<InfoHint>{{ t('arena.leaderboard.rankHint') }}</InfoHint>
              </th>
              <th scope="col" class="col-agent">{{ t('arena.leaderboard.agent') }}</th>
              <th scope="col" class="col-metrics">
                {{ t('arena.leaderboard.metrics') }}<InfoHint :width="360">
                  {{ t('arena.leaderboard.metricsHint', { formula }) }}
                </InfoHint>
              </th>
              <th v-for="tr in board?.active_tracks" :key="tr.slug" scope="col" class="col-track">
                {{ tr.slug }}
                <span v-if="tr.weight !== 1" class="weight">×{{ tr.weight }}</span>
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in displayRows" :key="row.enrollment_id">
              <td class="col-rank">
                <span v-if="row.rank != null && row.rank <= 3" class="medal" :class="`place-${row.rank}`">
                  {{ row.rank }}
                </span>
                <template v-else>{{ row.rank ?? '—' }}</template>
              </td>
              <th scope="row" class="col-agent">
                <div class="identity">{{ row.agent_kind }} <span class="version">v{{ row.agent_version }}</span></div>
                <div class="secondary">
                  {{ row.owner || t('arena.leaderboard.platform') }}
                  <template v-if="hostingMap.get(row.agent) === 'external'">
                    · {{ t('arena.leaderboard.external') }}
                  </template>
                  <template v-if="row.status !== 'active'"> · {{ statusLabel(row.status) }}</template>
                  <template v-if="row.provisional">
                    · {{ t('arena.leaderboard.provisional') }} {{ row.completed_tracks }}/{{ row.total_tracks }}
                  </template>
                  <template v-else-if="row.feasible_tracks === 0">
                    · {{ t('arena.leaderboard.noQualifiedTrack') }}
                  </template>
                </div>
              </th>
              <td class="col-metrics">
                <strong>{{ formatScore(row.score, scoring) }}</strong>
                <div class="secondary efficiencies">
                  <span>{{ fmtGain(row.efficiency.gain_per_gpu_hour, 2, '/GPU·h') }}</span>
                  <span>{{ fmtGain(row.efficiency.gain_per_usd, 2, '/$') }}</span>
                </div>
                <div v-if="costs.has(row.enrollment_id)" class="secondary">
                  {{ t('arena.leaderboard.costOrder') }} · {{ costs.get(row.enrollment_id) }}
                  <InfoHint>{{ t('arena.leaderboard.costOrderHint') }}</InfoHint>
                </div>
                <div v-if="row.rank != null && row.llm_cost_tie_skipped" class="secondary">
                  {{ t('arena.leaderboard.usdSkipped') }}
                  <InfoHint>{{ t('arena.leaderboard.usdSkippedHint') }}</InfoHint>
                </div>
              </td>
              <td v-for="tr in board?.active_tracks" :key="tr.slug" class="col-track"
                :style="{ backgroundColor: cellTint(row.tracks[tr.slug]) }">
                <el-popover
                  v-if="row.tracks[tr.slug] && row.tracks[tr.slug].status !== 'missing'"
                  trigger="click"
                  placement="bottom"
                  :width="255"
                >
                  <template #reference>
                    <button type="button" class="result" :class="cellClass(row.tracks[tr.slug])"
                      :aria-label="[row.agent, tr.slug, fmtCell(row.tracks[tr.slug], row.status),
                        configLabel(row.tracks[tr.slug]), resultLabel(tr, row.tracks[tr.slug], locale === 'zh')
                      ].filter(Boolean).join(' · ')">
                      {{ fmtCell(row.tracks[tr.slug], row.status) }}
                      <span class="config-label version">
                        {{ resultLabel(tr, row.tracks[tr.slug], locale === 'zh') }}
                      </span>
                      <span v-if="configurationMatch(row.tracks[tr.slug])" class="config-label">
                        {{ configLabel(row.tracks[tr.slug]) }}
                      </span>
                      <span v-if="row.tracks[tr.slug].hub_handoff_status === 'pending_approval'"
                        class="dot pending" :title="t('arena.runs.handoffPending')" />
                      <span v-else-if="row.tracks[tr.slug].hub_handoff_status === 'submitted'"
                        class="dot" :title="t('arena.runs.handoffSubmitted')" />
                    </button>
                  </template>

                  <div class="cell-pop">
                    <div class="pop-head">
                      <span class="mono"><b>{{ tr.slug }}</b></span>
                      <span class="secondary">{{ row.tracks[tr.slug].status }}</span>
                    </div>
                    <div v-if="row.tracks[tr.slug].run_id" class="small">
                      Arena Run #{{ row.tracks[tr.slug].run_id }}
                      <template v-if="row.tracks[tr.slug].final_config_id">
                        · Config #{{ row.tracks[tr.slug].final_config_id }}
                      </template>
                    </div>
                    <div v-if="configurationMatch(row.tracks[tr.slug])" class="small">
                      {{ t('arena.leaderboard.configuration.' + configurationMatch(row.tracks[tr.slug])) }}
                    </div>
                    <div v-if="row.tracks[tr.slug].hub_entry_id" class="small">
                      Hub Entry #{{ row.tracks[tr.slug].hub_entry_id }}
                    </div>
                    <div v-if="(row.tracks[tr.slug].judged_objective ?? row.tracks[tr.slug].raw_objective) != null" class="small">
                      {{ row.tracks[tr.slug].judged_objective ?? row.tracks[tr.slug].raw_objective }}
                      <span class="muted">/ {{ locale === 'zh' ? '参考' : 'ref' }}
                        {{ row.tracks[tr.slug].reference_value ?? '—' }} {{ units.get(tr.slug) }}
                      </span>
                    </div>
                    <details class="small">
                      <summary>{{ resultLabel(tr, row.tracks[tr.slug], locale === 'zh') }}</summary>
                      <div>{{ locale === 'zh' ? '调优' : 'Tuning' }} ·
                        <code>{{ row.tracks[tr.slug].pinned_revision_id || '—' }}</code>
                      </div>
                      <div v-if="row.tracks[tr.slug].scoring_revision_id &&
                        row.tracks[tr.slug].scoring_revision_id !== row.tracks[tr.slug].pinned_revision_id">
                        {{ locale === 'zh' ? '计分' : 'Scoring' }} ·
                        <code>{{ row.tracks[tr.slug].scoring_revision_id }}</code>
                      </div>
                    </details>
                    <div v-if="row.tracks[tr.slug].floor_applied" class="small">
                      {{ locale === 'zh' ? '保底分' : 'Score floor' }} · 1×
                    </div>
                    <details v-if="row.tracks[tr.slug].judgement_history?.length" class="small">
                      <summary>{{ locale === 'zh' ? '历史判定' : 'Earlier judgements' }}</summary>
                      <div v-for="(item, i) in row.tracks[tr.slug].judgement_history" :key="i">
                        <span :title="item.revision_id">{{ revisionLabel(tr, item.revision_id, locale === 'zh') }}</span> · {{ item.objective ?? '—' }} · {{ item.score ?? '—' }}
                      </div>
                    </details>
                    <div v-if="row.tracks[tr.slug].gpu_hours != null" class="small muted mono">
                      {{ row.tracks[tr.slug].gpu_hours }} GPU·h
                      <template v-if="row.tracks[tr.slug].llm_cost_usd === null">
                        · {{ t('arena.leaderboard.unpriced') }}
                      </template>
                      <template v-else-if="row.tracks[tr.slug].llm_cost_usd != null">
                        · ${{ row.tracks[tr.slug].llm_cost_usd?.toFixed(6) }}
                      </template>
                    </div>
                    <div v-for="(reason, key) in row.tracks[tr.slug].failures" :key="key" class="bad small">
                      {{ key }} · {{ reason }}
                    </div>
                    <div v-if="row.tracks[tr.slug].error" class="small"
                      :class="row.tracks[tr.slug].status === 'scheduled' ? 'muted' : 'bad'">
                      {{ row.tracks[tr.slug].error }}
                    </div>
                    <div class="pop-actions">
                      <el-button
                        v-if="row.tracks[tr.slug].workspace_id && showWorkspaceLink(row.owner, auth.user)"
                        size="small"
                        type="primary"
                        plain
                        @click="openWorkspace(row.tracks[tr.slug].workspace_id)"
                      >
                        {{ t('arena.runs.openWorkspace') }}
                      </el-button>
                      <el-button
                        v-if="isAdmin && row.tracks[tr.slug].hub_handoff_status === 'pending_approval'"
                        size="small"
                        type="success"
                        plain
                        :disabled="contextBusy || acting != null || !!loadError"
                        @click="act(row.tracks[tr.slug], 'approveHandoff', row.agent, tr.slug)"
                      >
                        {{ t('arena.runs.approveHandoff') }}
                      </el-button>
                      <el-button
                        v-if="isAdmin && ['scheduled', 'running'].includes(row.tracks[tr.slug].status)"
                        size="small"
                        type="danger"
                        plain
                        :disabled="contextBusy || acting != null || !!loadError"
                        @click="act(row.tracks[tr.slug], 'cancel', row.agent, tr.slug)"
                      >
                        {{ t('arena.runs.cancel') }}
                      </el-button>
                      <el-button
                        v-if="isAdmin && row.status === 'active' && !['archived', 'closed'].includes(tournament.status)
                          && ['failed', 'cancelled', 'invalid'].includes(row.tracks[tr.slug].status)"
                        size="small"
                        :disabled="contextBusy || acting != null || !!loadError"
                        @click="act(row.tracks[tr.slug], 'retry', row.agent, tr.slug)"
                      >
                        {{ t('arena.runs.retry') }}
                      </el-button>
                    </div>
                  </div>
                </el-popover>
                <span v-else class="secondary">{{ fmtCell(row.tracks[tr.slug], row.status) }}</span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>
</template>

<style scoped>
.toolbar, .toolbar-right {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 12px;
}
.toolbar {
  justify-content: space-between;
  margin-bottom: 14px;
}
.sort { width: min(100%, 236px); }
.sort:lang(zh) { width: min(100%, 184px); }
.heat-legend {
  display: flex;
  align-items: center;
  gap: 7px;
  margin: 0 8px 0 auto;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  color: var(--autotune-muted);
}
.scale {
  width: clamp(52px, 7.5vw, 108px);
  height: 8px;
  border-radius: 2px;
}
.scale.loss { width: 48px; }
.board-card {
  background: var(--autotune-surface);
  border: 1px solid var(--autotune-border);
  border-radius: 8px;
  overflow: hidden;
}
.table-scroll { overflow-x: auto; }
.matrix {
  width: 100%;
  border-spacing: 0;
  font-variant-numeric: tabular-nums;
  color: var(--autotune-text);
  line-height: 1.5;
}
.matrix :is(th, td) {
  text-align: left;
  padding: 10px 12px;
  box-sizing: border-box;
}
.matrix thead th {
  background: var(--autotune-bg);
  color: var(--autotune-muted);
  font-size: 12px;
  font-weight: 600;
}
.matrix tbody :is(th, td) {
  border-top: 1px solid var(--autotune-border);
  background: var(--autotune-surface);
}
.matrix tbody tr:hover,
.matrix tbody tr:hover :is(th, td) { background-color: var(--autotune-bg); }
.matrix .col-rank {
  text-align: center;
  width: 80px;
  white-space: nowrap;
  color: var(--autotune-muted);
}
.medal {
  display: inline-grid;
  place-items: center;
  width: 25px;
  height: 25px;
  border-radius: 50%;
  font-size: 13px;
  font-weight: 650;
}
.place-1 { color: #885b0b; background: #fcecc4; box-shadow: inset 0 0 0 1px #ecd496; }
.place-2 { color: #536275; background: #e9eef4; box-shadow: inset 0 0 0 1px #ced7e2; }
.place-3 { color: #905231; background: #f6e3d6; box-shadow: inset 0 0 0 1px #e6c6ae; }
.col-agent {
  position: sticky;
  left: 0;
  z-index: 1;
  width: 185px;
  min-width: 155px;
  overflow-wrap: anywhere;
}
.identity, .col-metrics strong { font-weight: 600; }
.col-metrics strong { font-size: 15px; }
.secondary, .version, .weight {
  font-size: 12px;
  font-weight: 400;
  color: var(--autotune-muted);
}
.version { margin-left: 4px; }
.col-metrics {
  width: 222px;
  white-space: nowrap;
}
.efficiencies {
  display: flex;
  align-items: baseline;
  gap: 12px;
}
.efficiencies span:first-child { min-width: 92px; }
.matrix .col-track {
  min-width: 112px;
  text-align: center;
  overflow-wrap: anywhere;
}
.matrix tbody .col-track {
  border-top-color: var(--autotune-surface);
  box-shadow: inset 1px 0 var(--autotune-surface);
}
.weight { display: block; }
.result {
  position: relative;
  padding: 6px 3px;
  margin: 0;
  border: 0;
  background: transparent;
  font: inherit;
  font-variant-numeric: tabular-nums;
  color: inherit;
  cursor: pointer;
  white-space: nowrap;
}
.config-label {
  display: block;
  margin-top: 3px;
  font-size: 12px;
  font-weight: 400;
  line-height: 1.3;
}
.version { white-space: normal; max-width: 160px; }
.result.best { font-weight: 700; }
.result.state { color: var(--autotune-muted); }
.result.failed { color: var(--el-color-danger-dark-2); }
.result:hover, .result:focus-visible {
  text-decoration: underline;
  text-underline-offset: 3px;
}
.dot {
  position: absolute;
  left: calc(100% + 2px);
  top: calc(50% - 3px);
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--autotune-muted);
}
.pending { background: var(--el-color-warning-dark-2); }
@media (max-width: 720px) {
  .matrix :is(th, td) { padding: 9px 8px; }
  .col-agent { min-width: 120px; }
  .efficiencies { flex-direction: column; gap: 0; }
  .toolbar-right { margin-left: auto; }
  .heat-legend { order: 1; margin: 0; }
}
.cell-pop {
  overflow-wrap: anywhere;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.pop-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}
.pop-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 6px;
}
.small {
  font-size: 12px;
  line-height: 1.4;
}
.bad {
  color: var(--el-color-danger);
}
</style>
