<script setup lang="ts">
/** Unified live-editable Machine Pools panel shared by Workspaces, Tracks, and
 *  Tournaments. Adding/removing members is live and pain-free (in-flight runs
 *  keep their existing grants). */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import {
  api,
  type Machine,
  type MachinePool,
  type MachinePoolPreflight,
} from '../api/client'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'

const props = defineProps<{
  machines: Machine[]
  isAdmin: boolean
}>()

const { t } = useI18n()

const pools = ref<MachinePool[]>([])
const loading = ref(false)
const showCreate = ref(false)
const saving = ref(false)
const form = reactive({
  name: '',
  description: '',
  machines: [] as string[],
})

const addMemberTarget = reactive<Record<string, string>>({})
const memberBusy = reactive<Record<string, boolean>>({})

const preflightPoolName = ref('')
const preflightOpen = ref(false)
const preflightLoading = ref(false)
const preflightModelPath = ref('')
const preflightMinCards = ref(0)
const preflightResult = ref<MachinePoolPreflight | null>(null)

async function loadPools() {
  loading.value = true
  try {
    const { data } = await api.get<{ items: MachinePool[] }>('/v1/machine-pools')
    pools.value = data.items ?? []
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('resources.pools.loadFailed')))
  } finally {
    loading.value = false
  }
}

onMounted(loadPools)

const selectedGpuType = computed(() => {
  if (!form.machines.length) return ''
  const first = props.machines.find((m) => m.name === form.machines[0])
  return first?.gpu_type ?? ''
})

function candidateMachinesForPool(pool: MachinePool): Machine[] {
  const existing = new Set(pool.machines.map((m) => m.name))
  return props.machines.filter(
    (m) =>
      !existing.has(m.name) &&
      (!pool.gpu_type || m.gpu_type === pool.gpu_type),
  )
}

async function createPool() {
  saving.value = true
  try {
    await api.post('/v1/machine-pools', {
      name: form.name.trim(),
      description: form.description.trim(),
      machines: form.machines,
    })
    showCreate.value = false
    form.name = ''
    form.description = ''
    form.machines = []
    await loadPools()
    ElMessage.success(t('resources.pools.created'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('resources.pools.createFailed')))
  } finally {
    saving.value = false
  }
}

async function addMember(pool: MachinePool) {
  const machine = addMemberTarget[pool.name]
  if (!machine) return
  memberBusy[pool.name] = true
  try {
    await api.post(`/v1/machine-pools/${encodeURIComponent(pool.name)}/members`, {
      machines: [machine],
    })
    addMemberTarget[pool.name] = ''
    await loadPools()
    ElMessage.success(t('resources.pools.memberAdded'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('resources.pools.memberUpdateFailed')))
  } finally {
    memberBusy[pool.name] = false
  }
}

async function removeMember(pool: MachinePool, machineName: string) {
  memberBusy[pool.name] = true
  try {
    await api.delete(
      `/v1/machine-pools/${encodeURIComponent(pool.name)}/members/${encodeURIComponent(machineName)}`,
    )
    await loadPools()
    ElMessage.success(t('resources.pools.memberRemoved'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('resources.pools.memberUpdateFailed')))
  } finally {
    memberBusy[pool.name] = false
  }
}

async function deletePool(pool: MachinePool) {
  try {
    await ElMessageBox.confirm(
      t('resources.pools.deleteConfirm', { name: pool.name }),
      t('resources.pools.delete'),
      { type: 'warning', confirmButtonText: t('resources.pools.delete'), cancelButtonText: t('common.cancel') },
    )
  } catch {
    return
  }
  try {
    await api.delete(`/v1/machine-pools/${encodeURIComponent(pool.name)}`)
    await loadPools()
    ElMessage.success(t('resources.pools.deleted'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('resources.pools.deleteFailed')))
  }
}

function openPreflight(pool: MachinePool) {
  preflightPoolName.value = pool.name
  preflightResult.value = null
  preflightModelPath.value = ''
  preflightMinCards.value = 0
  preflightOpen.value = true
  runPreflight()
}

async function runPreflight() {
  if (!preflightPoolName.value) return
  preflightLoading.value = true
  try {
    const { data } = await api.post<MachinePoolPreflight>(
      `/v1/machine-pools/${encodeURIComponent(preflightPoolName.value)}/preflight`,
      {
        model_path: preflightModelPath.value.trim(),
        min_cards: preflightMinCards.value,
      },
    )
    preflightResult.value = data
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('resources.pools.preflightFailed')))
  } finally {
    preflightLoading.value = false
  }
}

defineExpose({ count: computed(() => pools.value.length), reload: loadPools })
</script>

