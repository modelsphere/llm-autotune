<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { api, type Machine, type ResourcePool } from '../api/client'
import { nodeCapacityHint } from '../utils/capacityHints'
import WorkspaceIdPicker from '../components/WorkspaceIdPicker.vue'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { activeAgents, agentKey, invalidParam, paramDefaults, validWorkspaceId, type AgentKind, type Scalar, type WorkspaceChoice } from '../utils/workspace'
import {
  candidateLimitInput, validCandidateLimit, workspaceFit, workspacePools, type PlacementPin,
} from '../utils/workspaceGrant'

const route = useRoute()
const router = useRouter()
const { t } = useI18n()

const trackParam = computed(() => String(route.query.track ?? '').trim())

// Form state
const name = ref('')
const trackSlug = ref('')
const targetId = ref('')
const choice = ref<WorkspaceChoice>()
const startConfig = ref('')
const notes = ref('')

const selectedNodes = ref<number[]>([])
const poolId = ref<number>()
const nodesCount = ref(1)
const maxGpus = ref<number>()
const gangName = ref('')
const pin = ref<PlacementPin>()
const cardsPerNode = ref(1)
const hours = ref(4)
const maxDeployments = ref(2)
const llmTokensM = ref<number | ''>(50)
const agentSelection = ref('')
const params = ref<Record<string, Scalar>>({})
const canManageAgents = router.getRoutes().some(r => r.path === '/arena/agents')

// Reference lists & track prefill
const agents = ref<AgentKind[]>([])
const selectedAgent = computed(() => agents.value.find(a => agentKey(a) === agentSelection.value))
const inventory = ref<ResourcePool[]>([])
const loadingOptions = ref(true)
const agentError = ref('')
const nodeError = ref('')
const pools = computed(() => workspacePools(inventory.value, pin.value))
const selectedPool = computed(() => pools.value.find(pool => pool.pool_id === poolId.value))
const candidates = computed(() => selectedPool.value?.nodes ?? [])
const capacity = computed(() => workspaceFit(pools.value, {
  pool: poolId.value, nodes: selectedNodes.value, count: nodesCount.value,
  cards: cardsPerNode.value, group: nodesCount.value > 1 ? gangName.value.trim() : '',
}))
function nodeLabel(m: Machine) {
  const hint = nodeCapacityHint(m)
  return `${m.name} (${m.gpu_count} × ${m.gpu_type})` +
    (hint ? ' · ' + t('workspaces.' + hint, { count: m.gpus_free }) : '')
}

const sameType = computed(() => new Set(pools.value.map(p => p.gpu_type)).size === 1)
const warnings = ref<string[]>([])
const draftBase = ref<Record<string, any> | null>(null)
const loadingDraft = ref(false)
// A deliberate edit, including clearing a track default, survives a refresh.
const editedLimit = ref<string>()
const maxCandidates = computed({
  get: () => editedLimit.value ?? String(draftBase.value?.grant?.max_candidates ?? ''),
  set: (value: string) => { editedLimit.value = value },
})

// JSON editor & submission
const manualJson = ref(false)
const override = ref('')
const jsonText = computed({
  get: () => manualJson.value ? override.value : JSON.stringify(payload.value, null, 2),
  set: (text: string) => { override.value = text; manualJson.value = true },
})
const submitting = ref(false)
const errorMessage = ref('')

