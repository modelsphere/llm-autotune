<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { api, type Cluster, type Machine, type ResourcePool, type PoolPreflight } from '../api/client'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { absoluteTime } from '../utils/time'
import { capacityProbeTarget, preflightCapacityHint } from '../utils/capacityHints'

const props = defineProps<{
  pools: ResourcePool[]
  clusters: Cluster[]
  isAdmin: boolean
  unavailable: boolean
  probingId: number | null
}>()
const emit = defineEmits<{ changed: [], probeCapacity: [machine: Machine] }>()
const { t } = useI18n()
const showing = ref(false)
const busy = ref(false)
const editing = ref<ResourcePool | null>(null)
const empty = () => ({
  name: '', description: '', gpu_type: '', cluster_id: undefined as number | undefined,
  gang_mode: 'dynamic' as ResourcePool['gang_mode'], gang_groups: [] as ResourcePool['gang_groups'],
})
const form = ref(empty())
const valid = computed(() => form.value.name.trim() && form.value.cluster_id &&
  form.value.gpu_type.trim() && form.value.gang_groups.every((g) => g.name.trim() && g.nodes.length >= 2))

function edit(pool: ResourcePool | null) {
  editing.value = pool
  form.value = pool ? {
    name: pool.name, description: pool.description, cluster_id: pool.cluster_id, gpu_type: pool.gpu_type,
    gang_mode: pool.gang_mode, gang_groups: pool.gang_groups.map((g) => ({ name: g.name, nodes: [...g.nodes] })),
  } : { ...empty(), cluster_id: props.clusters[0]?.id }
  showing.value = true
}

async function save() {
  if (!props.isAdmin || !valid.value || busy.value) return
  busy.value = true
  try {
    if (editing.value) {
      const { description, gang_mode, gang_groups } = form.value
      await api.patch(`/v1/pools/${editing.value.id}`, { description, gang_mode, gang_groups })
    } else await api.post('/v1/pools', form.value)
    showing.value = false
    emit('changed')
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('resources.err.save')))
  } finally { busy.value = false }
}

async function remove(pool: ResourcePool) {
  try {
    await ElMessageBox.confirm(t('resources.pools.deleteConfirm', { name: pool.name }), { type: 'warning' })
  } catch { return }
  try {
    await api.delete(`/v1/pools/${pool.id}`)
    emit('changed')
  } catch (error) { ElMessage.error(apiErrorText(error, t('resources.pools.deleteFailed'))) }
}

const probeId = ref<string | null>(null)
const probe = computed(() => props.pools.find(pool => pool.id === probeId.value))
const path = ref('')
const cards = ref(0)
const result = ref<PoolPreflight | null>(null)
const checking = ref(false)
const rerunRequired = ref(false)
watch(probeId, () => { rerunRequired.value = false })
const checkError = ref('')
let revision = 0

// An unchanged poll replaces the pool object too. Only invalidate checks
// when the pool contents or the user-supplied requirements change.
watch([() => JSON.stringify(probe.value), path, cards, () => props.unavailable], () => {
  revision++
  checkError.value = probe.value && (checking.value || result.value) ? t('resources.pools.changed') : ''
  checking.value = false
  result.value = null
}, { flush: 'sync' })

function reread(row: PoolPreflight['nodes'][number]) {
  if (!props.isAdmin || props.unavailable || props.probingId != null || !result.value?.nodes.includes(row)) return
  const target = capacityProbeTarget(probe.value, row)
  if (!target) return
  // Invalidate immediately, including when the probe fails or inventory
  // reloads with an identical snapshot. Never repeat a weights check here.
  result.value = null
  rerunRequired.value = true
  emit('probeCapacity', target)
}

async function preflight() {
  const pool = probe.value
  if (!pool || props.unavailable || props.probingId != null || checking.value) return
  const id = ++revision
  rerunRequired.value = false
  result.value = null
  checkError.value = ''
  checking.value = true
  try {
    const { data } = await api.post<PoolPreflight>(`/v1/pools/${pool.id}/preflight`, {
      model_path: path.value.trim(), min_cards: cards.value,
    })
    if (id === revision) result.value = data
  } catch (error) {
    if (id === revision) checkError.value = apiErrorText(error, t('resources.pools.preflightFailed'))
  } finally {
    if (id === revision) checking.value = false
  }
}
</script>

