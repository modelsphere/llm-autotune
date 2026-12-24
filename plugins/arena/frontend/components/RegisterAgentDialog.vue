<script setup lang="ts">
import { ElMessage } from 'element-plus'
import { computed, reactive, ref, watch } from 'vue'
import { apiErrorText, useI18n } from '@/plugins/api'

import { arenaApi } from '../api'
import type { RegisteredAgent, RegistrationQuota } from '../types'

const props = defineProps<{
  modelValue: boolean
  quota?: RegistrationQuota
}>()

const emit = defineEmits<{
  'update:modelValue': [value: boolean]
  registered: [agent: RegisteredAgent]
}>()

const { t } = useI18n()
const saving = ref(false)

const form = reactive({
  kind: '',
  version: '1.0',
  contract: '1',
  multi: false,
  pod: '',
  image: '',
  cpu_cores: 2,
  memory_gib: 4,
  description: '',
})

const names = computed(() => Object.keys(props.quota?.versions_by_kind ?? {}))
const kind = computed(() => form.kind.trim())
const versions = computed(() => names.value.includes(kind.value)
  ? props.quota?.versions_by_kind[kind.value] : undefined)
const full = computed(() => !!props.quota && names.value.length >= props.quota.max_agent_kinds_per_user)
const blocked = computed(() => {
  if (!props.quota) return ''
  if (!props.quota.enabled) return t('arena.agents.disabled')
  if (versions.value != null && versions.value >= props.quota.max_versions_per_kind) {
    return t('arena.agents.versionLimit')
  }
  if (full.value && versions.value == null) return t('arena.agents.nameLimit')
  return ''
})

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      form.kind = ''
      form.version = '1.0'
      form.multi = false
      form.pod = ''
      form.image = ''
      form.description = ''
    }
  },
)

async function submit() {
  if (blocked.value || saving.value) return
  saving.value = true
  try {
    const body: Record<string, unknown> = {
      kind: form.kind.trim(),
      version: form.version.trim(),
      contract: form.contract,
      hosting: 'hosted',
      description: form.description.trim(),
    }
    if (form.multi) {
      try {
        body.pod = JSON.parse(form.pod)
      } catch {
        ElMessage.error(t('arena.agents.invalidPod'))
        return
      }
    } else {
      body.image = form.image.trim()
      body.cpu = String(form.cpu_cores)
      body.memory = String(form.memory_gib) + 'Gi'
    }
    const images = form.multi
      ? (body.pod as { containers?: { image?: string }[] } | null)?.containers
      : [{ image: form.image.trim() }]
    if (!Array.isArray(images) || !images.length ||
        !images.every((c) => /^[^@\s]+@sha256:[a-f0-9]{64}$/.test(c?.image || ''))) {
      ElMessage.error(t('arena.agents.digestRequired'))
      return
    }
    const created = await arenaApi.registerAgent(body)
    emit('registered', created)
    emit('update:modelValue', false)
    ElMessage.success(t('arena.agents.registered'))
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('arena.agents.registerFailed')))
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <el-dialog
    :model-value="modelValue"
    :title="t('arena.agents.registerTitle')"
    width="560px"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <el-form label-position="top" @submit.prevent="submit">
      <div class="grid-2">
        <el-form-item :label="t('arena.agents.kind')">
          <el-select v-if="full" v-model="form.kind" filterable>
            <el-option v-for="name in names" :key="name" :value="name" :label="name" />
          </el-select>
          <el-input v-else v-model="form.kind" class="mono" placeholder="my-bayes-agent" />
        </el-form-item>
        <el-form-item :label="t('arena.agents.version')">
          <el-input v-model="form.version" class="mono" placeholder="1.0" />
        </el-form-item>
      </div>
      <p v-if="blocked" class="limit" role="status">{{ blocked }}</p>
      <p v-else-if="versions != null && quota" class="muted small">
        {{ t('arena.agents.versionUsage', { used: versions, limit: quota.max_versions_per_kind }) }}
      </p>
      <el-form-item :label="t('arena.agents.hosting')">
        <el-radio-group v-model="form.multi">
          <el-radio-button :value="false">{{ t('arena.agents.hostedOption') }}</el-radio-button>
          <el-radio-button :value="true">{{ t('arena.agents.multiOption') }}</el-radio-button>
        </el-radio-group>
        <div class="muted small hint">{{ t('arena.agents.digestRequired') }}</div>
      </el-form-item>
      <el-form-item v-if="form.multi" :label="t('arena.agents.podJson')">
        <el-input v-model="form.pod" type="textarea" :rows="9" class="mono"
          placeholder='{"containers":[{"name":"runtime","image":"…","env":{"TA_TOKEN":"{token}"}}]}' />
      </el-form-item>
      <template v-else>
        <el-form-item :label="t('arena.agents.image')">
          <el-input
            v-model="form.image"
            class="mono"
            placeholder="ghcr.io/org/my-agent:1.0@sha256:..."
          />
        </el-form-item>
        <div class="grid-2">
          <el-form-item :label="t('arena.agents.cpu')">
            <el-input-number v-model="form.cpu_cores" :min="0.5" :max="64" :step="0.5" style="width: 100%" />
          </el-form-item>
          <el-form-item :label="t('arena.agents.mem')">
            <el-input-number v-model="form.memory_gib" :min="1" :max="256" style="width: 100%" />
          </el-form-item>
        </div>
      </template>

      <el-form-item :label="t('arena.agents.description')">
        <el-input v-model="form.description" type="textarea" :rows="2" />
      </el-form-item>
    </el-form>
    <template #footer>
      <el-button @click="emit('update:modelValue', false)">{{ t('common.cancel') }}</el-button>
      <el-button
        type="primary"
        :loading="saving"
        :disabled="
          !!blocked ||
          !form.kind.trim() ||
          !form.version.trim() ||
          !(form.multi ? form.pod.trim() : form.image.trim())
        "
        @click="submit"
      >
        {{ t('arena.agents.register') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.limit {
  font-size: 13px;
  margin: -4px 0 14px;
  color: var(--el-color-warning-dark-2);
}
.grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 8px 16px;
}
.hint {
  margin-top: 4px;
}
.small {
  font-size: 12px;
  line-height: 1.5;
}
</style>
