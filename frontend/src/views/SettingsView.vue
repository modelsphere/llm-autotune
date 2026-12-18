<script setup lang="ts">
/** Settings (admins): categorized site-wide configuration across Integrations,
 *  LLM Endpoints (with 3-part cache-aware pricing), Agent Hosting caps, and
 *  TuningAgent Arena defaults. */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  api,
  type AgentHostingSettings,
  type ArenaSettings,
  type LlmEndpoint,
  type LlmTest,
  type Machine,
  type PlatformCheck,
  type PlatformSettings,
} from '../api/client'
import InfoHint from '../components/InfoHint.vue'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { useFirstLoad } from '../utils/load'

const { t } = useI18n()
const route = useRoute()
const router = useRouter()

type SettingsTab = 'integrations' | 'llm' | 'agent_hosting' | 'arena'
const VALID_TABS: SettingsTab[] = ['integrations', 'llm', 'agent_hosting', 'arena']
const activeTab = ref<SettingsTab>(
  VALID_TABS.includes(route.query.tab as SettingsTab)
    ? (route.query.tab as SettingsTab)
    : 'integrations',
)
watch(activeTab, (value) => {
  router.replace({ query: { ...route.query, tab: value === 'integrations' ? undefined : value } })
})

const settings = ref<PlatformSettings | null>(null)
const endpoints = ref<LlmEndpoint[]>([])
const machines = ref<Machine[]>([])
const form = reactive({ victorialogs_url: '', catalog_url: '', catalog_token: '' })
const saving = ref(false)
const checks = reactive<Record<string, PlatformCheck | null>>({ victorialogs: null, catalog: null })
const checking = reactive<Record<string, boolean>>({ victorialogs: false, catalog: false })

const hostingForm = reactive<AgentHostingSettings & { allowed_registries_text: string }>({
  self_service_registration: true,
  default_cpu_cores: 2,
  max_cpu_cores: 8,
  default_memory_gib: 4,
  max_memory_gib: 16,
  default_storage_gib: 10,
  max_storage_gib: 50,
  default_timeout_hours: 4,
  max_timeout_hours: 24,
  allowed_registries: [],
  allowed_registries_text: '',
  require_digest_pinning: false,
  allow_external_agents: true,
  max_agents_per_user: 10,
})
const savingHosting = ref(false)

const arenaForm = reactive<ArenaSettings>({
  smoke_check_machine: '',
  smoke_check_benchmark_slug: 'autotune-quickstart-v1',
  smoke_check_timeout_minutes: 10,
  smoke_check_max_concurrent: 2,
  default_max_concurrent_runs: 4,
  default_max_concurrent_per_agent: 2,
  require_smoke_check_to_enroll: true,
})
const savingArena = ref(false)

function applyCategoryForms(data: PlatformSettings) {
  const cats = data.categories
  if (cats?.agent_hosting) {
    Object.assign(hostingForm, cats.agent_hosting)
    hostingForm.allowed_registries_text = (cats.agent_hosting.allowed_registries ?? []).join('\n')
  }
  if (cats?.arena) {
    Object.assign(arenaForm, cats.arena)
  }
}

async function load() {
  const [s, e, m] = await Promise.all([
    api.get<PlatformSettings>('/settings'),
    api.get<LlmEndpoint[]>('/llm-endpoints'),
    api.get<Machine[]>('/machines').catch(() => ({ data: [] as Machine[] })),
  ])
  settings.value = s.data
  endpoints.value = e.data
  machines.value = m.data
  form.victorialogs_url = s.data.victorialogs_url
  form.catalog_url = s.data.catalog_url
  form.catalog_token = ''
  rules.value = (s.data.catalog_url_rewrites ?? []).map((r) => ({ ...r }))
  applyCategoryForms(s.data)
}
const first = useFirstLoad(load)
onMounted(first.run)

const dirty = computed(
  () =>
    !!settings.value &&
    (form.victorialogs_url.trim() !== settings.value.victorialogs_url ||
      form.catalog_url.trim().replace(/\/+$/, '') !== settings.value.catalog_url ||
      form.catalog_token.trim() !== ''),
)

