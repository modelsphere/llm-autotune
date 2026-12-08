<script setup lang="ts">
/** The submit dialog. An entry arrives as a pasted cookbook command, so that
 *  is what the dialog asks for up front: a name, the image and the command.
 *  The platform compiles the command as you type and shows what will run;
 *  the parsed flags, env vars and volumes stay editable under Advanced, as
 *  rows or as JSON, and every edit there rebuilds the command.
 *
 *  In TRACK mode the track supplies everything it fixes: the weights path,
 *  served name, card type, precision and benchmark are shown locked, the
 *  image is a dropdown of the verified list, card count is read off the
 *  config, and a pasted command's fixed parts are replaced and reported —
 *  never silently. Without a track it is the free-form (admin) path.
 *
 *  "Start from" copies an earlier entry's config into a new entry; evolving
 *  an entry into its next version is the entry page's job.
 */
import { CopyDocument } from '@element-plus/icons-vue'
import { ElMessage } from 'element-plus'
import { computed, ref, watch } from 'vue'
import { api, apiErrorText, ConfigChips, InfoHint, useI18n } from '@/plugins/api'
import HubPreflight from './HubPreflight.vue'
import { type BaselineSubmission, type BaselineTrack, type FlagSpec } from '../types'

const props = defineProps<{
  modelValue: boolean
  track?: BaselineTrack | null
  resubmitOf?: BaselineSubmission | null
  gpuTypes: string[]
  flagCatalog: Record<string, FlagSpec[]>
}>()
const emit = defineEmits<{
  (e: 'update:modelValue', open: boolean): void
  (e: 'submitted', id: number): void
}>()

const { t } = useI18n()

const open = computed({
  get: () => props.modelValue,
  set: (v: boolean) => emit('update:modelValue', v),
})
const track = computed(() => props.track ?? null)
/** A contest token is asked for only when the track actually mirrors to a
 *  board — everywhere else it would be a field with no effect. */
const contestBoard = computed(() => track.value?.contest_benchmark_id ?? null)
const hasSavedToken = ref(false)
/** What this entry will be published as if the field is left blank — the name
 *  saved on the account, else the username. Shown as the placeholder so the
 *  answer is visible without typing anything. */
const publishedAs = ref('')
const resubmitOf = computed(() => props.resubmitOf ?? null)
/** The settings most entries never touch, collapsed until opened. */
const advanced = ref<string[]>([])
/** Under Advanced: the parsed config as rows, or the same as three JSON dicts. */
const asJson = ref(false)

const busy = ref(false)
const parsing = ref(false)
/** What the last compile dropped, rewrote or could not carry — never silent. */
const parseReport = ref<{
  platform_managed: string[]
  warnings: string[]
  normalized: string[]
} | null>(null)
/** Track mode: what the track overrode in the paste, and whether the pasted
 *  image is one of the verified ones. */
const trackReport = ref<{
  image_verified: boolean
  image_suggestion: string
  replaced: string[]
} | null>(null)

const emptyForm = () => ({
  name: '',
  scanEnabled: false, scanMin: 1, scanMax: 8, scanPoints: 5,
  is_baseline: false,
  served_model_name: '',
  model_path: '',
  engine: 'sglang',
  image: '',
  gpu_type: '',
  gpu_count: 1,
  machine_count: 1,
  precision: '',
  service_port: 28200,
  benchmark_slug: '',
  target_metric: '',
  max_run_minutes: 150,
  share_machine: false,
  contest_api_token: '',
  remember_contest_token: false,
  contributor: '',
  remember_contributor: false,
  notes: '',
  command: '',
  argsText: '{}',
  envText: '{}',
  volumesText: '{}',
})
const form = ref(emptyForm())
const scanPoints = computed(() => {
  const f = form.value, n = f.scanPoints - 1
  if (n < 1 || f.scanMax - f.scanMin + 1 < f.scanPoints) return []
  return Array.from({ length: f.scanPoints }, (_, i) =>
    f.scanMin + Math.floor((2 * i * (f.scanMax - f.scanMin) + n) / (2 * n)))
})
const canScan = computed(() => (track.value?.ranking_metric?.startsWith('bfcl_v4.')
    && !track.value?.slo.ttft_ms)
  || (!!resubmitOf.value?.track_id && !!resubmitOf.value?.bfcl_sweep?.resolved_concurrencies?.length))

type ArgRow = { key: string; mode: 'text' | 'bool'; value: string; on: boolean }
type KV = { key: string; value: string }
type Vol = { host: string; target: string }
const argRows = ref<ArgRow[]>([])
const envRows = ref<KV[]>([])
const volRows = ref<Vol[]>([])
const jsonBad = ref({ args: false, env: false, vols: false })
const commandFocused = ref(false)
const focusedPane = ref<'' | 'args' | 'env' | 'vols'>('')

/** Track mode: the engine follows the chosen verified image. */
watch(
  () => form.value.image,
  (image) => {
    const entry = track.value?.images.find((i) => i.image === image)
    if (entry) form.value.engine = entry.engine
  },
)

/** Cards the config occupies (tp × dp × pp), read off the rows. In track
 *  mode this IS the hardware ask; the server derives the same number. */
const cardsFromRows = computed(() => {
  let cards = 1
  for (const key of ['tp', 'dp', 'pp']) {
    const row = argRows.value.find((r) => r.key.trim() === key)
    const n = row && row.mode === 'text' ? parseInt(row.value, 10) : NaN
    if (!Number.isNaN(n) && n > 0) cards *= n
  }
  return cards
})

/** Multi-node is sglang-only until vLLM's Ray/external_launcher bootstrap is
 *  built, so the nodes control appears only where it could actually run. */
const supportsNodes = computed(() => form.value.engine === 'sglang')
const nodeCount = computed(() => Math.max(1, form.value.machine_count || 1))
/** Cards each machine holds: the world divided by the node count. `gpu_count`
 *  is the PER-MACHINE ask, which is exactly what the server expects. */