<template>
  <div class="pool-row">
    <span class="muted">{{ t('resources.pools.about') }}</span>
    <el-button v-if="isAdmin" type="primary" :disabled="!clusters.length" @click="edit(null)">
      {{ t('resources.pools.create') }}
    </el-button>
  </div>
  <el-empty v-if="!unavailable && !pools.length" :description="t(clusters.length || !isAdmin ? 'resources.pools.empty' : 'resources.noClusters')" />
  <el-card v-for="pool in pools" :key="pool.id" shadow="never" class="pool">
    <div class="pool-row">
      <div>
        <b>{{ pool.name }}</b>
        <span class="muted"> · {{ pool.cluster_name }} · {{ pool.gpu_type }} · {{ pool.driver }}</span>
      </div>
      <div>
        <el-button size="small" :disabled="unavailable" @click="probeId = pool.id; path = ''; cards = 0">
          {{ t('resources.preflight') }}
        </el-button>
        <template v-if="isAdmin">
          <el-button size="small" @click="edit(pool)">{{ t('resources.edit') }}</el-button>
          <el-button size="small" text type="danger" :disabled="!!pool.nodes.length" @click="remove(pool)">
            {{ t('resources.pools.delete') }}
          </el-button>
        </template>
      </div>
    </div>
    <p v-if="pool.description">{{ pool.description }}</p>
    <div class="members">
      {{ t('resources.pools.ready') }} {{ pool.ready_count }}/{{ pool.nodes.length }}
      <el-tag v-for="node in pool.nodes" :key="node.id" :type="node.ready ? 'success' : 'info'">
        {{ node.name }} · {{ node.gpu_count }} × {{ node.gpu_type }}
      </el-tag>
    </div>
    <p v-for="group in pool.gang_groups" :key="group.name">{{ group.name }} · {{ group.nodes.join(' → ') }}</p>
  </el-card>
  <el-dialog v-model="showing" :title="editing ? editing.name : t('resources.pools.create')" width="min(94vw, 540px)">
    <el-form label-position="top" @submit.prevent="save">
      <el-form-item :label="t('resources.cluster')" required>
        <el-select v-model="form.cluster_id" :disabled="!!editing">
          <el-option v-for="c in clusters" :key="c.id" :value="c.id" :label="c.name" />
        </el-select>
      </el-form-item>
      <el-form-item :label="t('resources.pools.name')" required><el-input v-model="form.name" :disabled="!!editing" /></el-form-item>
      <el-form-item :label="t('resources.gpuType')" required><el-input v-model="form.gpu_type" :disabled="!!editing" placeholder="H100" /></el-form-item>
      <el-form-item :label="t('resources.pools.description')"><el-input v-model="form.description" /></el-form-item>
      <template v-if="editing">
        <el-form-item :label="t('resources.nodeGroups')">
          <el-radio-group v-model="form.gang_mode">
            <el-radio-button value="dynamic">{{ t('resources.pools.dynamic') }}</el-radio-button>
            <el-radio-button value="explicit">{{ t('resources.pools.explicit') }}</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <div v-for="(g, i) in form.gang_groups" :key="i" class="members">
          <el-input v-model="g.name" :placeholder="t('common.name')" style="width: 30%" />
          <el-select v-model="g.nodes" multiple style="flex: 1">
            <el-option v-for="n in editing.nodes" :key="n.id" :label="n.name" :value="n.name" />
          </el-select>
          <el-button text type="danger" @click="form.gang_groups.splice(i, 1)">{{ t('resources.remove') }}</el-button>
        </div>
        <el-button :disabled="editing.nodes.length < 2" @click="form.gang_groups.push({name: '', nodes: []})">
          {{ t('resources.groupMachines') }}
        </el-button>
      </template>
    </el-form>
    <template #footer>
      <el-button @click="showing = false">{{ t('common.cancel') }}</el-button>
      <el-button type="primary" :disabled="!isAdmin || !valid" :loading="busy" @click="save">{{ t('common.save') }}</el-button>
    </template>
  </el-dialog>
  <el-dialog :model-value="!!probe" :title="probe?.name" width="min(94vw, 580px)" @close="probeId = null">
    <el-input v-model="path" :placeholder="t('resources.pools.modelPathPlaceholder')" />
    <div class="members">
      <span>{{ t('resources.gpuCount') }}</span>
      <el-input-number v-model="cards" :min="0" :precision="0" :aria-label="t('resources.gpuCount')" />
      <el-button type="primary" :disabled="unavailable || probingId != null" :loading="checking" @click="preflight">{{ t('resources.pools.runPreflight') }}</el-button>
    </div>
    <p v-if="probe" class="muted">
      {{ t('resources.pools.' + preflightCapacityHint(probe.driver, cards, result)) }}
    </p>
    <el-alert v-if="unavailable || checkError" type="warning" :closable="false"
      :title="unavailable ? t('resources.err.inventory') : checkError" />
    <el-alert v-else-if="rerunRequired" type="info" :closable="false"
      :title="t(probingId == null ? 'resources.pools.rerun' : 'resources.pools.reading')" />
    <template v-if="result">
      <el-alert :type="result.all_ok ? 'success' : 'warning'" :closable="false"
        :title="result.homogeneity_error || t(result.all_ok ? 'resources.pools.preflightOk' : 'resources.pools.preflightFailed')" />
      <div v-for="node in result.nodes" :key="node.node" class="checks">
        <p>
          <b>{{ node.node }}</b>
          <el-button v-if="isAdmin && !unavailable && capacityProbeTarget(probe, node)"
            size="small" link type="primary" :disabled="probingId != null" @click="reread(node)">
            {{ t('resources.reread') }}
          </el-button>
        </p>
        <p v-for="c in node.checks" :key="c.key">
          <template v-if="c.key === 'availability' && c.status === 'pass'">{{ t('resources.pools.acceptingWork') }}</template>
          <template v-else-if="c.key === 'capacity' && c.refresh_required">
            {{ t('resources.pools.capacityExpired') }}
          </template>
          <template v-else-if="c.key === 'capacity' && c.status === 'pass'">
            {{ t('resources.pools.capacityFits', { n: cards }) }}
          </template>
          <template v-else-if="c.key === 'capacity' && c.per_node_limit != null">
            {{ t('resources.pools.capacityPerNode', { n: cards, limit: c.per_node_limit, free: c.gpu_free }) }}
          </template>
          <template v-else-if="c.key === 'capacity' && c.status === 'fail' && c.gpu_free != null && c.gpu_free < cards">
            {{ t('resources.pools.capacityShort', { n: cards, free: c.gpu_free }) }}
          </template>
          <template v-else>{{ c.key }} · {{ c.status }} · {{ c.detail }}</template>
          <span v-if="c.key === 'capacity' && c.capacity_checked_at" class="muted">
            · {{ t('resources.probedAgo', { ago: absoluteTime(c.capacity_checked_at) }) }}
          </span>
        </p>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
.pool { margin-top: 14px; }
.checks { overflow-wrap: anywhere; }
.checks .el-button { margin-left: 10px; }
.pool-row, .members { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.pool-row { justify-content: space-between; }
.members { margin: 14px 0; font-size: 13px; }
</style>