async function save() {
  saving.value = true
  try {
    const body: Record<string, string> = {
      victorialogs_url: form.victorialogs_url.trim(),
      catalog_url: form.catalog_url.trim(),
    }
    if (form.catalog_token.trim()) body.catalog_token = form.catalog_token.trim()
    settings.value = (await api.put('/settings', body)).data
    form.catalog_token = ''
    ElMessage.success(t('settings.saved'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  } finally {
    saving.value = false
  }
}

async function saveHosting() {
  savingHosting.value = true
  try {
    const registries = hostingForm.allowed_registries_text
      .split(/[\n,]/)
      .map((s) => s.trim())
      .filter(Boolean)
    const payload = {
      self_service_registration: hostingForm.self_service_registration,
      default_cpu_cores: hostingForm.default_cpu_cores,
      max_cpu_cores: hostingForm.max_cpu_cores,
      default_memory_gib: hostingForm.default_memory_gib,
      max_memory_gib: hostingForm.max_memory_gib,
      default_storage_gib: hostingForm.default_storage_gib,
      max_storage_gib: hostingForm.max_storage_gib,
      default_timeout_hours: hostingForm.default_timeout_hours,
      max_timeout_hours: hostingForm.max_timeout_hours,
      allowed_registries: registries,
      require_digest_pinning: hostingForm.require_digest_pinning,
      allow_external_agents: hostingForm.allow_external_agents,
      max_agents_per_user: hostingForm.max_agents_per_user,
    }
    await api.put('/settings/categories/agent_hosting', payload)
    settings.value = (await api.get<PlatformSettings>('/settings')).data
    applyCategoryForms(settings.value)
    ElMessage.success(t('settings.saved'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  } finally {
    savingHosting.value = false
  }
}

async function saveArena() {
  savingArena.value = true
  try {
    await api.put('/settings/categories/arena', { ...arenaForm })
    settings.value = (await api.get<PlatformSettings>('/settings')).data
    applyCategoryForms(settings.value)
    ElMessage.success(t('settings.saved'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  } finally {
    savingArena.value = false
  }
}

// -- catalog link rules -------------------------------------------------------------

const rules = ref<{ from: string; to: string }[]>([])
const savingRules = ref(false)
const rulesDirty = computed(
  () => JSON.stringify(rules.value) !== JSON.stringify(settings.value?.catalog_url_rewrites ?? []),
)
const rulesComplete = computed(() => rules.value.every((r) => r.from.trim() && r.to.trim()))

async function saveRules() {
  savingRules.value = true
  try {
    const body = { catalog_url_rewrites: rules.value.map((r) => ({ from: r.from.trim(), to: r.to.trim() })) }
    settings.value = (await api.put('/settings', body)).data
    rules.value = (settings.value?.catalog_url_rewrites ?? []).map((r) => ({ ...r }))
    ElMessage.success(t('settings.saved'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  } finally {
    savingRules.value = false
  }
}

async function clearToken() {
  try {
    await ElMessageBox.confirm(t('settings.clearKeyConfirm'), t('settings.clearKey'), {
      confirmButtonText: t('settings.clearKey'),
      cancelButtonText: t('common.cancel'),
      type: 'warning',
    })
  } catch {
    return
  }
  settings.value = (await api.put('/settings', { catalog_token: '' })).data
}

async function check(target: 'victorialogs' | 'catalog') {
  checking[target] = true
  checks[target] = null
  try {
    const url = target === 'victorialogs' ? form.victorialogs_url : form.catalog_url
    const body: Record<string, string> = { target, url: url.trim() }
    if (target === 'catalog' && form.catalog_token.trim()) body.token = form.catalog_token.trim()
    checks[target] = (await api.post('/settings/check', body)).data
  } catch (error) {
    checks[target] = { ok: false, url: '', message: apiErrorText(error, t('settings.checkFailed')) }
  } finally {
    checking[target] = false
  }
}

// -- report writing -----------------------------------------------------------------

async function setReportsEndpoint(id: number | null) {
  try {
    const body = id == null ? { clear_reports_llm_endpoint: true } : { reports_llm_endpoint_id: id }
    settings.value = (await api.put('/settings', body)).data
    endpoints.value = (await api.get('/llm-endpoints')).data
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  }
}

// -- LLM endpoints ------------------------------------------------------------------

const editing = ref<LlmEndpoint | null>(null)
const showEdit = ref(false)
const draft = reactive({
  name: '',
  description: '',
  base_url: '',
  model: '',
  api_key: '',
  input_price_per_1m: null as number | null,
  cached_input_price_per_1m: null as number | null,
  output_price_per_1m: null as number | null,
  currency: 'USD',
})
const editBusy = ref(false)

function openEdit(row: LlmEndpoint | null) {
  editing.value = row
  Object.assign(draft, {
    name: row?.name ?? '',
    description: row?.description ?? '',
    base_url: row?.base_url ?? '',
    model: row?.model ?? '',
    api_key: '',
    input_price_per_1m: row?.input_price_per_1m ?? null,
    cached_input_price_per_1m: row?.cached_input_price_per_1m ?? null,
    output_price_per_1m: row?.output_price_per_1m ?? null,
    currency: row?.currency || 'USD',
  })
  showEdit.value = true
}

function formatPricing(row: LlmEndpoint): string {
  const parts: string[] = []
  const cur = row.currency || 'USD'
  if (row.input_price_per_1m != null) parts.push(`in ${row.input_price_per_1m}`)
  if (row.cached_input_price_per_1m != null) parts.push(`cache ${row.cached_input_price_per_1m}`)
  if (row.output_price_per_1m != null) parts.push(`out ${row.output_price_per_1m}`)
  return parts.length ? `${parts.join(' / ')} ${cur}/1M` : '—'
}

async function saveEndpoint() {
  editBusy.value = true
  try {
    const body = {
      name: draft.name.trim(),
      description: draft.description.trim(),
      base_url: draft.base_url.trim(),
      model: draft.model.trim(),
      // Left empty on an edit: keep the stored key.
      api_key: draft.api_key.trim() || (editing.value ? null : ''),
      input_price_per_1m: draft.input_price_per_1m,
      cached_input_price_per_1m: draft.cached_input_price_per_1m,
      output_price_per_1m: draft.output_price_per_1m,
      currency: draft.currency.trim() || 'USD',
    }
    if (editing.value) await api.put(`/llm-endpoints/${editing.value.id}`, body)
    else await api.post('/llm-endpoints', body)
    showEdit.value = false
    endpoints.value = (await api.get('/llm-endpoints')).data
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  } finally {
    editBusy.value = false
  }
}

async function clearKey(row: LlmEndpoint) {
  await api.put(`/llm-endpoints/${row.id}`, { ...row, api_key: '' })
  endpoints.value = (await api.get('/llm-endpoints')).data
}

async function remove(row: LlmEndpoint) {
  try {
    await ElMessageBox.confirm(t('settings.llm.deleteConfirm', { name: row.name }), t('settings.delete'), {
      confirmButtonText: t('settings.delete'),
      cancelButtonText: t('common.cancel'),
      type: 'warning',
    })
  } catch {
    return
  }
  try {
    await api.delete(`/llm-endpoints/${row.id}`)
    endpoints.value = (await api.get('/llm-endpoints')).data
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.llm.deleteFailed')))
  }
}

const tests = reactive<Record<number, LlmTest | 'running'>>({})
async function test(row: LlmEndpoint) {
  tests[row.id] = 'running'
  try {
    tests[row.id] = (await api.post(`/llm-endpoints/${row.id}/test`)).data
  } catch (error) {
    tests[row.id] = { ok: false, message: apiErrorText(error, t('settings.checkFailed')), seconds: null, reply: '' }
  }
}

function usedBy(row: LlmEndpoint): string {
  return row.used_by
    .map((u) => (u === 'reports' ? t('settings.llm.usedByReports') : u.replace(/^policy:/, '')))
    .join(', ')
}
</script>

<template>
  <div class="page">
    <h1 class="page-title">{{ t('settings.title') }}
      <InfoHint :width="380">{{ t('settings.about') }}</InfoHint>
    </h1>

    <el-skeleton v-if="!settings && first.loading" :rows="6" animated />
    <el-alert v-else-if="first.error" type="error" :closable="false" :title="first.error" />

    <template v-if="settings">
      <el-tabs v-model="activeTab" class="settings-tabs">
        <el-tab-pane :label="t('settings.tabs.integrations')" name="integrations" />
        <el-tab-pane :label="t('settings.tabs.llm')" name="llm" />
        <el-tab-pane :label="t('settings.tabs.agentHosting')" name="agent_hosting" />
        <el-tab-pane :label="t('settings.tabs.arena')" name="arena" />
      </el-tabs>

      <!-- Tab 1: Integrations -->
      <el-card v-if="activeTab === 'integrations'" shadow="never" class="block">
        <h3>{{ t('settings.platforms') }}</h3>
        <p class="muted small">{{ t('settings.platformsAbout') }}</p>
        <el-form label-position="top" @submit.prevent="save">
          <el-form-item :label="t('settings.victorialogs')">
            <div class="row">
              <el-input v-model="form.victorialogs_url" class="mono"
                :placeholder="settings.victorialogs_install || 'http://victorialogs.logging:9428'" clearable />
              <el-button :loading="checking.victorialogs" @click="check('victorialogs')">
                {{ t('settings.check') }}</el-button>
            </div>
            <div class="muted small">
              {{ t('settings.victorialogsHint') }}
              <template v-if="settings.victorialogs_install && !form.victorialogs_url">
                {{ t('settings.usingInstall', { value: settings.victorialogs_install }) }}
              </template>
            </div>
            <p v-if="checks.victorialogs" :class="checks.victorialogs.ok ? 'ok' : 'bad'">
              {{ checks.victorialogs.message }}</p>
          </el-form-item>

          <el-form-item :label="t('settings.catalog')">
            <div class="row">
              <el-input v-model="form.catalog_url" class="mono" placeholder="http://catalog.example:31556" clearable />
              <el-button :loading="checking.catalog" @click="check('catalog')">{{ t('settings.check') }}</el-button>
            </div>
            <div class="muted small">
              {{ t('settings.catalogHint') }}
              {{ t('settings.catalogReads', { value: settings.catalog_index_url || '—' }) }}
            </div>
            <p v-if="checks.catalog" :class="checks.catalog.ok ? 'ok' : 'bad'">{{ checks.catalog.message }}</p>
          </el-form-item>

          <el-form-item :label="t('settings.catalogKey')">
            <div class="row">
              <el-input v-model="form.catalog_token" type="password" show-password class="mono"
                autocomplete="new-password"
                :placeholder="settings.catalog_has_token ? t('settings.keySet') : t('settings.keyUnset')" />
              <el-button v-if="settings.catalog_has_token" type="danger" plain @click="clearToken">
                {{ t('settings.clearKey') }}</el-button>
            </div>
            <div class="muted small">{{ t('settings.catalogKeyHint') }}</div>
          </el-form-item>
          <el-button type="primary" :loading="saving" :disabled="!dirty" @click="save">
            {{ t('common.save') }}</el-button>
          <el-tag v-if="settings.catalog_writable" type="success" size="small" class="tag">
            {{ t('settings.publishOn') }}</el-tag>
        </el-form>

        <h4 class="uses">{{ t('settings.linkRules') }}</h4>
        <p class="muted small">{{ t('settings.linkRulesHint') }}</p>
        <p v-if="!rules.length" class="muted small">{{ t('settings.linkNone') }}</p>
        <div v-for="(rule, i) in rules" :key="i" class="rule">
          <el-input v-model="rule.from" class="mono" :placeholder="t('settings.linkFrom')"
            :aria-label="t('settings.linkFrom')" />
          <span class="arrow">→</span>
          <el-input v-model="rule.to" class="mono" :placeholder="t('settings.linkTo')"
            :aria-label="t('settings.linkTo')" />
          <el-button type="danger" plain @click="rules.splice(i, 1)">{{ t('settings.delete') }}</el-button>
        </div>
        <div class="rule-actions">
          <el-button @click="rules.push({ from: '', to: '' })">{{ t('settings.linkAdd') }}</el-button>
          <el-button type="primary" :loading="savingRules" :disabled="!rulesDirty || !rulesComplete"
            @click="saveRules">{{ t('settings.linkSave') }}</el-button>
        </div>
      </el-card>

      <!-- Tab 2: LLM Endpoints & Cache-Aware Pricing -->
      <el-card v-if="activeTab === 'llm'" shadow="never" class="block">
        <div class="head">
          <h3>{{ t('settings.llm.title') }}</h3>
          <el-button type="primary" size="small" @click="openEdit(null)">{{ t('settings.llm.add') }}</el-button>
        </div>
        <p class="muted small">{{ t('settings.llm.about') }}</p>
        <el-table :data="endpoints" :empty-text="t('settings.llm.empty')">
          <el-table-column :label="t('settings.llm.name')" min-width="140">
            <template #default="{ row }">
              <b>{{ row.name }}</b>
              <div v-if="row.description" class="muted small">{{ row.description }}</div>
            </template>
          </el-table-column>
          <el-table-column :label="t('settings.llm.address')" min-width="220">
            <template #default="{ row }">
              <div class="mono small">{{ row.base_url }}</div>
              <div class="mono small muted">{{ row.model }}</div>
            </template>
          </el-table-column>
          <el-table-column :label="t('settings.llm.pricing')" min-width="190">
            <template #default="{ row }">
              <span class="mono small">{{ formatPricing(row) }}</span>
            </template>
          </el-table-column>
          <el-table-column :label="t('settings.llm.key')" width="90">
            <template #default="{ row }">
              <el-tag v-if="row.has_api_key" size="small" type="success">{{ t('settings.keySetShort') }}</el-tag>
              <span v-else class="muted small">{{ t('settings.llm.noKey') }}</span>
            </template>
          </el-table-column>
          <el-table-column :label="t('settings.llm.usedBy')" min-width="130">
            <template #default="{ row }">
              <span v-if="row.used_by.length" class="small">{{ usedBy(row) }}</span>
              <span v-else class="muted small">—</span>
            </template>
          </el-table-column>
          <el-table-column width="220" align="right">
            <template #default="{ row }">
              <el-button size="small" :loading="tests[row.id] === 'running'" @click="test(row)">
                {{ t('settings.llm.test') }}</el-button>
              <el-button size="small" @click="openEdit(row)">{{ t('settings.edit') }}</el-button>
              <el-button size="small" type="danger" plain :disabled="row.used_by.length > 0"
                :title="row.used_by.length ? t('settings.llm.inUse') : ''" @click="remove(row)">
                {{ t('settings.delete') }}</el-button>
            </template>
          </el-table-column>
        </el-table>
        <div v-for="row in endpoints" :key="`t${row.id}`">
          <p v-if="tests[row.id] && tests[row.id] !== 'running'"
            :class="(tests[row.id] as LlmTest).ok ? 'ok' : 'bad'" class="small">
            <b>{{ row.name }}:</b> {{ (tests[row.id] as LlmTest).message }}
            <span v-if="(tests[row.id] as LlmTest).reply" class="muted">
              — “{{ (tests[row.id] as LlmTest).reply }}”</span>
          </p>
        </div>

        <h4 class="uses">{{ t('settings.llm.uses') }}</h4>
        <el-form label-position="left" label-width="160px">
          <el-form-item :label="t('settings.llm.reports')">
            <el-select :model-value="settings.reports_llm_endpoint_id" clearable
              :placeholder="t('settings.llm.none')" style="width: 280px"
              @update:model-value="(v: number | '' | null) => setReportsEndpoint(v === '' ? null : v)">
              <el-option v-for="e in endpoints" :key="e.id" :label="e.name" :value="e.id" />
            </el-select>
            <span class="muted small hint">{{ t('settings.llm.reportsHint') }}</span>
          </el-form-item>
        </el-form>
      </el-card>

      <!-- Tab 3: Agent Hosting Global Caps -->
      <el-card v-if="activeTab === 'agent_hosting'" shadow="never" class="block">
        <h3>{{ t('settings.hosting.title') }}</h3>
        <p class="muted small">{{ t('settings.hosting.about') }}</p>
        <el-form label-position="top" @submit.prevent="saveHosting">
          <div class="grid-3">
            <el-form-item :label="t('settings.hosting.selfService')">
              <el-switch v-model="hostingForm.self_service_registration" />
            </el-form-item>
            <el-form-item :label="t('settings.hosting.allowExternal')">
              <el-switch v-model="hostingForm.allow_external_agents" />
            </el-form-item>
            <el-form-item :label="t('settings.hosting.requireDigest')">
              <el-switch v-model="hostingForm.require_digest_pinning" />
            </el-form-item>
          </div>
          <div class="grid-2">
            <el-form-item :label="t('settings.hosting.defaultCpu')">
              <el-input-number v-model="hostingForm.default_cpu_cores" :min="0.5" :max="64" :step="0.5" />
            </el-form-item>
            <el-form-item :label="t('settings.hosting.maxCpu')">
              <el-input-number v-model="hostingForm.max_cpu_cores" :min="0.5" :max="128" :step="1" />
            </el-form-item>
            <el-form-item :label="t('settings.hosting.defaultMem')">
              <el-input-number v-model="hostingForm.default_memory_gib" :min="1" :max="256" :step="1" />
            </el-form-item>
            <el-form-item :label="t('settings.hosting.maxMem')">
              <el-input-number v-model="hostingForm.max_memory_gib" :min="1" :max="512" :step="1" />
            </el-form-item>
            <el-form-item :label="t('settings.hosting.defaultStorage')">
              <el-input-number v-model="hostingForm.default_storage_gib" :min="1" :max="500" :step="1" />
            </el-form-item>
            <el-form-item :label="t('settings.hosting.maxStorage')">
              <el-input-number v-model="hostingForm.max_storage_gib" :min="1" :max="2000" :step="5" />
            </el-form-item>
            <el-form-item :label="t('settings.hosting.defaultTimeout')">
              <el-input-number v-model="hostingForm.default_timeout_hours" :min="0.5" :max="168" :step="0.5" />
            </el-form-item>
            <el-form-item :label="t('settings.hosting.maxTimeout')">
              <el-input-number v-model="hostingForm.max_timeout_hours" :min="0.5" :max="336" :step="1" />
            </el-form-item>
            <el-form-item :label="t('settings.hosting.maxAgentsPerUser')">
              <el-input-number v-model="hostingForm.max_agents_per_user" :min="1" :max="200" :step="1" />
            </el-form-item>
          </div>
          <el-form-item :label="t('settings.hosting.allowedRegistries')">
            <el-input
              v-model="hostingForm.allowed_registries_text"
              type="textarea"
              :rows="3"
              class="mono"
              :placeholder="t('settings.hosting.allowedRegistriesHint')"
            />
          </el-form-item>
          <el-button type="primary" :loading="savingHosting" @click="saveHosting">
            {{ t('common.save') }}
          </el-button>
        </el-form>
      </el-card>

      <!-- Tab 4: Arena Defaults & Option B Smoke-Check -->
      <el-card v-if="activeTab === 'arena'" shadow="never" class="block">
        <h3>{{ t('settings.arena.title') }}</h3>
        <p class="muted small">{{ t('settings.arena.about') }}</p>
        <el-form label-position="top" @submit.prevent="saveArena">
          <div class="grid-2">
            <el-form-item :label="t('settings.arena.smokeMachine')">
              <el-select
                v-model="arenaForm.smoke_check_machine"
                filterable
                allow-create
                clearable
                :placeholder="t('settings.arena.smokeMachineHint')"
                style="width: 100%"
              >
                <el-option
                  v-for="m in machines"
                  :key="m.id"
                  :label="`${m.name} (${m.gpu_count}x ${m.gpu_type || 'CPU'})`"
                  :value="m.name"
                />
              </el-select>
            </el-form-item>
            <el-form-item :label="t('settings.arena.smokeBenchmark')">
              <el-input v-model="arenaForm.smoke_check_benchmark_slug" class="mono" />
            </el-form-item>
            <el-form-item :label="t('settings.arena.smokeTimeout')">
              <el-input-number v-model="arenaForm.smoke_check_timeout_minutes" :min="1" :max="120" />
            </el-form-item>
            <el-form-item :label="t('settings.arena.smokeMaxConcurrent')">
              <el-input-number v-model="arenaForm.smoke_check_max_concurrent" :min="1" :max="32" />
            </el-form-item>
            <el-form-item :label="t('settings.arena.defaultMaxRuns')">
              <el-input-number v-model="arenaForm.default_max_concurrent_runs" :min="1" :max="64" />
            </el-form-item>
            <el-form-item :label="t('settings.arena.defaultMaxPerAgent')">
              <el-input-number v-model="arenaForm.default_max_concurrent_per_agent" :min="1" :max="32" />
            </el-form-item>
          </div>
          <el-form-item :label="t('settings.arena.requireSmoke')">
            <el-switch v-model="arenaForm.require_smoke_check_to_enroll" />
          </el-form-item>
          <el-button type="primary" :loading="savingArena" @click="saveArena">
            {{ t('common.save') }}
          </el-button>
        </el-form>
      </el-card>
    </template>

    <el-dialog v-model="showEdit" :title="editing ? t('settings.llm.editTitle') : t('settings.llm.addTitle')"
      width="560px">
      <el-form label-position="top" @submit.prevent="saveEndpoint">
        <el-form-item :label="t('settings.llm.name')">
          <el-input v-model="draft.name" placeholder="glm-5" />
        </el-form-item>
        <el-form-item :label="t('settings.llm.baseUrl')">
          <el-input v-model="draft.base_url" class="mono" placeholder="https://llm.example.com/v1" />
          <div class="muted small">{{ t('settings.llm.baseUrlHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('settings.llm.model')">
          <el-input v-model="draft.model" class="mono" placeholder="glm-5" />
        </el-form-item>
        <el-form-item :label="t('settings.llm.key')">
          <el-input v-model="draft.api_key" type="password" show-password class="mono" autocomplete="new-password"
            :placeholder="editing?.has_api_key ? t('settings.keySet') : t('settings.llm.keyOptional')" />
          <div v-if="editing?.has_api_key" class="muted small">
            {{ t('settings.llm.keepKey') }}
            <el-button link type="danger" size="small" @click="clearKey(editing); showEdit = false">
              {{ t('settings.clearKey') }}</el-button>
          </div>
        </el-form-item>
        <el-divider content-position="left">{{ t('settings.llm.pricingSection') }}</el-divider>
        <div class="grid-2">
          <el-form-item :label="t('settings.llm.inputPrice')">
            <el-input-number v-model="draft.input_price_per_1m" :min="0" :precision="4" :step="0.1"
              controls-position="right" style="width: 100%" />
          </el-form-item>
          <el-form-item :label="t('settings.llm.cachedInputPrice')">
            <el-input-number v-model="draft.cached_input_price_per_1m" :min="0" :precision="4" :step="0.05"
              controls-position="right" style="width: 100%" />
          </el-form-item>
          <el-form-item :label="t('settings.llm.outputPrice')">
            <el-input-number v-model="draft.output_price_per_1m" :min="0" :precision="4" :step="0.5"
              controls-position="right" style="width: 100%" />
          </el-form-item>
          <el-form-item :label="t('settings.llm.currency')">
            <el-input v-model="draft.currency" class="mono" placeholder="USD" />
          </el-form-item>
        </div>
        <el-form-item :label="t('settings.llm.description')">
          <el-input v-model="draft.description" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="showEdit = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :loading="editBusy"
          :disabled="!draft.name.trim() || !draft.base_url.trim() || !draft.model.trim()"
          @click="saveEndpoint">{{ t('common.save') }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.settings-tabs {
  margin-bottom: 16px;
  max-width: 1060px;
}
.block {
  margin-bottom: 20px;
  max-width: 1060px;
}
.block h3 {
  margin: 0 0 4px;
}
.head {
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.row {
  display: flex;
  gap: 8px;
  width: 100%;
  max-width: 640px;
}
.grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 8px 16px;
}
.grid-3 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 8px 16px;
}
.small {
  font-size: 12px;
  line-height: 1.5;
}
.hint {
  margin-left: 10px;
}
.tag {
  margin-left: 10px;
}
.uses {
  margin: 20px 0 8px;
}
.rule {
  display: flex;
  gap: 8px;
  align-items: center;
  max-width: 900px;
  margin-bottom: 8px;
}
.arrow {
  color: var(--el-text-color-secondary);
}
.rule-actions {
  margin-top: 4px;
}
.ok {
  color: var(--el-color-success);
  margin: 4px 0 0;
}
.bad {
  color: var(--el-color-danger);
  margin: 4px 0 0;
}
</style>
