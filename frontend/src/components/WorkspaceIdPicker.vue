<script setup lang="ts">
import { onBeforeUnmount, ref } from 'vue'
import { api } from '../api/client'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { configOptions, type ConfigOption, type WorkspaceChoice } from '../utils/workspace'

interface Model { hf_id: string; targets: string[] }
interface Target {
  id: string
  revision: number
  model: { hf_id: string; served_name?: string }
  benchmark: { id: string }
  card_type: string
  track?: string
  track_id?: number
}

const { t } = useI18n()
const emit = defineEmits<{
  use: [choice: WorkspaceChoice]
  track: [slug: string]
}>()
const open = ref(false)
const loading = ref(false)
const error = ref('')
const options = ref<{ id: string; model: string }[]>([])
const targetId = ref('')
const target = ref<Target>()
const configs = ref<ConfigOption[]>([])
const configId = ref('')
let request: AbortController | undefined
onBeforeUnmount(() => request?.abort())

async function load(id = '') {
  request?.abort()
  request = new AbortController()
  const { signal } = request
  error.value = ''
  targetId.value = id
  configId.value = ''
  target.value = undefined
  configs.value = []
  loading.value = true
  try {
    if (!id) {
      options.value = []
      let cursor: string | undefined
      do {
        const { data } = await api.get<{ items: Model[]; next_cursor: string | null }>(
          '/v1/models', { signal, params: { cursor, limit: 1000 } },
        )
        if (signal.aborted) return
        options.value.push(...data.items.flatMap(m => m.targets.map(id => ({ id, model: m.hf_id }))))
        cursor = data.next_cursor ?? undefined
      } while (cursor)
      return
    }
    const { data } = await api.get<Target>('/v1/targets/' + encodeURIComponent(id), { signal })
    if (signal.aborted) return
    target.value = data
    if (data.track_id && data.track) return

    // Older config origins can use the served name instead of the HF ID.
    const names = new Set([data.model.hf_id, data.model.served_name].filter(Boolean))
    const pages = await Promise.all([...names].map(model =>
      api.get('/v1/configs', { signal, params: { model, limit: 50 } })))
    if (!signal.aborted) configs.value = configOptions(pages.flatMap(page => page.data.items))
  } catch (err) {
    if (!signal.aborted) error.value = apiErrorText(err, t('common.loadFailed'))
  } finally {
    if (!signal.aborted) loading.value = false
  }
}

function apply() {
  const picked = target.value
  if (!picked || loading.value || error.value) return
  if (picked.track_id && picked.track) {
    emit('track', picked.track)
  } else {
    const config = configs.value.find(c => c.id === configId.value)
    if (!config) return
    emit('use', {
      id: picked.id, revision: picked.revision, model: picked.model.hf_id,
      cardType: picked.card_type, config,
    })
  }
  open.value = false
}
</script>

<template>
  <el-button size="small" @click="open = true; load()">{{ t('workspaces.findIds') }}</el-button>
  <el-dialog v-model="open" :title="t('workspaces.findIds')" width="min(520px, 94vw)"
    append-to-body @close="request?.abort()">
    <el-form label-position="top">
      <el-form-item :label="t('workspaces.modelTarget')">
        <el-select v-model="targetId" filterable :loading="loading && !targetId"
          :placeholder="t('workspaces.modelTarget')" @change="load">
          <el-option v-for="item in options" :key="item.id" :value="item.id"
            :label="item.model + ' · Target #' + item.id" />
        </el-select>
      </el-form-item>
      <el-alert v-if="error" :title="error" :closable="false" type="error">
        <el-button size="small" @click="load(targetId)">{{ t('workspaces.refresh') }}</el-button>
      </el-alert>
      <p v-else-if="!loading && !options.length">{{ t('workspaces.noTargets') }}</p>
      <template v-else-if="target">
        <p class="target">
          Target {{ t('runs.targetRevision', { revision: target.revision }) }} · {{ target.card_type }}
          · Benchmark {{ target.benchmark.id }}
        </p>
        <p v-if="target.track_id && target.track">
          {{ t('workspaces.linkedTrack', { track: target.track }) }}
        </p>
        <el-form-item v-else :label="t('workspaces.startConfig')">
          <el-select v-model="configId" filterable :loading="loading"
            :placeholder="t('workspaces.startConfig')">
            <el-option v-for="config in configs" :key="config.id" :value="config.id" :label="config.label" />
          </el-select>
          <small>{{ t(!loading && !configs.length ? 'workspaces.noConfigs' : 'workspaces.configHelp') }}</small>
        </el-form-item>
      </template>
    </el-form>
    <template #footer>
      <el-button @click="open = false">{{ t('common.cancel') }}</el-button>
      <el-button type="primary" :disabled="loading || !!error || (!configId && !(target?.track_id && target.track))"
        @click="apply">
        {{ t(target?.track_id && target.track ? 'workspaces.loadTrack' : 'workspaces.useIds') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.target { overflow-wrap: anywhere; }
small { line-height: 1.5; margin-top: 6px; color: var(--el-text-color-regular); }
</style>
