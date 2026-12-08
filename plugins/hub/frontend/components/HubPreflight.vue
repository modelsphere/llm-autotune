<script setup lang="ts">
/** A button that runs the track's preflight — the whole way an entry goes,
 *  without submitting it — and shows each check in a popover as it runs:
 *  running, then its answer. `body` gives the entry to check (null when the
 *  form cannot be sent); without it the track itself is checked.
 *
 *  The popover stays open while the checks run. Once they are done it shows
 *  on hover, over the button or the popover itself, and closes when the
 *  pointer leaves or on a click elsewhere. The last results are kept for the
 *  page's life (per track, track or entry), so a reopened dialog still has
 *  them; a reload clears them. */
import { CircleCheck, CircleClose, Loading, Remove, Warning } from '@element-plus/icons-vue'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { apiErrorText, postLines, useI18n } from '@/plugins/api'

const props = defineProps<{
  slug: string
  label: string
  body?: () => Record<string, unknown> | null
  disabled?: boolean
}>()
const { t } = useI18n()

interface Step {
  key: string
  label: string
  group: string
  status: 'running' | 'pass' | 'warn' | 'fail' | 'skip'
  detail: string
  hint: string
}
interface Results {
  steps: Step[]
  done: { ok: boolean; runs_on: string[] } | null
  failure: string
  at: number
}
// The last results of each button, for the page's life.
const store = (globalThis as any).__hubPreflight ?? ((globalThis as any).__hubPreflight = new Map<string, Results>())
const storeKey = computed(() => `${props.slug}:${props.body ? 'entry' : 'track'}`)
const kept: Results | undefined = store.get(storeKey.value)

const steps = ref<Step[]>(kept?.steps ?? [])
const running = ref(false)
const visible = ref(false)
const done = ref<{ ok: boolean; runs_on: string[] } | null>(kept?.done ?? null)
const failure = ref(kept?.failure ?? '')
const ranAt = ref<number | null>(kept?.at ?? null)
let abort: AbortController | null = null

// -- showing: pinned while running, on hover after
let hideTimer: ReturnType<typeof setTimeout> | undefined
function enter() {
  clearTimeout(hideTimer)
  if (ranAt.value !== null || running.value) visible.value = true
}
function leave() {
  clearTimeout(hideTimer)
  hideTimer = setTimeout(() => {
    if (!running.value) visible.value = false
  }, 250)
}
const root = ref<HTMLElement | null>(null)
function clickAway(e: MouseEvent) {
  if (running.value || !visible.value) return
  const target = e.target as Node
  if (root.value?.contains(target)) return
  if ((target as HTMLElement).closest?.('.hub-preflight-popper')) return
  visible.value = false
}
onMounted(() => document.addEventListener('click', clickAway, true))
onBeforeUnmount(() => {
  document.removeEventListener('click', clickAway, true)
  clearTimeout(hideTimer)
})

/** Checks in the order they started, the track-wide ones first, then one
 *  block per machine. */
const groups = computed(() => {
  const out: { name: string; steps: Step[] }[] = []
  for (const s of steps.value) {
    let g = out.find((x) => x.name === s.group)
    if (!g) out.push((g = { name: s.group, steps: [] }))
    g.steps.push(s)
  }
  return out.sort((a, b) => (a.name ? 1 : 0) - (b.name ? 1 : 0))
})

function onEvent(e: any) {
  if (e.event === 'start') {
    steps.value.push({ key: e.key, label: e.label, group: e.group || '', status: 'running',
      detail: '', hint: '' })
  } else if (e.event === 'step') {
    const row = { key: e.key, label: e.label, group: e.group || '', status: e.status,
      detail: e.detail || '', hint: e.hint || '' }
    const i = steps.value.findIndex((s) => s.key === e.key && s.status === 'running')
    if (i >= 0) steps.value.splice(i, 1, row)
    else {
      // A check answered as several (node, image, weights mount...): each goes
      // before the placeholder of the check that produced it.
      const at = steps.value.findIndex((s) => s.group === row.group && s.status === 'running')
      if (at >= 0) steps.value.splice(at, 0, row)
      else steps.value.push(row)
    }
  } else if (e.event === 'end') {
    steps.value = steps.value.filter((s) => !(s.key === e.key && s.status === 'running'))
  } else if (e.event === 'done') {
    done.value = { ok: e.ok, runs_on: e.runs_on || [] }
  }
}

