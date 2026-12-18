<script setup lang="ts">
/** Self-service dialog to register a new TuningAgent (hosted single-image or
 *  external pull-based runner) subject to admin-configured global caps. */
import { ElMessage } from 'element-plus'
import { reactive, ref, watch } from 'vue'
import { apiErrorText, useI18n } from '@/plugins/api'

import { arenaApi } from '../api'
import type { RegisteredAgent } from '../types'

const props = defineProps<{
  modelValue: boolean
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
  hosting: 'hosted' as 'hosted' | 'external',
  image: '',
  cpu_cores: 2,
  memory_gib: 4,
  storage_gib: 10,
  description: '',
})

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      form.kind = ''
      form.version = '1.0'
      form.hosting = 'hosted'
      form.image = ''
      form.description = ''
    }
  },
)

async function submit() {
  saving.value = true
  try {
    const body: Record<string, unknown> = {
      kind: form.kind.trim(),
      version: form.version.trim(),
      contract: form.contract,
      hosting: form.hosting,
      description: form.description.trim(),
    }
    if (form.hosting === 'hosted') {
      body.image = form.image.trim()
      body.resources = {
        cpu_cores: form.cpu_cores,
        memory_gib: form.memory_gib,
        storage_gib: form.storage_gib,
      }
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
          <el-input v-model="form.kind" class="mono" placeholder="my-bayes-agent" />
        </el-form-item>
        <el-form-item :label="t('arena.agents.version')">
          <el-input v-model="form.version" class="mono" placeholder="1.0" />
        </el-form-item>
      </div>
      <el-form-item :label="t('arena.agents.hosting')">
        <el-radio-group v-model="form.hosting">
          <el-radio-button value="hosted">{{ t('arena.agents.hostedOption') }}</el-radio-button>
          <el-radio-button value="external">{{ t('arena.agents.externalOption') }}</el-radio-button>
        </el-radio-group>
        <div class="muted small hint">
          {{
            form.hosting === 'hosted'
              ? t('arena.agents.hostedHint')
              : t('arena.agents.externalHint')
          }}
        </div>
      </el-form-item>

      <template v-if="form.hosting === 'hosted'">
        <el-form-item :label="t('arena.agents.image')">
          <el-input
            v-model="form.image"
            class="mono"
            placeholder="ghcr.io/org/my-agent:1.0@sha256:..."
          />
        </el-form-item>
        <div class="grid-3">
          <el-form-item :label="t('arena.agents.cpu')">
            <el-input-number v-model="form.cpu_cores" :min="0.5" :max="64" :step="0.5" style="width: 100%" />
          </el-form-item>
          <el-form-item :label="t('arena.agents.mem')">
            <el-input-number v-model="form.memory_gib" :min="1" :max="256" style="width: 100%" />
          </el-form-item>
          <el-form-item :label="t('arena.agents.storage')">
            <el-input-number v-model="form.storage_gib" :min="1" :max="500" style="width: 100%" />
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
          !form.kind.trim() ||
          !form.version.trim() ||
          (form.hosting === 'hosted' && !form.image.trim())
        "
        @click="submit"
      >
        {{ t('arena.agents.register') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.grid-2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 8px 16px;
}
.grid-3 {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 8px 12px;
}
.hint {
  margin-top: 4px;
}
.small {
  font-size: 12px;
  line-height: 1.5;
}
</style>
