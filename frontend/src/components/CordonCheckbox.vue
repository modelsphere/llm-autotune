<script setup lang="ts">
import { computed } from 'vue'
import { useI18n } from '../i18n'
import { setCordon, toleratesCordon } from '../utils/cordon'

const rules = defineModel<string>({ required: true })
const { t } = useI18n()
const enabled = computed({
  get: () => toleratesCordon(rules.value),
  set: (value: boolean) => { rules.value = setCordon(rules.value, value) },
})
</script>

<template>
  <el-form-item>
    <el-checkbox v-model="enabled">{{ t('resources.allowCordon') }}</el-checkbox>
    <div class="muted tiny">{{ t('resources.allowCordonHint') }}</div>
  </el-form-item>
</template>