const payload = computed(() => {
  const base = draftBase.value ?? {}
  const track = trackSlug.value.trim()
  const selected = selectedAgent.value
  const labels = new Set<string>(base.labels ?? [])
  if (track) labels.add('track:' + track)
  return {
    ...base,
    name: name.value.trim() || (track ? 'tune ' + track : 'tuning workspace'),
    ...(labels.size ? { labels: [...labels] } : {}),
    target: track ? { ...base.target, track } : { id: targetId.value.trim(), revision: choice.value?.revision },
    search: {
      ...base.search,
      start: { config: startConfig.value.trim() },
      notes: notes.value.trim() || undefined,
    },
    grant: {
      ...(poolId.value ? { pool_id: poolId.value, node_ids: selectedNodes.value }
        : { candidate_pool_ids: sameType.value ? pools.value.map(p => p.pool_id) : [] }),
      nodes_count: nodesCount.value,
      max_gpus: maxGpus.value ?? undefined,
      gang_name: nodesCount.value > 1 ? gangName.value.trim() : '',
      cards_per_node: cardsPerNode.value,
      hours: hours.value,
      max_deployments: maxDeployments.value,
      max_candidates: candidateLimitInput(maxCandidates.value),
      llm: llmTokensM.value === '' ? undefined : { tokens: Math.round(llmTokensM.value * 1_000_000) },
    },
    agent: selected ? { kind: selected.kind, version: selected.version, params: params.value } : undefined,
  }
})

const validLimit = computed(() => validCandidateLimit(payload.value.grant.max_candidates))
const formError = computed(() => {
  if (loadingOptions.value || loadingDraft.value) return ''
  if (manualJson.value) {
    try {
      const grant = JSON.parse(override.value)?.grant
      return validCandidateLimit(grant?.max_candidates) ? '' : t('workspaces.invalidCandidates')
    } catch { return '' } // createWorkspace reports JSON syntax errors on submit.
  }
  if (!validLimit.value) return t('workspaces.invalidCandidates')
  if (trackSlug.value.trim()) {
    if (!draftBase.value?.target?.track_revision) return t('workspaces.loadTrackHint')
  } else if (!targetId.value.trim()) return t('workspaces.needTarget')
  if (!trackSlug.value.trim() && !validWorkspaceId(targetId.value)) return t('workspaces.invalidTargetId')
  if (!startConfig.value.trim()) return t('workspaces.needStart')
  if (!validWorkspaceId(startConfig.value)) return t('workspaces.invalidConfigId')
  if (!selectedAgent.value) return t('workspaces.needAgent')
  const invalid = invalidParam(selectedAgent.value, params.value)
  if (invalid) return t('workspaces.paramError', { key: invalid })
  if (!pools.value.length) return t('workspaces.noNodes')
  if (!poolId.value && !sameType.value) return t('workspaces.choosePool')
  if (![nodesCount.value, cardsPerNode.value, maxDeployments.value].every(n => Number.isSafeInteger(n) && n > 0)
    || !Number.isFinite(hours.value) || hours.value <= 0
    || (llmTokensM.value !== '' && (!Number.isSafeInteger(payload.value.grant.llm?.tokens)
      || (payload.value.grant.llm?.tokens ?? 0) < 1))
    || (maxGpus.value != null && maxGpus.value < nodesCount.value * cardsPerNode.value)) {
    return t('workspaces.invalidGrant')
  }
  if (capacity.value !== 'ready' && capacity.value !== 'busy') return t('workspaces.' + capacity.value)
  return ''
})

// Only the target explicitly reviewed in the picker carries its revision.
watch(targetId, () => {
  if (choice.value?.config.id === startConfig.value) startConfig.value = ''
  choice.value = undefined
}, { flush: 'sync' })

function useIds(picked: WorkspaceChoice) {
  targetId.value = picked.id
  choice.value = picked
  startConfig.value = picked.config.id
}

function useTrack(slug: string) {
  trackSlug.value = slug
  void loadTrackDraft()
}

let draftRequest = 0
function clearDraft() {
  ++draftRequest
  loadingDraft.value = false
  draftBase.value = null
  pin.value = undefined
  poolId.value = pools.value.length === 1 ? pools.value[0].pool_id : undefined
  selectedNodes.value = []
  gangName.value = ''
  cardsPerNode.value = 1
  nodesCount.value = 1
  maxGpus.value = undefined
  startConfig.value = ''
  warnings.value = []
  errorMessage.value = ''
}

