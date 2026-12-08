<script setup lang="ts">
/** One track: its rules at a glance (model, gate, benchmark, entries,
 *  baseline, budget), the config that currently leads, and — a tab down —
 *  the whole board, the entries still on their way and the full rules.
 *
 *  The leader is the page's point. A track exists to answer "what is the best
 *  known way to serve this model on this card", so the answer sits at the top
 *  with its launch command attached, copyable in one click: a leader you
 *  cannot reproduce is trivia. The ranking table underneath is for reading
 *  how it was won, which is a second question.
 */
import { inLineLabel, queueTooltip as queueTooltipOf } from '../utils/queue'
import { referenceFloors, type ManualReferenceFloor } from '../utils/reference'
import { ElMessage, ElMessageBox } from 'element-plus'
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { api } from '@/plugins/api'
import { type BaselineSubmission, type BaselineTrackDetail, type BenchmarkYaml, type ParamsRollout, type ParamRisk, type TemplateSync, type FlagSpec, type MachineWeights, type TrackBenchmarkLive, type TrackBoardRow, type TrackQualityCell, type TrackReferencePlan, type TrackTemplate } from '../types'
import { Aim, Cpu, Document, Medal, Timer, Trophy } from '@element-plus/icons-vue'
import { BackLink, CatalogExportDialog, FactTile, PluginSlot, type CatalogCandidate } from '@/plugins/api'
import BaselineSubmitDialog from '../components/BaselineSubmitDialog.vue'
import HubPreflight from '../components/HubPreflight.vue'
import { CopyButton } from '@/plugins/api'
import { FlagChips } from '@/plugins/api'
import { InfoHint } from '@/plugins/api'
import { useI18n } from '@/plugins/api'
import { useAuthStore } from '@/plugins/api'
import { apiErrorText } from '@/plugins/api'
import { copyText } from '@/plugins/api'
import { useRowLink } from '@/plugins/api'
import { usePoll } from '@/plugins/api'
import { PageLoading, useFirstLoad } from '@/plugins/api'
import { exactTime, relativeTime } from '@/plugins/api'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const { t } = useI18n()
const inLine = (row: { queued_reason?: string; queue_ahead?: string[] }) => inLineLabel(t, row)
const queueTooltip = (row: { queued_reason?: string; queue_ahead?: string[] }) => queueTooltipOf(t, row)
const slug = computed(() => String(route.params.slug))

const track = ref<BaselineTrackDetail | null>(null)
const live = ref<TrackBenchmarkLive | null>(null)
const templates = ref<TrackTemplate[]>([])
const gpuTypes = ref<string[]>([])
const flagCatalog = ref<Record<string, FlagSpec[]>>({})
const isAdmin = computed(() => auth.user?.role === 'admin')
const tab = ref('board')
/** Rows measured under an older version of the benchmark are hidden by
 *  default: they cannot be compared with the rest, so showing them next to
 *  numbers they do not share invites exactly the comparison the board
 *  refuses to make. The toggle is there because they are still real runs. */
const hideStale = ref(true)

const submitOpen = ref(false)
const resubmitOf = ref<BaselineSubmission | null>(null)
const editOpen = ref(false)
const editBusy = ref(false)
const benchOpen = ref(false)
const benchBusy = ref(false)
const columnsOpen = ref(false)
const columnsBusy = ref(false)
/** Metric keys the admin picked, in pick order; empty = automatic. */
const chosenColumns = ref<string[]>([])
const columnLabels = ref<Record<string, string>>({})
/** Confirming an entry as the baseline: the dialog shows the plan (floors,
 *  who drops) from a dry run before anything is written. */
const refOpen = ref(false)
const refBusy = ref(false)
const refPlanning = ref(false)
const refRow = ref<TrackBoardRow | null>(null)
const refMargin = ref(5)
const refManualFloors = ref<ManualReferenceFloor[]>([])
const refPlannedBody = ref<{
  measurement_id: number; margin_points: number; floors: Record<string, number>
} | null>(null)
const refPlan = ref<TrackReferencePlan | null>(null)
const refError = ref('')
const bench = ref({
  mode: 'bind' as 'create' | 'bind',
  template: '',
  bind_benchmark_slug: '',
  confirm: false,
})
type ImageRow = { engine: string; image: string; label: string }
/** Machines of this track's card type — what the pin may point at — plus
 *  the ones with no card type recorded, listed disabled: a k8s machine whose
 *  node probe failed has none, and a machine that silently isn't in the list
 *  reads as a bug. Loaded when the edit dialog opens; admins only see this
 *  dialog, and /machines is an admin call. */
const pinnableMachines = ref<{ id: number; name: string; untyped: boolean }[]>([])
async function loadPinnable() {
  try {
    const all = (await api.get('/machines')).data as { id: number; name: string; gpu_type: string }[]
    pinnableMachines.value = all
      .filter((m) => m.gpu_type === track.value?.gpu_type || !m.gpu_type)
      .map((m) => ({ id: m.id, name: m.name, untyped: !m.gpu_type }))
  } catch {
    pinnableMachines.value = []
  }
}

const edit = ref({
  // Only for a track made before tracks required a Hugging Face id: set once.
  hf_model_id: '',
  model_path: '',
  images: [] as ImageRow[],
  cookbook_url: '',
  notes: '',
  max_run_minutes: 150,
  ranking_metric: '',
  contest_benchmark_id: undefined as number | undefined,
  ttft_ms: 60000,
  ttft_percentile: 'p50',
  min_request_output_tps: 15,
  pinned_machine_id: 0,
})

async function load() {
  track.value = (await api.get(`/baseline-hub/tracks/${slug.value}`)).data
}
/** Once per visit, not per poll: this one asks LLMBench. */
async function loadLive() {
  try {
    live.value = (await api.get(`/baseline-hub/tracks/${slug.value}/benchmark`)).data
  } catch {
    live.value = null
  }
}
async function loadTemplates() {
  try {
    templates.value = (await api.get('/baseline-hub/track-templates')).data
  } catch {
    templates.value = []
  }
}
/** The template this track's benchmark was filled from, when it had one. */
const template = computed(
  () => templates.value.find((t) => t.name === track.value?.template) ?? null,
)

/** Scenario columns, in the order they first appear on the board. */
const scenarioLabels = computed(() => {
  const seen: string[] = []
  for (const row of board.value)
    for (const s of row.scenarios) if (s.kind !== 'bfcl' && !seen.includes(s.label)) seen.push(s.label)
  return seen
})
function scenario(row: TrackBoardRow, label: string) {
  return row.scenarios.find((s) => s.label === label) ?? null
}
/** The non-throughput columns, taken from the rows themselves: a benchmark
 *  that gates on quality puts that number on every row it measured. */
const qualityColumns = computed(() => {
  const seen = new Map<string, TrackQualityCell>()
  for (const row of board.value)
    for (const q of row.quality) if (!seen.has(q.key)) seen.set(q.key, q)
  const cells = [...seen.values()]
  const modules = cells.filter((c) => c.kind === 'module').length
  return cells.map((c) => ({
    key: c.key,
    kind: c.kind,
    // One quality suite is just "Quality"; two need naming apart.
    header: c.kind === 'metric' ? c.label : modules > 1 ? `Quality · ${c.label}` : 'Quality',
  }))
})
function quality(row: TrackBoardRow, key: string): TrackQualityCell | null {
  return row.quality.find((q) => q.key === key) ?? null
}
function qualityText(cell: TrackQualityCell | null): string {
  if (cell?.key.startsWith('bfcl_v4') && /\.accuracy(?:_|$)/.test(cell.key)) return percent(cell.value)
  if (!cell || cell.value == null) return '—'
  return Math.abs(cell.value) >= 100 ? cell.value.toFixed(0) : cell.value.toPrecision(3)
}
function qualityGate(cell: TrackQualityCell | null): string {
  if (!cell) return ''
  if (cell.kind === 'module') {
    if (cell.detail) return `${cell.key}: ${cell.detail}`
    return cell.ok === null
      ? `${cell.key}: not reported`
      : `${cell.key}: every gate held`
  }
  const parts = []
  if (cell.min != null) parts.push(`≥ ${cell.min}`)
  if (cell.max != null) parts.push(`≤ ${cell.max}`)
  const gate = parts.length ? ` (${parts.join(', ')})` : ''
  return `${cell.key}${gate}`
}
function first(row: TrackBoardRow) {
  return row.scenarios.find((s) => s.kind !== 'bfcl') ?? null
}
const pending = computed(() => (track.value?.entries ?? []).filter((e) => e.status !== 'measured'))
const staleRows = computed(() => (track.value?.board ?? []).filter((r) => r.stale_benchmark))
const board = computed(() =>
  hideStale.value
    ? (track.value?.board ?? []).filter((r) => !r.stale_benchmark)
    : (track.value?.board ?? []),
)
const winner = computed(() => (track.value?.board ?? []).find((r) => r.rank === 1) ?? null)
const rankedCount = computed(() => (track.value?.board ?? []).filter((r) => r.rank).length)
/** Every spelling the winner's engine knows, so novel flags get badged. */
const knownFlags = computed(() =>
  (flagCatalog.value[winner.value?.engine ?? ''] ?? []).flatMap((s) => [s.key, ...s.aliases]),
)

function fmtTpm(v: number | null | undefined): string {
  return v == null ? '—' : Math.round(v).toLocaleString('en-US')
}
function fmt1(v: number | null | undefined): string {
  return v == null ? '—' : v.toFixed(1)
}
function fmtSec(ms: number | null | undefined): string {
  return ms == null ? '—' : `${(ms / 1000).toFixed(1)} s`
}
function fmtConc(c: number | null | undefined): string {
  return c == null ? '—' : String(Math.round(c))
}
function shortImage(reference: string): string {
  return reference.split('/').pop() ?? reference
}
function tokens(n: number | null): string {
  if (n == null) return '?'
  if (n >= 1000) {
    const k = n / 1000
    return `${Number.isInteger(k) ? k.toFixed(0) : k.toFixed(1)}k`
  }
  return String(n)
}
/** A sweep reads as its token shape; a replay has none, so it reads as itself. */
function scenarioText(m: { label?: string; input_tokens: number | null; output_tokens: number | null }) {
  if (m.input_tokens == null && m.label) return m.label
  return `${tokens(m.input_tokens)} in + ${tokens(m.output_tokens)} out`
}
/** Whether the board ranks by this module: the track's ranking metric is
 *  read off it. A module's LLMBench weight plays no part in the board. */
const ranksBy = (key: string) => (track.value?.ranking_metric ?? '').startsWith(`${key}.`)
const rankedBy = computed(() => {
  const m = track.value?.ranking_metric ?? ''
  if (m === 'bfcl_v4.total_tpm_card_norm') return t('baselineHub.bfcl.rankingMetric')
  if (m.endsWith('total_tpm_card_norm')) return t('baselineHub.rules.rankedByTpm')
  if (m.endsWith('output_tpm_card_norm')) return t('baselineHub.rules.rankedByOutput')
  return m || t('baselineHub.rules.rankedByScore')
})
const rankedByShort = computed(() => {
  const m = track.value?.ranking_metric ?? ''
  if (m === 'bfcl_v4.total_tpm_card_norm') return t('baselineHub.bfcl.rankedByTpm')
  if (m.endsWith('total_tpm_card_norm')) return t('baselineHub.fact.rankedByTpm')
  if (m.endsWith('output_tpm_card_norm')) return t('baselineHub.fact.rankedByOutput')
  return m || t('baselineHub.fact.rankedByScore')
})
const hasPerformance = computed(() => board.value.some((r) => r.scenarios.some((s) => s.kind !== 'bfcl')))
const bfclScenarios = computed(() => {
  const seen = new Map<string, string>()
  for (const row of board.value)
    for (const s of row.scenarios) if (s.kind === 'bfcl') seen.set(s.key, s.label)
  return [...seen].map(([key, label]) => ({ key, label }))
})
const takesGate = computed(() => !!track.value && (track.value.slo.ttft_ms > 0 || track.value.slo.min_request_output_tps > 0))
function bfcl(row: TrackBoardRow, key: string) {
  return row.scenarios.find((s) => s.key === key)
}
function percent(v: number | null | undefined): string {
  return v == null ? '—' : `${(v * 100).toFixed(2)}%`
}
const ttftPercentile = computed(() => track.value?.slo.ttft_percentile ?? 'p50')
const ttftLabel = computed(() => `TTFT ${ttftPercentile.value}`)

/** Quantization belongs to the model name (Qwen3.8-27B-FP8). When it is
 *  already there, the separate precision field is noise, not information. */
const showPrecision = computed(() => {
  const t = track.value
  if (!t?.precision) return false
  return !t.model_name.toLowerCase().includes(t.precision.toLowerCase())
})
/** The leader's whole config as one pasteable block: the exact docker line
 *  that produced the measurement, or — when a run predates the capture — the
 *  declared parts, so the button never copies nothing. */
