<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { api } from '../api/client'
import { useI18n } from '../i18n'

interface WorkspaceItem {
  id: string
  name: string
  status: string
  agent?: { kind?: string; hosting?: string; version?: string }
  target?: { track?: { slug?: string } | string; name?: string }
  created_at?: string
}

const router = useRouter()
const { t } = useI18n()

const loading = ref(false)
const items = ref<WorkspaceItem[]>([])
const error = ref('')

async function load() {
  loading.value = true
  error.value = ''
  try {
    const { data } = await api.get('/v1/workspaces')
    items.value = Array.isArray(data?.items) ? data.items : []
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
  return w.target?.name || '—'
}

function statusType(status: string): 'success' | 'warning' | 'danger' | 'info' {
  if (status === 'running') return 'success'
  if (status === 'ready' || status === 'queued' || status === 'provisioning') return 'warning'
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
        <el-button :loading="loading" @click="load">{{ t('workspaces.refresh') }}</el-button>
      </div>
    </div>

    <el-alert v-if="error" :title="error" type="error" show-icon class="mb" />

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
          <el-tag :type="statusType(row.status)" size="small">{{ row.status }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('workspaces.agent')" width="200">
        <template #default="{ row }">
          <span>{{ row.agent?.kind || '—' }}</span>
          <el-tag v-if="row.agent?.hosting" size="small" type="info" style="margin-left: 6px">
            {{ row.agent.hosting }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('workspaces.target')" min-width="180">
        <template #default="{ row }">{{ trackLabel(row) }}</template>
      </el-table-column>
      <el-table-column :label="t('workspaces.created')" width="180">
        <template #default="{ row }">
          {{ row.created_at ? row.created_at.slice(0, 19).replace('T', ' ') : '—' }}
        </template>
      </el-table-column>
    </el-table>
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
</style>