const perNodeCards = computed(() => {
  if (nodeCount.value <= 1) return cardsFromRows.value
  return cardsFromRows.value % nodeCount.value === 0
    ? cardsFromRows.value / nodeCount.value
    : 0
})
const nodesBad = computed(
  () =>
    supportsNodes.value &&
    nodeCount.value > 1 &&
    (cardsFromRows.value % nodeCount.value !== 0 || perNodeCards.value < 1),
)

/** The parsed config at a glance, above the fold: what will actually run. */
const parsedArgs = computed(() => rowsToArgs())
const parsedKeys = computed(() => Object.keys(parsedArgs.value))
const extrasLine = computed(() => {
  const parts: string[] = []
  const env = envRows.value.filter((r) => r.key.trim()).length
  const vols = volRows.value.filter((r) => r.host.trim() && r.target.trim()).length
  if (env) parts.push(t('baselineHub.submit.envCount', { n: env }))
  if (vols) parts.push(t('baselineHub.submit.volumeCount', { n: vols }))
  return parts.join(' · ')
})
/** Advanced holds something that is not at its default: said on the header,
 *  so a collapsed section never hides a setting that changes the run. */
const advancedNote = computed(() => {
  const f = form.value
  const parts: string[] = []
  if (f.share_machine) parts.push(t('baselineHub.submit.noteSharing'))
  if (nodeCount.value > 1) parts.push(t('baselineHub.submit.noteNodes', { n: nodeCount.value }))
  if (f.service_port !== 28200) parts.push(t('baselineHub.submit.notePort', { n: f.service_port }))
  if (f.contributor.trim()) parts.push(t('baselineHub.submit.noteAs', { name: f.contributor.trim() }))
  return parts.join(' · ')
})

// ---------------------------------------------------------------- sync engine

const lookup = computed(() => {
  const known = new Set<string>()
  const switches = new Set<string>()
  const alias: Record<string, string> = {}
  for (const spec of props.flagCatalog[form.value.engine] ?? []) {
    known.add(spec.key)
    if (spec.kind === 'switch') switches.add(spec.key)
    for (const a of spec.aliases) {
      known.add(a)
      alias[a] = spec.key
    }
  }
  return { known, switches, alias }
})

function isKnown(key: string): boolean {
  return !lookup.value.known.size || lookup.value.known.has(key.trim())
}

function onArgKeyBlur(r: ArgRow) {
  const canonical = lookup.value.alias[r.key.trim()]
  if (canonical) r.key = canonical
  if (lookup.value.switches.has(r.key.trim()) && r.mode === 'text' && r.value === '') {
    r.mode = 'bool'
    r.on = true
  }
  onUiEdit()
}

function rowsToArgs(): Record<string, unknown> {
  const out: Record<string, unknown> = {}
  for (const r of argRows.value) {
    if (!r.key.trim()) continue
    out[r.key.trim()] = r.mode === 'bool' ? r.on : r.value === '' ? true : r.value
  }
  return out
}
function argsToRows(args: Record<string, unknown>): ArgRow[] {
  return Object.entries(args).map(([k, v]) =>
    typeof v === 'boolean'
      ? { key: k, mode: 'bool' as const, value: '', on: v }
      : { key: k, mode: 'text' as const, value: String(v), on: true },
  )
}
function rowsToDict(rows: KV[]): Record<string, string> {
  const out: Record<string, string> = {}
  for (const r of rows) if (r.key.trim()) out[r.key.trim()] = r.value
  return out
}
function dictToRows(d: Record<string, unknown>): KV[] {
  return Object.entries(d).map(([k, v]) => ({ key: k, value: v == null ? '' : String(v) }))
}
function rowsToVols(): Record<string, string> {
  const out: Record<string, string> = {}
  for (const r of volRows.value) if (r.host.trim() && r.target.trim())
    out[r.host.trim()] = r.target.trim()
  return out
}
function volsToRows(d: Record<string, unknown>): Vol[] {
  return Object.entries(d).map(([host, target]) => ({ host, target: String(target ?? '') }))
}

/** The config as one runnable docker run line. Platform-managed flags are
 *  absent (each substrate sets its own); the weights ride the /model mount. */
