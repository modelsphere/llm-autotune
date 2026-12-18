<script setup lang="ts">
/** Arena landing page: Tournaments directory with status filters, budget &
 *  scoring badges, admin Create Tournament action, and quick link to the
 *  TuningAgent Registry & 0-GPU Smoke Checks. */
import { ElMessage } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  apiErrorText,
  useAuthStore,
  useI18n,
  type LlmEndpoint,
  type MachinePool,
} from '@/plugins/api'

import { arenaApi } from '../api'
import CreateTournamentDialog from '../components/CreateTournamentDialog.vue'
import type { ArenaTournament } from '../types'

const { t } = useI18n()
const router = useRouter()
const auth = useAuthStore()
const isAdmin = computed(() => auth.user?.role === 'admin')

const loading = ref(false)
const statusFilter = ref('')
const tournaments = ref<ArenaTournament[]>([])
const pools = ref<MachinePool[]>([])
const endpoints = ref<LlmEndpoint[]>([])
const showCreate = ref(false)

async function load() {
  loading.value = true
  try {
    const [list, p, e] = await Promise.all([
      arenaApi.listTournaments(statusFilter.value || undefined),
      arenaApi.listPools().catch(() => [] as MachinePool[]),
      isAdmin.value ? arenaApi.listLlmEndpoints().catch(() => [] as LlmEndpoint[]) : Promise.resolve([]),
    ])
    tournaments.value = list
    pools.value = p
    endpoints.value = e
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.home.loadFailed')))
  } finally {
    loading.value = false
  }
}

onMounted(load)
watch(statusFilter, load)

function statusTagType(status: string): 'success' | 'warning' | 'info' | 'danger' {
  if (status === 'open') return 'success'
  if (status === 'paused') return 'warning'
  if (status === 'closed' || status === 'archived') return 'info'
  return 'info'
}

function onCreated(tRow: ArenaTournament) {
  router.push(`/arena/tournaments/${encodeURIComponent(tRow.slug)}`)
}
</script>

<template>
  <div class="page">
    <div class="header">
      <div>
        <h1 class="page-title">{{ t('arena.home.title') }}</h1>
        <p class="muted small">{{ t('arena.home.subtitle') }}</p>
      </div>
      <div class="actions">
        <el-button @click="router.push('/arena/agents')">
          {{ t('arena.agents.registryButton') }}
        </el-button>
        <el-button v-if="isAdmin" type="primary" @click="showCreate = true">
          {{ t('arena.tournament.create') }}
        </el-button>
      </div>
    </div>

    <div class="toolbar">
      <el-radio-group v-model="statusFilter" size="small">
        <el-radio-button value="">{{ t('arena.home.all') }}</el-radio-button>
        <el-radio-button value="open">open</el-radio-button>
        <el-radio-button value="draft">draft</el-radio-button>
        <el-radio-button value="paused">paused</el-radio-button>
        <el-radio-button value="closed">closed</el-radio-button>
        <el-radio-button value="archived">archived</el-radio-button>
      </el-radio-group>
      <el-button size="small" :loading="loading" @click="load">{{ t('common.refresh') }}</el-button>
    </div>

    <el-skeleton v-if="loading && !tournaments.length" :rows="4" animated />
    <el-empty v-else-if="!tournaments.length" :description="t('arena.home.empty')" />

    <div v-else class="card-grid">
      <el-card
        v-for="row in tournaments"
        :key="row.id"
        shadow="hover"
        class="tournament-card"
        @click="router.push(`/arena/tournaments/${encodeURIComponent(row.slug)}`)"
      >
        <div class="card-top">
          <div>
            <div class="card-title">{{ row.name }}</div>
            <div class="mono muted small">{{ row.slug }}</div>
          </div>
          <el-tag :type="statusTagType(row.status)" size="small">{{ row.status }}</el-tag>
        </div>
        <p v-if="row.description" class="muted small desc">{{ row.description }}</p>

        <div class="meta-row">
          <el-tag size="small" effect="plain">
            {{ row.track_count }} {{ t('arena.home.tracks') }}
          </el-tag>
          <el-tag size="small" effect="plain">
            {{ row.enrollment_count }} {{ t('arena.home.agents') }}
          </el-tag>
          <el-tag size="small" type="info" effect="plain">
            {{ row.budget.max_gpus }} GPU · {{ row.budget.wall_clock_hours }}h
          </el-tag>
          <el-tag size="small" type="info" effect="plain">
            {{ row.scoring.aggregator }}
          </el-tag>
        </div>
      </el-card>
    </div>

    <CreateTournamentDialog
      v-model="showCreate"
      :pools="pools"
      :endpoints="endpoints"
      @created="onCreated"
    />
  </div>
</template>

<style scoped>
.page {
  padding: 20px 28px;
  max-width: 1240px;
}
.header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 16px;
}
.page-title {
  margin: 0 0 4px;
}
.actions {
  display: flex;
  gap: 8px;
}
.toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 16px;
}
.card-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
  gap: 14px;
}
.tournament-card {
  cursor: pointer;
}
.card-top {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 8px;
}
.card-title {
  font-weight: 600;
  font-size: 16px;
}
.desc {
  margin: 8px 0;
}
.meta-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}
.small {
  font-size: 12px;
  line-height: 1.5;
}
</style>
