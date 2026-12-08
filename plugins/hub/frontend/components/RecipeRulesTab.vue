<script setup lang="ts">
/** The Hub's Recipe rules tab: chart values a recipe entry may not have.
 *
 *  Every recipe entry (submit, preflight, a new version, a TuningAgent result)
 *  and every variant a catalog export would write is checked against these
 *  rules. A blocking rule refuses it with the rule's reason; a warning rule
 *  lets it through and says why to look. Anyone signed in can read them;
 *  admins add, edit, switch off and delete them. */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref } from 'vue'
import { api, apiErrorText, InfoHint, PageLoading, useFirstLoad, useI18n } from '@/plugins/api'
import type { RecipeRule } from '../types'

const props = defineProps<{ isAdmin: boolean }>()
const { t } = useI18n()
const p = 'baselineHub.recipeRules.'

const rules = ref<RecipeRule[]>([])
async function load() {
  rules.value = (await api.get<RecipeRule[]>('/baseline-hub/recipe-rules')).data
}
const first = useFirstLoad(load)

const TOPOLOGIES = ['single-node', 'lws', 'pd'] as const
const NAME = /^[a-z0-9][a-z0-9-]{0,62}$/
const PATH = /^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$/

/** A typed value as the chart would read it: true/false, a number, or text. */
function parseValue(text: string): string | number | boolean | null {
  const s = text.trim()
  if (!s) return null
  if (/^(true|false)$/i.test(s)) return s.toLowerCase() === 'true'
  if (/^-?\d+(\.\d+)?$/.test(s)) return Number(s)
  return s
}
function shown(rule: RecipeRule): string {
  return rule.match === 'present' ? t(p + 'isSet') : `= ${String(rule.value)}`
}

// ------------------------------------------------------------------ editor
interface Form {
  name: string
  path: string
  match: 'equals' | 'present'
  value: string
  topologies: string[]
  severity: 'block' | 'warn'
  reason: string
  enabled: boolean
}
const open = ref(false)
const isNew = ref(false)
const busy = ref(false)
const error = ref('')
const form = ref<Form>(blank())
function blank(): Form {
  return { name: '', path: '', match: 'equals', value: 'true', topologies: [],
    severity: 'block', reason: '', enabled: true }
}

const nameOk = computed(() => NAME.test(form.value.name))
const nameTaken = computed(() => isNew.value && rules.value.some((r) => r.name === form.value.name))
const pathOk = computed(() => PATH.test(form.value.path.trim()))
const valueOk = computed(() => form.value.match === 'present' || parseValue(form.value.value) !== null)
const canSave = computed(() => props.isAdmin && nameOk.value && !nameTaken.value && pathOk.value
  && valueOk.value && !!form.value.reason.trim())

function openNew() {
  isNew.value = true
  form.value = blank()
  error.value = ''
  open.value = true
}
function openEdit(rule: RecipeRule) {
  isNew.value = false
  form.value = {
    name: rule.name, path: rule.path, match: rule.match,
    value: rule.value === null ? '' : String(rule.value), topologies: [...rule.topologies],
    severity: rule.severity, reason: rule.reason, enabled: rule.enabled,
  }
  error.value = ''
  open.value = true
}

function body(f: Form, enabled = f.enabled) {
  return {
    path: f.path.trim(), match: f.match,
    value: f.match === 'equals' ? parseValue(f.value) : null,
    topologies: f.topologies, severity: f.severity, reason: f.reason.trim(), enabled,
  }
}

async function save() {
  busy.value = true
  error.value = ''
  try {
    await api.put(`/baseline-hub/recipe-rules/${form.value.name}`, body(form.value))
    ElMessage.success(t(p + 'saved', { name: form.value.name }))
    open.value = false
    await load()
  } catch (e) {
    error.value = apiErrorText(e, t(p + 'saveFailed'))
  } finally {
    busy.value = false
  }
}

async function toggle(rule: RecipeRule, enabled: boolean) {
  try {
    await api.put(`/baseline-hub/recipe-rules/${rule.name}`, {
      ...body({ ...rule, value: rule.value === null ? '' : String(rule.value),
        topologies: [...rule.topologies] }, enabled),
    })
    ElMessage.success(t(p + (enabled ? 'switchedOn' : 'switchedOff'), { name: rule.name }))
  } catch (e) {
    ElMessage.error(apiErrorText(e, t(p + 'saveFailed')))
  }
  await load()
}

async function remove(rule: RecipeRule) {
  try {
    await ElMessageBox.confirm(t(p + 'deleteConfirm', { name: rule.name }), t(p + 'delete'),
      { type: 'warning', confirmButtonText: t(p + 'delete') })
  } catch {
    return
  }
  try {
    await api.delete(`/baseline-hub/recipe-rules/${rule.name}`)
    ElMessage.success(t(p + 'deleted', { name: rule.name }))
    open.value = false
    await load()
  } catch (e) {
    ElMessage.error(apiErrorText(e, t(p + 'deleteFailed')))
  }
}

onMounted(() => void first.run())
</script>