const winnerConfigText = computed(() => {
  const w = winner.value
  if (!w) return ''
  if (w.launch_command) return w.launch_command
  const args = Object.entries(w.engine_args)
    .map(([k, v]) => (v === true ? `--${k.replace(/_/g, '-')}` : `--${k.replace(/_/g, '-')} ${v}`))
    .sort()
  return [`# image: ${w.image}`, `# engine: ${w.engine} ${w.engine_version}`, ...args].join('\n')
})
function copyWinner() {
  copyText(winnerConfigText.value, t('baselineHub.winner.copied'))
}

type TagType = 'success' | 'warning' | 'danger' | 'info' | 'primary'
function trackStatusType(status: string): TagType {
  return ({ open: 'success', draft: 'warning', retired: 'info' } as Record<string, TagType>)[status] ?? 'info'
}
function statusType(status: string): TagType {
  const looks: Record<string, TagType> = {
    queued: 'info', running: 'primary', measured: 'success', failed: 'danger', aborted: 'warning',
  }
  return looks[status] ?? 'info'
}

function openEntry() {
  resubmitOf.value = null
  submitOpen.value = true
}
function openResubmit(s: BaselineSubmission) {
  resubmitOf.value = s
  submitOpen.value = true
}
/** Evolve straight off the board: the entry behind the row, from the ones the
 *  track already handed us — a leader you cannot iterate on is a dead end. */
function evolveRow(row: TrackBoardRow) {
  const entry = (track.value?.entries ?? []).find((e) => e.id === row.submission_id)
  if (entry) openResubmit(entry)
  else ElMessage.error(t('baselineHub.msg.entryGone'))
}

async function abort(s: BaselineSubmission) {
  try {
    await ElMessageBox.confirm(
      s.status === 'running'
        ? t('baselineHub.msg.abortRunning', { name: s.name })
        : t('baselineHub.msg.abortQueued', { name: s.name }),
      t('baselineHub.msg.abortTitle'),
      {
        confirmButtonText: t('baselineHub.msg.abortConfirm'),
        cancelButtonText: t('baselineHub.msg.keep'),
        type: 'warning',
      },
    )
  } catch {
    return
  }
  try {
    await api.post(`/baseline-hub/submissions/${s.id}/abort`)
    await load()
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('baselineHub.msg.abortFailed')))
  }
}

// -------------------------------------------------------------------- admin

async function adminPost(path: string, ok: string) {
  try {
    const { data } = await api.post(`/baseline-hub/tracks/${slug.value}/${path}`)
    ElMessage.success(ok)
    await load()
    return data
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('baselineHub.msg.didNotWork')))
    return null
  }
}

async function onAdmin(command: string) {
  if (command === 'retry') {
    const data = await adminPost('retry-benchmark', t('baselineHub.msg.benchmarkRetried'))
    if (data?.status === 'draft')
      ElMessage.warning(data.benchmark_error || t('baselineHub.msg.stillDraft'))
    await loadLive()
  } else if (command === 'retire') {
    try {
      await ElMessageBox.confirm(
        t('baselineHub.msg.retireConfirm'), t('baselineHub.admin.retire'), {
          confirmButtonText: t('baselineHub.msg.retireAction'),
          cancelButtonText: t('baselineHub.msg.keep'),
          type: 'warning',
        },
      )
    } catch {
      return
    }
    await adminPost('retire', t('baselineHub.msg.trackRetired'))
  } else if (command === 'reopen') {
    await adminPost('reopen', t('baselineHub.msg.trackReopened'))
  } else if (command === 'adopt') {
    const data = await adminPost('adopt-submissions', t('baselineHub.msg.legacyAttached'))
    if (data) ElMessage.info(t('baselineHub.msg.attachedCounts', {
      subs: data.submissions, measurements: data.measurements }))
  } else if (command === 'benchmark') {
    openBenchmark()
  } else if (command === 'columns') {
    openColumns()
  } else if (command === 'params') {
    await openParams()
  } else if (command === 'sync') {
    await openTemplateSync()
  } else if (command === 'redlines') {
    openRedlines()
  } else if (command === 'edit') {
    const t = track.value
    if (!t) return
    edit.value = {
      hf_model_id: '',
      model_path: t.model_path,
      images: t.images.map((i) => ({ engine: i.engine, image: i.image, label: i.label ?? '' })),
      cookbook_url: t.cookbook_url,
      notes: t.notes,
      max_run_minutes: t.max_run_minutes,
      ranking_metric: t.ranking_metric,
      contest_benchmark_id: t.contest_benchmark_id ?? undefined,
      pinned_machine_id: t.pinned_machine_id ?? 0,
      ttft_ms: t.slo.ttft_ms,
      ttft_percentile: t.slo.ttft_percentile,
      min_request_output_tps: t.slo.min_request_output_tps,
    }
    editOpen.value = true
    void loadPinnable()
  }
}

/** Redlines: the minimums an entry has to clear, moved without changing what
 *  the benchmark measures. The old config hash joins the lineage, so no row
 *  stops ranking, and no row is re-judged — a frozen verdict stands.
 *
 *  The gate's own redlines are NOT here. `apply_gate` writes the TTFT ceiling
 *  and the per-request tok/s floor and demotes every other redline on a gated
 *  module, so a floor set on one of those from here would leave the track
 *  advertising an SLO its benchmark no longer runs, and would be wiped by the
 *  next gate change anyway. The server refuses them; this list never offers
 *  them. They move under Edit track, with the un-ranking that a gate costs. */
const GATE_METRICS = /^(ttft_(mean|p50|p90|p99)_ms|request_output_tps)$/

const redlinesOpen = ref(false)
const redlinesBusy = ref(false)
const redlinesError = ref('')
const redlineEdits = ref<Record<string, number | null>>({})

/** Every minimum the benchmark judges on that this dialog owns, in benchmark
 *  order, with the track's own note of which are confirmed quality floors. */
const redlineRows = computed(() => {
  const confirmed = track.value?.quality_floors ?? {}
  const rows: { key: string; metric: string; module: string; now: number; quality: boolean }[] = []
  for (const mod of live.value?.modules ?? []) {
    for (const metric of mod.metrics) {
      if (metric.role !== 'redline' || metric.min_val == null) continue
      if (GATE_METRICS.test(metric.key)) continue
      const key = `${mod.key}.${metric.key}`
      rows.push({
        key, metric: metric.key, module: mod.key,
        now: metric.min_val, quality: key in confirmed,
      })
    }
  }
  return rows
})

/** Only what actually moved — sending a floor its metric already has would
 *  rewrite the benchmark for nothing and put a no-op in the audit log. */
const redlineChanges = computed(() => {
  const out: Record<string, number> = {}
  for (const row of redlineRows.value) {
    const next = redlineEdits.value[row.key]
    if (next != null && next !== row.now) out[row.key] = next
  }
  return out
})

function openRedlines() {
  redlinesError.value = ''
  redlineEdits.value = Object.fromEntries(
    redlineRows.value.map((row) => [row.key, row.now]),
  )
  redlinesOpen.value = true
}

async function saveRedlines() {
  redlinesBusy.value = true
  redlinesError.value = ''
  try {
    await api.post(`/baseline-hub/tracks/${slug.value}/redlines`,
                   { floors: redlineChanges.value })
    ElMessage.success(t('baselineHub.admin.redlines.saved'))
    redlinesOpen.value = false
    await load()
    await loadLive()
  } catch (e) {
    redlinesError.value = apiErrorText(e, t('baselineHub.admin.redlines.failed'))
  } finally {
    redlinesBusy.value = false
  }
}

/** The mini params editor: the track's benchmark as LLMBench's own export
 *  YAML, edited by hand, and applied to one or more tracks.
 *
 *  What is applied is the DIFF between the document loaded and the document
 *  saved — never the document itself. Every track's benchmark carries its own
 *  identity, its own gate and its own quality floors, so writing this one's
 *  document onto three others would stamp this track's rules over theirs. The
 *  server computes the diff and refuses anything in it that is not a module
 *  param, naming the control that owns it instead. */
const paramsOpen = ref(false)
const paramsBusy = ref(false)
const paramsLoading = ref(false)
const paramsBase = ref('')          // the document as loaded — the diff's other side
const paramsText = ref('')          // the document as edited
const paramsTargets = ref<string[]>([])
/** No default: keeping the boards and un-ranking them are both irreversible,
 *  so the admin picks one, after seeing the preview. */
const paramsComparable = ref<boolean | null>(null)
/** Set when the editor was opened by "Sync params from template". */
const paramsSync = ref<TemplateSync | null>(null)
const paramsNote = ref('')
const paramsPreview = ref<ParamsRollout | null>(null)
const paramsError = ref('')
/** Every track this edit could go to — only ones with a benchmark the
 *  platform owns, because those are the only ones it may rewrite. */
const paramsTracks = ref<{ slug: string; name: string }[]>([])

const paramsDirty = computed(() => paramsText.value !== paramsBase.value)
/** The preview must match what would be applied (the text and the targets):
 *  Apply waits for it, so the risk list and the row count have been on screen. */
const previewedKey = ref('')
const paramsKey = computed(() => JSON.stringify([paramsText.value, paramsTargets.value]))
const previewCurrent = computed(() =>
  !!paramsPreview.value?.dry_run && previewedKey.value === paramsKey.value)
const risk = computed<ParamRisk[]>(() => paramsPreview.value?.risk ?? paramsSync.value?.risk ?? [])
const measuring = computed(() => risk.value.filter((r) => r.kind === 'measures').map((r) => r.key))
const capping = computed(() => risk.value.filter((r) => r.kind === 'cap').map((r) => r.key))
const inert = computed(() => risk.value.filter((r) => r.kind === 'inert').map((r) => r.key))
const atStake = computed(() => paramsPreview.value?.measured_rows ?? 0)

async function openParams(sync: TemplateSync | null = null) {
  paramsOpen.value = true
  paramsLoading.value = true
  paramsError.value = ''
  paramsPreview.value = null
  previewedKey.value = ''
  paramsNote.value = sync ? t('baselineHub.admin.params.syncNote', { name: sync.template }) : ''
  paramsComparable.value = null
  paramsSync.value = sync
  paramsTargets.value = [slug.value]
  try {
    const [loaded, all] = await Promise.all([
      sync ? Promise.resolve({ data: { yaml: sync.base_yaml } })
        : api.get<BenchmarkYaml>(`/baseline-hub/tracks/${slug.value}/benchmark/yaml`),
      api.get<BaselineTrackDetail[]>('/baseline-hub/tracks'),
    ])
    paramsBase.value = loaded.data.yaml
    paramsText.value = sync ? sync.yaml : loaded.data.yaml
    paramsTracks.value = all.data
      .filter((tr) => tr.benchmark_managed && tr.status !== 'retired')
      .map((tr) => ({ slug: tr.slug, name: tr.name }))
  } catch (e) {
    paramsError.value = apiErrorText(e, t('baselineHub.admin.params.loadFailed'))
  } finally {
    paramsLoading.value = false
  }
}

function paramsBody(dryRun: boolean) {
  return {
    base_yaml: paramsBase.value,
    yaml: paramsText.value,
    tracks: paramsTargets.value,
    comparable: paramsComparable.value === true,
    note: paramsNote.value,
    dry_run: dryRun,
  }
}

/** A dry run: the same refusals, the same param-name check against LLMBench,
 *  and per track what it would actually move — against that track's own
 *  current values, which is not always the same as this one's. */
/** "Sync params from template": the track's live benchmark with the params
 *  of its template (as it is now) written in, opened in the same editor — so
 *  it goes through the same preview, the same choice and the same rollout as
 *  a hand edit. A template of another shape is refused with the reason. */
async function openTemplateSync() {
  try {
    const { data } = await api.post<TemplateSync>(
      `/baseline-hub/tracks/${slug.value}/template-sync`, {})
    if (!Object.keys(data.params).length) {
      ElMessage.info(t('baselineHub.admin.params.syncNothing', { name: data.template }))
      return
    }
    await openParams(data)
  } catch (e) {
    ElMessage.error(apiErrorText(e, t('baselineHub.admin.params.syncFailed')))
  }
}

async function previewParams() {
  paramsBusy.value = true
  paramsError.value = ''
  paramsPreview.value = null
  const key = paramsKey.value
  try {
    const { data } = await api.post<ParamsRollout>(
      '/baseline-hub/params-rollout', paramsBody(true))
    paramsPreview.value = data
    previewedKey.value = key
  } catch (e) {
    paramsError.value = apiErrorText(e, t('baselineHub.admin.params.previewFailed'))
  } finally {
    paramsBusy.value = false
  }
}

/** The preview runs by itself: once when the editor opens with a change in
 *  it, then again whenever the YAML or the tracks change (debounced). */