async function run() {
  const body = props.body ? props.body() : {}
  if (body === null) return
  abort?.abort()
  abort = new AbortController()
  steps.value = []
  done.value = null
  failure.value = ''
  visible.value = true
  running.value = true
  try {
    await postLines(`/baseline-hub/tracks/${props.slug}/preflight?stream=true`, onEvent,
      abort.signal, body)
  } catch (error: any) {
    if (error?.name !== 'AbortError') failure.value = apiErrorText(error, t('baselineHub.preflight.failed'))
  } finally {
    running.value = false
    // Whatever never answered (the stream broke off) is not still running.
    steps.value = steps.value.filter((s) => s.status !== 'running')
    ranAt.value = Date.now()
    store.set(storeKey.value, { steps: steps.value, done: done.value, failure: failure.value,
      at: ranAt.value })
  }
}

const ago = computed(() => {
  if (ranAt.value === null) return ''
  const s = Math.round((now.value - ranAt.value) / 1000)
  return s < 60 ? t('baselineHub.preflight.secondsAgo', { n: s })
    : t('baselineHub.preflight.minutesAgo', { n: Math.round(s / 60) })
})
const now = ref(Date.now())
let tick: ReturnType<typeof setInterval> | undefined
onMounted(() => { tick = setInterval(() => { now.value = Date.now() }, 15000) })
onBeforeUnmount(() => clearInterval(tick))

const icons = { running: Loading, pass: CircleCheck, warn: Warning, fail: CircleClose, skip: Remove }
</script>

<template>
  <span ref="root" class="hub-preflight">
  <el-popover :visible="visible" placement="bottom-end" :width="600"
    popper-class="hub-preflight-popper">
    <template #reference>
      <el-button :loading="running" :disabled="disabled" @click="run"
        @mouseenter="enter" @mouseleave="leave">{{ label }}</el-button>
    </template>
    <div class="preflight" @mouseenter="enter" @mouseleave="leave">
      <div class="head">
        <strong>{{ t('baselineHub.preflight.title') }}</strong>
        <span v-if="running" class="muted">{{ t('baselineHub.preflight.checking') }}</span>
        <span v-else-if="ago" class="muted">{{ ago }}</span>
        <el-tag v-else-if="done" size="small" :type="done.ok ? 'success' : 'danger'" effect="plain">
          {{ done.ok ? t('baselineHub.preflight.runsOn', { machines: done.runs_on.join(', ') })
            : t('baselineHub.preflight.nowhere') }}</el-tag>
      </div>
      <div v-if="failure" class="fail">{{ failure }}</div>
      <div v-for="g in groups" :key="g.name" class="group">
        <div v-if="g.name" class="group-name">{{ g.name }}</div>
        <div v-for="s in g.steps" :key="s.key + s.status" class="step" :class="s.status">
          <el-icon class="icon" :class="{ spin: s.status === 'running' }">
            <component :is="icons[s.status]" /></el-icon>
          <div class="body">
            <span class="label">{{ s.label }}</span>
            <span v-if="s.detail" class="detail">{{ s.detail }}</span>
            <div v-if="s.hint" class="hint muted">{{ s.hint }}</div>
          </div>
        </div>
      </div>
    </div>
  </el-popover>
  </span>
</template>

<style scoped>
.hub-preflight { display: inline-block; margin: 0 12px; }
.preflight { max-height: 60vh; overflow-y: auto; font-size: 13px; }
.head { display: flex; gap: 8px; align-items: center; margin-bottom: 8px; flex-wrap: wrap; }
.group + .group { margin-top: 8px; }
.group-name { font-weight: 600; margin: 4px 0; }
.step { display: flex; gap: 6px; align-items: flex-start; padding: 2px 0; }
.icon { margin-top: 2px; flex: none; }
.step.pass .icon { color: var(--el-color-success); }
.step.warn .icon { color: var(--el-color-warning); }
.step.fail .icon { color: var(--el-color-danger); }
.step.skip .icon, .step.running .icon { color: var(--el-text-color-secondary); }
.label { font-weight: 500; margin-right: 6px; }
.detail { word-break: break-word; }
.hint { font-size: 12px; }
.fail { color: var(--el-color-danger); margin-bottom: 6px; }
.spin { animation: spin 1s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
</style>
