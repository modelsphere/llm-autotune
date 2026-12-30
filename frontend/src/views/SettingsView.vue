<script setup lang="ts">
/** Settings (admins): categorized site-wide configuration across Integrations,
 *  LLM Endpoints with optional rates, Agent Hosting caps, and
 *  TuningAgent Arena defaults. */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  api,
  type AgentHostingSettings,
  type ArenaSettings,
  type LlmEndpoint,
  type LlmTest,
  type PlatformCheck,
  type PlatformSettings,
} from '../api/client'
import AgentDefaultSettings from '../components/AgentDefaultSettings.vue'
import InfoHint from '../components/InfoHint.vue'
import SettingsRow from '../components/SettingsRow.vue'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { useFirstLoad } from '../utils/load'

const { t } = useI18n()
const route = useRoute()
const router = useRouter()

type SettingsTab = 'integrations' | 'llm' | 'agent_hosting' | 'arena'
const VALID_TABS: SettingsTab[] = ['integrations', 'llm', 'agent_hosting', 'arena']
const activeTab = computed<SettingsTab>({
  get() {
    const tab = route.query.tab as SettingsTab
    return VALID_TABS.includes(tab) ? tab : 'integrations'
  },
  set(tab) {
    if (tab !== route.query.tab) {
      router.push({ query: { ...route.query, tab: tab === 'integrations' ? undefined : tab } })
    }
  },
})

const settings = ref<PlatformSettings | null>(null)
const endpoints = ref<LlmEndpoint[]>([])
const form = reactive({ victorialogs_url: '', catalog_url: '', catalog_token: '' })
const saving = ref(false)
const checks = reactive<Record<string, PlatformCheck | null>>({ victorialogs: null, catalog: null })
const checking = reactive<Record<string, boolean>>({ victorialogs: false, catalog: false })

const hostingForm = reactive<AgentHostingSettings>({
  llm_endpoint: null,
  allow_self_service_registration: true,
  require_digest_pin: false,
  allowed_image_registries: [],
  max_agent_kinds_per_user: 5,
  max_versions_per_kind: 10,
  max_containers_per_agent: 4,
  max_container_cpu_cores: 4,
  max_container_memory_gi: 8,
  max_pod_cpu_cores: 8,
  max_pod_memory_gi: 16,
  volume_gi: 10,
})
const registryText = ref('')
const savingHosting = ref(false)

const arenaForm = reactive<ArenaSettings>({
  max_enrollments_per_user: 3,
  max_concurrent_per_user: 2,
  smoke_check_timeout_minutes: 10,
  smoke_check_max_concurrent: 2,
  default_max_concurrent_runs: 4,
  default_max_concurrent_per_agent: 2,
})
const savingArena = ref(false)

// Only copy fields exposed by this form. Other categories and deployment fields
// can change independently while the admin has an unsaved draft.
function applyHosting(hosting: AgentHostingSettings) {
  const fields = Object.keys(hostingForm) as (keyof AgentHostingSettings)[]
  Object.assign(hostingForm, Object.fromEntries(fields.map(key => [key, hosting[key]])))
  registryText.value = hostingForm.allowed_image_registries.join('\n')
}

function applyArena(arena: ArenaSettings) {
  const fields = Object.keys(arenaForm) as (keyof ArenaSettings)[]
  Object.assign(arenaForm, Object.fromEntries(fields.map(key => [key, arena[key]])))
}

const rules = ref<{ from: string; to: string }[]>([])
const rulesDirty = computed(
  () => JSON.stringify(rules.value) !== JSON.stringify(settings.value?.catalog_url_rewrites ?? []),
)
const rulesComplete = computed(() => rules.value.every((r) => r.from.trim() && r.to.trim()))

function applyIntegrations(data: PlatformSettings) {
  form.victorialogs_url = data.victorialogs_url
  form.catalog_url = data.catalog_url
  form.catalog_token = ''
  rules.value = data.catalog_url_rewrites.map((r) => ({ ...r }))
}

