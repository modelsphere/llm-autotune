<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { api, downloadText } from '../api/client'
import { useI18n } from '../i18n'
import { apiErrorText } from '../utils/apiError'
import { workspaceRecipe, type WorkspaceConfig } from '../utils/workspace'
import { toYaml } from '../utils/yaml'
import CopyButton from './CopyButton.vue'

const id = defineModel<string>({ required: true })
const { t } = useI18n()
const config = ref<WorkspaceConfig>()
const recipe = ref('')
const error = ref('')
let request: AbortController | undefined

async function load() {
  request?.abort()
  config.value = undefined
  recipe.value = error.value = ''
  const selected = id.value
  if (!selected) return
  request = new AbortController()
  const { signal } = request
  try {
    const { data } = await api.get<WorkspaceConfig>('/v1/configs/' + encodeURIComponent(selected), { signal })
    if (signal.aborted) return
    const doc = workspaceRecipe(data, selected)
    if (!doc) {
      error.value = t('workspaces.configUnavailable')
      return
    }
    recipe.value = toYaml(doc)
    config.value = data
  } catch (err) {
    if (!signal.aborted) error.value = apiErrorText(err, t('workspaces.configUnavailable'))
  }
}
watch(id, load)
onBeforeUnmount(() => request?.abort())
</script>

<template>
  <el-drawer :model-value="!!id" :title="'Config #' + id" size="min(620px, 95vw)"
    destroy-on-close @close="id = ''">
    <el-alert v-if="error" :title="error" type="error" :closable="false">
      <el-button link type="primary" @click="load">{{ t('common.retry') }}</el-button>
    </el-alert>
    <template v-else-if="config">
      <div class="actions">
        <strong>Recipe YAML</strong>
        <CopyButton :value="recipe" :label="t('catalogExport.copied')" :title="t('common.copy')" />
        <el-button size="small" @click="downloadText('config-' + id + '.yaml', recipe)">
          {{ t('common.download') }}
        </el-button>
      </div>
      <p><code>{{ config.config_hash }}</code></p>
      <el-alert v-if="config.document.files.length" type="warning" :closable="false"
        :title="t('workspaces.configFiles')">
        <p v-for="file in config.document.files" :key="file.path">
          {{ file.path }} · {{ file.size }} B · {{ file.sha256 }}
        </p>
      </el-alert>
      <pre>{{ recipe }}</pre>
    </template>
    <span v-else>{{ t('common.loading') }}</span>
  </el-drawer>
</template>

<style scoped>
.actions { display: flex; gap: 8px; align-items: center; }
code { font-size: 12px; }
p { overflow-wrap: anywhere; }
pre { line-height: 1.6; user-select: text; overflow: auto; }
</style>
