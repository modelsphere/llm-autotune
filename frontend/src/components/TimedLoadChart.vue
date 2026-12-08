<script setup lang="ts">
/** A timed dataset's load over time, on production's clock: what the replay
 *  will send, and where the slice was taken from.
 *
 *  Three panels on one time axis each (never two scales on one panel):
 *  - requests in flight, as production served them and, when the gateway's
 *    429s were put back, with them; the gap is the load the limit kept off
 *    the backend;
 *  - arrivals per bin, admitted and put back, stacked;
 *  - the profile's whole window, served requests in flight, with the slice
 *    marked: it was chosen as the stretch whose load is closest to typical.
 *  Idle stretches the replay shortens are hatched across the first two. */
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import type { TimedSummary } from '../api/client'
import { locale, useI18n } from '../i18n'
import InfoHint from './InfoHint.vue'

const props = defineProps<{
  timed: TimedSummary
  /** The profile's window, hours: what the bottom panel spans. */
  windowHours?: number
}>()
const { t } = useI18n()

const root = ref<HTMLElement | null>(null)
const width = ref(720)
let observer: ResizeObserver | null = null
onMounted(() => {
  if (!root.value) return
  width.value = root.value.clientWidth || 720
  observer = new ResizeObserver(([entry]) => { width.value = Math.max(280, entry.contentRect.width) })
  observer.observe(root.value)
})
onBeforeUnmount(() => observer?.disconnect())

const s = computed(() => props.timed.series!)
const n = computed(() => s.value.served.length)
const t0 = computed(() => new Date(s.value.start).getTime())
const spanS = computed(() => n.value * s.value.bin_s)
const anyPutBack = computed(() => s.value.put_back.some((v) => v > 0))
const putBackTotal = computed(() => s.value.put_back.reduce((a, b) => a + b, 0))
const servedTotal = computed(() => s.value.served.reduce((a, b) => a + b, 0))
const idle = computed(() => s.value.idle ?? [])
const gapCap = computed(() => props.timed.max_idle_gap_s ?? 5)

// --- geometry ----------------------------------------------------------------
const L = 40
const R = 12
const H1 = 120 // in flight
const H2 = 64 // arrivals
const GAP = 30 // between panel 1 and 2: room for panel 2's title
const TOP = 20 // above panel 1: its title
const AXIS = 22
const plotW = computed(() => Math.max(100, width.value - L - R))
const y1Base = TOP + H1
const y2Top = y1Base + GAP
const y2Base = y2Top + H2
const mainH = y2Base + AXIS

const xb = (i: number) => L + (i / n.value) * plotW.value
const xs = (sec: number) => L + (sec / spanS.value) * plotW.value

/** 0, then a round step, up to just above the largest value. */
function niceMax(v: number): number {
  if (v <= 0) return 1
  const p = 10 ** Math.floor(Math.log10(v))
  for (const m of [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10]) if (m * p >= v) return m * p
  return 10 * p
}
const fMax = computed(() => niceMax(Math.max(...s.value.in_flight, ...s.value.in_flight_served)))
const aMax = computed(() => niceMax(Math.max(...s.value.served.map((v, i) => v + s.value.put_back[i]))))
const y1 = (v: number) => y1Base - (v / fMax.value) * H1
const y2 = (v: number) => y2Base - (v / aMax.value) * H2

/** A line through the bin centres, and the area under it. */
function line(values: number[], y: (v: number) => number): string {
  return values.map((v, i) => `${i ? 'L' : 'M'}${((xb(i) + xb(i + 1)) / 2).toFixed(1)},${y(v).toFixed(1)}`).join('')
}
function area(values: number[], y: (v: number) => number, base: number): string {
  if (!values.length) return ''
  const first = ((xb(0) + xb(1)) / 2).toFixed(1)
  const last = ((xb(values.length - 1) + xb(values.length)) / 2).toFixed(1)
  return `${line(values, y)}L${last},${base}L${first},${base}Z`
}
/** The band between the served line and the line with the 429s put back. */
const extraBand = computed(() => {
  const top = line(s.value.in_flight, y1)
  const back = s.value.in_flight_served
    .map((v, i) => [((xb(i) + xb(i + 1)) / 2).toFixed(1), y1(v).toFixed(1)])
    .reverse().map(([x, y]) => `L${x},${y}`).join('')
  return `${top}${back}Z`
})