function buildCommand(): string {
  const f = form.value
  const q = (s: string) => (/[\s"']/.test(s) ? JSON.stringify(s) : s)
  const lines = ['docker run']
  for (const r of envRows.value)
    if (r.key.trim()) lines.push(`  -e ${r.key.trim()}=${q(r.value)}`)
  for (const r of volRows.value)
    if (r.host.trim() && r.target.trim()) lines.push(`  -v ${r.host.trim()}:${r.target.trim()}`)
  if (f.model_path.trim()) lines.push(`  -v ${f.model_path.trim()}:/model`)
  lines.push(`  ${f.image.trim() || '<image>'}`)
  let serve = f.engine === 'vllm' ? '  vllm serve /model' : '  sglang serve --model-path /model'
  if (f.served_model_name.trim()) serve += ` --served-model-name ${q(f.served_model_name.trim())}`
  serve += ` --host 0.0.0.0 --port ${f.service_port}`
  lines.push(serve)
  for (const r of argRows.value) {
    if (!r.key.trim()) continue
    const flag = '--' + r.key.trim().replace(/_/g, '-')
    if (r.mode === 'bool') {
      lines.push(r.on ? `  ${flag}` : `  --no-${flag.slice(2)}`)
    } else {
      lines.push(r.value === '' ? `  ${flag}` : `  ${flag} ${q(r.value)}`)
    }
  }
  return lines.join(' \\\n')
}

function syncTextsFromRows() {
  if (focusedPane.value !== 'args') {
    form.value.argsText = JSON.stringify(rowsToArgs(), null, 2)
    jsonBad.value.args = false
  }
  if (focusedPane.value !== 'env') {
    form.value.envText = JSON.stringify(rowsToDict(envRows.value), null, 2)
    jsonBad.value.env = false
  }
  if (focusedPane.value !== 'vols') {
    form.value.volumesText = JSON.stringify(rowsToVols(), null, 2)
    jsonBad.value.vols = false
  }
}

function syncCommandFromState() {
  if (commandFocused.value) return
  const hasAnything = form.value.image.trim() || argRows.value.some((r) => r.key.trim())
  form.value.command = hasAnything ? buildCommand() : ''
}

function onUiEdit() {
  syncTextsFromRows()
  syncCommandFromState()
}

function parseDict(text: string): Record<string, unknown> | null {
  const parsed = JSON.parse(text || '{}')
  if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) return null
  return parsed as Record<string, unknown>
}

const timers: Record<string, number> = {}
function debounced(name: string, ms: number, fn: () => void) {
  window.clearTimeout(timers[name])
  timers[name] = window.setTimeout(fn, ms)
}

function onArgsText() {
  debounced('args', 350, () => {
    try {
      const parsed = parseDict(form.value.argsText)
      if (!parsed) throw new Error()
      argRows.value = argsToRows(parsed)
      jsonBad.value.args = false
      syncCommandFromState()
    } catch {
      jsonBad.value.args = true
    }
  })
}
function onEnvText() {
  debounced('env', 350, () => {
    try {
      const parsed = parseDict(form.value.envText)
      if (!parsed) throw new Error()
      envRows.value = dictToRows(parsed)
      jsonBad.value.env = false
      syncCommandFromState()
    } catch {
      jsonBad.value.env = true
    }
  })
}
function onVolumesText() {
  debounced('vols', 350, () => {
    try {
      const parsed = parseDict(form.value.volumesText)
      if (!parsed) throw new Error()
      volRows.value = volsToRows(parsed)
      jsonBad.value.vols = false
      syncCommandFromState()
    } catch {
      jsonBad.value.vols = true
    }
  })
}

function onCommandInput() {
  debounced('command', 600, parseCommand)
}

/** Server-side compile of the pasted command. In track mode the server
 *  answers with the track's fixed values already in place and a report of
 *  what it replaced; the image is taken only when it is a verified one. */
async function parseCommand(): Promise<boolean> {
  const command = form.value.command.trim()
  if (!command) return false
  parsing.value = true
  try {
    const { data } = await api.post('/baseline-hub/parse', {
      command,
      track: track.value?.slug ?? '',
    })
    if (data.engine) form.value.engine = data.engine
    if (data.cards > 0) form.value.gpu_count = data.cards
    const pastedImage = String(data.image ?? '').trim()
    if (track.value) {
      trackReport.value = data.track ?? null
      if (pastedImage && data.track?.image_verified) form.value.image = pastedImage
    } else if (pastedImage) {
      form.value.image = pastedImage
    }
    if ((data.model_path ?? '').trim()) form.value.model_path = data.model_path.trim()
    if (data.served_model_name && !resubmitOf.value)
      form.value.served_model_name = data.served_model_name
    if (data.service_port) form.value.service_port = data.service_port
    if (Object.keys(data.engine_args ?? {}).length)
      argRows.value = argsToRows(data.engine_args)
    if (Object.keys(data.extra_env ?? {}).length) envRows.value = dictToRows(data.extra_env)
    if (Object.keys(data.extra_volumes ?? {}).length)
      volRows.value = volsToRows(data.extra_volumes)
    parseReport.value = {
      platform_managed: data.platform_managed ?? [],
      warnings: data.warnings ?? [],
      normalized: data.normalized ?? [],
    }
    syncTextsFromRows()
    return true
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, 'Could not parse that command'))
    return false
  } finally {
    parsing.value = false
  }
}

function onCommandBlur() {
  commandFocused.value = false
  window.clearTimeout(timers.command)
  const command = form.value.command.trim()
  if (!command) {
    syncCommandFromState()
    return
  }
  parseCommand().then((ok) => {
    if (ok) syncCommandFromState()
  })
}

function onPaneBlur(pane: 'args' | 'env' | 'vols') {
  focusedPane.value = ''
  if (!jsonBad.value[pane]) syncTextsFromRows()
}

function useSuggestedImage() {
  if (!trackReport.value?.image_suggestion) return
  form.value.image = trackReport.value.image_suggestion
  trackReport.value = { ...trackReport.value, image_verified: true, image_suggestion: '' }
  onUiEdit()
}

// ------------------------------------------------------------------- dialog

/** Rebuild the form each time the dialog opens: empty, seeded from the track,
 *  or a copy of the submission being evolved. */
function prime() {
  const t = track.value
  form.value = emptyForm()
  // Only to word the token field ("saved — leave blank" vs "enter one"); the
  // token itself is never sent back to us, so there is nothing to prefill.
  hasSavedToken.value = false
  publishedAs.value = ''
  copiedFrom.value = null
  fromId.value = null
  advanced.value = []
  asJson.value = false
  if (track.value) {
    api.get('/auth/me')
      .then(({ data }) => {
        hasSavedToken.value = !!data.has_contest_token
        publishedAs.value = data.contest_contributor || data.username || ''
      })
      .catch(() => { hasSavedToken.value = false })
  }
  if (t) {
    form.value.served_model_name = t.served_model_name
    form.value.model_path = t.model_path
    form.value.gpu_type = t.gpu_type
    form.value.precision = t.precision
    form.value.benchmark_slug = t.benchmark_slug
    form.value.target_metric = t.ranking_metric
    form.value.max_run_minutes = t.max_run_minutes
    if (t.images.length === 1) form.value.image = t.images[0].image
    form.value.engine = t.images[0]?.engine ?? 'sglang'
  }
  if (resubmitOf.value) fill(resubmitOf.value)
  else void loadEntries()
  parseReport.value = null
  trackReport.value = null
  jsonBad.value = { args: false, env: false, vols: false }
  syncTextsFromRows()
  syncCommandFromState()
}

