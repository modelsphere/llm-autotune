<script setup lang="ts">
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref } from 'vue'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import {
  activeAgents, agentKey, agentParams, invalidParam,
  type AgentKind, type AgentList, type AgentPreset, type Scalar,
} from '../utils/workspace'
import AgentParamFields from './AgentParamFields.vue'

const { t } = useI18n()
const picker = ref<HTMLInputElement>()
const agents = ref<AgentKind[]>([])
const saved = ref<AgentPreset | null>(null)
const imported = ref<AgentPreset>()
const selection = ref('')
const selected = computed(() => agents.value.find(a => agentKey(a) === selection.value))
const params = ref<Record<string, Scalar>>({})
const busy = ref(false)
const error = ref('')
const containers = computed(() => selected.value?.pod?.containers ?? [])
const invalid = computed(() => selected.value && invalidParam(selected.value, params.value))
const pinned = computed(() => containers.value.length > 0 &&
  containers.value.every(c => /^[^@\s]+@sha256:[a-f0-9]{64}$/.test(c.image)))
const usingImport = computed(() => imported.value && agentKey(imported.value) === selection.value)

function select(key: string) {
  selection.value = key
  params.value = agentParams(selected.value, usingImport.value ? imported.value : saved.value)
  error.value = ''
}

async function load() {
  busy.value = true
  try {
    const { data } = await api.get<AgentList>('/v1/agents', { params: { status: 'active' } })
    agents.value = activeAgents(data.items).filter(a => a.hosting === 'hosted')
    saved.value = data.default_agent ?? null
    imported.value = undefined
    select(saved.value ? agentKey(saved.value) : '')
    if (saved.value && !selected.value) {
      select('')
      error.value = t('workspaces.agentArchived')
    }
  } catch (err) {
    error.value = apiErrorText(err, t('common.loadFailed'))
  } finally {
    busy.value = false
  }
}
onMounted(load)

async function importFile() {
  const file = picker.value?.files?.[0]
  if (!file || !picker.value) return
  picker.value.value = ''
  // A failed replacement must leave no previous instance ready to apply.
  imported.value = undefined
  select('')
  if (file.size > 65536) {
    error.value = t('settings.agentDefault.fileLimit')
    return
  }
  busy.value = true
  try {
    const { data } = await api.post<{ registered: AgentKind; agent: AgentPreset }>(
      '/v1/agents/import', file, { headers: { 'Content-Type': 'application/yaml' } },
    )
    if (data.registered.status !== 'active') {
      error.value = t('workspaces.agentArchived')
      return
    }
    const key = agentKey(data.registered)
    agents.value = [data.registered, ...agents.value.filter(a => agentKey(a) !== key)]
    imported.value = data.agent
    select(key)
  } catch (err) {
    error.value = apiErrorText(err, t('settings.agentDefault.importFailed'))
  } finally {
    busy.value = false
  }
}

async function save(clear = false) {
  if (busy.value) return
  const agent = selected.value
  if (clear) {
    try {
      await ElMessageBox.confirm(t('settings.agentDefault.clearHint'), t('settings.agentDefault.clear'))
    } catch { return }
  } else if (!agent || !pinned.value || invalid.value) return
  busy.value = true
  try {
    const url = '/v1/agents/default'
    const { data } = clear
      ? await api.delete<{ default_agent: null }>(url)
      : await api.put<{ default_agent: AgentPreset }>(url, {
        kind: agent!.kind, version: agent!.version, params: params.value,
      })
    saved.value = data.default_agent
    imported.value = undefined
    select(saved.value ? agentKey(saved.value) : '')
    ElMessage.success(t('settings.saved'))
  } catch (err) {
    error.value = apiErrorText(err, t('settings.saveFailed'))
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <el-card shadow="never" v-loading="busy">
    <div class="heading">
      <h3>{{ t('settings.agentDefault.title') }}</h3>
      <el-button size="small" :disabled="busy" @click="load">{{ t('common.refresh') }}</el-button>
    </div>
    <p class="status">
      {{ t('settings.agentDefault.current') }}
      <strong>{{ saved ? agentKey(saved) : t('settings.agentDefault.automatic') }}</strong>
      <el-button v-if="saved" text @click="save(true)">{{ t('settings.agentDefault.clear') }}</el-button>
    </p>
    <p class="note">{{ t('settings.agentDefault.about') }}</p>
    <div class="actions">
      <input ref="picker" type="file" hidden accept=".yaml,.yml,.json" @change="importFile" />
      <el-button :disabled="busy" @click="picker?.click()">{{ t('settings.agentDefault.import') }}</el-button>
      <el-select filterable :disabled="busy" :model-value="selection" :aria-label="t('workspaces.agentVersion')"
        :placeholder="t('settings.agentDefault.pick')" @change="select">
        <el-option v-for="a in agents" :key="agentKey(a)" :value="agentKey(a)"
          :label="[agentKey(a), a.owner].filter(Boolean).join(' · ')" />
      </el-select>
    </div>
    <el-alert v-if="error" type="error" :closable="false" :title="error" />
    <el-alert v-else-if="usingImport" type="info" :closable="false"
      :title="t('settings.agentDefault.imported')" />
    <template v-if="selected">
      <p v-if="selected.description" class="note">{{ selected.description }}</p>
      <dl>
        <template v-for="container in containers" :key="container.name">
          <dt>{{ container.name }}</dt>
          <dd><code>{{ container.image }}</code></dd>
        </template>
      </dl>
      <el-alert v-if="!pinned" type="warning" :closable="false" :title="t('settings.agentDefault.pin')" />
      <el-form v-if="selected.params_schema?.properties" label-position="top" @submit.prevent>
        <AgentParamFields v-model="params" :agent="selected" />
      </el-form>
      <el-alert v-if="invalid" type="warning" :closable="false"
        :title="t('workspaces.paramError', { key: invalid })" />
      <p class="note">{{ t('settings.agentDefault.trust') }}</p>
      <el-button type="primary" :disabled="!pinned || !!invalid" @click="save()">
        {{ t('settings.agentDefault.apply') }}
      </el-button>
    </template>
  </el-card>
</template>

<style scoped>
.heading, .actions, .status { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.heading { justify-content: space-between; }
h3 { margin: 0; }
.actions { margin: 12px 0; }
.actions .el-select { flex: 1 1 220px; max-width: 480px; }
.note, dl { font-size: 13px; line-height: 1.5; color: var(--el-text-color-regular); }
dl { display: grid; grid-template-columns: minmax(64px, 16%) minmax(0, 1fr); gap: 6px 16px; }
dt { font-weight: 600; }
dd { margin: 0; }
dl, p { overflow-wrap: anywhere; }
.el-form { max-width: 520px; }
</style>
