<script setup lang="ts">
/** The Hub's Templates tab: every benchmark template a track can be created
 *  from, one card each, drawn by the same TemplateModules the new-track form
 *  uses — and, for an admin, where templates are created, edited, listed or
 *  unlisted, made the default and deleted.
 *
 *  A template is LLMBench's own benchmark export YAML, stored in the database.
 *  A track reads its template only when its benchmark is created or replaced,
 *  so a save never changes a benchmark that already exists. */
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'
import { api, apiErrorText, InfoHint, PageLoading, useFirstLoad, useI18n } from '@/plugins/api'
import type { TrackTemplate, TrackTemplateCheck, TrackTemplateDetail } from '../types'
import TemplateModules from './TemplateModules.vue'

const props = defineProps<{ isAdmin: boolean }>()
const { t } = useI18n()
const p = 'baselineHub.templates.'

const templates = ref<TrackTemplate[]>([])
const showUnlisted = ref(false)
const visible = computed(() =>
  showUnlisted.value ? templates.value : templates.value.filter((tp) => tp.listed !== false))
const unlistedCount = computed(() => templates.value.filter((tp) => tp.listed === false).length)

async function load() {
  templates.value = (await api.get<TrackTemplate[]>('/baseline-hub/track-templates',
    { params: { all: true } })).data
}
const first = useFirstLoad(load)


// ------------------------------------------------------------------ editor
const NAME = /^[a-z0-9][a-z0-9-]{0,62}$/
const editOpen = ref(false)
const editLoading = ref(false)
const editBusy = ref(false)
const isNew = ref(false)
const editName = ref('')
const editText = ref('')
const loadedText = ref('')
const detail = ref<TrackTemplateDetail | null>(null)
const check = ref<TrackTemplateCheck | null>(null)
const checking = ref(false)
const editError = ref('')

const nameOk = computed(() => NAME.test(editName.value))
const nameTaken = computed(() =>
  isNew.value && templates.value.some((tp) => tp.name === editName.value))
const dirty = computed(() => isNew.value || editText.value !== loadedText.value)
const canSave = computed(() =>
  props.isAdmin && nameOk.value && !nameTaken.value && dirty.value && !!check.value?.ok)
const preview = computed(() => check.value?.template ?? detail.value?.template ?? null)

async function openEditor(name: string) {
  isNew.value = false
  editName.value = name
  editOpen.value = true
  editLoading.value = true
  editError.value = ''
  check.value = null
  detail.value = null
  try {
    const { data } = await api.get<TrackTemplateDetail>(`/baseline-hub/track-templates/${name}`)
    detail.value = data
    loadedText.value = data.yaml
    editText.value = data.yaml
  } catch (e) {
    editError.value = apiErrorText(e, t(p + 'loadFailed'))
  } finally {
    editLoading.value = false
  }
}

/** A new template, starting from an existing one's YAML (or empty). */
async function openNew(from?: TrackTemplate) {
  isNew.value = true
  editOpen.value = true
  editError.value = ''
  check.value = null
  detail.value = null
  editName.value = from ? `${from.name}-copy` : ''
  editText.value = ''
  loadedText.value = ''
  if (!from) return
  editLoading.value = true
  try {
    const { data } = await api.get<TrackTemplateDetail>(`/baseline-hub/track-templates/${from.name}`)
    editText.value = data.yaml
  } catch (e) {
    editError.value = apiErrorText(e, t(p + 'loadFailed'))
  } finally {
    editLoading.value = false
  }
}

/** The live preview: what the YAML being typed would run, and why it could
 *  not be saved yet. Debounced; only the latest answer is kept. */
let checkTimer: ReturnType<typeof setTimeout> | undefined
let checkSeq = 0
watch([editText, editOpen], () => {
  clearTimeout(checkTimer)
  if (!editOpen.value || !editText.value.trim() || !props.isAdmin) {
    check.value = null
    return
  }
  checkTimer = setTimeout(runCheck, 500)
})
async function runCheck() {
  const seq = ++checkSeq
  checking.value = true
  try {
    const { data } = await api.post<TrackTemplateCheck>('/baseline-hub/track-templates/check',
      { yaml: editText.value }, { params: { name: nameOk.value ? editName.value : '' } })
    if (seq === checkSeq) check.value = data
  } catch (e) {
    if (seq === checkSeq)
      check.value = { ok: false, error: apiErrorText(e, t(p + 'checkFailed')), warnings: [], template: null }
  } finally {
    if (seq === checkSeq) checking.value = false
  }
}