/** Copy an entry's config into the form. Inside a track only what an entrant
 *  chooses is copied — the image (when still verified) and the launch config;
 *  the track's fixed fields stay the track's. */
function fill(s: BaselineSubmission) {
  const f = form.value
  if (track.value) {
    if (track.value.images.some((i) => i.image === s.image)) f.image = s.image
  } else {
    Object.assign(f, {
      served_model_name: s.served_model_name,
      model_path: s.model_path,
      engine: s.engine,
      image: s.image,
      gpu_type: s.gpu_type,
      gpu_count: s.gpu_count,
      precision: s.precision,
      benchmark_slug: s.benchmark_slug,
      target_metric: String((s.objective ?? {}).target_metric ?? ''),
      max_run_minutes: s.max_run_minutes,
    })
  }
  Object.assign(f, {
    name: s.name,
    is_baseline: !!s.is_baseline,
    machine_count: s.machine_count || 1,
    service_port: s.service_port,
    share_machine: s.share_machine,
    notes: s.notes,
  })
  form.value.scanEnabled = !!s.bfcl_sweep?.resolved_concurrencies?.length
  form.value.scanMin = s.bfcl_sweep?.min ?? 1
  form.value.scanMax = s.bfcl_sweep?.max ?? 8
  form.value.scanPoints = s.bfcl_sweep?.points ?? 5
  argRows.value = argsToRows(s.engine_args ?? {})
  envRows.value = dictToRows(s.extra_env ?? {})
  volRows.value = volsToRows(s.extra_volumes ?? {})
}

// -- start from an earlier entry ---------------------------------------------

/** Entries to start from: this track's, or every entry on the free-form path. */
const entries = ref<BaselineSubmission[]>([])
const fromId = ref<number | null>(null)
const copiedFrom = ref<{ id: number; name: string } | null>(null)

async function loadEntries() {
  try {
    const params = track.value ? { track_id: track.value.id } : {}
    entries.value = (await api.get('/baseline-hub/submissions', { params })).data
  } catch {
    entries.value = []
  }
}

function entryLabel(s: BaselineSubmission): string {
  return `#${s.id} · ${s.name} v${s.version} · ${s.status}`
}

function startFrom(id: number) {
  const s = entries.value.find((e) => e.id === id)
  if (!s) return
  fill(s)
  form.value.name = `${s.name} (copy)`
  form.value.notes = ''
  copiedFrom.value = { id: s.id, name: `${s.name} v${s.version}` }
  parseReport.value = null
  trackReport.value = null
  jsonBad.value = { args: false, env: false, vols: false }
  syncTextsFromRows()
  syncCommandFromState()
  fromId.value = null
}

watch(
  () => props.modelValue,
  (isOpen) => {
    if (isOpen) prime()
  },
)

/** The entry's config as the server takes it, or null (with the reason
 *  shown) when the form cannot be sent as it is. */
function entryConfig() {
  if (jsonBad.value.args || jsonBad.value.env || jsonBad.value.vols) {
    ElMessage.error('A JSON pane is invalid — fix it (or re-edit the rows) first')
    return null
  }
  const f = form.value
  if (f.scanEnabled && !scanPoints.value.length) {
    ElMessage.error(t('baselineHub.bfcl.scanInvalid'))
    return
  }
  if (nodesBad.value) {
    ElMessage.error(t('baselineHub.submit.nodesBad'))
    return null
  }
  if (!track.value && nodeCount.value > 1 && f.gpu_count !== perNodeCards.value) {
    ElMessage.error(t('baselineHub.submit.gpuAskBad', { n: perNodeCards.value }))
    return null
  }
  return {
    ...(canScan.value ? { bfcl_sweep: f.scanEnabled ? {
      mode: 'linear', min: f.scanMin, max: f.scanMax, points: f.scanPoints,
    } : null } : {}),
    engine_args: rowsToArgs(),
    extra_env: rowsToDict(envRows.value),
    extra_volumes: rowsToVols(),
    service_port: f.service_port,
    machine_count: supportsNodes.value ? nodeCount.value : 1,
    share_machine: f.share_machine,
    notes: f.notes,
    // The published name applies with or without a contest — LLMBench lists
    // every submission under it. Blank = the saved name, else the username.
    ...(track.value
      ? {
          contributor: f.contributor.trim(),
          remember_contributor: f.remember_contributor,
          is_baseline: f.is_baseline,
        }
      : {}),
    // The token only does something where a board exists. Blank = fall back to
    // the saved one; with none, the entry is measured but not forwarded.
    ...(contestBoard.value
      ? {
          contest_api_token: f.contest_api_token.trim(),
          remember_contest_token: f.remember_contest_token,
        }
      : {}),
  }
}

/** The entry as the submit would send it, for the preflight; null (with the
 *  reason shown) when the form cannot be sent. */
function preflightBody() {
  const config = entryConfig()
  if (!config) return null
  const f = form.value
  return { name: f.name.trim() || 'preflight', image: f.image.trim(), ...config }
}