// Invalidate the old revision, reference config and node pin before a new
// slug can make it into the preview. Late responses must not restore them.
watch(trackSlug, (_, previous) => {
  if (name.value === 'tune ' + previous) name.value = ''
  targetId.value = ''
  clearDraft()
}, { flush: 'sync' })

async function loadTrackDraft() {
  const slug = trackSlug.value.trim()
  if (!slug) return
  clearDraft()
  const request = draftRequest
  loadingDraft.value = true
  try {
    const { data } = await api.get('/v1/hub/tracks/' + encodeURIComponent(slug) + '/workspace')
    if (request !== draftRequest) return
    const ws = data.workspace
    trackSlug.value = ws.target.track
    draftBase.value = ws
    pin.value = data.placement
    poolId.value = pin.value?.pool_id ?? (pools.value.length === 1 ? pools.value[0].pool_id : undefined)
    selectedNodes.value = [...(pin.value?.node_ids ?? [])]
    cardsPerNode.value = ws.grant?.cards_per_node ?? 1
    nodesCount.value = ws.grant?.nodes_count ?? 1
    name.value ||= 'tune ' + trackSlug.value
    startConfig.value = String(ws.search?.start?.config ?? '')
    warnings.value = (data.warnings ?? []).map(String)
  } catch (err: any) {
    if (request === draftRequest) errorMessage.value = explain(err)
  } finally {
    if (request === draftRequest) loadingDraft.value = false
  }
}

function explain(err: unknown) {
  return apiErrorText(err, t('common.loadFailed'))
}

function selectAgent(key: string) {
  agentSelection.value = key
  params.value = paramDefaults(selectedAgent.value)
}

async function loadOptions() {
  loadingOptions.value = true
  agentError.value = nodeError.value = ''
  await Promise.all([
    api.get('/v1/agents', { params: { status: 'active' } })
      .then(({ data }) => {
        agents.value = activeAgents(data.items)
        if (agentSelection.value && !selectedAgent.value) {
          selectAgent('')
          agentError.value = t('workspaces.agentArchived')
        } else if (!agentSelection.value) {
          const standard = agents.value.find(a => a.kind === 'tuning-agent')
          if (standard) selectAgent(agentKey(standard))
        }
      })
      .catch(err => { agents.value = []; agentError.value = explain(err) }),
    api.get<{ items: ResourcePool[] }>('/v1/pools')
      .then(({ data }) => {
        inventory.value = data.items
        if (!poolId.value && pools.value.length === 1) poolId.value = pools.value[0].pool_id
      })
      .catch(err => { inventory.value = []; nodeError.value = explain(err) }),
  ])
  loadingOptions.value = false
}

let lastRequest = ''
let key = ''
async function createWorkspace() {
  if (submitting.value || formError.value || loadingDraft.value || loadingOptions.value) return
  errorMessage.value = ''
  let body
  try {
    body = JSON.parse(jsonText.value)
  } catch (err: any) {
    errorMessage.value = 'JSON · ' + err.message
    return
  }
  if (body?.target?.track && !body.target.track_revision) {
    errorMessage.value = t('workspaces.loadTrackHint')
    return
  }
  if (!body?.agent?.kind || !body.agent.version) {
    errorMessage.value = t('workspaces.needAgent')
    return
  }
  const request = JSON.stringify(body)
  if (request !== lastRequest) {
    key = crypto.getRandomValues(new Uint32Array(4)).join('-')
    lastRequest = request
  }
  submitting.value = true
  try {
    const { data } = await api.post('/v1/workspaces', body, { headers: { 'Idempotency-Key': key } })
    ElMessage.success(t('workspaces.createdOk'))
    router.push(`/workspaces/${data.id}`)
  } catch (err: any) {
    const problems = err?.response?.data?.error?.problems
    const has = (path: string) => Array.isArray(problems) && problems.some(p => p?.path === path)
    const hint = has('/target/track_revision') ? t('workspaces.staleTrack')
      : has('/agent/version') ? t('workspaces.agentArchived') : ''
    const fallback = err?.response && err.response.status < 500
      ? t('workspaces.createRefused') : t('workspaces.createUnconfirmed')
    errorMessage.value = [hint, apiErrorText(err, fallback)].filter(Boolean).join(' ')
  } finally {
    submitting.value = false
  }
}