<template>
  <div>
    <div class="toolbar">
      <p class="muted tiny intro">
        {{ t(p + 'intro') }}
        <InfoHint :width="440">{{ t(p + 'introHint') }}</InfoHint>
      </p>
      <el-button v-if="isAdmin" type="primary" @click="openNew">{{ t(p + 'new') }}</el-button>
    </div>

    <PageLoading v-if="!rules.length && (first.loading || first.error)" :error="first.error"
      @retry="first.run" />
    <el-table v-else :data="rules" size="small" class="rules" :empty-text="t(p + 'empty')">
      <el-table-column :label="t(p + 'on')" width="64">
        <template #default="{ row }">
          <el-switch :model-value="row.enabled" size="small" :disabled="!isAdmin"
            @change="(v: string | number | boolean) => toggle(row, Boolean(v))" />
        </template>
      </el-table-column>
      <el-table-column :label="t(p + 'rule')" min-width="230">
        <template #default="{ row }">
          <div class="mono">{{ row.path }} <span class="muted">{{ shown(row) }}</span></div>
          <div class="mono muted tiny">{{ row.name }}</div>
        </template>
      </el-table-column>
      <el-table-column :label="t(p + 'appliesTo')" width="150">
        <template #default="{ row }">
          <span v-if="!row.topologies.length" class="muted tiny">{{ t(p + 'anyShape') }}</span>
          <el-tag v-for="tp in row.topologies" :key="tp" size="small" effect="plain" class="tag">
            {{ tp }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t(p + 'severity')" width="100">
        <template #default="{ row }">
          <el-tag size="small" :type="row.severity === 'block' ? 'danger' : 'warning'"
            effect="light">{{ t(p + row.severity) }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t(p + 'reason')" min-width="320">
        <template #default="{ row }">
          <span class="tiny reason">{{ row.reason }}</span>
          <div v-if="row.updated_by" class="muted tiny">
            {{ t(p + 'updated', { who: row.updated_by,
              when: row.updated_at ? new Date(row.updated_at).toLocaleString() : '' }) }}</div>
        </template>
      </el-table-column>
      <el-table-column v-if="isAdmin" width="130" align="right">
        <template #default="{ row }">
          <el-button size="small" @click="openEdit(row)">{{ t(p + 'edit') }}</el-button>
          <el-button size="small" text type="danger" @click="remove(row)">
            {{ t(p + 'delete') }}</el-button>
        </template>
      </el-table-column>
    </el-table>

    <el-dialog v-model="open" width="min(640px, 96vw)"
      :title="isNew ? t(p + 'newTitle') : t(p + 'editTitle', { name: form.name })">
      <el-alert v-if="error" type="error" :closable="false" class="alert">{{ error }}</el-alert>
      <el-form label-position="top" @submit.prevent>
        <el-form-item v-if="isNew" :label="t(p + 'name')"
          :error="form.name && !nameOk ? t(p + 'nameRule')
            : nameTaken ? t(p + 'nameTaken', { name: form.name }) : ''">
          <el-input v-model="form.name" class="mono" placeholder="host-network-single-node" />
        </el-form-item>
        <el-form-item :error="form.path && !pathOk ? t(p + 'pathRule') : ''">
          <template #label>
            {{ t(p + 'path') }} <InfoHint :width="360">{{ t(p + 'pathHint') }}</InfoHint>
          </template>
          <el-input v-model="form.path" class="mono" placeholder="securityContext.privileged" />
        </el-form-item>
        <div class="row">
          <el-form-item :label="t(p + 'matches')">
            <el-radio-group v-model="form.match">
              <el-radio-button value="equals">{{ t(p + 'equals') }}</el-radio-button>
              <el-radio-button value="present">{{ t(p + 'present') }}</el-radio-button>
            </el-radio-group>
          </el-form-item>
          <el-form-item v-if="form.match === 'equals'" :label="t(p + 'value')"
            :error="!valueOk ? t(p + 'valueRule') : ''">
            <el-input v-model="form.value" class="mono value" placeholder="true" />
          </el-form-item>
        </div>
        <div class="row">
          <el-form-item>
            <template #label>
              {{ t(p + 'appliesTo') }} <InfoHint :width="320">{{ t(p + 'shapesHint') }}</InfoHint>
            </template>
            <el-checkbox-group v-model="form.topologies">
              <el-checkbox v-for="tp in TOPOLOGIES" :key="tp" :value="tp">{{ tp }}</el-checkbox>
            </el-checkbox-group>
          </el-form-item>
          <el-form-item :label="t(p + 'severity')">
            <el-radio-group v-model="form.severity">
              <el-radio-button value="block">{{ t(p + 'block') }}</el-radio-button>
              <el-radio-button value="warn">{{ t(p + 'warn') }}</el-radio-button>
            </el-radio-group>
          </el-form-item>
        </div>
        <el-form-item :label="t(p + 'reason')">
          <el-input v-model="form.reason" type="textarea" :rows="3"
            :placeholder="t(p + 'reasonPlaceholder')" />
        </el-form-item>
        <el-checkbox v-model="form.enabled">{{ t(p + 'enabled') }}</el-checkbox>
      </el-form>
      <template #footer>
        <el-button v-if="!isNew" text type="danger" class="left"
          @click="remove(rules.find((r) => r.name === form.name)!)">{{ t(p + 'delete') }}</el-button>
        <el-button @click="open = false">{{ t(p + 'close') }}</el-button>
        <el-button type="primary" :disabled="!canSave" :loading="busy" @click="save">
          {{ t(p + 'save') }}</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.toolbar {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 12px;
}
.intro {
  margin: 0;
  max-width: 760px;
}
.rules :deep(.cell) {
  word-break: normal;
}
.reason {
  white-space: pre-line;
}
.tag {
  margin-right: 4px;
}
.row {
  display: flex;
  gap: 24px;
  flex-wrap: wrap;
}
.value {
  width: 220px;
}
.alert {
  margin-bottom: 8px;
}
.left {
  float: left;
}
.tiny {
  font-size: 12px;
}
</style>
