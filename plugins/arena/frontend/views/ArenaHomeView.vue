<script setup lang="ts">
import { ArrowRight, DataAnalysis, Plus, Refresh } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { apiErrorText, useAuthStore, useI18n, type LlmEndpoint } from '@/plugins/api'

import { arenaApi } from '../api'
import CreateTournamentDialog from '../components/CreateTournamentDialog.vue'
import type { AggregatorKind, ArenaPool, ArenaTournament, TournamentStatus } from '../types'

const { t } = useI18n()
const router = useRouter()
const auth = useAuthStore()
const isAdmin = computed(() => auth.user?.role === 'admin')

const loading = ref(false)
const tournaments = ref<ArenaTournament[]>([])
const pools = ref<ArenaPool[]>([])
const endpoints = ref<LlmEndpoint[]>([])
const showCreate = ref(false)
const preparing = ref(false)
const statuses: TournamentStatus[] = ['open', 'draft', 'paused', 'closed', 'archived']
const filter = ref<TournamentStatus | 'all'>('all')
const filtered = computed(() => tournaments.value.filter(
  (row) => filter.value === 'all' || row.status === filter.value,
))
const scoringLabel: Record<AggregatorKind, string> = {
  geometric_mean: 'arena.scoring.optGeoMean',
  weighted_mean: 'arena.scoring.optWeighted',
  points: 'arena.scoring.optPoints',
  pairwise_win_rate: 'arena.scoring.optPairwise',
}

async function load() {
  loading.value = true
  try {
    tournaments.value = await arenaApi.listTournaments()
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.home.loadFailed')))
  } finally {
    loading.value = false
  }
}

async function openCreate() {
  preparing.value = true
  try {
    const [availablePools, availableEndpoints] = await Promise.all([
      arenaApi.listPools(), arenaApi.listLlmEndpoints(),
    ])
    pools.value = availablePools
    endpoints.value = availableEndpoints
    showCreate.value = true
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.tournament.createFailed')))
  } finally {
    preparing.value = false
  }
}

function tournamentPath(row: ArenaTournament) {
  return `/arena/tournaments/${encodeURIComponent(row.slug)}`
}

onMounted(load)
</script>

<template>
  <section class="page">
    <header class="heading">
      <h1 class="page-title">{{ t('arena.home.title') }}
        <span v-if="!loading || tournaments.length">{{ filtered.length }}</span>
      </h1>
      <div class="actions">
        <el-select v-model="filter" :aria-label="t('arena.home.filter')" style="width: 145px">
          <el-option value="all" :label="t('arena.home.all')" />
          <el-option v-for="status in statuses" :key="status" :value="status" :label="t(`arena.status.${status}`)" />
        </el-select>
        <el-button :icon="Refresh" :loading="loading" :title="t('common.refresh')"
          :aria-label="t('common.refresh')" @click="load" />
        <el-button v-if="isAdmin" type="primary" :icon="Plus" :loading="preparing" @click="openCreate">
          {{ t('arena.tournament.create') }}
        </el-button>
      </div>
    </header>

    <el-skeleton v-if="loading && !tournaments.length" :rows="4" animated />
    <el-empty v-else-if="!filtered.length" :description="t(filter === 'all' ? 'arena.home.empty' : 'arena.home.noMatches')" />
    <div v-else class="tournament-grid">
      <RouterLink v-for="row in filtered" :key="row.id" :to="tournamentPath(row)" class="tournament">
        <div class="card-head">
          <h2>{{ row.name }}</h2>
          <span class="state" :class="row.status">{{ t(`arena.status.${row.status}`) }}</span>
        </div>
        <p class="description" :title="row.description">{{ row.description || row.slug }}</p>
        <dl>
          <div><dt>{{ t('arena.home.tracks') }}</dt><dd>{{ row.track_count }}</dd></div>
          <div><dt>{{ t('arena.home.agents') }}</dt><dd>{{ row.enrollment_count }}</dd></div>
          <div><dt>{{ t('arena.home.gpus') }}</dt><dd>{{ row.budget.max_gpus }}</dd></div>
          <div><dt>{{ t('arena.home.time') }}</dt><dd>{{ row.budget.wall_clock_hours }}</dd></div>
        </dl>
        <footer>
          <el-icon><DataAnalysis /></el-icon>
          {{ t(scoringLabel[row.scoring.aggregator]) }}
          <el-icon class="go"><ArrowRight /></el-icon>
        </footer>
      </RouterLink>
    </div>

    <CreateTournamentDialog v-if="isAdmin" v-model="showCreate" :pools="pools" :endpoints="endpoints"
      @created="(row) => router.push(tournamentPath(row))" />
  </section>
</template>

<style scoped>
.page {
  max-width: 1240px;
  padding: 22px clamp(12px, 2vw, 28px);
}
.heading, .actions, .card-head, footer {
  display: flex;
  align-items: center;
  gap: 10px;
}
.heading {
  justify-content: space-between;
  flex-wrap: wrap;
  margin-bottom: 20px;
}
.page-title {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 0;
}
.page-title span {
  font-size: 13px;
  font-weight: 500;
  color: #475569;
  padding: 2px 9px;
  border-radius: 12px;
  background: #eaf0f6;
}
.actions { flex-wrap: wrap; gap: 8px; }
.actions .el-button + .el-button { margin-left: 0; }
.tournament-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 340px), 1fr));
  gap: 16px;
}
.tournament {
  display: flex;
  flex-direction: column;
  color: inherit;
  background: var(--autotune-surface);
  text-decoration: none;
  padding: 20px 20px 0;
  border: 1px solid var(--autotune-border);
  border-radius: 10px;
  transition: border-color .15s, box-shadow .15s;
}
.tournament:hover, .tournament:focus-visible {
  border-color: #74b5ae;
  box-shadow: 0 4px 12px rgb(15 73 75 / 7%);
}
.card-head {
  justify-content: space-between;
  align-items: baseline;
}
h2 {
  font-size: 17px;
  line-height: 1.4;
  letter-spacing: -.015em;
  margin: 0;
  overflow-wrap: anywhere;
}
.state {
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--autotune-muted);
}
.state::before {
  content: '';
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
}
.open { color: var(--el-color-primary); }
.open::before { box-shadow: 0 0 0 3px #def7f1; }
.paused { color: #a3540b; }
.draft { color: #546891; }
.description {
  font-size: 13px;
  color: var(--autotune-muted);
  line-height: 1.55;
  margin: 8px 0 18px;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
}
dl {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  margin: auto 0 18px;
  font-variant-numeric: tabular-nums;
}
dl div { display: flex; flex-direction: column-reverse; gap: 2px; }
dt, footer { font-size: 12px; color: var(--autotune-muted); }
dd { margin: 0; font-size: 19px; font-weight: 600; }
footer {
  gap: 6px;
  border-top: 1px solid var(--autotune-border);
  padding: 13px 0;
}
footer .el-icon { font-size: 15px; }
.go { margin-left: auto; color: var(--el-color-primary); }
</style>
