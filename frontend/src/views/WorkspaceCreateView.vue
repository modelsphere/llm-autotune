<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { api } from '../api/client'
import { useI18n } from '../i18n'

interface AgentKind {
  kind: string
  version: string
  hosting: string
  description?: string
}

interface NodeOption {
  id: number
  pool_id: number
  pool_name: string
  name: string
  gpu_type?: string
  gpu_count?: number
}

const route = useRoute()
const router = useRouter()
const { t } = useI18n()

const trackParam = computed(() => String(route.query.track ?? '').trim())

// Form state
const name = ref('')
const trackSlug = ref('')
const targetId = ref('')
const startConfig = ref('')
const submitMode = ref<'auto' | 'approve' | 'off'>('approve')
const winners = ref(1)
const notes = ref('')

const selectedNodes = ref<number[]>([])
const poolId = ref<number>()
const nodesCount = ref(1)
const maxGpus = ref<number>()
const gangName = ref('')
const pin = ref<{pool_id: number | null, node_ids: number[], gpu_type: string}>()
const cardsPerNode = ref(2)
const hours = ref(4)
const maxDeployments = ref(2)
const llmTokensM = ref<number | null>(50)
const agentKind = ref('tuning-agent')

// Reference lists & track prefill
const agents = ref<AgentKind[]>([])
const nodes = ref<NodeOption[]>([])
const eligible = computed(() => nodes.value.filter(n =>
  (!pin.value?.gpu_type || pin.value.gpu_type === n.gpu_type)
  && (!pin.value?.pool_id || pin.value.pool_id === n.pool_id)
  && (!pin.value?.node_ids.length || pin.value.node_ids.includes(n.id))))
const pools = computed(() => [...new Map(eligible.value.map(n => [n.pool_id, n])).values()])
const candidates = computed(() => eligible.value.filter(n => n.pool_id === poolId.value))
const warnings = ref<string[]>([])
const draftBase = ref<Record<string, any> | null>(null)
const loadingDraft = ref(false)

// JSON editor & submission
const jsonText = ref('')
const manualJson = ref(false)
const submitting = ref(false)
const errorMessage = ref('')
const errorProblems = ref<string[]>([])

function buildPayload(): Record<string, any> {
  const base = draftBase.value ? JSON.parse(JSON.stringify(draftBase.value)) : {}
  const target: Record<string, any> = { ...(base.target || {}) }
  if (trackSlug.value.trim()) {
    target.track = trackSlug.value.trim()
    delete target.id
  } else if (targetId.value.trim()) {
    target.id = targetId.value.trim()
    delete target.track
  }

  const search: Record<string, any> = {
    ...(base.search || {}),
    submit: submitMode.value,
    winners: Math.max(1, Number(winners.value) || 1),
  }
  if (startConfig.value.trim()) {
    search.start = { config: startConfig.value.trim() }
  }
  if (notes.value.trim()) {
    search.notes = notes.value.trim()
  }

  const count = Math.max(1, Number(cardsPerNode.value) || 1)
  const grant: Record<string, any> = {
    ...(poolId.value ? { pool_id: poolId.value, node_ids: selectedNodes.value } : {
      candidate_pool_ids: pools.value.map(p => p.pool_id),
    }),
    nodes_count: nodesCount.value,
    max_gpus: maxGpus.value || undefined,
    gang_name: nodesCount.value > 1 ? gangName.value.trim() : '',
    cards_per_node: count,
    hours: Number(hours.value) || 1,
    max_deployments: Math.max(1, Number(maxDeployments.value) || 1),
  }
  if (llmTokensM.value && llmTokensM.value > 0) {
    grant.llm = { tokens: Math.round(llmTokensM.value * 1_000_000) }
  }

  const labels: string[] = Array.isArray(base.labels) ? [...base.labels] : []
  if (trackSlug.value.trim()) {
    const tag = `track:${trackSlug.value.trim()}`
    if (!labels.includes(tag)) labels.push(tag)
  }

  return {
    ...base,
    name: name.value.trim() || (trackSlug.value.trim() ? `tune ${trackSlug.value.trim()}` : 'tuning workspace'),
    ...(labels.length ? { labels } : {}),
    target,
    search,
    grant,
    agent: { kind: agentKind.value.trim() || 'tuning-agent' },
  }
}