watch(trackParam, (slug) => {
  manualJson.value = false
  trackSlug.value = slug
  if (slug) void loadTrackDraft()
}, { immediate: true })

onMounted(loadOptions)
</script>

<template>
  <div class="page">
    <div class="topbar">
      <div class="left">
        <el-button link @click="router.push('/workspaces')">← {{ t('workspaces.title') }}</el-button>
        <h2 class="title">
          {{ t('workspaces.newTitle') }}
          <span v-if="trackSlug" class="muted">· {{ trackSlug }}</span>
        </h2>
      </div>
    </div>

    <el-alert
      v-for="(w, idx) in warnings"
      :key="idx"
      :title="w"
      type="warning"
      show-icon
      class="mb"
    />

    <el-alert v-if="errorMessage" :title="errorMessage" type="error" show-icon class="mb"
      @close="errorMessage = ''" />

    <div v-loading="loadingDraft || loadingOptions" class="grid">
      <div class="form-col" :inert="manualJson || submitting">
        <el-card shadow="never" class="mb">
          <template #header>
            <div class="json-bar">
              <strong>{{ t('workspaces.sectionTarget') }}</strong>
              <WorkspaceIdPicker v-if="!trackSlug.trim()" @use="useIds" @track="useTrack" />
            </div>
          </template>
          <el-form label-position="top">
            <el-form-item :label="t('workspaces.name')">
              <el-input v-model="name" placeholder="tune p6-v1-qwen36-h100" />
            </el-form-item>
            <div class="row">
              <el-form-item :label="t('workspaces.trackSlug')" class="grow">
                <el-input v-model="trackSlug" clearable placeholder="p6-v1-qwen36-h100">
                  <template v-if="trackSlug.trim()" #append>
                    <el-button @click="loadTrackDraft">{{ t('workspaces.loadTrack') }}</el-button>
                  </template>
                </el-input>
                <span v-if="draftBase?.target?.track_revision" class="hint">
                  {{ t('workspaces.tuningRevision') }} {{ draftBase.target.track_revision }}
                </span>
              </el-form-item>
              <el-form-item v-if="!trackSlug.trim()" :label="t('workspaces.targetId')" class="grow">
                <el-input v-model="targetId" placeholder="1" />
                <span v-if="choice" class="hint">
                  {{ choice.model }} · {{ choice.cardType }} · {{ t('workspaces.tuningRevision') }} {{ choice.revision }}
                </span>
              </el-form-item>
            </div>
            <div class="row">
              <el-form-item :label="t('workspaces.startConfig')" class="grow">
                <el-input v-model="startConfig" placeholder="274" />
                <span v-if="choice && choice.config.id === startConfig" class="hint">{{ choice.config.label }}</span>
              </el-form-item>
            </div>
            <p v-if="trackSlug" class="hint">{{ t('workspaces.returnHint') }}</p>
          </el-form>
        </el-card>

        <el-card shadow="never" class="mb">
          <template #header><strong>{{ t('workspaces.sectionGrant') }}</strong></template>
          <el-form label-position="top">
            <el-alert v-if="nodeError" :title="nodeError" type="error" :closable="false" />
            <el-form-item :label="t('workspaces.pool')">
              <el-select v-model="poolId" filterable :disabled="!!pin?.pool_id"
                :clearable="sameType" :placeholder="sameType ? t('workspaces.selectPool') : t('workspaces.choosePool')"
                @change="selectedNodes = []; gangName = ''">
                <el-option v-for="p in pools" :key="p.pool_id" :value="p.pool_id"
                  :label="[p.cluster_name, p.name, p.gpu_type].filter(Boolean).join(' · ')" />
              </el-select>
            </el-form-item>
            <el-form-item :label="t('workspaces.candidates')">
              <el-select v-model="selectedNodes" multiple filterable clearable :disabled="!poolId"
                :placeholder="t('workspaces.machinesPlaceholder')" style="width: 100%">
                <el-option v-for="m in candidates" :key="m.id" :value="m.id"
                  :label="nodeLabel(m)" />
              </el-select>
            </el-form-item>
            <el-alert v-if="!loadingOptions && capacity === 'busy'" class="mb" type="warning"
              :closable="false" :title="t('workspaces.busyPool')" />
            <div class="row">
              <el-form-item :label="t('workspaces.nodesCount')" class="num">
                <el-input-number v-model="nodesCount" :min="1" :precision="0" />
              </el-form-item>
              <el-form-item :label="t('workspaces.maxGpus')" class="num">
                <el-input-number v-model="maxGpus" :min="1" :precision="0" />
              </el-form-item>
              <el-form-item v-if="nodesCount > 1 && (selectedPool?.gang_groups.length || gangName)" :label="t('workspaces.gangName')">
                <el-select v-model="gangName" filterable clearable value-on-clear="">
                  <el-option v-for="group in selectedPool?.gang_groups" :key="group.name"
                    :value="group.name" :label="group.name + ' · ' + group.nodes.join(', ')" />
                </el-select>
              </el-form-item>
              <el-form-item :label="t('workspaces.cardsPerNode')" class="num">
                <el-input v-model.number="cardsPerNode" type="number" min="1" max="64" step="1" />
              </el-form-item>
              <el-form-item :label="t('workspaces.hours')" class="num">
                <el-input v-model.number="hours" type="number" min="0.1" step="any" />
              </el-form-item>
              <el-form-item :label="t('workspaces.maxDeployments')" class="num">
                <el-input v-model.number="maxDeployments" type="number" min="1" max="16" step="1" />
              </el-form-item>
              <el-form-item :label="t('workspaces.llmTokensM')" class="num">
                <el-input v-model.number="llmTokensM" type="number" min="0.000001" step="any" />
              </el-form-item>
            </div>
            <el-form-item :label="t('workspaces.maxCandidates')">
              <el-input id="workspace-max-candidates" v-model="maxCandidates" inputmode="numeric"
                name="grant.max_candidates" aria-describedby="workspace-max-candidates-help"
                :aria-invalid="!validLimit" />
              <span id="workspace-max-candidates-help" class="hint" :class="{ invalid: !validLimit }">
                {{ t(validLimit ? 'workspaces.maxCandidatesHint' : 'workspaces.invalidCandidates') }}
              </span>
            </el-form-item>
          </el-form>
        </el-card>

        <el-card shadow="never">
          <template #header>
            <div class="json-bar">
              <strong>{{ t('workspaces.sectionAgent') }}</strong>
              <router-link v-if="canManageAgents" to="/arena/agents" target="_blank">
                {{ t('workspaces.manageAgents') }} ↗
              </router-link>
            </div>
          </template>
          <el-form label-position="top">
            <el-alert v-if="!loadingOptions && (agentError || !agents.length)" type="warning" :closable="false"
              :title="agentError || t('workspaces.noAgents')" />
            <el-form-item :label="t('workspaces.agentVersion')">
              <el-select :model-value="agentSelection" filterable @change="selectAgent">
                <el-option v-for="a in agents" :key="agentKey(a)" :value="agentKey(a)"
                  :label="[agentKey(a), a.hosting, a.owner].filter(Boolean).join(' · ')" />
              </el-select>
              <span v-if="selectedAgent?.description" class="hint">{{ selectedAgent.description }}</span>
              <span v-if="selectedAgent?.hosting === 'external'" class="hint">{{ t('workspaces.externalHint') }}</span>
            </el-form-item>
            <el-form-item v-for="(spec, key) in selectedAgent?.params_schema?.properties" :key="key"
              :label="key" :required="selectedAgent?.params_schema?.required?.includes(key)">
              <el-select v-if="spec.enum || spec.type === 'boolean'" v-model="params[key]"
                :clearable="spec.default === undefined">
                <el-option v-for="v in (spec.enum ?? [true, false])" :key="JSON.stringify(v)"
                  :label="String(v)" :value="v" />
              </el-select>
              <el-input v-else-if="spec.type === 'integer' || spec.type === 'number'" type="number"
                :model-value="params[key]" :min="spec.minimum" :max="spec.maximum"
                :step="spec.type === 'integer' ? 1 : 'any'"
                @update:model-value="(v: string) => v === '' ? delete params[key] : params[key] = Number(v)" />
              <el-input v-else v-model="params[key]" :maxlength="spec.maxLength" />
              <span v-if="spec.description" class="hint">{{ spec.description }}</span>
              <span v-if="spec.minimum != null || spec.maximum != null" class="hint">
                {{ spec.minimum ?? '−∞' }} … {{ spec.maximum ?? '+∞' }}
              </span>
            </el-form-item>
            <el-form-item :label="t('workspaces.notes')">
              <el-input v-model="notes" type="textarea" :rows="2" />
            </el-form-item>
          </el-form>
        </el-card>
      </div>

      <div class="json-col">
        <el-card shadow="never">
          <template #header>
            <div class="json-bar">
              <strong>{{ t('workspaces.requestPreview') }}</strong>
              <div class="json-actions">
                <el-button v-if="!manualJson" size="small" :disabled="submitting" @click="loadOptions">
                  {{ t('workspaces.refresh') }}
                </el-button>
                <el-button v-if="manualJson" size="small" :disabled="submitting" @click="manualJson = false">
                  {{ t('workspaces.rebuildJson') }}
                </el-button>
                <el-button type="primary" :loading="submitting" :disabled="!!formError" @click="createWorkspace">
                  {{ t('workspaces.create') }}
                </el-button>
              </div>
            </div>
          </template>
          <el-alert v-if="manualJson || formError" type="warning" :closable="false" class="mb"
            :title="formError || t('workspaces.jsonOverride')" />
          <el-input
            v-model="jsonText"
            type="textarea"
            :rows="24"
            class="mono"
            :readonly="submitting"
          />
          <p class="hint">{{ t('workspaces.createHint') }}</p>
          <p class="hint"><code>POST /api/v1/workspaces</code></p>
        </el-card>
      </div>
    </div>
  </div>
</template>

<style scoped>
.page {
  padding: 16px 24px;
}
.topbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
}
.left {
  display: flex;
  align-items: center;
  gap: 10px;
}
.title {
  margin: 0;
  font-size: 18px;
}
.muted {
  color: var(--el-text-color-secondary);
  font-weight: 400;
}
.mb {
  margin-bottom: 12px;
}
.form-col[inert] { opacity: 0.6; }
.hint.invalid { color: var(--el-color-danger); }
.json-col { position: sticky; top: 12px; }
.grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}
@media (max-width: 1000px) {
  .form-col[inert] { opacity: 0.6; }
.json-col { position: sticky; top: 12px; }
.grid {
    grid-template-columns: 1fr;
  }
}
.row {
  display: flex;
  gap: 12px;
  flex-wrap: wrap;
}
.grow {
  flex: 1;
  min-width: 140px;
}
.num {
  flex: 1 1 110px;
  min-width: 100px;
}
.json-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.json-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.mono :deep(textarea) {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  line-height: 1.45;
}
.hint {
  margin: 8px 0 0;
  overflow-wrap: anywhere;
  font-size: 12px;
  line-height: 1.45;
  color: var(--el-text-color-regular);
}
</style>