const bars = computed(() => {
  const w = plotW.value / n.value
  const gap = w > 4 ? 1 : 0
  return s.value.served.map((served, i) => {
    const put = s.value.put_back[i]
    const x = xb(i) + gap / 2
    const bw = Math.max(0.5, w - gap)
    const yServed = y2(served)
    const yTop = y2(served + put)
    // A 1px surface gap between the two segments when both show.
    const split = served > 0 && put > 0 && yServed - yTop > 2 ? 1 : 0
    return { i, x, w: bw, served: { y: yServed, h: y2Base - yServed }, put: { y: yTop, h: Math.max(0, yServed - yTop - split) } }
  })
})

const fTicks = computed(() => [0, fMax.value / 2, fMax.value])
const aTicks = computed(() => [0, aMax.value])
const num = (v: number) => (Number.isInteger(v) ? v.toLocaleString() : v.toFixed(1))

// --- time axis -----------------------------------------------------------------
const tag = () => (locale.value === 'zh' ? 'zh-CN' : 'en-US')
const clock = (ms: number) => new Date(ms).toLocaleTimeString(tag(), { hour: '2-digit', minute: '2-digit', hour12: false })
const dayClock = (ms: number) => new Date(ms).toLocaleString(tag(), {
  month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
})
/** Ticks on round local clock times, at most `most` of them. */
function clockTicks(from: number, spanMs: number, most: number): number[] {
  const steps = [1, 2, 5, 10, 15, 30, 60, 120, 180, 360, 720, 1440, 2880].map((m) => m * 60_000)
  const step = steps.find((st) => spanMs / st <= most) ?? steps[steps.length - 1]
  const offset = new Date(from).getTimezoneOffset() * 60_000
  const first = Math.ceil((from - offset) / step) * step + offset
  const out: number[] = []
  for (let v = first; v <= from + spanMs; v += step) out.push(v)
  return out
}
const ticks = computed(() =>
  clockTicks(t0.value, spanS.value * 1000, Math.max(2, Math.floor(plotW.value / 90)))
    .map((ms) => ({ x: xs((ms - t0.value) / 1000), label: clock(ms) })))

function dur(sec: number): string {
  if (sec < 60) return t('datasets.chart.sec', { n: Math.round(sec) })
  if (sec < 3600) return t('datasets.chart.min', { n: +(sec / 60).toFixed(sec < 600 ? 1 : 0) })
  return t('datasets.chart.hours', { n: +(sec / 3600).toFixed(1) })
}
const binLabel = computed(() => dur(s.value.bin_s))

// --- the facts above the chart ---------------------------------------------------
const peak = computed(() => Math.max(...s.value.in_flight))
const peakServed = computed(() => Math.max(...s.value.in_flight_served))
const rangeLabel = computed(() => `${clock(t0.value)}–${clock(t0.value + spanS.value * 1000)}`)
const replayMin = computed(() => Math.max(1, Math.round((props.timed.replay_s ?? 0) / 60)))
const realMin = computed(() => Math.max(1, Math.round((props.timed.window_s ?? 0) / 60)))
const putBackPct = computed(() => (servedTotal.value ? Math.round((putBackTotal.value / servedTotal.value) * 100) : 0))