function syncJson() {
  if (!manualJson.value) {
    jsonText.value = JSON.stringify(buildPayload(), null, 2)
  }
}

watch(
  [name, trackSlug, targetId, startConfig, submitMode, winners, notes, poolId, selectedNodes, nodesCount, maxGpus, gangName, cardsPerNode, hours, maxDeployments, llmTokensM, agentKind],
  syncJson,
  { deep: true },
)

function onJsonEdit() {
  manualJson.value = true
}

function resetJson() {
  manualJson.value = false
  syncJson()
}

async function loadTrackDraft(slug: string) {
  loadingDraft.value = true
  warnings.value = []
  errorMessage.value = ''
  try {
    const { data } = await api.get(`/v1/hub/tracks/${encodeURIComponent(slug)}/workspace`)
    const ws = data?.workspace ?? {}
    draftBase.value = ws
    pin.value = data.placement
    poolId.value = pin.value?.pool_id ?? undefined
    selectedNodes.value = [...(pin.value?.node_ids || [])]
    trackSlug.value = ws?.target?.track || slug
    name.value = `tune ${trackSlug.value}`
    if (ws?.search?.start?.config) {
      startConfig.value = String(ws.search.start.config)
    }
    warnings.value = Array.isArray(data?.warnings) ? data.warnings.map(String) : []
  } catch (err: any) {
    trackSlug.value = slug
    name.value = `tune ${slug}`
    errorMessage.value = err?.response?.data?.error?.message || err?.message || String(err)
  } finally {
    loadingDraft.value = false
    syncJson()
  }
}

async function createWorkspace() {
  errorMessage.value = ''
  errorProblems.value = []
  let body: Record<string, any>
  try {
    body = JSON.parse(jsonText.value)
  } catch (err: any) {
    errorMessage.value = `Invalid JSON: ${err?.message || String(err)}`
    return
  }

  submitting.value = true
  try {
    const { data } = await api.post('/v1/workspaces', body)
    ElMessage.success(t('workspaces.createdOk'))
    router.push(`/workspaces/${data.id}`)
  } catch (err: any) {
    const e = err?.response?.data?.error
    errorMessage.value = e?.message || err?.response?.data?.detail || err?.message || String(err)
    if (Array.isArray(e?.problems)) {
      errorProblems.value = e.problems.map((p: any) =>
        typeof p === 'string' ? p : [p?.path, p?.message].filter(Boolean).join(': '),
      )
    }
  } finally {
    submitting.value = false
  }
}

