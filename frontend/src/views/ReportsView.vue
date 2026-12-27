<script setup lang="ts">
/** Saved reports. Plugins may add actions to the header (`reports.actions`)
 *  and a section above the list (`reports.sections`), e.g. to write reports
 *  from here; both get `reload` to refresh the list. */
import { onMounted, ref } from 'vue'
import { api, type AgentReport } from '../api/client'
import InfoHint from '../components/InfoHint.vue'
import PluginSlot from '../components/PluginSlot.vue'
import { useI18n } from '../i18n'
import { useFirstLoad } from '../utils/load'
import { useRowLink } from '../utils/nav'
import { exactTime, relativeTime } from '../utils/time'

const { t } = useI18n()
const reportRows = useRowLink((row: AgentReport) => `/reports/${row.id}`)
const reports = ref<AgentReport[]>([])

async function load() {
  reports.value = (await api.get('/agent/v1/reports')).data
}
const first = useFirstLoad(load)
function retry() {
  if (first.loading) return
  first.loading = true
  void first.run()
}

onMounted(first.run)
</script>

<template>
  <div class="page">
    <div class="header-row">
      <div>
        <h1 class="page-title">{{ t('reports.title') }}
          <InfoHint :width="380">{{ t('reports.how') }}</InfoHint>
        </h1>
        <span class="muted">{{ t('reports.subtitle') }}</span>
      </div>
      <div class="actions"><PluginSlot name="reports.actions" :props="{ reload: first.run }" /></div>
    </div>
    <PluginSlot name="reports.sections" :props="{ reload: first.run }" />

    <el-alert v-if="first.error" type="error" :title="first.error" :closable="false" show-icon>
      <el-button link type="primary" :loading="first.loading" @click="retry">{{ t('common.retry') }}</el-button>
    </el-alert>
    <el-table v-if="!first.error || reports.length" :data="reports"
      v-loading="first.loading" :empty-text="first.emptyText(t('reports.empty'))"
      v-bind="reportRows" class="clickable">
      <el-table-column :label="t('reports.title')" min-width="280">
        <template #default="{ row }">
          <router-link :to="`/reports/${row.id}`">{{ row.title }}</router-link>
          <el-tag v-if="!row.comparable" size="small" type="warning" class="tag"
            :title="t('reports.notComparableHint')">
            {{ t('reports.notComparable') }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('reports.campaign')" min-width="140">
        <template #default="{ row }">
          <span v-if="row.campaign_id">#{{ row.campaign_id }}</span>
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column v-if="reports.some((r) => r.group)" :label="t('reports.group')"
        min-width="140">
        <template #default="{ row }">
          <template v-if="row.group">
            <router-link v-if="row.group.page_path" :to="row.group.page_path">
              {{ row.group.name || row.group.slug }}
            </router-link>
            <span v-else>{{ row.group.name || row.group.slug }}</span>
          </template>
          <span v-else class="muted">—</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('reports.baseline')" width="130">
        <template #default="{ row }"><span class="mono">run {{ row.baseline_run_id }}</span></template>
      </el-table-column>
      <el-table-column :label="t('reports.attempts')" min-width="160">
        <template #default="{ row }">
          <span class="mono">{{ row.attempt_run_ids.map((id: number) => `run ${id}`).join(', ') }}</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('reports.by')" width="140">
        <template #default="{ row }">{{ row.created_by_name || '—' }}</template>
      </el-table-column>
      <el-table-column :label="t('reports.when')" width="140">
        <template #default="{ row }">
          <span :title="exactTime(row.created_at)">{{ relativeTime(row.created_at) }}</span>
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>

<style scoped>
.header-row {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 24px;
  margin-bottom: 12px;
}
.clickable :deep(.el-table__row) { cursor: pointer; }
.tag { margin-left: 8px; }
.actions { display: flex; gap: 8px; }
</style>