let previewTimer: ReturnType<typeof setTimeout> | undefined
watch([paramsKey, paramsOpen, paramsLoading], () => {
  clearTimeout(previewTimer)
  if (!paramsOpen.value || paramsLoading.value || !paramsDirty.value
      || !paramsTargets.value.length || previewCurrent.value) return
  previewTimer = setTimeout(() => void previewParams(), 600)
})

/** Keeping rows ranking across a change that alters what is measured is a
 *  force: the button says so and asks once more. Un-ranking asks too. */
const forcing = computed(() => paramsComparable.value === true && measuring.value.length > 0)

async function applyParams() {
  if (paramsComparable.value === null) return
  if (!previewCurrent.value) {
    await previewParams()
    if (!previewCurrent.value) return
  }
  const n = paramsTargets.value.length
  if (forcing.value || paramsComparable.value === false) {
    try {
      await ElMessageBox.confirm(
        forcing.value
          ? t('baselineHub.admin.params.forceConfirm', { params: measuring.value.join(', ') })
          : t('baselineHub.admin.params.unrankConfirm', { rows: atStake.value, n }),
        forcing.value ? t('baselineHub.admin.params.forceTitle')
          : t('baselineHub.admin.params.unrankTitle', { rows: atStake.value }),
        { confirmButtonText: forcing.value ? t('baselineHub.admin.params.forceAction')
          : t('baselineHub.admin.params.unrankAction'),
          cancelButtonText: t('common.cancel'), type: 'warning' })
    } catch {
      return
    }
  }
  paramsBusy.value = true
  paramsError.value = ''
  try {
    const { data } = await api.post<ParamsRollout>(
      '/baseline-hub/params-rollout',
      { ...paramsBody(false), confirm: !paramsComparable.value })
    paramsPreview.value = data
    const done = data.tracks.filter((r) => r.ok).length
    if (data.stopped_at) {
      ElMessage.error(t('baselineHub.admin.params.stopped',
        { slug: data.stopped_at, n: done }))
    } else {
      ElMessage.success(t('baselineHub.admin.params.applied', { n: done }))
      paramsOpen.value = false
      await load()
      await loadLive()
    }
  } catch (e) {
    paramsError.value = apiErrorText(e, t('baselineHub.admin.params.applyFailed'))
  } finally {
    paramsBusy.value = false
  }
}

/** Replacing the benchmark is the one rule that can be changed rather than
 *  only re-read — and it costs the board its comparability, so the dialog
 *  says how many rows stop ranking before it will submit. Re-binding the
 *  benchmark the track already has is the exception: that only re-reads the
 *  live config hash, which is how a deliberate drift is accepted. */
function openBenchmark() {
  const t = track.value
  if (!t) return
  bench.value = {
    mode: t.benchmark_slug ? 'bind' : 'create',
    template: t.template || templates.value[0]?.name || '',
    bind_benchmark_slug: t.benchmark_slug,
    confirm: false,
  }
  benchOpen.value = true
}

/** Does this dialog point the track at something else than it has now? */
const benchChanges = computed(() => {
  const t = track.value
  if (!t) return false
  if (bench.value.mode === 'bind') return bench.value.bind_benchmark_slug.trim() !== t.benchmark_slug
  return true  // a fresh benchmark is always a different one
})
const benchLosses = computed(() =>
  benchChanges.value ? (track.value?.measured_count ?? 0) : 0,
)

/** What the benchmark runs, as LLMBench holds it now — the throughput
 *  scenarios and the modules that gate on something else. The template is
 *  only a fallback: a bound benchmark has no template, and a live one can
 *  have moved on from the template it was made from. */
const liveScenarios = computed(() => (live.value?.modules ?? []).filter((m) => m.is_scenario))
const liveQuality = computed(() => (live.value?.modules ?? []).filter(
  (m) => !m.is_scenario || m.module_name === 'bfcl_v4'))
function moduleGates(key: string): string {
  const mod = (live.value?.modules ?? []).find((m) => m.key === key)
  return (mod?.metrics ?? [])
    .filter((metric) => metric.role === 'redline')
    .map((metric) =>
      metric.min_val != null ? `${metric.key} ≥ ${metric.min_val}`
        : metric.max_val != null ? `${metric.key} ≤ ${metric.max_val}` : metric.key,
    )
    .join(', ')
}

/** Candidates: every metric the live benchmark declares, quality modules
 *  first — a throughput module's metrics are already the board's own columns. */
const columnCandidates = computed(() => {
  const mods = [...(live.value?.modules ?? [])].sort(
    (a, b) => Number(a.is_scenario) - Number(b.is_scenario) || a.order_index - b.order_index,
  )
  return mods.map((m) => ({
    key: m.key,
    module_name: m.module_name,
    is_scenario: m.is_scenario,
    metrics: m.metrics.map((metric) => ({
      key: `${m.key}.${metric.key}`,
      name: metric.key,
      role: metric.role,
      gate: metric.min_val != null ? `≥ ${metric.min_val}`
        : metric.max_val != null ? `≤ ${metric.max_val}` : '',
    })),
  }))
})

function openColumns() {
  const t = track.value
  chosenColumns.value = (t?.board_columns ?? []).map((c) => c.key)
  columnLabels.value = Object.fromEntries(
    (t?.board_columns ?? []).map((c) => [c.key, c.label]),
  )
  columnsOpen.value = true
}

async function saveColumns() {
  columnsBusy.value = true
  try {
    await api.patch(`/baseline-hub/tracks/${slug.value}`, {
      board_columns: chosenColumns.value.map((key) => ({
        key,
        label: (columnLabels.value[key] ?? '').trim(),
      })),
    })
    columnsOpen.value = false
    await load()
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('baselineHub.msg.couldNotSaveColumns')))
  } finally {
    columnsBusy.value = false
  }
}

async function saveBenchmark() {
  benchBusy.value = true
  try {
    const body = bench.value.mode === 'bind'
      ? {
          mode: 'bind',
          bind_benchmark_slug: bench.value.bind_benchmark_slug.trim(),
          confirm: bench.value.confirm,
        }
      : { mode: 'create', template: bench.value.template, confirm: bench.value.confirm }
    const { data } = await api.post(`/baseline-hub/tracks/${slug.value}/benchmark`, body)
    ElMessage.success(t('baselineHub.msg.measuresAgainst', { slug: data.benchmark_slug }))
    benchOpen.value = false
    await load()
    await loadLive()
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('baselineHub.msg.couldNotChangeBenchmark')))
  } finally {
    benchBusy.value = false
  }
}

async function saveEdit() {
  editBusy.value = true
  try {
    await api.patch(`/baseline-hub/tracks/${slug.value}`, {
      model_name: edit.value.hf_model_id.trim() || undefined,
      model_path: edit.value.model_path.trim() || undefined,
      images: edit.value.images
        .filter((i) => i.image.trim())
        .map((i) => ({ engine: i.engine, image: i.image.trim(), label: i.label.trim() })),
      cookbook_url: edit.value.cookbook_url.trim(),
      notes: edit.value.notes,
      max_run_minutes: edit.value.max_run_minutes,
      ranking_metric: edit.value.ranking_metric.trim(),
      // 0 unbinds. LLMBench holds the binding, so this has to be sent even
      // when it is being cleared — the board would keep forwarding otherwise.
      contest_benchmark_id: edit.value.contest_benchmark_id || 0,
      // 0 clears the pin: entries may again land on any machine of the card type.
      pinned_machine_id: edit.value.pinned_machine_id || 0,
    })
    const e = edit.value
    const before = track.value?.slo
    const gateChanged = !!before && (
      e.ttft_ms !== before.ttft_ms
      || e.ttft_percentile !== before.ttft_percentile
      || e.min_request_output_tps !== before.min_request_output_tps
    )
    if (gateChanged) {
      // Its own endpoint, and its own confirmation: this rewrites the
      // benchmark on LLMBench and stops every existing row from ranking.
      await ElMessageBox.confirm(
        t('baselineHub.admin.edit.gateConfirm'),
        t('baselineHub.admin.edit.confirmGate'),
        { type: 'warning' },
      )
      await api.post(`/baseline-hub/tracks/${slug.value}/gate`, {
        gate: {
          ttft_ms: e.ttft_ms,
          ttft_percentile: e.ttft_percentile,
          min_request_output_tps: e.min_request_output_tps,
        },
        confirm: true,
      })
      ElMessage.success(t('baselineHub.admin.edit.gateChanged'))
    }
    editOpen.value = false
    await load()
  } catch (error: any) {
    if (error === 'cancel' || error === 'close') return
    ElMessage.error(apiErrorText(error, t('baselineHub.msg.couldNotSave')))
  } finally {
    editBusy.value = false
  }
}

// ---------------------------------------------------------- model-catalog export

const catalogOpen = ref(false)
/** Every measured entry on the board, once each, by the platform's run
 *  behind its measurement. */
const catalogCandidates = computed<CatalogCandidate[]>(() => {
  const seen = new Set<number>()
  return (track.value?.board ?? []).flatMap((r) => {
    if (!r.run_id || seen.has(r.run_id)) return []
    seen.add(r.run_id)
    return [{
      run_id: r.run_id,
      label: r.version > 1 ? `${r.name} v${r.version}` : r.name,
      detail: r.rank ? `#${r.rank}` : '',
    }]
  })
})
/** Opens with the track's pair ticked: the same baseline and optimized entry
 *  a report on this track compares (the Hub picks them, see pair.py), so the
 *  export finds that report. */
const catalogInitial = computed(() => {
  const pair = track.value?.pair
  const picks: { run_id: number; role: string }[] = []
  if (pair?.baseline_run_id) picks.push({ run_id: pair.baseline_run_id, role: 'baseline' })
  if (pair?.optimized_run_id) picks.push({ run_id: pair.optimized_run_id, role: 'optimized' })
  return picks
})

// ---------------------------------------------------------- baseline

/** The track's confirmed baseline, if any — typed narrowly because the API
 *  sends `{}` until one exists. */
const reference = computed(() => {
  const r = track.value?.reference
  return r && 'measurement_id' in r ? r : null
})
const floorsList = computed(() =>
  Object.entries(track.value?.quality_floors ?? {}).map(([key, min]) => ({
    key, name: key.split('.').pop() ?? key, module: key.split('.')[0], min,
  })),
)
function floorsOf(moduleKey: string) {
  return floorsList.value.filter((f) => f.module === moduleKey)
}

// ---------------------------------------------------------- where the weights are

const weightsRows = computed(() => track.value?.weights ?? [])
const weightsSummary = computed(() => {
  const rows = weightsRows.value
  if (!rows.length) return ''
  if (rows.some((w) => w.state === 'checking')) return t('baselineHub.weights.checkingShort')
  const on = rows.filter((w) => w.state === 'present').length
  return t('baselineHub.weights.summary', { n: on, of: rows.length })
})
function weightsType(state: string) {
  return state === 'present' ? 'success' : ['absent', 'nocards'].includes(state) ? 'danger' : 'info'
}
/** On a machine of several nodes: which of them hold the weights. */
function weightsNodes(w: MachineWeights): string {
  if (w.state === 'absent') return w.nodes.find((n) => n.detail)?.detail ?? ''
  if (w.nodes.length < 2) return ''
  const on = w.nodes.filter((n) => n.present).map((n) => n.node)
  return t('baselineHub.weights.onNodes', { nodes: on.join(', '), n: on.length, of: w.nodes.length })
}
const weightsChecking = ref(false)
/** Ask every machine again, then follow the answers in as they come (a k8s
 *  machine probes its nodes, up to a minute). */
async function recheckWeights() {
  weightsChecking.value = true
  try {
    await api.post(`/baseline-hub/tracks/${slug.value}/weights/check`)
    for (let i = 0; i < 30; i++) {
      await load()
      if (!weightsRows.value.some((w) => w.state === 'checking')) break
      await new Promise((r) => setTimeout(r, 5000))
    }
  } catch (error) {
    ElMessage.error(apiErrorText(error, t('baselineHub.weights.recheckFailed')))
  } finally {
    weightsChecking.value = false
  }
}
/** A baseline can be confirmed when it passed, or missed only a quality
 *  minimum (its own scores then set the floors); the server has the last word. */
function confirmable(row: TrackBoardRow): boolean {
  if (row.passed) return true
  const reason = row.unranked_reason ?? ''
  return reason.startsWith('did not pass:') && reason.includes(' < ')
}

