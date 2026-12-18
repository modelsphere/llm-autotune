<script setup lang="ts">
/** Self-service TuningAgent Registry with owner attribution, hosted/external
 *  mode badges, and Option B 0-GPU contract smoke-check history drawer. */
import { ElMessage } from 'element-plus'
import { onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { apiErrorText, BackLink, useI18n } from '@/plugins/api'

import { arenaApi } from '../api'
import RegisterAgentDialog from '../components/RegisterAgentDialog.vue'
import type { RegisteredAgent, SmokeCheckHistory } from '../types'

const { t } = useI18n()
const router = useRouter()

const loading = ref(false)
const agents = ref<RegisteredAgent[]>([])
const verifiedMap = reactive<Record<string, boolean | null>>({})
const showRegister = ref(false)

const checksOpen = ref(false)
const checksBusy = ref(false)
const checksHistory = ref<SmokeCheckHistory | null>(null)
const selectedAgent = ref<RegisteredAgent | null>(null)
const triggerBusy = reactive<Record<string, boolean>>({})

function agentKey(a: RegisteredAgent): string {
  return `${a.kind}@${a.version}`
}

async function load() {
  loading.value = true
  try {
    agents.value = await arenaApi.listAgents()
    await Promise.all(
      agents.value.map(async (a) => {
        const key = agentKey(a)
        try {
          const hist = await arenaApi.getSmokeChecks(a.kind, a.version)
          verifiedMap[key] = hist.verified
        } catch {
          verifiedMap[key] = null
        }
      }),
    )
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.loadFailed')))
  } finally {
    loading.value = false
  }
}

onMounted(load)

async function triggerCheck(a: RegisteredAgent) {
  const key = agentKey(a)
  triggerBusy[key] = true
  try {
    await arenaApi.triggerSmokeCheck(a.kind, a.version)
    ElMessage.success(t('arena.agents.checkTriggered'))
    await openChecks(a)
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.checkFailed')))
  } finally {
    triggerBusy[key] = false
  }
}

async function openChecks(a: RegisteredAgent) {
  selectedAgent.value = a
  checksOpen.value = true
  checksBusy.value = true
  try {
    checksHistory.value = await arenaApi.getSmokeChecks(a.kind, a.version)
    verifiedMap[agentKey(a)] = checksHistory.value.verified
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.checkFailed')))
  } finally {
    checksBusy.value = false
  }
}
</script>

<template>
  <div class="page">
    <BackLink to="/arena" :label="t('arena.home.title')" />

    <div class="header">
      <div>
        <h1 class="page-title">{{ t('arena.agents.title') }}</h1>
        <p class="muted small">{{ t('arena.agents.subtitle') }}</p>
      </div>
      <div class="actions">
        <el-button :loading="loading" @click="load">{{ t('common.refresh') }}</el-button>
        <el-button type="primary" @click="showRegister = true">
          {{ t('arena.agents.register') }}
        </el-button>
      </div>
    </div>

    <el-table v-loading="loading" :data="agents" :empty-text="t('arena.agents.empty')">
      <el-table-column :label="t('arena.agents.agent')" min-width="200">
        <template #default="{ row }">
          <div class="mono"><b>{{ row.kind }}@{{ row.version }}</b></div>
          <div v-if="row.description" class="muted small">{{ row.description }}</div>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.agents.hosting')" width="120">
        <template #default="{ row }">
          <el-tag size="small" :type="row.hosting === 'hosted' ? 'primary' : 'warning'">
            {{ row.hosting }}
          </el-tag>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.agents.owner')" width="130">
        <template #default="{ row }">{{ row.owner || 'platform' }}</template>
      </el-table-column>

      <el-table-column :label="t('arena.agents.image')" min-width="220">
        <template #default="{ row }">
          <span class="mono small">{{ row.image || '— (external pull)' }}</span>
        </template>
      </el-table-column>

      <el-table-column :label="t('arena.agents.verified')" width="130">
        <template #default="{ row }">
          <el-tag
            v-if="verifiedMap[agentKey(row)] === true"
            size="small"
            type="success"
          >
            {{ t('arena.agents.passed') }}
          </el-tag>
          <el-tag v-else size="small" type="info" effect="plain">
            {{ t('arena.agents.unverified') }}
          </el-tag>
        </template>
      </el-table-column>

      <el-table-column width="230" align="right">
        <template #default="{ row }">
          <el-button size="small" @click="openChecks(row)">
            {{ t('arena.agents.checks') }}
          </el-button>
          <el-button
            size="small"
            type="primary"
            plain
            :loading="triggerBusy[agentKey(row)]"
            @click="triggerCheck(row)"
          >
            {{ t('arena.agents.runCheck') }}
          </el-button>
        </template>
      </el-table-column>
    </el-table>

    <RegisterAgentDialog v-model="showRegister" @registered="load" />

    <el-drawer
      v-model="checksOpen"
      :title="selectedAgent ? `${selectedAgent.kind}@${selectedAgent.version} · ${t('arena.agents.checks')}` : ''"
      size="520px"
    >
      <el-skeleton v-if="checksBusy && !checksHistory" :rows="4" animated />
      <template v-else-if="checksHistory">
        <div class="drawer-top">
          <el-tag :type="checksHistory.verified ? 'success' : 'warning'">
            {{ checksHistory.verified ? t('arena.agents.passed') : t('arena.agents.unverified') }}
          </el-tag>
          <el-button
            v-if="selectedAgent"
            size="small"
            type="primary"
            :loading="triggerBusy[agentKey(selectedAgent)]"
            @click="triggerCheck(selectedAgent)"
          >
            {{ t('arena.agents.runCheck') }}
          </el-button>
        </div>

        <el-empty v-if="!checksHistory.items.length" :description="t('arena.agents.noChecks')" />

        <div v-else class="check-list">
          <el-card v-for="item in checksHistory.items" :key="item.id" shadow="never" class="check-card">
            <div class="check-card-head">
              <div>
                <el-tag
                  size="small"
                  :type="item.status === 'passed' ? 'success' : item.status === 'failed' ? 'danger' : 'warning'"
                >
                  {{ item.status }}
                </el-tag>
                <span class="muted small ml">#{{ item.id }}</span>
              </div>
              <el-button
                v-if="item.workspace_id"
                link
                type="primary"
                size="small"
                @click="router.push(`/workspaces/${item.workspace_id}`)"
              >
                Workspace #{{ item.workspace_id }}
              </el-button>
            </div>
            <p v-if="item.error" class="bad small">{{ item.error }}</p>
            <div v-for="step in item.checks" :key="step.name" class="step-row">
              <el-tag size="small" :type="step.ok ? 'success' : 'danger'">{{ step.name }}</el-tag>
              <span class="small">{{ step.detail }}</span>
            </div>
          </el-card>
        </div>
      </template>
    </el-drawer>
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
  margin: 10px 0 16px;
}
.page-title {
  margin: 0 0 4px;
}
.actions {
  display: flex;
  gap: 8px;
}
.drawer-top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 14px;
}
.check-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.check-card-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}
.step-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}
.ml {
  margin-left: 6px;
}
.bad {
  color: var(--el-color-danger);
}
.small {
  font-size: 12px;
  line-height: 1.5;
}
</style>
