<script setup lang="ts">
import type { AgentKind, Scalar } from '../utils/workspace'

defineProps<{ agent?: AgentKind }>()
const params = defineModel<Record<string, Scalar>>({ required: true })
</script>

<template>
  <el-form-item v-for="(spec, key) in agent?.params_schema?.properties" :key="key"
    :label="key" :required="agent?.params_schema?.required?.includes(key)">
    <el-select v-if="spec.enum || spec.type === 'boolean'" :model-value="params[key]"
      :clearable="spec.default === undefined" :empty-values="[null, undefined]"
      :value-on-clear="() => undefined"
      @update:model-value="(v?: Scalar) => v === undefined ? delete params[key] : params[key] = v">
      <el-option v-for="v in (spec.enum ?? [true, false])" :key="JSON.stringify(v)"
        :label="String(v)" :value="v" />
    </el-select>
    <el-input v-else-if="spec.type === 'integer' || spec.type === 'number'" type="number"
      :model-value="params[key]" :placeholder="String(spec.default ?? '')" :min="spec.minimum" :max="spec.maximum"
      :step="spec.type === 'integer' ? 1 : 'any'"
      @update:model-value="(v: string) => v === '' ? delete params[key] : params[key] = Number(v)" />
    <el-input v-else v-model="params[key]" :maxlength="spec.maxLength" />
    <span v-if="spec.description" class="hint">{{ spec.description }}</span>
    <span v-if="spec.minimum != null || spec.maximum != null" class="hint">
      {{ spec.minimum ?? '−∞' }} … {{ spec.maximum ?? '+∞' }}
    </span>
  </el-form-item>
</template>

<style scoped>
.hint {
  margin: 8px 0 0;
  overflow-wrap: anywhere;
  font-size: 12px;
  line-height: 1.45;
  color: var(--el-text-color-regular);
}
</style>