async function load() {
  const [s, e] = await Promise.all([
    api.get<PlatformSettings>('/settings'),
    api.get<LlmEndpoint[]>('/llm-endpoints'),
  ])
  settings.value = s.data
  endpoints.value = e.data
  applyIntegrations(s.data)
  reportsEndpoint.value = s.data.reports_llm_endpoint_id
  if (s.data.categories) {
    applyHosting(s.data.categories.agent_hosting)
    applyArena(s.data.categories.arena)
  }
}
const first = useFirstLoad(load)
onMounted(first.run)

const dirty = computed(
  () =>
    !!settings.value &&
    (form.victorialogs_url.trim() !== settings.value.victorialogs_url ||
      form.catalog_url.trim().replace(/\/+$/, '') !== settings.value.catalog_url ||
      form.catalog_token.trim() !== '' || rulesDirty.value),
)

async function save() {
  if (!dirty.value || !rulesComplete.value) return
  saving.value = true
  try {
    const { data } = await api.put<PlatformSettings>('/settings', {
      victorialogs_url: form.victorialogs_url.trim() === settings.value?.victorialogs_url
        ? undefined : form.victorialogs_url.trim(),
      catalog_url: form.catalog_url.trim() === settings.value?.catalog_url ? undefined : form.catalog_url.trim(),
      catalog_token: form.catalog_token.trim() || undefined,
      catalog_url_rewrites: rulesDirty.value
        ? rules.value.map((r) => ({ from: r.from.trim(), to: r.to.trim() }))
        : undefined,
    })
    settings.value = data
    applyIntegrations(data)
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
    const registries = registryText.value
      .split(/[\n,]/)
      .map((s) => s.trim())
      .filter(Boolean)
    const { llm_endpoint, ...limits } = hostingForm
    const endpoint = llm_endpoint == null ? { clear_llm_endpoint: true } : { llm_endpoint }
    const { data } = await api.put<AgentHostingSettings>('/settings/categories/agent_hosting', {
      ...limits, ...endpoint, allowed_image_registries: registries,
    })
    applyHosting(data)
    if (settings.value?.categories) settings.value.categories.agent_hosting = data
    await refreshEndpoints()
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
    const { data } = await api.put<ArenaSettings>('/settings/categories/arena', arenaForm)
    applyArena(data)
    if (settings.value?.categories) settings.value.categories.arena = data
    ElMessage.success(t('settings.saved'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  } finally {
    savingArena.value = false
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
  try {
    settings.value = (await api.put('/settings', { catalog_token: '' })).data
    form.catalog_token = ''
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  }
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

// -- LLM endpoints and saved assignments ---------------------------------------------

const reportsEndpoint = ref<number | null>(null)
const savingReports = ref(false)
const savedHostingEndpoint = computed(() => endpoints.value.find(ep => ep.used_by.includes('agent_hosting')))

function endpointLabel(ep: LlmEndpoint): string {
  return `${ep.name} (${ep.model})`
}

async function refreshEndpoints() {
  endpoints.value = (await api.get<LlmEndpoint[]>('/llm-endpoints')).data
}

async function saveReports() {
  savingReports.value = true
  try {
    const id = reportsEndpoint.value
    const body = id == null ? { clear_reports_llm_endpoint: true } : { reports_llm_endpoint_id: id }
    const { data } = await api.put<PlatformSettings>('/settings', body)
    settings.value = data
    reportsEndpoint.value = data.reports_llm_endpoint_id
    await refreshEndpoints()
    ElMessage.success(t('settings.saved'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  } finally {
    savingReports.value = false
  }
}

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
const addForHosting = ref(false)

function openEdit(row: LlmEndpoint | null, forHosting = false) {
  addForHosting.value = forHosting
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

function hasRates(row: LlmEndpoint): boolean {
  return [row.input_price_per_1m, row.cached_input_price_per_1m, row.output_price_per_1m]
    .some((rate) => rate != null)
}

function formatPricing(row: LlmEndpoint): string {
  const parts: string[] = []
  const cur = row.currency || 'USD'
  if (row.input_price_per_1m != null) parts.push(`${t('settings.llm.inputPrice')} ${row.input_price_per_1m}`)
  if (row.cached_input_price_per_1m != null) parts.push(`${t('settings.llm.cachedInputPrice')} ${row.cached_input_price_per_1m}`)
  if (row.output_price_per_1m != null) parts.push(`${t('settings.llm.outputPrice')} ${row.output_price_per_1m}`)
  return parts.length ? `${parts.join(' · ')} ${cur}` : t('settings.llm.tokensOnly')
}

async function saveEndpoint() {
  if (!draft.name.trim() || !draft.base_url.trim() || !draft.model.trim() || editBusy.value) return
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
    const { data } = editing.value
      ? await api.put<LlmEndpoint>(`/llm-endpoints/${editing.value.id}`, body)
      : await api.post<LlmEndpoint>('/llm-endpoints', body)
    endpoints.value = [...endpoints.value.filter(ep => ep.id !== data.id), data]
      .sort((a, b) => a.name.localeCompare(b.name))
    delete tests[data.id]
    if (addForHosting.value) hostingForm.llm_endpoint = data.id
    showEdit.value = false
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  } finally {
    editBusy.value = false
  }
}

async function clearKey(row: LlmEndpoint) {
  try {
    await ElMessageBox.confirm(t('settings.llm.clearKeyConfirm', { name: row.name }), t('settings.clearKey'), {
      confirmButtonText: t('settings.clearKey'),
      cancelButtonText: t('common.cancel'),
      type: 'warning',
    })
  } catch {
    return
  }
  try {
    await api.put(`/llm-endpoints/${row.id}`, { ...row, api_key: '' })
    showEdit.value = false
    delete tests[row.id]
    await refreshEndpoints()
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('settings.saveFailed')))
  }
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
    endpoints.value = endpoints.value.filter(ep => ep.id !== row.id)
    if (reportsEndpoint.value === row.id) reportsEndpoint.value = settings.value?.reports_llm_endpoint_id ?? null
    if (hostingForm.llm_endpoint === row.id) hostingForm.llm_endpoint = savedHostingEndpoint.value?.id ?? null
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

function usageLabel(usage: string): string {
  if (usage === 'reports') return t('settings.llm.reports')
  if (usage === 'agent_hosting') return t('settings.tabs.agentHosting')
  return usage.replace(/^policy:/, '')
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

      <AgentDefaultSettings v-if="activeTab === 'agent_hosting'" class="block" />
      <el-card v-if="activeTab === 'integrations'" shadow="never" class="block">
        <div class="head">
          <h3>{{ t('settings.platforms') }}<InfoHint>{{ t('settings.platformsAbout') }}</InfoHint></h3>
          <el-tag v-if="settings.catalog_writable" type="success" size="small">{{ t('settings.publishOn') }}</el-tag>
        </div>
        <el-form @submit.prevent="save">
          <SettingsRow :label="t('settings.victorialogs')" :hint="t('settings.victorialogsHint')">
            <el-input v-model="form.victorialogs_url" class="mono" clearable
              :placeholder="settings.victorialogs_install || 'http://victorialogs.logging:9428'"
              @input="checks.victorialogs = null" />
            <el-button :loading="checking.victorialogs" @click="check('victorialogs')">
              {{ t('settings.check') }}
            </el-button>
            <div v-if="checks.victorialogs" class="result" :class="checks.victorialogs.ok ? 'ok' : 'bad'">
              {{ checks.victorialogs.message }}
            </div>
          </SettingsRow>
          <SettingsRow :label="t('settings.catalog')"
            :hint="t('settings.catalogHint') + ' ' + t('settings.catalogReads', { value: settings.catalog_index_url || '—' })">
            <el-input v-model="form.catalog_url" class="mono" placeholder="http://catalog.example:31556"
              clearable @input="checks.catalog = null" />
            <el-button :loading="checking.catalog" @click="check('catalog')">{{ t('settings.check') }}</el-button>
            <div v-if="checks.catalog" class="result" :class="checks.catalog.ok ? 'ok' : 'bad'">
              {{ checks.catalog.message }}
            </div>
          </SettingsRow>
          <SettingsRow :label="t('settings.catalogKey')" :hint="t('settings.catalogKeyHint')">
            <el-input v-model="form.catalog_token" type="password" show-password class="mono"
              autocomplete="new-password" @input="checks.catalog = null"
              :placeholder="settings.catalog_has_token ? t('settings.keySetShort') : t('settings.keyUnset')" />
            <el-button v-if="settings.catalog_has_token" type="danger" plain @click="clearToken">
              {{ t('settings.clearKey') }}
            </el-button>
          </SettingsRow>

          <div class="head subsection">
            <h3>{{ t('settings.linkRules') }}<InfoHint>{{ t('settings.linkRulesHint') }}</InfoHint></h3>
            <el-button :disabled="rules.length >= 50" @click="rules.push({ from: '', to: '' })">
              {{ t('settings.linkAdd') }}
            </el-button>
          </div>
          <div v-if="!rules.length" class="empty muted">{{ t('settings.linkNone') }}</div>
          <div v-for="(rule, i) in rules" :key="i" class="rule">
            <SettingsRow :label="t('settings.linkFrom', { n: i + 1 })">
              <el-input v-model="rule.from" class="mono" />
              <el-button type="danger" plain @click="rules.splice(i, 1)">{{ t('settings.delete') }}</el-button>
            </SettingsRow>
            <SettingsRow :label="t('settings.linkTo', { n: i + 1 })">
              <el-input v-model="rule.to" class="mono" />
            </SettingsRow>
          </div>
          <div class="actions">
            <el-button type="primary" :loading="saving" :disabled="!dirty || !rulesComplete" native-type="submit">
              {{ t('common.save') }}
            </el-button>
          </div>
        </el-form>
      </el-card>

      <el-card v-else-if="activeTab === 'llm'" shadow="never" class="block">
        <div class="head">
          <h3>{{ t('settings.llm.title') }}<InfoHint>{{ t('settings.llm.about') }}</InfoHint></h3>
          <el-button type="primary" @click="openEdit(null)">{{ t('settings.llm.add') }}</el-button>
        </div>
        <div v-if="!endpoints.length" class="empty muted">{{ t('settings.llm.empty') }}</div>
        <table v-else class="registry" :aria-label="t('settings.llm.title')">
          <thead>
            <tr>
              <th scope="col">{{ t('settings.llm.name') }}</th>
              <th scope="col">{{ t('settings.llm.address') }}</th>
              <th scope="col">{{ t('settings.llm.usedBy') }}<InfoHint>{{ t('settings.llm.inUse') }}</InfoHint></th>
              <th scope="col">{{ t('settings.llm.key') }}</th>
              <th scope="col">{{ t('settings.llm.pricing') }}<InfoHint>{{ t('settings.llm.rateHint') }}</InfoHint></th>
              <th scope="col" class="commands">{{ t('settings.llm.actions') }}</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="row in endpoints" :key="row.id">
              <th scope="row">
                {{ row.name }}<InfoHint v-if="row.description">{{ row.description }}</InfoHint>
              </th>
              <td class="address">
                <div>{{ row.model }}</div>
                <div class="mono muted">{{ row.base_url }}</div>
              </td>
              <td class="references">
                <div v-if="row.used_by.length" class="usage">
                  <el-tag v-for="usage in row.used_by" :key="usage" size="small">{{ usageLabel(usage) }}</el-tag>
                </div>
                <span v-else class="muted">—</span>
              </td>
              <td :data-label="t('settings.llm.key')">
                <el-tag v-if="row.has_api_key" size="small" type="success">{{ t('settings.keySetShort') }}</el-tag>
                <span v-else class="muted">{{ t('settings.llm.noKey') }}</span>
              </td>
              <td :data-label="t('settings.llm.pricing')">
                <template v-if="hasRates(row)">
                  {{ row.currency }} {{ row.input_price_per_1m ?? '—' }} / {{ row.output_price_per_1m ?? '—' }}<InfoHint>{{ formatPricing(row) }}</InfoHint>
                </template>
                <span v-else class="muted">{{ t('settings.llm.tokensOnly') }}</span>
              </td>
              <td class="commands">
                <el-button link type="primary" :loading="tests[row.id] === 'running'" @click="test(row)">
                  {{ t('settings.llm.test') }}
                </el-button>
                <el-button link type="primary" @click="openEdit(row)">{{ t('settings.edit') }}</el-button>
                <el-button link type="danger" :disabled="row.used_by.length > 0" @click="remove(row)">
                  {{ t('settings.delete') }}
                </el-button>
              </td>
            </tr>
          </tbody>
        </table>
        <template v-for="row in endpoints" :key="row.id">
          <div v-if="tests[row.id] && tests[row.id] !== 'running'" class="result"
            :class="(tests[row.id] as LlmTest).ok ? 'ok' : 'bad'">
            <strong>{{ row.name }}</strong> · {{ (tests[row.id] as LlmTest).message }}
            <span v-if="(tests[row.id] as LlmTest).reply" class="muted">
              “{{ (tests[row.id] as LlmTest).reply }}”
            </span>
          </div>
        </template>

        <div class="head subsection">
          <h3>{{ t('settings.llm.defaults') }}</h3>
        </div>
        <el-form @submit.prevent="saveReports">
          <SettingsRow :label="t('settings.llm.reports')" :hint="t('settings.llm.reportsHint')">
            <el-select v-model="reportsEndpoint" clearable filterable :value-on-clear="null"
              :placeholder="t('settings.hosting.noDefault')">
              <el-option v-for="ep in endpoints" :key="ep.id" :label="endpointLabel(ep)" :value="ep.id" />
            </el-select>
          </SettingsRow>
          <SettingsRow :label="t('settings.tabs.agentHosting')" :hint="t('settings.hosting.endpointHint')">
            <span class="saved-endpoint" :class="{ muted: !savedHostingEndpoint }">
              {{ savedHostingEndpoint ? endpointLabel(savedHostingEndpoint) : t('settings.hosting.noDefault') }}
            </span>
            <router-link class="configure" :to="{ query: { ...route.query, tab: 'agent_hosting' } }">
              {{ t('settings.llm.configureHosting') }}
            </router-link>
          </SettingsRow>
          <div class="actions">
            <el-button type="primary" :loading="savingReports" native-type="submit"
              :disabled="reportsEndpoint === settings.reports_llm_endpoint_id">{{ t('common.save') }}</el-button>
          </div>
        </el-form>
      </el-card>

      <el-card v-else-if="activeTab === 'agent_hosting'" shadow="never" class="block">
        <div class="head">
          <h3>{{ t('settings.hosting.title') }}<InfoHint>{{ t('settings.hosting.about') }}</InfoHint></h3>
        </div>
        <!-- Resource steppers allow arbitrary decimals within the Element Plus limits. -->
        <el-form novalidate @submit.prevent="saveHosting">
          <SettingsRow :label="t('settings.hosting.endpoint')" :hint="t('settings.hosting.endpointHint')">
            <el-select v-model="hostingForm.llm_endpoint" clearable filterable :value-on-clear="null"
              :placeholder="t('settings.hosting.noDefault')">
              <el-option v-for="ep in endpoints" :key="ep.id" :label="endpointLabel(ep)" :value="ep.id" />
            </el-select>
            <el-button @click="openEdit(null, true)">{{ t('settings.llm.add') }}</el-button>
          </SettingsRow>
          <SettingsRow :label="t('settings.hosting.selfService')" :hint="t('settings.hosting.selfServiceHint')">
            <el-switch v-model="hostingForm.allow_self_service_registration" />
          </SettingsRow>
          <SettingsRow :label="t('settings.hosting.requireDigest')" :hint="t('settings.hosting.requireDigestHint')">
            <el-switch v-model="hostingForm.require_digest_pin" />
          </SettingsRow>
          <SettingsRow :label="t('settings.hosting.maxAgentsPerUser')" :hint="t('settings.hosting.maxAgentsPerUserHint')">
            <el-input-number v-model="hostingForm.max_agent_kinds_per_user" :precision="0" :min="1" />
          </SettingsRow>
          <SettingsRow :label="t('settings.hosting.maxVersions')" :hint="t('settings.hosting.maxVersionsHint')">
            <el-input-number v-model="hostingForm.max_versions_per_kind" :precision="0" :min="1" />
          </SettingsRow>
          <details class="advanced">
            <summary>{{ t('settings.hosting.advanced') }}</summary>
            <SettingsRow :label="t('settings.hosting.maxContainers')" :hint="t('settings.hosting.maxContainersHint')">
              <el-input-number v-model="hostingForm.max_containers_per_agent" :precision="0" :min="1" :max="16" />
            </SettingsRow>
            <SettingsRow :label="t('settings.hosting.maxCpu')" :hint="t('settings.hosting.maxCpuHint')">
              <el-input-number v-model="hostingForm.max_container_cpu_cores" :min="0.01" :max="64" :step="0.5" />
            </SettingsRow>
            <SettingsRow :label="t('settings.hosting.maxMem')" :hint="t('settings.hosting.maxMemHint')">
              <el-input-number v-model="hostingForm.max_container_memory_gi" :min="0.01" :max="256" :step="0.5" />
            </SettingsRow>
            <SettingsRow :label="t('settings.hosting.maxPodCpu')" :hint="t('settings.hosting.maxPodCpuHint')">
              <el-input-number v-model="hostingForm.max_pod_cpu_cores" :min="0.01" :max="128" :step="0.5" />
            </SettingsRow>
            <SettingsRow :label="t('settings.hosting.maxPodMem')" :hint="t('settings.hosting.maxPodMemHint')">
              <el-input-number v-model="hostingForm.max_pod_memory_gi" :min="0.01" :max="512" :step="0.5" />
            </SettingsRow>
            <SettingsRow :label="t('settings.hosting.defaultStorage')" :hint="t('settings.hosting.defaultStorageHint')">
              <el-input-number v-model="hostingForm.volume_gi" :precision="0" :min="1" :max="500" />
            </SettingsRow>
            <SettingsRow :label="t('settings.hosting.allowedRegistries')" :hint="t('settings.hosting.allowedRegistriesHint')">
              <el-input v-model="registryText" type="textarea" :rows="3" class="mono" />
            </SettingsRow>
          </details>
          <div class="actions">
            <el-button type="primary" :loading="savingHosting" native-type="submit">{{ t('common.save') }}</el-button>
          </div>
        </el-form>
      </el-card>
      <el-card v-else-if="activeTab === 'arena'" shadow="never" class="block">
        <div class="head">
          <h3>{{ t('settings.arena.title') }}<InfoHint>{{ t('settings.arena.about') }}</InfoHint></h3>
        </div>
        <el-form @submit.prevent="saveArena">
          <SettingsRow :label="t('settings.arena.maxEnrollments')" :hint="t('settings.arena.maxEnrollmentsHint')">
            <el-input-number v-model="arenaForm.max_enrollments_per_user" :min="1" :precision="0" />
          </SettingsRow>
          <SettingsRow :label="t('settings.arena.maxConcurrent')" :hint="t('settings.arena.maxConcurrentHint')">
            <el-input-number v-model="arenaForm.max_concurrent_per_user" :min="1" :precision="0" />
          </SettingsRow>
          <SettingsRow :label="t('settings.arena.defaultMaxRuns')" :hint="t('settings.arena.defaultMaxRunsHint')">
            <el-input-number v-model="arenaForm.default_max_concurrent_runs"
              :min="1" :max="100" :precision="0" />
          </SettingsRow>
          <SettingsRow :label="t('settings.arena.defaultMaxPerAgent')" :hint="t('settings.arena.defaultMaxPerAgentHint')">
            <el-input-number v-model="arenaForm.default_max_concurrent_per_agent"
              :min="1" :max="50" :precision="0" />
          </SettingsRow>
          <details class="advanced">
            <summary>{{ t('settings.arena.advanced') }}</summary>
            <SettingsRow :label="t('settings.arena.smokeTimeout')" :hint="t('settings.arena.smokeTimeoutHint')">
              <el-input-number v-model="arenaForm.smoke_check_timeout_minutes"
                :min="1" :max="120" :precision="0" />
            </SettingsRow>
            <SettingsRow :label="t('settings.arena.smokeMaxConcurrent')" :hint="t('settings.arena.smokeMaxConcurrentHint')">
              <el-input-number v-model="arenaForm.smoke_check_max_concurrent" :min="1" :max="32" :precision="0" />
            </SettingsRow>
          </details>
          <div class="actions">
            <el-button type="primary" :loading="savingArena" native-type="submit">{{ t('common.save') }}</el-button>
          </div>
        </el-form>
      </el-card>
    </template>

    <el-dialog v-model="showEdit" :title="editing ? t('settings.llm.editTitle') : t('settings.llm.addTitle')"
      width="min(680px, 95vw)" top="5vh" destroy-on-close @closed="draft.api_key = ''">
      <el-form class="endpoint-form" novalidate @submit.prevent="saveEndpoint">
        <SettingsRow :label="t('settings.llm.name')" :hint="t('settings.llm.nameHint')">
          <el-input v-model="draft.name" maxlength="128" placeholder="glm-5" />
        </SettingsRow>
        <SettingsRow :label="t('settings.llm.baseUrl')" :hint="t('settings.llm.baseUrlHint')">
          <el-input v-model="draft.base_url" maxlength="512" class="mono" placeholder="https://llm.example.com/v1" />
        </SettingsRow>
        <SettingsRow :label="t('settings.llm.model')" :hint="t('settings.llm.modelHint')">
          <el-input v-model="draft.model" maxlength="255" class="mono" placeholder="glm-5" />
        </SettingsRow>
        <SettingsRow :label="t('settings.llm.key')" :hint="t('settings.llm.keepKey')">
          <el-input v-model="draft.api_key" type="password" show-password class="mono" autocomplete="new-password"
            :placeholder="editing?.has_api_key ? t('settings.keySetShort') : t('settings.llm.keyOptional')" />
          <el-button v-if="editing?.has_api_key" type="danger" plain @click="clearKey(editing)">
            {{ t('settings.clearKey') }}
          </el-button>
        </SettingsRow>
        <SettingsRow :label="t('settings.llm.description')">
          <el-input v-model="draft.description" />
        </SettingsRow>
        <details class="advanced" :open="editing != null && hasRates(editing)">
          <summary>{{ t('settings.llm.pricingSection') }}<InfoHint @click.prevent>{{ t('settings.llm.pricingHint') }}</InfoHint></summary>
          <SettingsRow :label="t('settings.llm.inputPrice')">
            <el-input-number v-model="draft.input_price_per_1m"
              :min="0" :precision="4" :step="0.1" controls-position="right" />
          </SettingsRow>
          <SettingsRow :label="t('settings.llm.cachedInputPrice')">
            <el-input-number v-model="draft.cached_input_price_per_1m"
              :min="0" :precision="4" :step="0.05" controls-position="right" />
          </SettingsRow>
          <SettingsRow :label="t('settings.llm.outputPrice')">
            <el-input-number v-model="draft.output_price_per_1m"
              :min="0" :precision="4" :step="0.5" controls-position="right" />
          </SettingsRow>
          <SettingsRow :label="t('settings.llm.currency')">
            <el-input v-model="draft.currency" class="mono" placeholder="USD" />
          </SettingsRow>
        </details>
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
.page { max-width: 1080px; }
.settings-tabs { margin-bottom: 4px; }
.head, .actions, .usage {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.head {
  min-height: 32px;
  justify-content: space-between;
  margin-bottom: 12px;
}
.head h3 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
}
.subsection { margin-top: 22px; }
.advanced, .actions, .empty { border-top: 1px solid var(--el-border-color-lighter); }
.advanced summary {
  padding: 16px 0;
  color: var(--el-color-primary);
  font-weight: 500;
  cursor: pointer;
}
.empty { padding: 16px 0; }
.actions {
  justify-content: flex-end;
  padding-top: 16px;
}
.actions .el-button { min-width: 90px; }
.endpoint-form { --settings-label-width: 165px; }
.endpoint-form .settings-row { padding: 9px 0; }
.endpoint-form .advanced summary { padding-bottom: 12px; }
.saved-endpoint {
  flex: 1 1 min(220px, 100%);
  max-width: 480px;
  line-height: 32px;
  overflow-wrap: anywhere;
}
.configure {
  color: var(--el-color-primary);
  text-decoration: none;
}
.configure:hover { text-decoration: underline; }
.result {
  flex-basis: 100%;
  font-size: 13px;
  overflow-wrap: anywhere;
}
.registry {
  width: 100%;
  border: 1px solid var(--autotune-border);
  border-spacing: 0;
  border-radius: 8px;
  overflow: hidden;
  text-align: left;
  line-height: 1.6;
  color: var(--el-text-color-regular);
  font-variant-numeric: tabular-nums;
}
.registry :is(th, td) {
  padding: 9px 12px;
  overflow-wrap: anywhere;
}
.registry thead {
  background: #f8fafc;
  color: var(--autotune-muted);
  font-size: 12px;
}
.registry tbody :is(th, td) { border-top: 1px solid var(--autotune-border); }
@media (min-width: 961px) {
  .registry tbody th { width: 18%; }
  .registry .address { width: 24%; }
  .registry .references { width: 16%; }
}
.registry .usage :deep(.el-tag) {
  max-width: 100%;
  height: auto;
  min-height: 20px;
  line-height: 1.5;
  white-space: normal;
}
.commands {
  text-align: right;
  white-space: nowrap;
}
.registry ~ .result { margin-top: 8px; }
.ok { color: var(--el-color-success); }
.bad { color: var(--el-color-danger); }
@media (max-width: 960px) {
  .registry, .registry tbody { display: block; box-sizing: border-box; }
  .registry thead { display: none; }
  .registry tbody tr {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    padding: 14px;
    gap: 6px;
  }
  .registry tbody tr + tr { border-top: 1px solid var(--autotune-border); }
  .registry tbody tr > :is(th, td) {
    border: 0;
    padding: 0;
    width: auto;
    grid-column: 1 / -1;
  }
  .registry [data-label]::before {
    content: attr(data-label);
    margin-right: 10px;
    color: var(--autotune-muted);
    font-size: 12px;
  }
  .registry tbody tr > .references { grid-row: 2; }
  .registry .references > .muted { display: none; }
  .commands { margin-top: 4px; }
}
@media (max-width: 720px) {
  .page { padding: 16px; }
  .block { --el-card-padding: 14px; }
}
</style>
