<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../api/client'
import WorkspaceRevision from '../components/WorkspaceRevision.vue'
import { useI18n } from '../i18n'
import { workspacePlacement, type WorkspaceAllocation } from '../utils/workspace'
import { absoluteTime, exactTime } from '../utils/time'

interface WorkspaceItem {
  id: string
  name: string
  status: string
  outcome?: string | null
  allocation?: WorkspaceAllocation | null
  queue?: { position: number; reason: string } | null
  agent?: { kind?: string; hosting?: string; version?: string }
  target?: { id?: string; track_revision?: string; track?: { slug?: string } | string; name?: string }
  created_at?: string
}

const router = useRouter()
const { t } = useI18n()

const loading = ref(false)
const items = ref<WorkspaceItem[]>([])
const cursor = ref<string>()
const error = ref('')

async function load(more = false) {
  loading.value = true
  error.value = ''
  try {
    const { data } = await api.get('/v1/workspaces', { params: { cursor: more ? cursor.value : undefined } })
    items.value = more ? [...items.value, ...data.items] : data.items
    cursor.value = data.next_cursor
  } catch (err: any) {
    error.value = err?.response?.data?.error?.message || err?.message || String(err)
  } finally {
    loading.value = false
  }
}

function trackLabel(w: WorkspaceItem): string {
  const tr = w.target?.track
  if (typeof tr === 'string') return tr
  if (tr && typeof tr === 'object' && tr.slug) return tr.slug
  return w.target?.name || (w.target?.id ? 'Target #' + w.target.id : '—')
}

function statusType({ status, outcome }: WorkspaceItem): 'success' | 'warning' | 'danger' | 'info' {
  if (status === 'stopped' && outcome === 'completed') return 'success'
  if (status === 'stopped' && outcome === 'budget') return 'warning'
  if (status === 'stopped' && (outcome === 'missing_llm_usage' || outcome === 'unplaceable')) return 'danger'
  if (status === 'running') return 'success'
  if (status === 'ready' || status === 'waiting') return 'warning'
  if (status === 'failed') return 'danger'
  return 'info'
}

function openWorkspace(row: WorkspaceItem) {
  router.push(`/workspaces/${row.id}`)
}

onMounted(load)
</script>

<template>
  <div class="page">
    <div class="header">
      <h2>{{ t('workspaces.title') }}</h2>
      <div class="actions">
        <el-button type="primary" @click="router.push('/workspaces/new')">
          + {{ t('workspaces.newTitle') }}
        </el-button>
        <el-button :loading="loading" @click="load()">{{ t('workspaces.refresh') }}</el-button>
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="error" :closable="false" show-icon class="mb" />

    <el-table
      v-loading="loading"
      :data="items"
      row-key="id"
      style="width: 100%; cursor: pointer"
      @row-click="openWorkspace"
    >
      <el-table-column prop="id" label="ID" width="80" />
      <el-table-column prop="name" :label="t('workspaces.name')" min-width="220" />
      <el-table-column :label="t('workspaces.status')" width="130">
        <template #default="{ row }">
          <el-tag :type="statusType(row)" size="small">{{ row.status }}</el-tag>
          <div v-if="row.outcome && row.outcome !== row.status" class="outcome">{{ row.outcome }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t('workspaces.allocation')" min-width="170">
        <template #default="{ row }">
          <template v-if="row.allocation?.status === 'held'">
            <div v-for="item in workspacePlacement(row.allocation).assigned" :key="item.node">
              {{ item.node }} · {{ item.count ? item.count + ' GPU' : 'CPU' }}
            </div>
          </template>
          <template v-else-if="row.allocation?.status === 'waiting'">
            {{ row.queue?.position ? t('workspaces.queue') + ' ' + row.queue.position : t('workspaces.allocating') }}
          </template>
          <span v-else-if="row.allocation?.status === 'released'">{{ t('workspaces.released') }}</span>
          <span v-else>—</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('workspaces.agent')" width="200">
        <template #default="{ row }">
          <span>{{ [row.agent?.kind, row.agent?.version].filter(Boolean).join('@') || '—' }}</span>
          <el-tag v-if="row.agent?.hosting" size="small" type="info" style="margin-left: 6px">
            {{ row.agent.hosting }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('workspaces.target')" min-width="180">
        <template #default="{ row }">
          {{ trackLabel(row) }}
          <WorkspaceRevision v-if="row.target?.track || row.target?.track_revision" :target="row.target" />
        </template>
      </el-table-column>
      <el-table-column :label="t('workspaces.created')" width="180">
        <template #default="{ row }">
          <span :title="exactTime(row.created_at)">{{ absoluteTime(row.created_at) }}</span>
        </template>
      </el-table-column>
    </el-table>
    <el-button v-if="cursor" :loading="loading" @click="load(true)">{{ t('workspaces.loadMore') }}</el-button>
  </div>
</template>

<style scoped>
.page {
  padding: 20px 24px;
}
.header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 16px;
}
.header h2 {
  margin: 0;
}
.actions {
  display: flex;
  gap: 8px;
}
.mb {
  margin-bottom: 12px;
}
.outcome { font-size: 12px; overflow-wrap: anywhere; }
</style>