function openReference(row: TrackBoardRow) {
  refRow.value = row
  refMargin.value = reference.value?.margin_points ?? 5
  refManualFloors.value = []
  invalidateReferencePlan()
  refOpen.value = true
  void planReference()
}
let planSeq = 0
function invalidateReferencePlan() {
  ++planSeq
  refPlan.value = null
  refPlannedBody.value = null
  refError.value = ''
  refPlanning.value = false
}
// Invalidate immediately on every edit, including while an older preview is
// still in flight. Only a successful preview of these inputs enables confirm.
watch([refMargin, refManualFloors], invalidateReferencePlan, { deep: true, flush: 'sync' })
async function planReference() {
  const row = refRow.value
  if (!row) return
  const seq = ++planSeq
  refPlanning.value = true
  refPlan.value = null
  refPlannedBody.value = null
  refError.value = ''
  try {
    let floors: Record<string, number>
    try {
      floors = referenceFloors(refManualFloors.value)
    } catch (error) {
      refError.value = t(`baselineHub.admin.reference.${(error as Error).message}`)
      return
    }
    const body = {
      measurement_id: row.measurement_id, margin_points: refMargin.value, floors,
    }
    const { data } = await api.post(`/baseline-hub/tracks/${slug.value}/reference`, {
      ...body, dry_run: true,
    })
    if (seq === planSeq) {
      refPlan.value = data
      refPlannedBody.value = body
    }
  } catch (error: any) {
    if (seq === planSeq) {
      refPlan.value = null
      refError.value = apiErrorText(error, t('baselineHub.admin.reference.failed'))
    }
  } finally {
    if (seq === planSeq) refPlanning.value = false
  }
}
async function confirmReference() {
  const body = refPlannedBody.value
  if (!body || !refPlan.value?.floors.length || refPlanning.value || refBusy.value) return
  refBusy.value = true
  try {
    await api.post(`/baseline-hub/tracks/${slug.value}/reference`, body)
    ElMessage.success(t('baselineHub.admin.reference.done'))
    refOpen.value = false
    await Promise.all([load(), loadLive()])
  } catch (error: any) {
    ElMessage.error(apiErrorText(error, t('baselineHub.admin.reference.failed')))
  } finally {
    refBusy.value = false
  }
}
function fmtScore(v: number | null | undefined): string {
  if (v == null) return '—'
  return Math.abs(v) >= 100 ? v.toFixed(0) : v.toPrecision(3)
}

/** TuningAgent's console, when the install names one: "Tune with
 *  TuningAgent" opens its new-workspace form filled from this track. */
const tuningAgentUrl = ref('')
const tuneHref = computed(() =>
  tuningAgentUrl.value && track.value
    ? `${tuningAgentUrl.value}/new?track=${encodeURIComponent(track.value.slug)}`
    : '')
function openTuningAgent() {
  if (tuneHref.value) window.open(tuneHref.value, '_blank', 'noopener')
}

const page = useFirstLoad(load)
const poll = usePoll(load, 10000)
const pendingRows = useRowLink((row: BaselineSubmission) => `/baseline-hub/${row.id}`)
onMounted(async () => {
  // The page's own data first; the lists only its dialogs use come alongside.
  api.get('/machines/gpu-types')
    .then(({ data }) => (gpuTypes.value = data.gpu_types))
    .catch(() => (gpuTypes.value = []))
  api.get('/baseline-hub/flag-catalog')
    .then(({ data }) => (flagCatalog.value = data.engines))
    .catch(() => (flagCatalog.value = {}))
  api.get('/baseline-hub/tuning-agent')
    .then(({ data }) => (tuningAgentUrl.value = data.url || ''))
    .catch(() => (tuningAgentUrl.value = ''))
  if (!auth.user) void auth.fetchMe().catch(() => undefined)
  await Promise.all([page.run(), loadLive(), loadTemplates()])
  poll.start()
})
</script>

<template>
  <div v-if="track" class="page">
    <BackLink to="/baseline-hub" />
    <div class="header-row">
      <div>
        <h1 class="page-title">
          {{ track.name }}
          <el-tag :type="trackStatusType(track.status)" class="version" effect="plain">
            {{ track.status }}</el-tag>
        </h1>
        <span class="muted">
          {{ track.model_name }} · {{ track.gpu_type }}
          <template v-if="showPrecision"> · {{ track.precision }}</template>
          <template v-if="track.opened_at"> · opened {{ relativeTime(track.opened_at) }}</template>
          <template v-if="track.retired_at"> · retired {{ relativeTime(track.retired_at) }}</template>
        </span>
      </div>
      <div class="actions">
        <el-button v-if="track.status === 'open'" type="primary" @click="openEntry">
          {{ t('baselineHub.enterTrack') }}
        </el-button>
        <HubPreflight v-if="track.status === 'open'" :slug="track.slug"
          :label="t('baselineHub.preflight.trackCheck')" />
        <el-button v-if="tuneHref && track.status === 'open'" @click="openTuningAgent">
          {{ t('baselineHub.tuneWithTuningAgent') }}
        </el-button>
        <el-button v-if="catalogCandidates.length" @click="catalogOpen = true">
          {{ t('catalogExport.menu') }}
        </el-button>
        <el-dropdown v-if="isAdmin" trigger="click" @command="onAdmin">
          <el-button>{{ t('baselineHub.admin.menu') }} ▾</el-button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item v-if="track.status === 'draft'" command="retry">
                {{ t('baselineHub.admin.retryBenchmark') }}</el-dropdown-item>
              <el-dropdown-item command="edit">
                {{ t('baselineHub.admin.editTrack') }}</el-dropdown-item>
              <el-dropdown-item command="benchmark">
                {{ t('baselineHub.admin.changeBenchmark') }}</el-dropdown-item>
              <el-dropdown-item command="columns" :disabled="!track.benchmark_slug">
                {{ t('baselineHub.admin.chooseColumns') }}</el-dropdown-item>
              <el-dropdown-item command="params" :disabled="!track.benchmark_managed">
                {{ t('baselineHub.admin.editParams') }}</el-dropdown-item>
              <el-dropdown-item command="sync" :disabled="!track.benchmark_managed || !track.template">
                {{ t('baselineHub.admin.syncFromTemplate') }}</el-dropdown-item>
              <el-dropdown-item command="redlines" :disabled="!track.benchmark_managed">
                {{ t('baselineHub.admin.editRedlines') }}</el-dropdown-item>
              <el-dropdown-item command="adopt" :disabled="!track.benchmark_slug">
                {{ t('baselineHub.admin.adopt') }}</el-dropdown-item>
              <el-dropdown-item v-if="track.status === 'open'" command="retire" divided>
                {{ t('baselineHub.admin.retire') }}</el-dropdown-item>
              <el-dropdown-item v-if="track.status === 'retired'" command="reopen" divided>
                {{ t('baselineHub.admin.reopen') }}</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </div>
    </div>

    <el-alert v-if="track.status === 'draft'" type="warning" :closable="false" class="block">
      <b>{{ t('baselineHub.admin.draftAlert') }}</b>
      {{ track.benchmark_error || t('baselineHub.admin.draftWaiting') }}
      <template v-if="isAdmin">{{ t('baselineHub.admin.draftRetryHint') }}</template>
    </el-alert>
    <el-alert v-if="live?.drifted" type="error" :closable="false" class="block">
      <b>{{ t('baselineHub.admin.driftAlert') }}</b> {{ t('baselineHub.admin.driftSince') }}
      <span class="mono">{{ live.recorded_config_hash }}</span> →
      <span class="mono">{{ live.live?.config_hash }}</span>).
      {{ t('baselineHub.admin.driftNotComparable') }}
      <template v-if="isAdmin">
        <a class="link" @click="openBenchmark">{{ t('baselineHub.admin.driftRebind') }}</a>
        {{ t('baselineHub.admin.driftRebindTail') }}
      </template>
    </el-alert>

    <!-- The track at a glance; the full rules are a tab down. -->
    <div class="facts">
      <FactTile :icon="Cpu" :label="t('baselineHub.fact.model')">
        {{ track.served_model_name }}
        <template #sub>{{ track.gpu_type }}<template v-if="track.precision">
          · {{ track.precision }}</template><template v-if="weightsSummary">
          · {{ weightsSummary }}</template></template>
        <template #tip>{{ track.model_path }}<template v-for="i in track.images" :key="i.image">
{{ i.image }}</template></template>
      </FactTile>
      <FactTile :icon="Aim" :label="t('baselineHub.fact.gate')">
        <span class="mono">{{ track.gate_text }}</span>
        <template #sub>{{ rankedByShort }}</template>
        <template #tip>{{ t(takesGate ? 'baselineHub.rules.gateHint' : 'baselineHub.bfcl.ownRules') }}