// --- the window the slice was taken from ------------------------------------------
const day = computed(() => s.value.day ?? null)
const DH = 44
const dayTop = 18
const dayBase = dayTop + DH
const dayH = dayBase + AXIS
const dn = computed(() => day.value?.served.length ?? 0)
const dSpan = computed(() => dn.value * (day.value?.bin_s ?? 1))
const d0 = computed(() => (day.value ? new Date(day.value.start).getTime() : 0))
const dMax = computed(() => niceMax(Math.max(0.01, ...(day.value?.in_flight ?? [0]))))
const dx = (sec: number) => L + (sec / Math.max(1, dSpan.value)) * plotW.value
const dy = (v: number) => dayBase - (v / dMax.value) * DH
const dayArea = computed(() => {
  const v = day.value?.in_flight ?? []
  if (!v.length) return ''
  const bin = day.value!.bin_s
  const pts = v.map((f, i) => `${i ? 'L' : 'M'}${dx((i + 0.5) * bin).toFixed(1)},${dy(f).toFixed(1)}`).join('')
  return `${pts}L${dx((v.length - 0.5) * bin).toFixed(1)},${dayBase}L${dx(0.5 * bin).toFixed(1)},${dayBase}Z`
})
const sliceBand = computed(() => {
  if (!day.value) return null
  const [a, b] = day.value.slice
  const x0 = dx(a)
  const w = Math.max(3, dx(b) - x0)
  return { x: x0, w, mid: x0 + w / 2 }
})
const dayTicks = computed(() => {
  if (!day.value) return []
  const spanMs = dSpan.value * 1000
  const fmt = spanMs > 26 * 3600_000 ? dayClock : clock
  return clockTicks(d0.value, spanMs, Math.max(2, Math.floor(plotW.value / 110)))
    .map((ms) => ({ x: dx((ms - d0.value) / 1000), label: fmt(ms) }))
})
const windowHours = computed(() => props.windowHours || Math.round(dSpan.value / 3600))

// --- hover --------------------------------------------------------------------------
const hover = ref<number | null>(null)
const dayHover = ref<number | null>(null)
function onMove(e: PointerEvent) {
  const box = (e.currentTarget as SVGElement).getBoundingClientRect()
  const i = Math.floor(((e.clientX - box.left - L) / plotW.value) * n.value)
  hover.value = i >= 0 && i < n.value ? i : null
}
function onDayMove(e: PointerEvent) {
  const box = (e.currentTarget as SVGElement).getBoundingClientRect()
  const i = Math.floor(((e.clientX - box.left - L) / plotW.value) * dn.value)
  dayHover.value = i >= 0 && i < dn.value ? i : null
}
const tip = computed(() => {
  const i = hover.value
  if (i == null) return null
  const from = t0.value + i * s.value.bin_s * 1000
  const sec0 = i * s.value.bin_s
  const sec1 = sec0 + s.value.bin_s
  const cut = idle.value.some(([a, b]) => a < sec1 && b > sec0)
  const x = (xb(i) + xb(i + 1)) / 2
  return {
    left: Math.min(Math.max(x, 110), width.value - 110),
    x,
    time: `${clock(from)}–${clock(from + s.value.bin_s * 1000)}`,
    inFlight: s.value.in_flight[i],
    inFlightServed: s.value.in_flight_served[i],
    served: s.value.served[i],
    put: s.value.put_back[i],
    cut,
  }
})
const dayTip = computed(() => {
  const i = dayHover.value
  if (i == null || !day.value) return null
  const from = d0.value + i * day.value.bin_s * 1000
  const x = dx((i + 0.5) * day.value.bin_s)
  return {
    left: Math.min(Math.max(x, 110), width.value - 110),
    x,
    time: `${dayClock(from)}–${clock(from + day.value.bin_s * 1000)}`,
    inFlight: day.value.in_flight[i],
    served: day.value.served[i],
  }
})
</script>

