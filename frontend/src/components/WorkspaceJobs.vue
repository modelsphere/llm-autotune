<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from '../i18n'
import { absoluteTime, duration, exactTime } from '../utils/time'
import { gateStart, jobStatusKey, type WorkspaceJob } from '../utils/workspace'
import RunDrawer from './RunDrawer.vue'

const props = defineProps<{ jobs: WorkspaceJob[]; loading: boolean; error: string }>()
const focus = defineModel<string>('focus', { required: true })
const { t } = useI18n()
const page = ref(1)
const pageSize = 25
const drawerOpen = ref(false)
const runId = ref<number | null>(null)
const rows = computed(() => focus.value
  ? props.jobs.filter(job => job.id === focus.value)
  : props.jobs.slice((page.value - 1) * pageSize, page.value * pageSize))
watch(focus, () => { page.value = 1 })

function status(job: WorkspaceJob) {
  const key = 'workspaces.jobStatus.' + jobStatusKey(job)
  const label = t(key)
  return label === key ? job.status : label
}

function openRun(id: string) {
  runId.value = Number(id)
  drawerOpen.value = true
}
</script>

<template>
  <el-tag v-if="focus" closable class="focus" @close="focus = ''">Job #{{ focus }}</el-tag>
  <el-table v-if="!error || rows.length" :data="rows" row-key="id" v-loading="loading && !rows.length"
    :empty-text="loading ? t('common.loading') : t(focus ? 'workspaces.noJob' : 'workspaces.noJobs')">
    <el-table-column label="Job" width="105">
      <template #default="{ row }">
        #{{ row.id }}
        <el-tag v-if="row.final" size="small" type="primary">{{ t('workspaces.finalCheck') }}</el-tag>
      </template>
    </el-table-column>
    <el-table-column label="Config" width="105">
      <template #default="{ row }">#{{ row.config.id }}</template>
    </el-table-column>
    <el-table-column prop="dataset" :label="t('workspaces.jobDataset')" min-width="120" />
    <el-table-column :label="t('common.status')" min-width="250">
      <template #default="{ row }">
        <strong :class="{ failed: row.status === 'failed' }">{{ status(row) }}</strong>
        <span v-if="gateStart(row)" :title="exactTime(gateStart(row))">
          · {{ duration(gateStart(row), new Date().toISOString()) }}
        </span>
        <div v-if="row.status === 'gating'" class="muted">{{ t('runs.gateHint') }}</div>
        <template v-if="row.failure">
          <span v-if="row.status === 'failed' && ['config', 'infra'].includes(row.failure.class)">
            · {{ t('workspaces.jobFailure.' + row.failure.class) }}
          </span>
          <span v-if="row.failure.reason && row.failure.reason !== row.status">
            · {{ row.failure.reason }}
          </span>
          <pre v-if="row.failure.message" class="failure">{{ row.failure.message }}</pre>
        </template>
      </template>
    </el-table-column>
    <el-table-column :label="t('workspaces.jobRuns')" min-width="145">
      <template #default="{ row }">
        <span v-if="!row.runs?.length">—</span>
        <el-button v-for="id in row.runs" :key="id" link type="primary" @click="openRun(id)">
          Run #{{ id }}
        </el-button>
      </template>
    </el-table-column>
    <el-table-column :label="t('common.created')" width="165">
      <template #default="{ row }">
        <span :title="exactTime(row.created_at)">{{ absoluteTime(row.created_at) }}</span>
      </template>
    </el-table-column>
  </el-table>
  <el-pagination v-if="!focus && jobs.length > pageSize" v-model:current-page="page"
    :page-size="pageSize" :total="jobs.length" layout="total, prev, pager, next" class="pager" />
  <RunDrawer v-model="drawerOpen" :run-id="runId" />
</template>

<style scoped>
.focus { margin-bottom: 10px; }
.failed { color: var(--el-color-danger); }
.failure {
  margin: 4px 0 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  max-height: 10em;
  overflow: auto;
  font-size: 12px;
}
.pager { margin-top: 12px; justify-content: flex-end; }
</style>