{{ t('baselineHub.rules.rankedBy') }}: {{ rankedBy }}</template>
      </FactTile>
      <FactTile :icon="Document" :label="t('baselineHub.fact.benchmark')">
        <a v-if="live?.url" class="link mono" :href="live.url" target="_blank" rel="noopener">
          {{ track.benchmark_slug || '—' }}</a>
        <span v-else class="mono">{{ track.benchmark_slug || '—' }}</span>
        <template v-if="track.benchmark_slug" #sub>{{ track.benchmark_locked
          ? t('baselineHub.rules.locked') : t('baselineHub.rules.unlocked') }} ·
          {{ track.benchmark_managed ? t('baselineHub.rules.managed')
            : t('baselineHub.rules.bound') }}</template>
        <template v-if="track.benchmark_config_hash" #tip>{{
          t('baselineHub.rules.hash', { hash: track.benchmark_config_hash }) }}</template>
      </FactTile>
      <FactTile :icon="Trophy" :label="t('baselineHub.fact.entries')">
        {{ t('baselineHub.fact.ranked', { n: rankedCount }) }}
        <template #sub>{{ t('baselineHub.fact.entriesSub',
          { measured: track.board.length, pending: pending.length }) }}</template>
      </FactTile>
      <FactTile :icon="Medal" :label="t('baselineHub.fact.baseline')">
        <router-link v-if="reference" class="link nav-link"
          :to="`/baseline-hub/${reference.submission_id}`">{{ reference.name }}</router-link>
        <span v-else class="muted">{{ t('baselineHub.fact.noBaseline') }}</span>
        <template v-if="reference" #sub>{{ t('baselineHub.rules.referenceMargin',
          { margin: reference.margin_points }) }}</template>
        <template v-if="!reference" #tip>{{ t('baselineHub.rules.noReferenceHint') }}</template>
      </FactTile>
      <FactTile :icon="Timer" :label="t('baselineHub.fact.budget')">
        {{ t('baselineHub.rules.perEntry', { n: track.max_run_minutes }) }}
        <template v-if="track.cookbook_url" #sub>
          <a class="link" :href="track.cookbook_url" target="_blank" rel="noopener">
            {{ t('baselineHub.rules.cookbook') }}</a></template>
      </FactTile>
    </div>

    <!-- The answer the track exists to give, with the command that reproduces it. -->
    <el-card v-if="winner" class="block winner-card" shadow="never">
      <div class="winner-grid">
        <div class="winner-left">
          <div class="eyebrow">{{ t('baselineHub.winner.eyebrow') }}</div>
          <div class="winner-name">
            <router-link class="link nav-link" :to="`/baseline-hub/${winner.submission_id}`">
              {{ winner.name }}</router-link>
            <el-tag v-if="winner.version > 1" size="small" effect="plain" class="version">
              v{{ winner.version }}</el-tag>
          </div>
          <div class="hero-num mono">{{ track.ranking_metric.includes('.accuracy') ? percent(winner.value) : fmtTpm(winner.value) }}</div>
          <div class="muted hero-label">
            {{ track.ranking_metric.startsWith('bfcl_v4') ? rankedBy : t('baselineHub.winner.tpm') }}
            <InfoHint v-if="!track.ranking_metric.startsWith('bfcl_v4')" :width="360">{{ t('baselineHub.winner.tpmHint',
              { how: rankedBy, n: winner.gpu_count, card: track.gpu_type }) }}</InfoHint>
          </div>
          <div v-if="winner.quality.length" class="quality-line">
            <span v-for="q in winner.quality" :key="q.key" class="quality-chip">
              <template v-if="q.kind === 'module'">
                <span class="muted">{{ t('baselineHub.board.quality') }}</span>
                <el-tooltip :content="qualityGate(q)">
                  <el-tag v-if="q.ok === true" type="success" size="small" effect="plain">
                    {{ t('baselineHub.board.qualityPass') }}</el-tag>
                  <el-tag v-else-if="q.ok === false" type="danger" size="small">
                    {{ t('baselineHub.board.qualityFail') }}</el-tag>
                  <span v-else class="muted">—</span>
                </el-tooltip>
              </template>
              <template v-else>
                <span class="muted">{{ q.label }}</span>
                <b class="mono" :class="q.ok === false ? 'missed' : ''">{{ qualityText(q) }}</b>
                <span v-if="q.min != null" class="muted tiny">≥ {{ q.min }}</span>
                <span v-else-if="q.max != null" class="muted tiny">≤ {{ q.max }}</span>
              </template>
            </span>
          </div>
          <PluginSlot name="hub.track.winner" :props="{ track, row: winner }" />
          <div class="muted tiny-line">
            {{ t('baselineHub.winner.by', { who: winner.submitted_by || '—' }) }} ·
            {{ winner.gpu_count }}×{{ track.gpu_type }}
            <template v-if="winner.machine_name"> · {{ winner.machine_name }}</template> ·
            <span :title="exactTime(winner.measured_at)">{{ relativeTime(winner.measured_at) }}</span>
            <template v-if="rankedCount > 1"> ·
              {{ t(rankedCount === 2 ? 'baselineHub.winner.aheadOne' : 'baselineHub.winner.aheadMany',
                { n: rankedCount - 1 }) }}</template>
          </div>
          <div class="scenario-row">
            <div v-for="s in winner.scenarios" :key="s.key" class="scenario">
              <div class="scenario-label">{{ s.label }}</div>
              <template v-if="s.kind === 'bfcl'">
                <div class="scenario-tpm mono">{{ percent(s.accuracy) }}</div>
                <div class="muted tiny-line">{{ t('baselineHub.bfcl.cardNormTpm') }} {{ fmtTpm(s.tpm_card_norm) }} ·
                  {{ fmt1(s.passed_cases_per_hour) }} {{ t('baselineHub.bfcl.passed') }} ·
                  {{ t('baselineHub.bfcl.caseConcurrency') }} {{ fmtConc(s.case_concurrency) }}</div>
                <div class="muted tiny-line">
                  {{ ttftLabel }} {{ fmtSec(s.ttft_ms) }} ·
                  {{ fmt1(s.request_output_tps) }} {{ t('baselineHub.winner.perReq') }} ·
                  {{ t('baselineHub.bfcl.uptime') }} {{ percent(s.uptime) }}
                </div>
              </template>
              <div v-else class="scenario-tpm mono">{{ fmtTpm(s.tpm_card_norm) }}</div>
              <div v-if="s.kind !== 'bfcl'" class="muted tiny-line">
                {{ fmt1(s.request_output_tps) }} {{ t('baselineHub.winner.perReq') }} ·
                {{ ttftLabel }} {{ fmtSec(s.ttft_ms) }} ·
                {{ t('baselineHub.winner.concurrent', { n: fmtConc(s.concurrency) }) }}
              </div>
            </div>
          </div>
        </div>
        <div class="winner-right">
          <div class="config-head">
            <b>{{ t('baselineHub.winner.config') }}</b>
            <el-button size="small" type="primary" plain @click="copyWinner">
              {{ t('baselineHub.winner.copy') }}
            </el-button>
          </div>
          <div class="image-line">
            <span class="mono tiny-mono">{{ winner.image }}</span>
            <CopyButton :value="winner.image" label="Image copied" />
          </div>
          <FlagChips class="args-block" :args="winner.engine_args" :known="knownFlags" />
          <div v-if="Object.keys(winner.extra_env).length" class="muted tiny-line">
            env <span class="mono">{{ JSON.stringify(winner.extra_env) }}</span>
          </div>
          <div v-if="Object.keys(winner.extra_volumes).length" class="muted tiny-line">
            volumes <span class="mono">{{ JSON.stringify(winner.extra_volumes) }}</span>
          </div>
          <details class="command">
            <summary class="muted tiny-line">
              {{ winner.launch_command ? t('baselineHub.winner.exact')
                : t('baselineHub.winner.declared') }}
            </summary>
            <pre class="mono cmd">{{ winnerConfigText }}</pre>
          </details>
        </div>
      </div>
    </el-card>
    <el-card v-else class="block" shadow="never">
      <span v-if="!track.board.length" class="muted">{{ t('baselineHub.winner.none') }}</span>
      <span v-else class="muted">
        {{ t('baselineHub.winner.nothingRanks', { n: track.board.length }) }}
        <b>{{ track.board[0].unranked_reason }}</b>. {{ t('baselineHub.winner.eachReason') }}
      </span>
    </el-card>


    <el-tabs v-model="tab">
      <el-tab-pane name="board">
        <template #label>{{ t('baselineHub.board.tab') }}
          <span class="count">{{ track.board.length }}</span></template>
        <div class="tabhead">
          <p class="muted tabnote">
            {{ t('baselineHub.board.note', { n: track.measured_count }) }}
          </p>
          <div class="tabhead-actions">
            <el-checkbox v-if="staleRows.length" v-model="hideStale" size="small">
              {{ t('baselineHub.board.hideStale', { n: staleRows.length }) }}
              <InfoHint :width="360">{{ t('baselineHub.board.hideStaleHint') }}</InfoHint>
            </el-checkbox>
          </div>
        </div>
        <el-table :data="board" size="small"
          :empty-text="t('baselineHub.board.empty')">
          <el-table-column label="#" width="58">
            <template #default="{ row }">
              <span v-if="row.rank && row.rank <= 3" class="medal" :class="`medal-${row.rank}`">
                {{ row.rank }}</span>
              <span v-else-if="row.rank">{{ row.rank }}</span>
              <el-tooltip v-else :content="row.unranked_reason">
                <span class="muted">—</span>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column :label="t('baselineHub.entry')" min-width="190">
            <template #default="{ row }">
              <router-link class="link nav-link" :to="`/baseline-hub/${row.submission_id}`">{{ row.name }}</router-link>
              <el-tag v-if="row.version > 1" size="small" effect="plain" class="version">v{{ row.version }}</el-tag>
              <el-tooltip v-if="row.is_reference" :content="t('baselineHub.board.referenceHint')">
                <el-tag size="small" type="success" class="version">
                  {{ t('baselineHub.board.reference') }}</el-tag>
              </el-tooltip>
              <div class="muted tiny">{{ row.submitted_by }}<template v-if="row.machine_name"> · {{ row.machine_name }}</template></div>
            </template>
          </el-table-column>
          <el-table-column v-for="label in scenarioLabels" :key="label"
            :label="t('baselineHub.board.tpm', { label })" width="140" align="right">
            <template #default="{ row }">
              <span class="mono" :class="scenario(row, label)?.meets_gate === false ? 'missed' : ''">
                {{ fmtTpm(scenario(row, label)?.tpm_card_norm) }}</span>
            </template>
          </el-table-column>
          <template v-for="mod in bfclScenarios" :key="mod.key">
            <el-table-column :label="`${mod.label} · ${t('baselineHub.bfcl.accuracy')}`" min-width="180" align="right">
              <template #default="{ row }">
                <el-popover trigger="hover" width="520" :disabled="!bfcl(row, mod.key)?.levels?.length">
                  <template #reference><span>{{ percent(bfcl(row, mod.key)?.accuracy) }}
                    <small v-if="bfcl(row, mod.key)?.levels?.length"> · {{ bfcl(row, mod.key)?.levels?.length }} points</small>
                    <el-tag v-if="bfcl(row, mod.key)?.sweep_canceled" size="small" type="danger">
                      {{ t('baselineHub.bfcl.canceled') }}</el-tag>
                    <el-tag v-else-if="bfcl(row, mod.key)?.sweep_complete === false" size="small" type="warning">
                      {{ t('baselineHub.bfcl.partial', {
                        completed: bfcl(row, mod.key)?.sweep_points_completed ?? '?',
                        planned: bfcl(row, mod.key)?.sweep_points_planned ?? '?',
                      }) }}</el-tag></span></template>
                  <div v-for="level in bfcl(row, mod.key)?.levels ?? []" :key="level.concurrency" class="mono">
                    c{{ level.concurrency }} · {{ t('baselineHub.bfcl.cardNormTpm') }} {{ fmtTpm(level.metrics.total_tpm_card_norm) }} ·
                    {{ percent(level.metrics.accuracy) }} · {{ ttftLabel }} {{ fmtSec(level.metrics[`ttft_${ttftPercentile}_ms`]) }} ·
                    {{ fmt1(level.metrics.request_output_tps) }} {{ t('baselineHub.winner.perReq') }} ·
                    {{ t('baselineHub.bfcl.uptime') }} {{ percent(level.metrics.uptime) }}
                    <span v-if="level.metrics.valid === 0"> · {{ level.error || t('baselineHub.bfcl.pointFailed') }}</span>
                  </div>
                </el-popover>
              </template>
            </el-table-column>
            <el-table-column :label="`${mod.label} · ${t('baselineHub.bfcl.cardNormTpm')}`" min-width="180" align="right">
              <template #default="{ row }">{{ fmtTpm(bfcl(row, mod.key)?.tpm_card_norm) }}</template>
            </el-table-column>
            <el-table-column :label="t('baselineHub.bfcl.passed')" width="150" align="right">
              <template #default="{ row }">{{ fmt1(bfcl(row, mod.key)?.passed_cases_per_hour) }}</template>
            </el-table-column>
            <el-table-column :label="`${mod.label} · ${ttftLabel}`" min-width="180" align="right">
              <template #default="{ row }">{{ fmtSec(bfcl(row, mod.key)?.ttft_ms) }}</template>
            </el-table-column>
            <el-table-column :label="t('baselineHub.board.perRequest')" width="130" align="right">
              <template #default="{ row }">{{ fmt1(bfcl(row, mod.key)?.request_output_tps) }}</template>
            </el-table-column>
            <el-table-column :label="t('baselineHub.bfcl.uptime')" width="100" align="right">
              <template #default="{ row }">{{ percent(bfcl(row, mod.key)?.uptime) }}</template>
            </el-table-column>
            <el-table-column :label="t('baselineHub.bfcl.caseConcurrency')" width="125" align="right">
              <template #default="{ row }">{{ fmtConc(bfcl(row, mod.key)?.case_concurrency) }}</template>
            </el-table-column>
            <el-table-column :label="t('baselineHub.bfcl.coverage')" width="160" align="right">
              <template #default="{ row }">
                <el-tooltip :content="`TTFT: ${percent(bfcl(row, mod.key)?.ttft_coverage)} · Input: ${percent(bfcl(row, mod.key)?.input_usage_coverage)} · Output: ${percent(bfcl(row, mod.key)?.output_usage_coverage)} · Cache: ${percent(bfcl(row, mod.key)?.cache_usage_coverage)}`">
                  <span>{{ percent(bfcl(row, mod.key)?.ttft_coverage) }}</span>
                </el-tooltip>
              </template>
            </el-table-column>
          </template>
          <el-table-column v-if="hasPerformance" :label="t('baselineHub.board.perRequest')" width="130" align="right">
            <template #default="{ row }"><span class="mono">{{ fmt1(first(row)?.request_output_tps) }}</span></template>
          </el-table-column>
          <el-table-column v-if="hasPerformance" :label="ttftLabel" width="100" align="right">
            <template #default="{ row }"><span class="mono">{{ fmtSec(first(row)?.ttft_ms) }}</span></template>
          </el-table-column>
          <el-table-column v-for="col in qualityColumns" :key="col.key"
            :label="col.header" :width="col.kind === 'module' ? 110 : 110"
            :align="col.kind === 'module' ? 'center' : 'right'">
            <template #default="{ row }">
              <el-tooltip :content="qualityGate(quality(row, col.key))"
                :disabled="!quality(row, col.key)">
                <template v-if="col.kind === 'module'">
                  <el-tag v-if="quality(row, col.key)?.ok === true" type="success" size="small"
                    effect="plain">{{ t('baselineHub.board.qualityPass') }}</el-tag>
                  <el-tag v-else-if="quality(row, col.key)?.ok === false" type="danger"
                    size="small">{{ t('baselineHub.board.qualityFail') }}</el-tag>
                  <span v-else class="muted">—</span>
                </template>
                <span v-else class="mono"
                  :class="quality(row, col.key)?.ok === false ? 'missed' : ''">
                  {{ qualityText(quality(row, col.key)) }}</span>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column v-if="hasPerformance" :label="t('baselineHub.board.conc')" width="70" align="right">
            <template #default="{ row }"><span class="mono">{{ fmtConc(first(row)?.concurrency) }}</span></template>
          </el-table-column>
          <el-table-column :label="t('baselineHub.cards')" width="70" align="right">
            <template #default="{ row }">{{ row.gpu_count }}</template>
          </el-table-column>
          <el-table-column :label="t('baselineHub.image')" min-width="150">
            <template #default="{ row }">
              <span class="mono tiny-mono" :title="row.image">{{ shortImage(row.image) }}</span>
              <div v-if="row.engine_version" class="muted tiny">{{ row.engine }} {{ row.engine_version }}</div>
            </template>
          </el-table-column>
          <el-table-column :label="t('baselineHub.board.verdict')" min-width="170">
            <template #default="{ row }">
              <el-tag v-if="row.rank" type="success" size="small" effect="plain">
                {{ t('baselineHub.board.meetsGate') }}</el-tag>
              <el-tooltip v-else :content="row.unranked_reason">
                <el-tag type="danger" size="small">{{ row.unranked_reason.split(':')[0].split(' (')[0] }}</el-tag>
              </el-tooltip>
            </template>
          </el-table-column>
          <el-table-column :label="t('baselineHub.board.measured')" width="110">
            <template #default="{ row }">
              <span :title="exactTime(row.measured_at)">{{ relativeTime(row.measured_at) }}</span>
            </template>
          </el-table-column>
          <el-table-column label="" :width="isAdmin && track.benchmark_managed ? 180 : 90">
            <template #default="{ row }">
              <el-button v-if="track.status === 'open'" size="small" text type="primary"
                @click.stop="evolveRow(row)">{{ t('baselineHub.evolve') }}</el-button>
              <el-button v-if="isAdmin && track.benchmark_managed && confirmable(row) && !row.stale_benchmark"
                size="small" text :type="row.is_reference ? 'info' : 'success'"
                @click.stop="openReference(row)">{{ t('baselineHub.admin.confirmReference') }}</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>

      <el-tab-pane name="pending">
        <template #label>{{ t('baselineHub.board.pending') }}
          <span class="count">{{ pending.length }}</span></template>
        <p class="muted tabnote">{{ t('baselineHub.board.pendingNote') }}</p>
        <el-table :data="pending" size="small" style="cursor: pointer"
          :empty-text="t('baselineHub.board.pendingEmpty')"
          v-bind="pendingRows">
          <el-table-column prop="id" :label="t('common.id')" width="60" />
          <el-table-column :label="t('baselineHub.entry')" min-width="180">
            <template #default="{ row }">
              <b>{{ row.name }}</b>
              <el-tag v-if="row.version > 1" size="small" effect="plain" class="version">v{{ row.version }}</el-tag>
              <div class="muted tiny">{{ row.notes }}</div>
            </template>
          </el-table-column>
          <el-table-column :label="t('common.status')" width="120">
            <template #default="{ row }">
              <el-tooltip v-if="row.status === 'queued' && (row.queued_reason || row.queue_ahead?.length)"
                :content="queueTooltip(row)" placement="top">
                <el-tag :type="statusType(row.status)" size="small">{{ row.status }}</el-tag>
              </el-tooltip>
              <el-tag v-else :type="statusType(row.status)" size="small">{{ row.status }}</el-tag>
              <div v-if="row.status === 'running' && row.run_status" class="muted tiny">{{ row.run_status }}</div>
              <template v-else-if="row.status === 'queued'">
                <div class="muted tiny">{{ inLine(row) }}</div>
                <div v-if="row.queued_reason" class="muted tiny">{{ row.queued_reason }}</div>
              </template>
              <div v-else-if="row.status === 'failed'" class="muted tiny">{{ row.failure_class }}</div>
            </template>
          </el-table-column>
          <el-table-column :label="t('baselineHub.cards')" width="70">
            <template #default="{ row }">{{ row.gpu_count }}</template>
          </el-table-column>
          <el-table-column :label="t('baselineHub.submitted')" width="140">
            <template #default="{ row }">
              <span :title="exactTime(row.created_at)">{{ relativeTime(row.created_at) }}</span>
              <div class="muted tiny">{{ row.created_by_name }}</div>
            </template>
          </el-table-column>
          <el-table-column label="" width="170">
            <template #default="{ row }">
              <el-button v-if="['queued', 'running'].includes(row.status)" size="small"
                type="danger" plain @click.stop="abort(row)">
                {{ t('baselineHub.abort') }}</el-button>
              <el-button v-if="track!.status === 'open'" size="small"
                @click.stop="openResubmit(row)">{{ t('baselineHub.evolve') }}</el-button>
            </template>
          </el-table-column>
        </el-table>
      </el-tab-pane>
      <el-tab-pane name="rules" :label="t('baselineHub.rules.title')">
        <p class="muted tabnote">{{ t('baselineHub.fact.rulesNote') }}</p>
        <dl class="rules">
          <dt>{{ t('baselineHub.rules.weights') }}</dt>
          <dd><span class="mono">{{ track.model_path }}</span>
            <span class="muted tiny">{{ t('baselineHub.rules.servedAs',
              { name: track.served_model_name }) }}</span>
            <div v-for="w in weightsRows" :key="w.machine_id" class="image-line">
              <span>{{ w.machine }}</span>
              <el-tag size="small" :type="weightsType(w.state)" effect="plain">
                {{ t(`baselineHub.weights.${w.state}`) }}</el-tag>
              <span class="muted tiny">{{ weightsNodes(w) }}</span>
            </div>
            <el-button v-if="isAdmin && weightsRows.length" size="small" link type="primary"
              @click="recheckWeights">{{ t('baselineHub.weights.recheck') }}</el-button>
          </dd>
          <dt>{{ t('baselineHub.rules.images') }}</dt>
          <dd>
            <div v-for="i in track.images" :key="i.image" class="image-line">
              <span class="mono">{{ i.image }}</span>
              <el-tag size="small" effect="plain">{{ i.engine }}</el-tag>
              <span v-if="i.label" class="muted tiny">{{ i.label }}</span>
            </div>
          </dd>
          <dt>{{ t('baselineHub.rules.gate') }}</dt>
          <dd><span class="gate mono">{{ track.gate_text }}</span>
            <InfoHint :width="380">{{ t(takesGate ? 'baselineHub.rules.gateHint' : 'baselineHub.bfcl.ownRules') }}</InfoHint></dd>
          <dt>{{ t('baselineHub.rules.scenarios') }}</dt>
          <dd>
            <template v-if="liveScenarios.length">
              <span v-for="(m, i) in liveScenarios" :key="m.key">
                <template v-if="i > 0"> · </template>
                {{ scenarioText(m) }}
                <span v-if="ranksBy(m.key)" class="muted tiny">({{ t('baselineHub.rules.ranked') }})</span>
              </span>
            </template>
            <template v-else-if="template">
              <span v-for="(m, i) in template.modules.filter((x) => ['sweep', 'replay', 'bfcl'].includes(x.kind))"
                :key="m.key">
                <template v-if="i > 0"> · </template>
                {{ scenarioText({ label: m.kind === 'bfcl' ? `BFCL — ${m.task_set}` : m.dataset, input_tokens: m.input_tokens,
                                  output_tokens: m.output_tokens }) }}
                <span v-if="ranksBy(m.key)" class="muted tiny">({{ t('baselineHub.rules.ranked') }})</span>
              </span>
            </template>
            <span v-else class="muted">{{ t('baselineHub.rules.byBenchmark') }}</span>
          </dd>
          <dt v-if="liveQuality.length">{{ t('baselineHub.rules.quality') }}</dt>
          <dd v-if="liveQuality.length">
            <div v-for="m in liveQuality" :key="m.key" class="quality-mod">
              <span class="mono">{{ m.module_name }}</span>
              <span v-if="moduleGates(m.key)" class="mono gate-inline">{{ moduleGates(m.key) }}</span>
              <span v-else class="muted tiny">{{ t('baselineHub.rules.notGated') }}</span>
              <el-tag v-if="floorsOf(m.key).length" size="small" type="success" effect="plain"
                class="version">{{ t('baselineHub.rules.qualityFloor') }}</el-tag>
            </div>
          </dd>
          <dt v-if="liveQuality.length || reference">{{ t('baselineHub.rules.reference') }}</dt>
          <dd v-if="liveQuality.length || reference">
            <template v-if="reference">
              <router-link class="link nav-link" :to="`/baseline-hub/${reference.submission_id}`">
                {{ reference.name }}</router-link>
              <el-tag v-if="reference.version > 1" size="small" effect="plain" class="version">
                v{{ reference.version }}</el-tag>
              <span class="muted tiny">
                · {{ reference.confirmed_by }} ·
                <span :title="exactTime(reference.confirmed_at)">{{ relativeTime(reference.confirmed_at) }}</span>
                · {{ t('baselineHub.rules.referenceMargin', { margin: reference.margin_points }) }}
              </span>
              <div class="muted tiny mono">
                <span v-for="f in floorsList" :key="f.key" class="floor-chip">
                  {{ f.name }} ≥ {{ f.min }}<template v-if="reference.scores[f.key] != null">
                    ({{ fmtScore(reference.scores[f.key]) }})</template>
                </span>
              </div>
            </template>
            <template v-else>
              <span class="muted">{{ t('baselineHub.rules.noReference') }}</span>
              <InfoHint :width="360">{{ t('baselineHub.rules.noReferenceHint') }}</InfoHint>
            </template>
          </dd>
          <dt>{{ t('baselineHub.rules.rankedBy') }}</dt>
          <dd>{{ rankedBy }} <span class="muted tiny mono">{{ track.ranking_metric }}</span></dd>
          <dt>{{ t('baselineHub.rules.benchmark') }}</dt>
          <dd>
            <a v-if="live?.url" class="link mono" :href="live.url" target="_blank" rel="noopener">
              {{ track.benchmark_slug || '—' }}</a>
            <span v-else class="mono">{{ track.benchmark_slug || '—' }}</span>
            <el-tag v-if="track.benchmark_slug" size="small" effect="plain"
              :type="track.benchmark_locked ? 'success' : 'warning'" class="version">
              {{ track.benchmark_locked ? t('baselineHub.rules.locked')
                : t('baselineHub.rules.unlocked') }}</el-tag>
            <el-tag v-if="track.benchmark_slug" size="small" effect="plain" class="version">
              {{ track.benchmark_managed ? t('baselineHub.rules.managed')
                : t('baselineHub.rules.bound') }}</el-tag>
            <span v-if="track.benchmark_config_hash" class="muted tiny mono">
              {{ t('baselineHub.rules.hash', { hash: track.benchmark_config_hash }) }}</span>
            <el-button v-if="isAdmin" link type="primary" class="inline-change"
              @click="openBenchmark">{{ t('baselineHub.rules.change') }}</el-button>
          </dd>
          <dt v-if="track.cookbook_url">{{ t('baselineHub.rules.cookbook') }}</dt>
          <dd v-if="track.cookbook_url">
            <a class="link" :href="track.cookbook_url" target="_blank" rel="noopener">
              {{ track.cookbook_url }}</a>
          </dd>
          <dt>{{ t('baselineHub.rules.budget') }}</dt>
          <dd>{{ t('baselineHub.rules.perEntry', { n: track.max_run_minutes }) }}
            <span v-if="track.notes" class="muted tiny">· {{ track.notes }}</span></dd>
        </dl>
      </el-tab-pane>
      <!-- Tabs other plugins add to a track (pricing: what its winner is worth). -->
      <PluginSlot name="hub.track.tabs" :props="{ track, board, isAdmin }" />
    </el-tabs>

    <CatalogExportDialog v-model="catalogOpen" :candidates="catalogCandidates"
      :initial="catalogInitial" :model-name="track.model_name"
      :hf="track.hf_model_id" />
    <BaselineSubmitDialog v-model="submitOpen" :track="track" :resubmit-of="resubmitOf"
      :gpu-types="gpuTypes" :flag-catalog="flagCatalog"
      @submitted="(id: number) => { load(); router.push(`/baseline-hub/${id}`) }" />

    <el-dialog v-model="columnsOpen" :title="t('baselineHub.admin.columns.title')" width="680px">
      <p class="muted dialog-note">{{ t('baselineHub.admin.columns.note') }}</p>
      <p v-if="!columnCandidates.length" class="muted">
        {{ t('baselineHub.admin.columns.noModules') }}
      </p>
      <div v-for="mod in columnCandidates" :key="mod.key" class="col-module">
        <div class="col-module-head">
          <b class="mono">{{ mod.key }}</b>
          <el-tag size="small" effect="plain" :type="mod.is_scenario ? 'info' : 'success'">
            {{ mod.is_scenario ? t('baselineHub.admin.columns.throughput')
              : t('baselineHub.admin.columns.quality') }}</el-tag>
        </div>
        <el-checkbox-group v-model="chosenColumns" class="col-metrics">
          <div v-for="metric in mod.metrics" :key="metric.key" class="col-metric">
            <el-checkbox :value="metric.key">
              <span class="mono">{{ metric.name }}</span>
              <span v-if="metric.role !== 'display'" class="muted tiny">{{ metric.role }}</span>
              <span v-if="metric.gate" class="muted tiny">{{ metric.gate }}</span>
            </el-checkbox>
            <el-input v-if="chosenColumns.includes(metric.key)"
              v-model="columnLabels[metric.key]" size="small" class="col-label"
              :placeholder="t('baselineHub.admin.columns.headerPlaceholder')" />
          </div>
        </el-checkbox-group>
      </div>
      <template #footer>
        <el-button @click="chosenColumns = []">
          {{ t('baselineHub.admin.columns.automatic') }}</el-button>
        <el-button @click="columnsOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :loading="columnsBusy" @click="saveColumns">
          {{ t('baselineHub.admin.columns.save') }}</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="refOpen" :title="t('baselineHub.admin.reference.title')" width="640px"
      @close="invalidateReferencePlan">
      <p class="muted">{{ t('baselineHub.admin.reference.intro') }}</p>
      <dl v-if="refRow" class="rules current">
        <dt>{{ t('baselineHub.entry') }}</dt>
        <dd>
          <b>{{ refRow.name }}</b>
          <el-tag v-if="refRow.version > 1" size="small" effect="plain" class="version">v{{ refRow.version }}</el-tag>
          <span class="muted tiny"> · {{ refRow.submitted_by }} · {{ shortImage(refRow.image) }}</span>
        </dd>
      </dl>
      <el-form label-position="top" :disabled="refBusy">
        <el-form-item :label="t('baselineHub.admin.reference.margin')">
          <el-input-number v-model="refMargin" :min="0" :max="100" :step="1" :precision="1"
            @change="planReference" />
          <div class="muted tiny-line">{{ t('baselineHub.admin.reference.marginHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('baselineHub.admin.reference.manualFloors')">
          <div class="reference-manual-floors">
            <div class="muted tiny-line">{{ t('baselineHub.admin.reference.manualFloorsHint') }}</div>
            <div v-for="(floor, index) in refManualFloors" :key="index" class="reference-floor-row">
              <el-input v-model="floor.key" class="reference-floor-key"
                :aria-label="t('baselineHub.admin.reference.metric')"
                :placeholder="t('baselineHub.admin.reference.metricPlaceholder')" />
              <el-input-number v-model="floor.floor" :controls="false"
                :aria-label="t('baselineHub.admin.reference.floor')"
                :placeholder="t('baselineHub.admin.reference.floor')" />
              <el-button type="danger" plain @click="refManualFloors.splice(index, 1)">
                {{ t('baselineHub.admin.reference.removeFloor') }}
              </el-button>
            </div>
            <el-button @click="refManualFloors.push({ key: '', floor: null })">
              {{ t('baselineHub.admin.reference.addFloor') }}
            </el-button>
          </div>
        </el-form-item>
      </el-form>
      <el-button :loading="refPlanning" :disabled="refBusy" class="block" @click="planReference">
        {{ t('baselineHub.admin.reference.preview') }}
      </el-button>
      <div v-if="refPlanning" class="muted">{{ t('baselineHub.admin.reference.planning') }}</div>
      <el-alert v-else-if="refError" type="error" :closable="false" class="block">{{ refError }}</el-alert>
      <template v-else-if="refPlan">
        <div class="muted tiny-label">{{ t('baselineHub.admin.reference.floors') }}</div>
        <el-table :data="refPlan.floors" size="small" class="block">
          <el-table-column :label="t('baselineHub.admin.reference.metric')" min-width="200">
            <template #default="{ row }"><span class="mono">{{ row.key }}</span></template>
          </el-table-column>
          <el-table-column :label="t('baselineHub.admin.reference.score')" width="120" align="right">
            <template #default="{ row }"><span class="mono">{{ fmtScore(row.score) }}</span></template>
          </el-table-column>
          <el-table-column :label="t('baselineHub.admin.reference.was')" width="110" align="right">
            <template #default="{ row }"><span class="mono muted">{{ fmtScore(row.previous_min) }}</span></template>
          </el-table-column>
          <el-table-column :label="t('baselineHub.admin.reference.floor')" width="110" align="right">
            <template #default="{ row }"><b class="mono">{{ fmtScore(row.floor) }}</b></template>
          </el-table-column>
        </el-table>
        <el-alert v-if="refPlan.drops.length" type="warning" :closable="false" class="block">
          <b>{{ t('baselineHub.admin.reference.drops', { n: refPlan.drops.length }) }}</b>
          <div v-for="d in refPlan.drops" :key="d.measurement_id" class="tiny-line">
            {{ d.name }}<template v-if="d.version > 1"> v{{ d.version }}</template>
            <span class="muted"> — {{ d.reason }}</span>
          </div>
        </el-alert>
        <div v-else class="muted tiny-line">{{ t('baselineHub.admin.reference.noDrops') }}</div>
      </template>
      <template #footer>
        <el-button :disabled="refBusy" @click="refOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button type="success" :loading="refBusy"
          :disabled="refPlanning || !refPlannedBody || !refPlan || !refPlan.floors.length" @click="confirmReference">
          {{ t('baselineHub.admin.reference.confirm') }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="benchOpen" :title="t('baselineHub.admin.benchmark.title')" width="640px">
      <dl class="rules current">
        <dt>{{ t('baselineHub.admin.benchmark.now') }}</dt>
        <dd>
          <span class="mono">{{ track.benchmark_slug
            || t('baselineHub.admin.benchmark.noneBound') }}</span>
          <el-tag v-if="track.benchmark_slug" size="small" effect="plain" class="version">
            {{ track.benchmark_managed ? t('baselineHub.rules.managed')
              : t('baselineHub.rules.bound') }}</el-tag>
          <div v-if="track.benchmark_error" class="warn tiny-line">{{ track.benchmark_error }}</div>
          <div v-if="track.contest_benchmark_id" class="muted tiny-line">
            {{ t('baselineHub.rules.contestBoard', { id: track.contest_benchmark_id }) }}
          </div>
          <div v-if="track.contest_error" class="warn tiny-line">{{ track.contest_error }}</div>
        </dd>
        <dt>{{ t('baselineHub.admin.benchmark.measured') }}</dt>
        <dd>{{ t('baselineHub.admin.benchmark.rowsOnBoard', { n: track.measured_count }) }}</dd>
      </dl>
      <el-radio-group v-model="bench.mode" class="modes">
        <el-radio value="bind">{{ t('baselineHub.admin.benchmark.modeBind') }}</el-radio>
        <el-radio value="create">{{ t('baselineHub.admin.benchmark.modeCreate') }}</el-radio>
      </el-radio-group>
      <el-form label-position="top">
        <el-form-item v-if="bench.mode === 'bind'"
          :label="t('baselineHub.admin.benchmark.bindLabel')">
          <el-input v-model="bench.bind_benchmark_slug" class="mono" placeholder="sweep-test" />
          <div class="muted tiny-line">{{ t('baselineHub.admin.benchmark.bindHint') }}</div>
        </el-form-item>
        <el-form-item v-else :label="t('baselineHub.admin.benchmark.templateLabel')">
          <el-select v-model="bench.template" style="width: 100%">
            <el-option v-for="tpl in templates" :key="tpl.name" :value="tpl.name"
              :label="`${tpl.title || tpl.name} — ${t('baselineHub.admin.benchmark.scenarios',
                { n: tpl.modules.length })}`" />
          </el-select>
          <div class="muted tiny-line">{{ t('baselineHub.admin.benchmark.templateHint') }}</div>
        </el-form-item>
      </el-form>
      <el-alert v-if="benchLosses" type="warning" :closable="false" class="block">
        <b>{{ t('baselineHub.admin.benchmark.losing', { n: benchLosses }) }}</b>
        {{ t('baselineHub.admin.benchmark.losingNote', { slug: track.benchmark_slug }) }}
        <el-checkbox v-model="bench.confirm" class="confirm">
          {{ t('baselineHub.admin.benchmark.confirm') }}</el-checkbox>
      </el-alert>
      <template #footer>
        <el-button @click="benchOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :loading="benchBusy"
          :disabled="!!benchLosses && !bench.confirm" @click="saveBenchmark">
          {{ benchChanges ? t('baselineHub.admin.benchmark.change')
            : t('baselineHub.admin.benchmark.reread') }}
        </el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="redlinesOpen" :title="t('baselineHub.admin.redlines.title')"
      width="620px">
      <p class="muted tiny">{{ t('baselineHub.admin.redlines.intro') }}</p>
      <el-alert v-if="redlinesError" type="error" :closable="false" class="params-alert">
        {{ redlinesError }}</el-alert>

      <div v-if="!redlineRows.length" class="muted tiny section">
        {{ t('baselineHub.admin.redlines.none') }}</div>
      <div v-for="row in redlineRows" :key="row.key" class="redline-row">
        <div class="redline-name">
          <span class="mono">{{ row.metric }}</span>
          <span class="muted tiny">{{ row.module }}</span>
          <el-tag v-if="row.quality" size="small" type="warning" effect="plain">
            {{ t('baselineHub.admin.redlines.qualityFloor') }}</el-tag>
        </div>
        <el-input-number v-model="redlineEdits[row.key]" :controls="false" :min="0"
          :step="0.01" style="width: 130px" />
        <span v-if="redlineEdits[row.key] !== row.now" class="muted tiny mono">
          {{ t('baselineHub.admin.redlines.was', { v: row.now }) }}</span>
      </div>

      <p class="muted tiny section">{{ t('baselineHub.admin.redlines.gateHint') }}</p>
      <template #footer>
        <el-button @click="redlinesOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :loading="redlinesBusy"
          :disabled="!Object.keys(redlineChanges).length" @click="saveRedlines">
          {{ t('baselineHub.admin.redlines.save',
               { n: Object.keys(redlineChanges).length }) }}</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="paramsOpen" :title="t('baselineHub.admin.params.title')" width="860px">
      <div v-loading="paramsLoading">
        <p class="muted tiny">{{ t('baselineHub.admin.params.intro') }}</p>
        <el-alert v-if="paramsError" type="error" :closable="false" class="params-alert">
          {{ paramsError }}</el-alert>
        <el-alert v-if="paramsSync" type="info" :closable="false" class="params-alert"
          :title="t('baselineHub.admin.params.syncTitle', {
            name: paramsSync.template, n: Object.keys(paramsSync.params).length })">
          <div class="tiny">{{ t('baselineHub.admin.params.syncHint') }}</div>
          <div v-for="note in paramsSync.notes" :key="note" class="mono tiny">{{ note }}</div>
        </el-alert>

        <div class="muted tiny section">
          {{ t('baselineHub.admin.params.yamlSection', { slug: track?.benchmark_slug }) }}
          <InfoHint :width="420">{{ t('baselineHub.admin.params.yamlHint') }}</InfoHint>
        </div>
        <el-input v-model="paramsText" type="textarea" :rows="16" class="mono yaml-edit"
          spellcheck="false" />

        <div class="muted tiny section">{{ t('baselineHub.admin.params.applyTo') }}</div>
        <el-select v-model="paramsTargets" multiple filterable style="width: 100%"
          :placeholder="t('baselineHub.admin.params.applyToPlaceholder')">
          <el-option v-for="tr in paramsTracks" :key="tr.slug"
            :label="`${tr.name} (${tr.slug})`" :value="tr.slug" />
        </el-select>
        <p class="muted tiny tiny-line">{{ t('baselineHub.admin.params.orderHint') }}</p>

        <!-- What each changed param does to "old and new rows compare". -->
        <div v-if="risk.length" class="risk">
          <div class="muted tiny section">{{ t('baselineHub.admin.params.riskTitle') }}</div>
          <div v-if="measuring.length" class="risk-row">
            <el-tag type="danger" size="small" effect="dark">{{ t('baselineHub.admin.params.riskMeasures') }}</el-tag>
            <span class="mono tiny">{{ measuring.join(', ') }}</span>
          </div>
          <div v-if="capping.length" class="risk-row">
            <el-tag type="warning" size="small">{{ t('baselineHub.admin.params.riskCap') }}</el-tag>
            <span class="mono tiny">{{ capping.join(', ') }}</span>
          </div>
          <div v-if="inert.length" class="risk-row">
            <el-tag type="info" size="small">{{ t('baselineHub.admin.params.riskInert') }}</el-tag>
            <span class="mono tiny">{{ inert.join(', ') }}</span>
          </div>
        </div>

        <div class="muted tiny section">{{ t('baselineHub.admin.params.choiceTitle') }}
          <InfoHint :width="380">{{ t('baselineHub.admin.params.choiceHint') }}</InfoHint></div>
        <el-radio-group v-model="paramsComparable" class="choice">
          <el-radio :value="true">{{ t('baselineHub.admin.params.comparable') }}</el-radio>
          <el-radio :value="false">{{ t('baselineHub.admin.params.notComparable') }}</el-radio>
        </el-radio-group>
        <el-alert v-if="forcing" type="warning" :closable="false" show-icon class="params-alert"
          :title="t('baselineHub.admin.params.altered')" />
        <el-alert v-else-if="paramsComparable === false" type="warning" :closable="false" show-icon
          class="params-alert"
          :title="previewCurrent ? t('baselineHub.admin.params.unrankWarnTitle', { rows: atStake })
            : t('baselineHub.admin.params.unrankWarnTitleUnknown')" />

        <el-form-item :label="t('baselineHub.admin.params.note')" label-position="top">
          <el-input v-model="paramsNote"
            :placeholder="t('baselineHub.admin.params.notePlaceholder')" />
        </el-form-item>

        <template v-if="paramsPreview">
          <div class="muted tiny section">
            {{ paramsPreview.dry_run ? t('baselineHub.admin.params.wouldChange')
              : t('baselineHub.admin.params.didChange') }}</div>
          <div v-for="row in paramsPreview.tracks" :key="row.slug" class="params-row">
            <div class="params-row-head">
              <span class="mono">{{ row.slug }}</span>
              <span v-if="row.ok" class="ok tiny">{{ row.benchmark_config_hash.slice(0, 8) }}</span>
              <span v-else class="warn tiny">{{ row.error }}</span>
            </div>
            <div v-if="!row.applied.length && row.ok" class="muted tiny">
              {{ t('baselineHub.admin.params.noMove') }}</div>
            <div v-for="(line, i) in row.applied" :key="i" class="mono tiny params-line">
              {{ line }}</div>
          </div>
          <p v-if="paramsPreview.stopped_at" class="warn tiny">
            {{ t('baselineHub.admin.params.stoppedHint', { slug: paramsPreview.stopped_at }) }}</p>
        </template>
      </div>
      <template #footer>
        <el-button @click="paramsOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button :type="forcing || paramsComparable === false ? 'danger' : 'primary'"
          :loading="paramsBusy"
          :disabled="!paramsDirty || !paramsTargets.length || paramsComparable === null"
          @click="applyParams">
          {{ forcing ? t('baselineHub.admin.params.applyForce', { n: paramsTargets.length })
            : t('baselineHub.admin.params.apply', { n: paramsTargets.length }) }}</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="editOpen" :title="t('baselineHub.admin.edit.title')" width="720px">
      <el-form label-position="top">
        <el-form-item v-if="track && !track.hf_model_id">
          <template #label>
            <span>{{ t('baselineHub.admin.newTrack.modelName') }}</span>
            <InfoHint :width="360">{{ t('baselineHub.admin.edit.hfOnceHint') }}</InfoHint>
          </template>
          <el-input v-model="edit.hf_model_id" class="mono" placeholder="Qwen/Qwen3.8-27B-FP8" />
        </el-form-item>
        <el-form-item>
          <template #label>
            <span>{{ t('baselineHub.admin.edit.weightsPath') }}</span>
            <InfoHint :width="360">{{ t('baselineHub.admin.edit.weightsPathHint') }}</InfoHint>
          </template>
          <el-input v-model="edit.model_path" class="mono" />
        </el-form-item>
        <div class="muted tiny section">{{ t('baselineHub.admin.edit.images') }}</div>
        <div v-for="(row, i) in edit.images" :key="i" class="image-row">
          <el-select v-model="row.engine" style="width: 110px">
            <el-option value="sglang" label="sglang" />
            <el-option value="vllm" label="vllm" />
          </el-select>
          <el-input v-model="row.image" class="mono" />
          <el-input v-model="row.label" :placeholder="t('baselineHub.admin.newTrack.labelOptional')"
            style="width: 160px" />
          <el-button text class="row-remove" @click="edit.images.splice(i, 1)">−</el-button>
        </div>
        <el-button size="small" class="add"
          @click="edit.images.push({ engine: 'sglang', image: '', label: '' })">
          {{ t('baselineHub.admin.edit.addImage') }}</el-button>
        <div class="grid-2">
          <el-form-item :label="t('baselineHub.admin.edit.rankingMetric')">
            <el-input v-model="edit.ranking_metric" class="mono" />
          </el-form-item>
          <el-form-item :label="t('baselineHub.admin.edit.budget')">
            <el-input-number v-model="edit.max_run_minutes" :min="5" :max="1440" style="width: 100%" />
          </el-form-item>
        </div>
        <el-form-item :label="t('baselineHub.admin.edit.pinnedMachine')">
          <el-select v-model="edit.pinned_machine_id" style="width: 100%">
            <el-option :value="0" :label="t('baselineHub.admin.edit.anyMachine', { gpu: track?.gpu_type ?? '' })" />
            <el-option v-for="m in pinnableMachines" :key="m.id" :value="m.id" :disabled="m.untyped"
              :label="m.untyped ? t('baselineHub.admin.edit.untypedMachine', { name: m.name }) : m.name" />
          </el-select>
          <div class="hint">{{ t('baselineHub.admin.edit.pinnedMachineHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('baselineHub.admin.edit.cookbook')">
          <el-input v-model="edit.cookbook_url" />
        </el-form-item>
        <el-form-item :label="t('baselineHub.admin.edit.notes')">
          <el-input v-model="edit.notes" />
        </el-form-item>
        <el-form-item>
          <template #label>
            <span>{{ t('baselineHub.admin.edit.contestBoard') }}</span>
            <InfoHint :width="380">{{ t('baselineHub.admin.newTrack.contestBoardHint') }}</InfoHint>
          </template>
          <el-input-number v-model="edit.contest_benchmark_id" :min="1" :controls="false"
            :placeholder="t('baselineHub.admin.newTrack.contestBoardNone')" style="width: 220px" />
          <div v-if="track?.contest_error" class="warn tiny-line">{{ track.contest_error }}</div>
        </el-form-item>
        <div v-if="takesGate" class="muted tiny section">
          {{ t('baselineHub.admin.edit.gateSection') }}
          <InfoHint :width="380">{{ t('baselineHub.admin.edit.gateHint') }}</InfoHint>
        </div>
        <p v-if="!takesGate" class="muted tiny">{{ t('baselineHub.bfcl.ownRules') }}</p>
        <div v-if="takesGate" class="grid-3">
          <el-form-item :label="t('baselineHub.admin.edit.ttftCeiling')">
            <el-input-number v-model="edit.ttft_ms" :min="1" :step="1000"
              style="width: 100%" />
          </el-form-item>
          <el-form-item :label="t('baselineHub.admin.edit.ttftPercentile')">
            <el-select v-model="edit.ttft_percentile" style="width: 100%">
              <el-option v-for="p in ['mean', 'p50', 'p90', 'p99']" :key="p"
                :label="p" :value="p" />
            </el-select>
          </el-form-item>
          <el-form-item :label="t('baselineHub.admin.edit.minRequestTps')">
            <el-input-number v-model="edit.min_request_output_tps" :min="0"
              style="width: 100%" />
          </el-form-item>
        </div>
        <p class="muted tiny">{{ t('baselineHub.admin.edit.immutable') }}</p>
      </el-form>
      <template #footer>
        <el-button @click="editOpen = false">{{ t('common.cancel') }}</el-button>
        <el-button type="primary" :loading="editBusy" @click="saveEdit">
          {{ t('baselineHub.admin.edit.save') }}</el-button>
      </template>
    </el-dialog>
  </div>
  <PageLoading v-else :error="page.error" @retry="page.run" />
</template>

<style scoped>
.reference-manual-floors {
  width: 100%;
}
.reference-floor-row {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin: 8px 0;
}
.reference-floor-key {
  flex: 1;
  min-width: 200px;
}
.facts {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 14px 22px;
  padding: 14px 18px;
  margin-bottom: 12px;
  background: var(--el-bg-color, #fff);
  border: 1px solid var(--autotune-border);
  border-radius: 8px;
}
.header-row {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 24px;
  margin-bottom: 12px;
}
.actions {
  display: flex;
  gap: 8px;
  flex: none;
}
.block {
  margin-bottom: 16px;
}
.winner-card {
  border-color: var(--el-color-primary-light-7, #c6e2ff);
}
.winner-grid {
  display: grid;
  grid-template-columns: minmax(280px, 1fr) minmax(300px, 1fr);
  gap: 28px;
}
@media (max-width: 900px) {
  .winner-grid {
    grid-template-columns: 1fr;
  }
}
.eyebrow {
  color: var(--el-color-primary);
  font-size: 11.5px;
  font-weight: 700;
  text-transform: uppercase;
  letter-spacing: 0.08em;
}
.winner-name {
  margin-top: 2px;
  font-size: 17px;
  font-weight: 600;
}
.hero-num {
  margin-top: 6px;
  font-size: 34px;
  font-weight: 700;
  line-height: 1.1;
}
.hero-label {
  font-size: 12.5px;
}
.tiny-line {
  margin-top: 6px;
  font-size: 11.5px;
}
.scenario-row {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-top: 14px;
}
.scenario {
  flex: 1 1 180px;
  padding: 8px 10px;
  border: 1px solid var(--el-border-color-lighter, #ebeef5);
  border-radius: 5px;
}
.scenario-label {
  font-size: 11.5px;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--autotune-muted, #909399);
}
.scenario-tpm {
  font-size: 17px;
  font-weight: 600;
}
.scenario .tiny-line {
  margin-top: 2px;
}
.config-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 8px;
}
.args-block {
  margin: 8px 0;
}
.command {
  margin-top: 8px;
}
.command summary {
  cursor: pointer;
}
.cmd {
  max-height: 200px;
  overflow: auto;
  margin: 6px 0 0;
  padding: 8px 10px;
  border-radius: 4px;
  background: var(--autotune-bg, #f5f7fa);
  font-size: 11.5px;
  white-space: pre-wrap;
  word-break: break-all;
}
.tabhead {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 24px;
  margin-bottom: 10px;
}
.tabhead-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex: none;
}
.tabnote {
  margin: 0;
  max-width: 680px;
  font-size: 12px;
}
.grid-3 {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  gap: 12px;
  margin-top: 6px;
}
.dialog-note {
  margin: 0 0 14px;
  font-size: 13px;
}
.medal {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 21px;
  height: 21px;
  border-radius: 50%;
  font-weight: 700;
  font-size: 12px;
  color: #5a4300;
}
.medal-1 {
  background: #f7d774;
}
.medal-2 {
  background: #dcdfe6;
  color: #4a4f57;
}
.medal-3 {
  background: #e6c8a8;
  color: #5c4326;
}
.quality-mod {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 3px;
}
.floor-chip {
  margin-right: 10px;
}
.tiny-label {
  font-size: 12px;
  margin: 8px 0 4px;
}
.gate-inline {
  padding: 1px 7px;
  border-radius: 4px;
  background: var(--el-color-primary-light-9, #ecf5ff);
  color: var(--el-color-primary);
  font-size: 12px;
  font-weight: 600;
}
.quality-line {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  margin-top: 10px;
  font-size: 13px;
}
.quality-chip {
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
}
.col-module {
  margin-bottom: 14px;
}
.col-module-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}
.col-metrics {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
  gap: 2px 16px;
}
.col-metric {
  display: flex;
  align-items: center;
  gap: 8px;
}
.col-label {
  width: 150px;
}
.count {
  margin-left: 4px;
  color: var(--autotune-muted, #909399);
  font-size: 11.5px;
}
.rules {
  display: grid;
  grid-template-columns: 110px 1fr;
  gap: 8px 16px;
  margin: 0;
}
.rules dt {
  color: var(--autotune-muted, #909399);
  font-size: 12px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  padding-top: 3px;
}
.rules dd {
  margin: 0;
  word-break: break-word;
}
.image-line {
  display: flex;
  gap: 8px;
  align-items: center;
  margin-bottom: 3px;
}
.gate {
  display: inline-block;
  padding: 3px 9px;
  border-radius: 4px;
  background: var(--el-color-primary-light-9, #ecf5ff);
  color: var(--el-color-primary);
  font-weight: 600;
}
.winner {
  font-weight: 700;
}
.missed {
  color: var(--el-color-danger);
}
.tiny-mono {
  font-size: 12px;
}
.tiny {
  font-size: 11.5px;
  margin-left: 6px;
}
.version {
  margin-left: 6px;
}
.link {
  color: var(--el-color-primary);
  cursor: pointer;
}
.section {
  margin: 0 0 8px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
}
.image-row {
  display: flex;
  gap: 6px;
  align-items: center;
  margin-bottom: 6px;
}
.image-row .row-remove {
  padding: 2px 6px;
  font-size: 16px;
  font-weight: 700;
  color: var(--autotune-muted, #909399);
}
.add {
  margin-bottom: 14px;
}
.grid-2 {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px;
}
.current {
  grid-template-columns: 80px 1fr;
  margin-bottom: 14px;
}
.modes {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  margin-bottom: 6px;
}
.confirm {
  display: block;
  margin-top: 6px;
}
.inline-change {
  margin-left: 8px;
  font-size: 12px;
}
.warn {
  color: var(--el-color-warning);
}
.ok {
  color: var(--el-color-success);
}
.risk {
  margin: 8px 0;
}
.risk-row {
  display: flex;
  gap: 8px;
  align-items: baseline;
  margin: 3px 0;
  flex-wrap: wrap;
}
.choice {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  margin-bottom: 6px;
}
.params-alert {
  margin: 8px 0;
}
/* .mono sets the font on the wrapper; the textarea inherits nothing. */
.yaml-edit :deep(textarea) {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  line-height: 1.5;
}
/* One target's outcome. Each track is diffed against its OWN current values,
   so the same roll can move three params here and none there. */
.params-row {
  padding: 6px 0;
  border-top: 1px solid var(--el-border-color-lighter);
}
.params-row-head {
  display: flex;
  gap: 8px;
  align-items: baseline;
}
.params-line {
  color: var(--el-text-color-regular);
  padding-left: 12px;
}
.redline-row {
  display: flex;
  gap: 10px;
  align-items: center;
  padding: 7px 0;
  border-top: 1px solid var(--el-border-color-lighter);
}
.redline-name {
  display: flex;
  gap: 8px;
  align-items: center;
  flex: 1;
  min-width: 0;
}
</style>