<template>
  <section ref="root" class="timed-load">
    <div class="head">
      <div class="label">
        {{ t('datasets.chart.title') }}
        <InfoHint :width="380">{{ t('datasets.chart.hint') }}</InfoHint>
      </div>
      <ul class="legend">
        <li><span class="sw sw-served" />{{ t('datasets.chart.admitted') }}</li>
        <li v-if="anyPutBack"><span class="sw sw-put" />{{ t('datasets.chart.putBack') }}</li>
        <li v-if="idle.length"><span class="sw sw-idle" />{{ t('datasets.chart.idle', { s: gapCap }) }}</li>
      </ul>
    </div>

    <dl class="facts">
      <div><dt>{{ t('datasets.chart.slice') }}</dt><dd>{{ rangeLabel }}</dd></div>
      <div><dt>{{ t('datasets.chart.replays') }}</dt><dd>{{ t('datasets.chart.replaysIn', { real: realMin, replay: replayMin }) }}</dd></div>
      <div><dt>{{ t('datasets.chart.peak') }}</dt>
        <dd>{{ num(peak) }}<span v-if="anyPutBack" class="muted-in"> {{ t('datasets.chart.peakServed', { n: num(peakServed) }) }}</span></dd></div>
      <div><dt>{{ t('datasets.chart.requests') }}</dt>
        <dd>{{ servedTotal.toLocaleString() }}<span v-if="anyPutBack" class="put-in"> {{ t('datasets.chart.plusPutBack', { n: putBackTotal.toLocaleString(), pct: putBackPct }) }}</span></dd></div>
    </dl>

    <div class="plot">
      <svg :width="width" :height="mainH" role="img" :aria-label="t('datasets.chart.title')"
        @pointermove="onMove" @pointerleave="hover = null">
        <defs>
          <pattern id="tl-hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)">
            <rect width="6" height="6" class="hatch-bg" />
            <line x1="0" y1="0" x2="0" y2="6" class="hatch-line" />
          </pattern>
        </defs>

        <!-- panel titles -->
        <text :x="L" :y="TOP - 7" class="ptitle">{{ t('datasets.chart.inFlightTitle', { bin: binLabel }) }}</text>
        <text :x="L" :y="y2Top - 7" class="ptitle">{{ t('datasets.chart.arrivalsTitle', { bin: binLabel }) }}</text>

        <!-- idle stretches, across both panels -->
        <g>
          <template v-for="(g, k) in idle" :key="k">
            <rect :x="xs(g[0])" :y="TOP" :width="Math.max(1, xs(g[1]) - xs(g[0]))" :height="H1" fill="url(#tl-hatch)" />
            <rect :x="xs(g[0])" :y="y2Top" :width="Math.max(1, xs(g[1]) - xs(g[0]))" :height="H2" fill="url(#tl-hatch)" />
          </template>
        </g>

        <!-- grid + y labels -->
        <g class="grid">
          <template v-for="v in fTicks" :key="`f${v}`">
            <line :x1="L" :x2="L + plotW" :y1="y1(v)" :y2="y1(v)" :class="{ base: v === 0 }" />
            <text :x="L - 6" :y="y1(v) + 3.5" class="ylab">{{ num(v) }}</text>
          </template>
          <template v-for="v in aTicks" :key="`a${v}`">
            <line :x1="L" :x2="L + plotW" :y1="y2(v)" :y2="y2(v)" :class="{ base: v === 0 }" />
            <text :x="L - 6" :y="y2(v) + 3.5" class="ylab">{{ num(v) }}</text>
          </template>
        </g>

        <!-- in flight -->
        <path :d="area(s.in_flight_served, y1, y1Base)" class="area-served" />
        <path v-if="anyPutBack" :d="extraBand" class="area-put" />
        <!-- The served line on top: where nothing was put back the two are
             the same, and that load is production's own. -->
        <path v-if="anyPutBack" :d="line(s.in_flight, y1)" class="line-put" />
        <path :d="line(s.in_flight_served, y1)" class="line-served" />

        <!-- arrivals -->
        <g>
          <template v-for="b in bars" :key="b.i">
            <rect v-if="b.served.h > 0" :x="b.x" :y="b.served.y" :width="b.w" :height="b.served.h" class="bar-served" />
            <rect v-if="b.put.h > 0" :x="b.x" :y="b.put.y" :width="b.w" :height="b.put.h" class="bar-put" />
          </template>
        </g>

        <!-- time axis -->
        <g class="axis">
          <template v-for="tk in ticks" :key="tk.x">
            <line :x1="tk.x" :x2="tk.x" :y1="y2Base" :y2="y2Base + 4" />
            <text :x="tk.x" :y="y2Base + 16" text-anchor="middle">{{ tk.label }}</text>
          </template>
        </g>

        <!-- crosshair -->
        <g v-if="tip" class="cross">
          <line :x1="tip.x" :x2="tip.x" :y1="TOP" :y2="y2Base" />
          <circle :cx="tip.x" :cy="y1(tip.inFlightServed)" r="4" class="dot-served" />
          <circle v-if="anyPutBack" :cx="tip.x" :cy="y1(tip.inFlight)" r="4" class="dot-put" />
        </g>
        <!-- hit area -->
        <rect :x="L" :y="TOP" :width="plotW" :height="y2Base - TOP" fill="transparent" />
      </svg>
      <div v-if="tip" class="tip" :style="{ left: `${tip.left}px` }">
        <div class="tip-time">{{ tip.time }}<span v-if="tip.cut" class="tip-cut"> · {{ t('datasets.chart.tipCut', { s: gapCap }) }}</span></div>
        <div><span class="sw sw-served" />{{ t('datasets.chart.tipInFlight', { n: num(tip.inFlightServed) }) }}</div>
        <div v-if="anyPutBack"><span class="sw sw-put" />{{ t('datasets.chart.tipInFlightAll', { n: num(tip.inFlight) }) }}</div>
        <div class="tip-sub">{{ t('datasets.chart.tipArrivals', { served: tip.served, put: tip.put }) }}</div>
      </div>
    </div>

    <template v-if="day && sliceBand">
      <div class="label day-label">
        {{ t('datasets.chart.dayTitle', { h: windowHours }) }}
        <InfoHint :width="340">{{ t('datasets.chart.dayHint') }}</InfoHint>
      </div>
      <div class="plot">
        <svg :width="width" :height="dayH" role="img" :aria-label="t('datasets.chart.dayTitle', { h: windowHours })"
          @pointermove="onDayMove" @pointerleave="dayHover = null">
          <rect :x="sliceBand.x" :y="dayTop - 4" :width="sliceBand.w" :height="DH + 4" class="slice-band" />
          <path :d="dayArea" class="area-day" />
          <line :x1="L" :x2="L + plotW" :y1="dayBase" :y2="dayBase" class="day-base" />
          <text :x="L - 6" :y="dy(dMax) + 3.5" class="ylab">{{ num(dMax) }}</text>
          <text :x="Math.min(Math.max(sliceBand.mid, L + 30), L + plotW - 30)" :y="dayTop - 7"
            text-anchor="middle" class="slice-label">{{ t('datasets.chart.thisSlice') }}</text>
          <g class="axis">
            <template v-for="tk in dayTicks" :key="tk.x">
              <line :x1="tk.x" :x2="tk.x" :y1="dayBase" :y2="dayBase + 4" />
              <text :x="tk.x" :y="dayBase + 16" text-anchor="middle">{{ tk.label }}</text>
            </template>
          </g>
          <line v-if="dayTip" :x1="dayTip.x" :x2="dayTip.x" :y1="dayTop" :y2="dayBase" class="cross-line" />
          <rect :x="L" :y="dayTop" :width="plotW" :height="DH" fill="transparent" />
        </svg>
        <div v-if="dayTip" class="tip" :style="{ left: `${dayTip.left}px` }">
          <div class="tip-time">{{ dayTip.time }}</div>
          <div>{{ t('datasets.chart.tipDay', { n: num(dayTip.inFlight), r: dayTip.served.toLocaleString() }) }}</div>
        </div>
      </div>
    </template>
  </section>