onMounted(async () => {
  await Promise.all([
    api.get('/v1/agents')
      .then(({ data }) => {
        const list: AgentKind[] = Array.isArray(data?.items) ? data.items : []
        // Deduplicate by kind (keep latest registered entry per kind).
        const byKind = new Map<string, AgentKind>()
        for (const a of list) byKind.set(a.kind, a)
        agents.value = [...byKind.values()]
        if (agents.value.length && !agents.value.some((a) => a.kind === agentKind.value)) {
          agentKind.value = agents.value[0].kind
        }
      })
      .catch(() => { agents.value = [] }),
    api.get('/v1/nodes')
      .then(({ data }) => {
        const list = Array.isArray(data) ? data : Array.isArray(data?.items) ? data.items : []
        nodes.value = list
        if (pools.value.length === 1) poolId.value = pools.value[0].pool_id
      })
      .catch(() => { nodes.value = [] }),
  ])

  if (trackParam.value) {
    await loadTrackDraft(trackParam.value)
  } else {
    syncJson()
  }
})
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

    <el-alert v-if="errorMessage" :title="errorMessage" type="error" show-icon class="mb">
      <ul v-if="errorProblems.length" class="problems">
        <li v-for="(p, i) in errorProblems" :key="i">{{ p }}</li>
      </ul>
    </el-alert>

    <div v-loading="loadingDraft" class="grid">
      <div class="form-col">
        <el-card shadow="never" class="mb">
          <template #header><strong>{{ t('workspaces.sectionTarget') }}</strong></template>
          <el-form label-position="top">
            <el-form-item :label="t('workspaces.name')">
              <el-input v-model="name" placeholder="tune p6-v1-qwen36-h100" />
            </el-form-item>
            <div class="row">
              <el-form-item :label="t('workspaces.trackSlug')" class="grow">
                <el-input v-model="trackSlug" placeholder="p6-v1-qwen36-h100" />
              </el-form-item>
              <el-form-item v-if="!trackSlug" :label="t('workspaces.targetId')" class="grow">
                <el-input v-model="targetId" placeholder="1" />
              </el-form-item>
            </div>
            <div class="row">
              <el-form-item :label="t('workspaces.startConfig')" class="grow">
                <el-input v-model="startConfig" placeholder="274" />
              </el-form-item>
              <el-form-item :label="t('workspaces.submitMode')" style="width: 150px">
                <el-select v-model="submitMode">
                  <el-option value="approve" label="approve" />
                  <el-option value="auto" label="auto" />
                  <el-option value="off" label="off" />
                </el-select>
              </el-form-item>
              <el-form-item :label="t('workspaces.winners')" style="width: 100px">
                <el-input-number v-model="winners" :min="1" :max="8" controls-position="right" style="width: 100%" />
              </el-form-item>
            </div>
          </el-form>
        </el-card>

        <el-card shadow="never" class="mb">
          <template #header><strong>{{ t('workspaces.sectionGrant') }}</strong></template>
          <el-form label-position="top">
            <el-form-item :label="t('workspaces.pool')">
              <el-select v-model="poolId" filterable :disabled="!!pin?.pool_id"
                :clearable="!!pin?.gpu_type" :placeholder="t('workspaces.selectPool')"
                @change="selectedNodes = []; gangName = ''">
                <el-option v-for="p in pools" :key="p.pool_id" :value="p.pool_id"
                  :label="p.pool_name + ' · ' + p.gpu_type" />
              </el-select>
            </el-form-item>
            <el-form-item :label="t('workspaces.candidates')">
              <el-select v-model="selectedNodes" multiple filterable clearable :disabled="!poolId"
                :placeholder="t('workspaces.machinesPlaceholder')" style="width: 100%">
                <el-option v-for="m in candidates" :key="m.id" :value="m.id"
                  :label="m.name + ' (' + m.gpu_count + ' × ' + m.gpu_type + ')'" />
              </el-select>
            </el-form-item>
            <div class="row">
              <el-form-item :label="t('workspaces.nodesCount')" class="num">
                <el-input-number v-model="nodesCount" :min="1" :precision="0" />
              </el-form-item>
              <el-form-item :label="t('workspaces.maxGpus')" class="num">
                <el-input-number v-model="maxGpus" :min="1" :precision="0" />
              </el-form-item>
              <el-form-item v-if="nodesCount > 1 && poolId" :label="t('workspaces.gangName')">
                <el-input v-model="gangName" clearable />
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
                <el-input v-model.number="llmTokensM" type="number" min="1" step="any" />
              </el-form-item>
            </div>
          </el-form>
        </el-card>

        <el-card shadow="never">
          <template #header><strong>{{ t('workspaces.sectionAgent') }}</strong></template>
          <el-form label-position="top">
            <el-form-item :label="t('workspaces.agent')">
              <el-select v-model="agentKind" filterable allow-create style="width: 100%">
                <el-option
                  v-for="a in agents"
                  :key="a.kind"
                  :value="a.kind"
                  :label="`${a.kind} (${a.hosting}, v${a.version})`"
                />
              </el-select>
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
              <strong>POST /api/v1/workspaces</strong>
              <div class="json-actions">
                <el-button v-if="manualJson" size="small" @click="resetJson">
                  {{ t('workspaces.rebuildJson') }}
                </el-button>
                <el-button type="primary" :loading="submitting" @click="createWorkspace">
                  {{ t('workspaces.create') }}
                </el-button>
              </div>
            </div>
          </template>
          <el-input
            v-model="jsonText"
            type="textarea"
            :rows="24"
            class="mono"
            @input="onJsonEdit"
          />
          <p class="hint">{{ t('workspaces.createHint') }}</p>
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
.grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}
@media (max-width: 1000px) {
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
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.json-actions {
  display: flex;
  gap: 8px;
}
.mono :deep(textarea) {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  line-height: 1.45;
}
.hint {
  margin: 8px 0 0;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.problems {
  margin: 6px 0 0;
  padding-left: 18px;
}
</style>