async function submit() {
  const config = entryConfig()
  if (!config) return
  const f = form.value
  busy.value = true
  try {
    let data: { id: number; warnings?: string[] }
    if (resubmitOf.value) {
      // Inside a track only the config may change; the fixed fields are not
      // even sent, so the server never has to refuse them.
      const body = track.value
        ? { name: f.name.trim(), image: f.image.trim(), ...config }
        : {
            name: f.name.trim(),
            model_path: f.model_path.trim(),
            image: f.image.trim(),
            gpu_type: f.gpu_type,
            gpu_count: f.gpu_count,
            precision: f.precision.trim(),
            benchmark_slug: f.benchmark_slug.trim(),
            target_metric: f.target_metric.trim(),
            max_run_minutes: f.max_run_minutes,
            ...config,
          }
      data = (await api.post(`/baseline-hub/submissions/${resubmitOf.value.id}/resubmit`, body)).data
    } else if (track.value) {
      data = (
        await api.post(`/baseline-hub/tracks/${track.value.slug}/submissions`, {
          name: f.name.trim(),
          image: f.image.trim(),
          ...config,
        })
      ).data
    } else {
      data = (
        await api.post('/baseline-hub/submissions', {
          name: f.name.trim(),
          served_model_name: f.served_model_name.trim(),
          model_path: f.model_path.trim(),
          engine: f.engine,
          image: f.image.trim(),
          gpu_type: f.gpu_type,
          gpu_count: f.gpu_count,
          precision: f.precision.trim(),
          benchmark_slug: f.benchmark_slug.trim(),
          target_metric: f.target_metric.trim(),
          max_run_minutes: f.max_run_minutes,
          ...config,
        })
      ).data
    }
    open.value = false
    // The Hub's warning recipe rules: the entry went in, but say why to look.
    if (data.warnings?.length)
      ElMessage({ type: 'warning', message: data.warnings.join('\n'), duration: 10000,
        showClose: true })
    emit('submitted', data.id)
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, 'Submit failed'))
  } finally {
    busy.value = false
  }
}

const title = computed(() => {
  const s = resubmitOf.value
  if (s) return `Evolve · ${s.name} → v${s.version + 1}`
  return track.value ? `Enter track · ${track.value.name}` : 'Submit baseline (free-form)'
})
</script>