</template>

<style scoped>
.timed-load {
  /* Two categorical slots, validated together on the card surface: the
     theme's teal for what production admitted, orange for the 429s put
     back (below 3:1 on white, so both always come with a label). */
  --tl-served: #14b8a6;
  --tl-put: #f47230;
  padding: 14px 18px; border-top: 1px solid var(--autotune-border); position: relative;
}
.head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px 16px; }
.label {
  display: flex; align-items: center; gap: 6px; font-size: 11.5px; font-weight: 500;
  text-transform: uppercase; letter-spacing: 0.04em; color: var(--autotune-muted);
}
.legend { display: flex; flex-wrap: wrap; gap: 4px 14px; margin: 0; padding: 0; list-style: none; font-size: 12px; color: var(--autotune-text); }
.legend li { display: flex; align-items: center; gap: 6px; }
.sw { display: inline-block; width: 10px; height: 10px; border-radius: 2px; flex: none; }
.sw-served { background: var(--tl-served); }
.sw-put { background: var(--tl-put); }
.sw-idle {
  background: repeating-linear-gradient(45deg, var(--el-fill-color-light) 0 2px, var(--el-border-color) 2px 3px);
  box-shadow: inset 0 0 0 1px var(--el-border-color-lighter);
}
.facts { display: flex; flex-wrap: wrap; gap: 4px 28px; margin: 10px 0 6px; }
.facts dt { font-size: 11.5px; color: var(--autotune-muted); }
.facts dd { margin: 0; font-size: 14px; font-weight: 600; color: var(--autotune-text); font-variant-numeric: tabular-nums; }
.muted-in { font-weight: 400; font-size: 12.5px; color: var(--autotune-muted); }
.muted-in, .put-in { margin-left: 4px; }
.put-in { font-weight: 500; font-size: 12.5px; color: var(--autotune-text); }
.plot { position: relative; }
svg { display: block; overflow: visible; touch-action: none; }
.ptitle { font-size: 11.5px; fill: var(--autotune-muted); }
.ylab { font-size: 10.5px; fill: var(--autotune-muted); text-anchor: end; font-variant-numeric: tabular-nums; }
.grid line { stroke: var(--autotune-border); stroke-width: 1; stroke-dasharray: 2 3; }
.grid line.base { stroke: var(--el-border-color); stroke-dasharray: none; }
.axis line { stroke: var(--el-border-color); }
.axis text { font-size: 10.5px; fill: var(--autotune-muted); font-variant-numeric: tabular-nums; }
.hatch-bg { fill: var(--el-fill-color-lighter); }
.hatch-line { stroke: var(--el-border-color); stroke-width: 1.2; }
.area-served { fill: var(--tl-served); fill-opacity: 0.16; }
.area-put { fill: var(--tl-put); fill-opacity: 0.2; }
.line-served { fill: none; stroke: var(--tl-served); stroke-width: 2; stroke-linejoin: round; }
.line-put { fill: none; stroke: var(--tl-put); stroke-width: 2; stroke-linejoin: round; }
.bar-served { fill: var(--tl-served); }
.bar-put { fill: var(--tl-put); }
.cross line, .cross-line { stroke: var(--autotune-text); stroke-opacity: 0.35; stroke-width: 1; }
.dot-served { fill: var(--tl-served); stroke: var(--autotune-surface); stroke-width: 2; }
.dot-put { fill: var(--tl-put); stroke: var(--autotune-surface); stroke-width: 2; }
.day-label { margin-top: 14px; }
.area-day { fill: var(--el-color-primary-light-5); fill-opacity: 0.55; stroke: var(--el-color-primary-light-3); stroke-width: 1; }
.day-base { stroke: var(--el-border-color); }
.slice-band { fill: var(--el-color-primary-light-8); stroke: var(--el-color-primary); stroke-width: 1; rx: 2; }
.slice-label { font-size: 11px; font-weight: 600; fill: var(--el-color-primary-dark-2); }
.tip {
  position: absolute; top: 0; transform: translateX(-50%); pointer-events: none; z-index: 2;
  min-width: 190px; padding: 7px 10px; border-radius: 6px; font-size: 12px; line-height: 1.55;
  color: var(--autotune-text); background: var(--autotune-surface);
  border: 1px solid var(--autotune-border); box-shadow: 0 4px 14px rgb(15 23 42 / 10%);
}
.tip .sw { margin-right: 6px; width: 8px; height: 8px; }
.tip-time { font-weight: 600; font-variant-numeric: tabular-nums; }
.tip-cut { font-weight: 400; color: var(--autotune-muted); }
.tip-sub { color: var(--autotune-muted); }
</style>