async function save() {
  editBusy.value = true
  editError.value = ''
  try {
    const { data } = await api.put<TrackTemplateDetail>(
      `/baseline-hub/track-templates/${editName.value}`, { yaml: editText.value })
    detail.value = data
    loadedText.value = data.yaml
    isNew.value = false
    ElMessage.success(t(p + 'saved', { name: data.name }))
    await load()
  } catch (e) {
    editError.value = apiErrorText(e, t(p + 'saveFailed'))
  } finally {
    editBusy.value = false
  }
}

/** Offer a template for new tracks or not, or make it the default. */
async function flag(name: string, body: { listed?: boolean; default?: boolean }) {
  try {
    const { data } = await api.patch<TrackTemplateDetail>(
      `/baseline-hub/track-templates/${name}`, body)
    if (editOpen.value && editName.value === name) detail.value = data
    ElMessage.success(t(p + (body.default ? 'madeDefault' : data.listed ? 'listedNow' : 'unlistedNow'),
      { name }))
    await load()
  } catch (e) {
    ElMessage.error(apiErrorText(e, t(p + 'flagFailed')))
  }
}

async function remove(name: string) {
  try {
    await ElMessageBox.confirm(t(p + 'deleteConfirm', { name }), t(p + 'delete'),
      { type: 'warning', confirmButtonText: t(p + 'delete') })
  } catch {
    return
  }
  try {
    await api.delete(`/baseline-hub/track-templates/${name}`)
    ElMessage.success(t(p + 'deleted', { name }))
    if (editOpen.value && editName.value === name) editOpen.value = false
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
        <InfoHint :width="420">{{ t(p + 'introHint') }}</InfoHint>
      </p>
      <div class="actions">
        <el-switch v-if="unlistedCount" v-model="showUnlisted" size="small"
          :active-text="t(p + 'showUnlisted', { n: unlistedCount })" />
        <el-button v-if="isAdmin" type="primary" @click="openNew()">{{ t(p + 'new') }}</el-button>
      </div>
    </div>

    <PageLoading v-if="!templates.length && (first.loading || first.error)" :error="first.error"
      @retry="first.run" />
    <div v-else class="grid">
      <el-card v-for="tp in visible" :key="tp.name" shadow="hover" class="tpl"
        :class="{ unlisted: tp.listed === false }">
        <div class="head">
          <b class="title">{{ tp.title }}</b>
          <span class="tags">
            <el-tag v-if="tp.default" size="small" type="primary" effect="light">
              {{ t(p + 'default') }}</el-tag>
            <el-tag v-if="tp.listed === false" size="small" type="info" effect="plain">
              {{ t(p + 'unlisted') }}</el-tag>
          </span>
        </div>
        <div class="mono muted tiny">{{ tp.name }}</div>
        <p v-if="tp.description" class="desc muted tiny" :title="tp.description">
          {{ tp.description }}</p>
        <TemplateModules v-if="tp.modules.length" :modules="tp.modules" class="modules" />
        <p v-else class="bad tiny">{{ tp.error || t(p + 'broken') }}</p>
        <div class="card-actions">
          <el-button size="small" @click="openEditor(tp.name)">
            {{ isAdmin ? t(p + 'edit') : t(p + 'view') }}</el-button>
          <el-button v-if="isAdmin" size="small" text @click="openNew(tp)">
            {{ t(p + 'duplicate') }}</el-button>
          <template v-if="isAdmin && !tp.default">
            <el-button v-if="tp.listed !== false && !tp.error" size="small" text
              @click="flag(tp.name, { default: true })">{{ t(p + 'makeDefault') }}</el-button>
            <el-button size="small" text @click="flag(tp.name, { listed: tp.listed === false })">
              {{ tp.listed === false ? t(p + 'list') : t(p + 'unlist') }}</el-button>
            <el-button size="small" text type="danger" @click="remove(tp.name)">
              {{ t(p + 'delete') }}</el-button>
          </template>
        </div>
      </el-card>
    </div>

    <el-dialog v-model="editOpen" width="min(1180px, 96vw)" top="4vh"
      :title="isNew ? t(p + 'newTitle') : t(p + 'editTitle', { name: editName })">
      <div v-loading="editLoading">
        <el-alert v-if="editError" type="error" :closable="false" class="alert">{{ editError }}</el-alert>
        <div class="meta">
          <el-input v-if="isNew" v-model="editName" class="mono name-input"
            :placeholder="t(p + 'namePlaceholder')">
            <template #prepend>{{ t(p + 'name') }}</template>
          </el-input>
          <template v-else-if="detail">
            <el-tag v-if="detail.default" size="small" type="primary" effect="light">
              {{ t(p + 'default') }}</el-tag>
            <el-tag v-if="!detail.listed" size="small" type="info" effect="plain">
              {{ t(p + 'unlisted') }}</el-tag>
            <span v-if="detail.updated_at" class="muted tiny">
              {{ t(p + 'updated', { who: detail.updated_by || '?', when: new Date(detail.updated_at).toLocaleString() }) }}</span>
            <span class="muted tiny">
              {{ detail.used_by.length ? t(p + 'usedBy', { tracks: detail.used_by.join(', ') }) : t(p + 'unused') }}
              <InfoHint :width="340">{{ t(p + 'usedByHint') }}</InfoHint></span>
          </template>
        </div>
        <p v-if="isNew && editName && !nameOk" class="bad tiny">{{ t(p + 'nameRule') }}</p>
        <p v-if="nameTaken" class="bad tiny">{{ t(p + 'nameTaken', { name: editName }) }}</p>

        <div class="split">
          <div class="pane">
            <div class="muted tiny section">
              {{ t(p + 'yaml') }} <InfoHint :width="420">{{ t(p + 'yamlHint') }}</InfoHint></div>
            <el-input v-model="editText" type="textarea" :rows="26" class="mono yaml-edit"
              spellcheck="false" :readonly="!isAdmin" :placeholder="t(p + 'yamlPlaceholder')" />
          </div>
          <div class="pane">
            <div class="muted tiny section">
              {{ t(p + 'preview') }}
              <span v-if="checking" class="muted">· {{ t(p + 'checking') }}</span>
            </div>
            <el-alert v-if="check && !check.ok" type="error" :closable="false" class="alert">
              {{ check.error }}</el-alert>
            <el-alert v-for="w in check?.warnings ?? []" :key="w" type="warning" :closable="false"
              class="alert">{{ w }}</el-alert>
            <el-alert v-if="detail?.error && !check" type="error" :closable="false" class="alert">
              {{ detail.error }}</el-alert>
            <template v-if="preview">
              <div class="preview-title"><b>{{ preview.title }}</b></div>
              <TemplateModules :modules="preview.modules" />
            </template>
            <p v-else-if="!check" class="muted tiny">{{ t(p + 'previewEmpty') }}</p>
          </div>
        </div>
      </div>
      <template #footer>
        <el-button v-if="isAdmin && !isNew && detail && !detail.default" text type="danger"
          class="left" @click="remove(detail.name)">{{ t(p + 'delete') }}</el-button>
        <el-button @click="editOpen = false">{{ t(p + 'close') }}</el-button>
        <el-button v-if="isAdmin" type="primary" :disabled="!canSave" :loading="editBusy"
          @click="save">{{ t(p + 'save') }}</el-button>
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
  max-width: 720px;
}
.actions {
  display: flex;
  align-items: center;
  gap: 12px;
}
.grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 460px), 1fr));
  gap: 12px;
}
.tpl.unlisted {
  opacity: 0.75;
}
.head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.tags {
  display: flex;
  gap: 4px;
}
.desc {
  margin: 6px 0 0;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
  white-space: pre-line;
}
.modules {
  margin-top: 8px;
}
.card-actions {
  margin-top: 10px;
  display: flex;
  gap: 4px;
  flex-wrap: wrap;
}
.meta {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.name-input {
  max-width: 420px;
}
.bad {
  color: var(--el-color-danger);
  margin: 0 0 6px;
}
.split {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
  gap: 16px;
}
@media (max-width: 900px) {
  .split {
    grid-template-columns: minmax(0, 1fr);
  }
}
.section {
  margin-bottom: 4px;
}
.yaml-edit :deep(textarea) {
  font-family: var(--el-font-family-mono, ui-monospace, monospace);
  font-size: 12px;
  line-height: 1.45;
}
.alert {
  margin-bottom: 8px;
}
.preview-title {
  margin-bottom: 6px;
}
.left {
  float: left;
}
.tiny {
  font-size: 12px;
}
</style>