<template>
  <el-dialog v-model="open" :title="title" width="860px" top="4vh" class="hub-dialog">
    <div class="head-row">
      <div v-if="track" class="track-banner">
        <b>{{ track.model_name }} · {{ track.gpu_type }}</b>
        <span v-if="track.gate_text" class="gate mono">{{ track.gate_text }}</span>
      </div>
      <span v-else />
      <el-select v-if="!resubmitOf && entries.length" v-model="fromId" filterable
        class="start-from" :placeholder="t('baselineHub.submit.startFrom')"
        @change="startFrom">
        <el-option v-for="e in entries" :key="e.id" :label="entryLabel(e)" :value="e.id" />
      </el-select>
    </div>
    <div v-if="copiedFrom" class="copied-from muted tiny">
      <el-icon><CopyDocument /></el-icon>
      {{ t('baselineHub.submit.copiedFrom') }}
      <router-link :to="`/baseline-hub/${copiedFrom.id}`" target="_blank" class="link">
        {{ copiedFrom.name }}</router-link>
    </div>

    <el-form label-position="top">
      <div v-if="track" class="baseline-flag">
        <el-checkbox v-model="form.is_baseline">{{ t('baselineHub.submit.isBaseline') }}</el-checkbox>
        <div v-if="canScan">
          <el-checkbox v-model="form.scanEnabled">{{ t('baselineHub.bfcl.scan') }}</el-checkbox>
          <div v-if="form.scanEnabled">
            <span>{{ t('baselineHub.bfcl.range') }}</span>
            <el-input-number v-model="form.scanMin" :min="1" :max="128" :precision="0" />
            <span>–</span>
            <el-input-number v-model="form.scanMax" :min="1" :max="128" :precision="0" />
            <span>{{ t('baselineHub.bfcl.points') }}</span>
            <el-input-number v-model="form.scanPoints" :min="2" :max="16" :precision="0" />
            <p class="muted tiny">{{ scanPoints.length ? scanPoints.join(', ') : t('baselineHub.bfcl.scanInvalid') }}</p>
            <p class="muted tiny">{{ t('baselineHub.bfcl.scanNote') }}</p>
          </div>
        </div>
        <InfoHint :width="360">{{ t('baselineHub.submit.isBaselineHint') }}</InfoHint>
      </div>
      <div class="grid-2">
        <el-form-item :label="t('baselineHub.submit.name')">
          <el-input v-model="form.name" placeholder="e.g. sglang cookbook" />
        </el-form-item>
        <el-form-item v-if="track">
          <template #label>
            <span>{{ t('baselineHub.submit.verifiedImage') }}</span>
            <InfoHint>{{ t('baselineHub.submit.verifiedHint') }}</InfoHint>
          </template>
          <el-select v-model="form.image" :placeholder="t('baselineHub.submit.pickImage')"
            style="width: 100%" @change="onUiEdit">
            <el-option v-for="i in track.images" :key="i.image"
              :label="i.label ? `${i.label} · ${i.image}` : i.image" :value="i.image" />
          </el-select>
          <div v-if="trackReport && !trackReport.image_verified" class="warn tiny">
            ⚠ {{ t('baselineHub.submit.notVerified') }}
            <template v-if="trackReport.image_suggestion">
              — <a class="link" @click="useSuggestedImage">{{
                t('baselineHub.submit.useSuggested', { image: trackReport.image_suggestion }) }}</a>
            </template>
          </div>
        </el-form-item>
        <el-form-item v-else :label="t('baselineHub.submit.dockerImage')">
          <el-input v-model="form.image" class="mono"
            placeholder="lmsysorg/sglang:v0.4.9" @input="onUiEdit" />
        </el-form-item>
      </div>
      <el-form-item v-if="!track" :label="t('baselineHub.submit.weightsPath')">
        <el-input v-model="form.model_path" class="mono"
          placeholder="/data/models/glm-5" @input="onUiEdit" />
      </el-form-item>

      <el-form-item>
        <template #label>
          <span>{{ t('baselineHub.submit.wholeCommand') }}</span>
          <span v-if="parsing" class="muted tiny compiling">
            {{ t('baselineHub.submit.compiling') }}</span>
          <InfoHint :width="420">{{ t('baselineHub.submit.commandHint') }}</InfoHint>
        </template>
        <el-input v-model="form.command" type="textarea" :rows="8" class="mono"
          placeholder="docker run -d --gpus all -v /mnt/models/x:/model … image sglang serve --tp 2 …"
          @input="onCommandInput" @focus="commandFocused = true" @blur="onCommandBlur" />
        <div v-if="parseReport" class="parse-report">
          <div v-if="parseReport.platform_managed.length" class="muted tiny">
            {{ t('baselineHub.submit.dropped') }}
            <span class="mono">{{ parseReport.platform_managed.join('  ') }}</span>
          </div>
          <div v-if="parseReport.normalized.length" class="muted tiny">
            {{ t('baselineHub.submit.normalized') }}
            <span class="mono">{{ parseReport.normalized.join(', ') }}</span>
          </div>
          <div v-for="w in parseReport.warnings" :key="w" class="warn tiny">⚠ {{ w }}</div>
        </div>
      </el-form-item>

      <!-- What will run: the parsed config, and what the track fixes. -->
      <div class="summary">
        <div class="summary-row">
          <span class="summary-label muted">{{ t('baselineHub.submit.willRun') }}</span>
          <span>
            <ConfigChips v-if="parsedKeys.length" :config="parsedArgs" :keys="parsedKeys"
              :cards="cardsFromRows" />
            <span v-else class="muted">{{ t('baselineHub.submit.nothingParsed') }}</span>
            <span v-if="extrasLine" class="muted tiny">{{ extrasLine }}</span>
          </span>
        </div>
        <div v-if="track" class="summary-row">
          <span class="summary-label muted">{{ t('baselineHub.submit.fixedByTrack') }}</span>
          <span class="fixed-line">
            <span class="mono">{{ track.model_path }}</span>
            · {{ t('baselineHub.submit.servedAs') }}
            <span class="mono">{{ track.served_model_name }}</span>
            · {{ cardsFromRows }} × {{ track.gpu_type }}<template v-if="nodeCount > 1">
              ({{ perNodeCards }} × {{ nodeCount }} {{ t('baselineHub.submit.nodes') }})</template>
            <template v-if="track.precision"> · {{ track.precision }}</template>
            <template v-if="track.benchmark_slug"> · {{ t('baselineHub.detail.benchmark') }}
              <span class="mono">{{ track.benchmark_slug }}</span></template>
          </span>
        </div>
        <div v-for="r in trackReport?.replaced ?? []" :key="r" class="muted tiny replaced">
          ↺ {{ r }}
        </div>
      </div>

      <!-- The one setting an entrant on a contest track has to supply. -->
      <el-form-item v-if="contestBoard && !hasSavedToken">
        <template #label>
          <span>{{ t('baselineHub.submit.contestToken') }}</span>
          <InfoHint :width="380">{{ t('baselineHub.submit.contestTokenHint',
            { id: contestBoard }) }}</InfoHint>
        </template>
        <el-input v-model="form.contest_api_token" type="password" show-password
          autocomplete="off" :placeholder="t('baselineHub.submit.contestTokenBlank')" />
        <el-checkbox v-if="form.contest_api_token.trim()" v-model="form.remember_contest_token">
          {{ t('baselineHub.submit.rememberToken') }}
        </el-checkbox>
      </el-form-item>

      <el-collapse v-model="advanced" class="advanced">
        <el-collapse-item name="advanced">
          <template #title>
            <span>{{ t('baselineHub.submit.advanced') }}</span>
            <span v-if="advancedNote" class="muted tiny advanced-note">{{ advancedNote }}</span>
          </template>

          <div class="pane-head">
            <span class="section-label">{{ t('baselineHub.submit.launchParams') }}</span>
            <el-radio-group v-model="asJson" size="small">
              <el-radio-button :value="false">{{ t('baselineHub.submit.asRows') }}</el-radio-button>
              <el-radio-button :value="true">JSON</el-radio-button>
            </el-radio-group>
          </div>

          <template v-if="!asJson">
            <el-form-item>
              <template #label>
                <span>{{ t('baselineHub.submit.flags') }}</span>
                <InfoHint :width="380">{{ t('baselineHub.submit.flagsHint') }}</InfoHint>
              </template>
              <div v-for="(r, i) in argRows" :key="i" class="kv-row">
                <el-input v-model="r.key" class="mono key" placeholder="flag_name"
                  @input="onUiEdit" @blur="onArgKeyBlur(r)" />
                <el-switch v-if="r.mode === 'bool'" v-model="r.on" class="val-switch"
                  @change="onUiEdit" />
                <el-input v-else v-model="r.value" class="mono val" placeholder="value"
                  @input="onUiEdit" />
                <el-tooltip v-if="r.key.trim() && !isKnown(r.key)"
                  :content="t('baselineHub.submit.unknownFlag')">
                  <span class="unknown-badge">?</span>
                </el-tooltip>
                <span v-else class="badge-spacer" />
                <el-button text class="row-remove" :title="t('baselineHub.submit.remove')"
                  @click="argRows.splice(i, 1); onUiEdit()">−</el-button>
              </div>
              <el-button size="small"
                @click="argRows.push({ key: '', mode: 'text', value: '', on: true })">
                {{ t('baselineHub.submit.addParam') }}
              </el-button>
            </el-form-item>

            <div class="grid-2">
              <el-form-item :label="t('baselineHub.submit.envVars')">
                <div v-for="(r, i) in envRows" :key="i" class="kv-row">
                  <el-input v-model="r.key" class="mono key" placeholder="NAME" @input="onUiEdit" />
                  <el-input v-model="r.value" class="mono val" placeholder="value"
                    @input="onUiEdit" />
                  <el-button text class="row-remove" :title="t('baselineHub.submit.remove')"
                    @click="envRows.splice(i, 1); onUiEdit()">−</el-button>
                </div>
                <el-button size="small" @click="envRows.push({ key: '', value: '' })">
                  {{ t('baselineHub.submit.addEnv') }}
                </el-button>
              </el-form-item>
              <el-form-item :label="t('baselineHub.submit.volumes')">
                <div v-for="(r, i) in volRows" :key="i" class="kv-row">
                  <el-input v-model="r.host" class="mono key" placeholder="/host/path"
                    @input="onUiEdit" />
                  <span class="arrow">→</span>
                  <el-input v-model="r.target" class="mono val" placeholder="/container/path"
                    @input="onUiEdit" />
                  <el-button text class="row-remove" :title="t('baselineHub.submit.remove')"
                    @click="volRows.splice(i, 1); onUiEdit()">−</el-button>
                </div>
                <el-button size="small" @click="volRows.push({ host: '', target: '' })">
                  {{ t('baselineHub.submit.addVolume') }}
                </el-button>
              </el-form-item>
            </div>
          </template>

          <template v-else>
            <el-form-item>
              <template #label>
                <span>{{ t('baselineHub.submit.argsJson') }}</span>
                <span v-if="jsonBad.args" class="warn tiny bad-note">
                  {{ t('baselineHub.submit.badJson') }}</span>
              </template>
              <el-input v-model="form.argsText" type="textarea" :rows="6" class="mono"
                :class="jsonBad.args ? 'json-bad' : ''" @input="onArgsText"
                @focus="focusedPane = 'args'" @blur="onPaneBlur('args')" />
            </el-form-item>
            <div class="grid-2">
              <el-form-item>
                <template #label>
                  <span>{{ t('baselineHub.submit.envJson') }}</span>
                  <span v-if="jsonBad.env" class="warn tiny bad-note">
                    {{ t('baselineHub.submit.badJsonShort') }}</span>
                </template>
                <el-input v-model="form.envText" type="textarea" :rows="3" class="mono"
                  :class="jsonBad.env ? 'json-bad' : ''" placeholder='{"SGLANG_XXX": "1"}'
                  @input="onEnvText" @focus="focusedPane = 'env'" @blur="onPaneBlur('env')" />
              </el-form-item>
              <el-form-item>
                <template #label>
                  <span>{{ t('baselineHub.submit.volumesJson') }}</span>
                  <span v-if="jsonBad.vols" class="warn tiny bad-note">
                    {{ t('baselineHub.submit.badJsonShort') }}</span>
                </template>
                <el-input v-model="form.volumesText" type="textarea" :rows="3" class="mono"
                  :class="jsonBad.vols ? 'json-bad' : ''"
                  placeholder='{"/data/moe-config": "/config:ro"}' @input="onVolumesText"
                  @focus="focusedPane = 'vols'" @blur="onPaneBlur('vols')" />
              </el-form-item>
            </div>
          </template>

          <div class="section-label">{{ t('baselineHub.submit.placement') }}</div>
          <template v-if="!track">
            <div class="grid-3">
              <el-form-item :label="t('baselineHub.submit.engine')">
                <el-select v-model="form.engine" style="width: 100%" :disabled="!!resubmitOf"
                  @change="onUiEdit">
                  <el-option value="sglang" label="sglang" />
                  <el-option value="vllm" label="vllm" />
                </el-select>
              </el-form-item>
              <el-form-item :label="t('baselineHub.submit.servedModel')">
                <el-input v-model="form.served_model_name" placeholder="e.g. glm-5"
                  :disabled="!!resubmitOf" @input="onUiEdit" />
              </el-form-item>
              <el-form-item :label="t('baselineHub.submit.precisionOptional')">
                <el-input v-model="form.precision" placeholder="fp8, awq-int4, …" />
              </el-form-item>
            </div>
            <div class="grid-2">
              <el-form-item>
                <template #label>
                  <span>{{ t('baselineHub.submit.gpuType') }}</span>
                  <InfoHint>{{ t('baselineHub.submit.gpuTypeHint') }}</InfoHint>
                </template>
                <el-select v-model="form.gpu_type" clearable
                  :placeholder="t('baselineHub.submit.anyCard')" style="width: 100%">
                  <el-option v-for="g in gpuTypes" :key="g" :label="g" :value="g" />
                </el-select>
              </el-form-item>
              <el-form-item>
                <template #label>
                  <span>{{ nodeCount > 1
                    ? t('baselineHub.submit.gpuCountPerNode')
                    : t('baselineHub.submit.gpuCount') }}</span>
                  <InfoHint>{{ nodeCount > 1
                    ? t('baselineHub.submit.gpuCountPerNodeHint')
                    : t('baselineHub.submit.gpuCountHint') }}</InfoHint>
                </template>
                <el-input-number v-model="form.gpu_count" :min="1" :max="16"
                  style="width: 100%" />
              </el-form-item>
            </div>
          </template>
          <div class="grid-2">
            <el-form-item>
              <template #label>
                <span>{{ t('baselineHub.submit.servicePort') }}</span>
                <InfoHint>{{ t('baselineHub.submit.servicePortHint') }}</InfoHint>
              </template>
              <el-input-number v-model="form.service_port" :min="1024" :max="65535"
                :controls="false" style="width: 100%" @change="onUiEdit" />
            </el-form-item>
            <el-form-item v-if="supportsNodes">
              <template #label>
                <span>{{ t('baselineHub.submit.nodes') }}</span>
                <InfoHint>{{ t('baselineHub.submit.nodesHint') }}</InfoHint>
              </template>
              <el-input-number v-model="form.machine_count" :min="1" :max="16"
                style="width: 100%" />
              <div v-if="nodesBad" class="warn tiny">{{ t('baselineHub.submit.nodesBad') }}</div>
              <div v-else-if="nodeCount > 1" class="muted tiny">
                {{ t('baselineHub.submit.perNodeCards', { n: perNodeCards }) }}
              </div>
            </el-form-item>
          </div>
          <el-form-item>
            <el-checkbox v-model="form.share_machine">
              {{ t('baselineHub.submit.allowSharing') }}
              <span class="muted tiny">{{ t('baselineHub.submit.allowSharingNote') }}</span>
            </el-checkbox>
          </el-form-item>

          <template v-if="!track">
            <div class="section-label">{{ t('baselineHub.submit.measurement') }}</div>
            <div class="grid-3">
              <el-form-item>
                <template #label>
                  <span>{{ t('baselineHub.submit.benchmark') }}</span>
                  <InfoHint>{{ t('baselineHub.submit.benchmarkHint') }}</InfoHint>
                </template>
                <el-input v-model="form.benchmark_slug" class="mono"
                  placeholder="(platform default)" />
              </el-form-item>
              <el-form-item>
                <template #label>
                  <span>{{ t('baselineHub.submit.rankingMetric') }}</span>
                  <InfoHint :width="360">{{ t('baselineHub.submit.rankingMetricHint') }}</InfoHint>
                </template>
                <el-input v-model="form.target_metric" class="mono"
                  placeholder="(benchmark score)" />
              </el-form-item>
              <el-form-item :label="t('baselineHub.submit.maxRunMinutes')">
                <el-input-number v-model="form.max_run_minutes" :min="5" :max="1440"
                  style="width: 100%" />
              </el-form-item>
            </div>
          </template>

          <div class="section-label">{{ t('baselineHub.submit.publishing') }}</div>
          <template v-if="track">
            <el-form-item>
              <template #label>
                <span>{{ t('baselineHub.submit.contributor') }}</span>
                <InfoHint :width="380">{{ t('baselineHub.submit.contributorHint') }}</InfoHint>
              </template>
              <el-input v-model="form.contributor" maxlength="255"
                :placeholder="publishedAs" />
              <el-checkbox v-if="form.contributor.trim()" v-model="form.remember_contributor">
                {{ t('baselineHub.submit.rememberContributor') }}
              </el-checkbox>
            </el-form-item>
          </template>
          <el-form-item v-if="contestBoard && hasSavedToken">
            <template #label>
              <span>{{ t('baselineHub.submit.contestToken') }}</span>
              <InfoHint :width="380">{{ t('baselineHub.submit.contestTokenHint',
                { id: contestBoard }) }}</InfoHint>
            </template>
            <el-input v-model="form.contest_api_token" type="password" show-password
              autocomplete="off" :placeholder="t('baselineHub.submit.contestTokenSaved')" />
            <el-checkbox v-if="form.contest_api_token.trim()" v-model="form.remember_contest_token">
              {{ t('baselineHub.submit.rememberToken') }}
            </el-checkbox>
          </el-form-item>
          <el-form-item :label="t('baselineHub.submit.notes')">
            <el-input v-model="form.notes" :placeholder="t('baselineHub.submit.notesPlaceholder')" />
          </el-form-item>
        </el-collapse-item>
      </el-collapse>
    </el-form>

    <template #footer>
      <el-button @click="open = false">{{ t('common.cancel') }}</el-button>
      <HubPreflight v-if="track" :slug="track.slug" :label="t('baselineHub.preflight.check')"
        :body="preflightBody" />
      <el-button type="primary" :loading="busy" @click="submit">
        {{ resubmitOf ? t('baselineHub.submit.submitAsVersion', { n: resubmitOf.version + 1 })
          : track ? t('baselineHub.enterTrack') : t('baselineHub.submit.submit') }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.head-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  margin-bottom: 10px;
}
.track-banner {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.gate {
  padding: 2px 8px;
  border-radius: 4px;
  background: var(--el-color-primary-light-9, #ecf5ff);
  color: var(--el-color-primary);
  font-weight: 600;
}
.start-from {
  width: 280px;
  flex: none;
}
.copied-from {
  display: flex;
  align-items: center;
  gap: 4px;
  margin: -4px 0 10px;
}
.summary {
  margin: -4px 0 16px;
  padding: 8px 12px;
  border-radius: 6px;
  background: var(--el-fill-color-light, #f5f7fa);
  font-size: 13px;
}
.summary-row {
  display: grid;
  grid-template-columns: 130px 1fr;
  gap: 12px;
  align-items: baseline;
  padding: 3px 0;
}
.summary-label {
  font-size: 12px;
}
.fixed-line {
  word-break: break-all;
}
.replaced {
  padding-left: 142px;
}
.advanced {
  margin-top: 4px;
}
.advanced-note {
  margin-left: 10px;
}
.pane-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}
.section-label {
  margin: 6px 0 8px;
  font-size: 12px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--autotune-muted, #909399);
}
.baseline-flag {
  display: flex;
  align-items: center;
  gap: 4px;
  margin-bottom: 8px;
}
.grid-2 {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px;
}
.grid-3 {
  display: grid;
  grid-template-columns: 1fr 1fr 1fr;
  gap: 16px;
}
@media (max-width: 760px) {
  .grid-2,
  .grid-3 {
    grid-template-columns: 1fr;
  }
  .head-row {
    flex-wrap: wrap;
  }
}
.kv-row {
  display: flex;
  gap: 6px;
  width: 100%;
  margin-bottom: 6px;
  align-items: center;
}
.kv-row .key {
  flex: 1.2;
}
.kv-row .val {
  flex: 1;
}
.kv-row .arrow {
  color: var(--autotune-muted, #909399);
}
.kv-row .val-switch {
  flex: 1;
}
.kv-row .row-remove {
  padding: 2px 6px;
  font-size: 16px;
  font-weight: 700;
  color: var(--autotune-muted, #909399);
}
.kv-row .row-remove:hover {
  color: var(--el-color-danger);
}
.unknown-badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 18px;
  flex: none;
  border-radius: 50%;
  background: var(--el-color-warning-light-8, #f8e3c5);
  color: var(--el-color-warning);
  font-size: 12px;
  font-weight: 700;
  cursor: help;
}
.badge-spacer {
  width: 18px;
  flex: none;
}
.parse-report {
  margin-top: 6px;
  width: 100%;
}
.warn {
  color: var(--el-color-warning);
}
.bad-note {
  margin-left: 8px;
}
.compiling {
  margin-left: 8px;
}
:deep(.json-bad .el-textarea__inner) {
  box-shadow: 0 0 0 1px var(--el-color-danger) inset;
}
.tiny {
  font-size: 11.5px;
  margin-left: 6px;
}
.link {
  color: var(--el-color-primary);
  cursor: pointer;
}
</style>