<template>
  <div class="pools-panel">
    <div class="panel-head">
      <div>
        <h3 class="panel-title">{{ t('resources.pools.title') }}</h3>
        <p class="muted small">{{ t('resources.pools.about') }}</p>
      </div>
      <div class="actions">
        <el-button :loading="loading" @click="loadPools">{{ t('common.refresh') }}</el-button>
        <el-button v-if="isAdmin" type="primary" @click="showCreate = true">
          {{ t('resources.pools.create') }}
        </el-button>
      </div>
    </div>

    <el-empty v-if="!loading && !pools.length" :description="t('resources.pools.empty')" />

    <div v-else class="pool-grid">
      <el-card v-for="pool in pools" :key="pool.id" shadow="never" class="pool-card">
        <div class="pool-card-head">
          <div>
            <span class="pool-name">{{ pool.name }}</span>
            <el-tag size="small" type="info" class="ml">{{ pool.gpu_type || 'any' }}</el-tag>
            <el-tag size="small" class="ml">{{ pool.driver || 'default' }}</el-tag>
            <el-tag
              size="small"
              :type="pool.ready_count > 0 ? 'success' : 'warning'"
              class="ml"
            >
              {{ pool.ready_count }}/{{ pool.machine_count }} {{ t('resources.pools.ready') }}
            </el-tag>
          </div>
          <div class="actions">
            <el-button size="small" @click="openPreflight(pool)">
              {{ t('resources.pools.preflight') }}
            </el-button>
            <el-button v-if="isAdmin" size="small" type="danger" plain @click="deletePool(pool)">
              {{ t('resources.pools.delete') }}
            </el-button>
          </div>
        </div>
        <p v-if="pool.description" class="muted small">{{ pool.description }}</p>

        <div class="members">
          <el-tag
            v-for="m in pool.machines"
            :key="m.id"
            :type="m.ready ? 'success' : 'warning'"
            :closable="isAdmin"
            class="member-tag"
            @close="removeMember(pool, m.name)"
          >
            {{ m.name }} · {{ m.gpus_free }}/{{ m.gpu_count }} {{ m.gpu_type || 'CPU' }}
          </el-tag>
          <span v-if="!pool.machines.length" class="muted small">
            {{ t('resources.pools.noMembers') }}
          </span>
        </div>

        <div v-if="isAdmin" class="add-member-row">
          <el-select
            v-model="addMemberTarget[pool.name]"
            size="small"
            filterable
            clearable
            :placeholder="t('resources.pools.addMemberPlaceholder')"
            style="width: 240px"
          >
            <el-option
              v-for="m in candidateMachinesForPool(pool)"
              :key="m.id"
              :label="`${m.name} (${m.gpu_count}x ${m.gpu_type || 'CPU'})`"
              :value="m.name"
            />
          </el-select>
          <el-button
            size="small"
            type="primary"
            plain
            :loading="memberBusy[pool.name]"
            :disabled="!addMemberTarget[pool.name]"
            @click="addMember(pool)"
          >
            {{ t('resources.pools.addMember') }}
          </el-button>
        </div>
      </el-card>
    </div>

    <el-dialog v-model="showCreate" :title="t('resources.pools.create')" width="520px">
      <el-form label-position="top" @submit.prevent="createPool">
        <el-form-item :label="t('resources.pools.name')">
          <el-input v-model="form.name" class="mono" placeholder="arena-h100" />
        </el-form-item>
        <el-form-item :label="t('resources.pools.machines')">
          <el-select
            v-model="form.machines"
            multiple
            filterable
            style="width: 100%"
            :placeholder="t('resources.pools.selectMachines')"
          >
            <el-option
              v-for="m in machines"
              :key="m.id"
              :label="`${m.name} (${m.gpu_count}x ${m.gpu_type || 'CPU'})`"
              :value="m.name"
              :disabled="Boolean(selectedGpuType && m.gpu_type && m.gpu_type !== selectedGpuType)"
            />
          </el-select>
          <div class="muted small">{{ t('resources.pools.homogeneousHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('resources.pools.description')">
          <el-input v-model="form.description" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showCreate = false">{{ t('common.cancel') }}</el-button>
        <el-button
          type="primary"
          :loading="saving"
          :disabled="!form.name.trim() || !form.machines.length"
          @click="createPool"
        >
          {{ t('resources.pools.create') }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="preflightOpen"
      :title="`${t('resources.pools.preflight')} · ${preflightPoolName}`"
      width="680px"
    >
      <div class="preflight-bar">
        <el-input
          v-model="preflightModelPath"
          size="small"
          class="mono"
          :placeholder="t('resources.pools.modelPathPlaceholder')"
        />
        <el-input-number v-model="preflightMinCards" size="small" :min="0" :max="64" />
        <el-button size="small" type="primary" :loading="preflightLoading" @click="runPreflight">
          {{ t('resources.pools.runPreflight') }}
        </el-button>
      </div>
      <div v-if="preflightResult">
        <el-alert
          :type="preflightResult.ok ? 'success' : 'error'"
          :closable="false"
          class="mb"
          :title="
            preflightResult.homogeneous
              ? preflightResult.ok
                ? t('resources.pools.preflightOk')
                : t('resources.pools.preflightFailed')
              : preflightResult.homogeneity_error
          "
        />
        <el-table :data="preflightResult.machines" size="small">
          <el-table-column prop="machine" :label="t('resources.pools.machine')" width="150" />
          <el-table-column :label="t('resources.pools.status')" width="90">
            <template #default="{ row }">
              <el-tag size="small" :type="row.ok ? 'success' : 'danger'">
                {{ row.ok ? 'OK' : 'FAIL' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column :label="t('resources.pools.checks')">
            <template #default="{ row }">
              <div v-for="c in row.checks" :key="c.key" class="check-row">
                <el-tag
                  size="small"
                  :type="c.status === 'pass' ? 'success' : c.status === 'warn' ? 'warning' : 'danger'"
                >
                  {{ c.key }}
                </el-tag>
                <span class="small">{{ c.detail }}</span>
              </div>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </el-dialog>
  </div>
</template>

<style scoped>
.panel-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  margin-bottom: 16px;
  gap: 12px;
}
.panel-title {
  margin: 0 0 4px;
}
.actions {
  display: flex;
  gap: 8px;
}
.pool-grid {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.pool-card-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.pool-name {
  font-weight: 600;
  font-size: 15px;
}
.ml {
  margin-left: 6px;
}
.members {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 10px 0;
}
.member-tag {
  font-family: var(--el-font-family-monospace, monospace);
}
.add-member-row {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-top: 8px;
}
.preflight-bar {
  display: flex;
  gap: 8px;
  margin-bottom: 12px;
}
.check-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}
.mb {
  margin-bottom: 12px;
}
.small {
  font-size: 12px;
  line-height: 1.5;
}
</style>
