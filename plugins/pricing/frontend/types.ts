/** The pricing plugin's API shapes. */
import type { TrackScenario } from '../hub/public'

/** List price per 1M tokens in one currency. */
export interface CurrencyPrices {
  input: number
  cached_input: number
  output: number
}

/** What a track's tokens would be worth. Display only — nothing ranks by it.
 *  Each currency is its own list price, not a conversion of the other. */
export interface TrackPricing {
  usd: CurrencyPrices | null
  cny: CurrencyPrices | null
  /** Percent of input tokens billed at the cached rate. 0 is what the sweep
   *  runs: its prompts are unique, so nothing hits a prefix cache. */
  cache_hit_percent: number
  display: 'usd' | 'cny' | 'both'
}

/** Where a track's prices came from.
 *
 *  `model` — the platform's price list, resolved from the track's model
 *  (`pinned` when an admin chose the row rather than the name matching it);
 *  `track` — the track's own legacy list, from before prices were shared;
 *  `missing` — pinned to a key the list no longer holds; `none` — unpriced. */
export interface TrackPricingSource {
  kind: 'model' | 'track' | 'missing' | 'none'
  model_key: string
  display_name: string
  provider: string
  pinned: boolean
}

/** One model's list price, shared by every track that serves it. A token's
 *  price belongs to the model; the card only decides how many tokens a
 *  machine makes per minute. */
export interface ModelPrice {
  id: number
  model_key: string
  display_name: string
  provider: string
  /** Other spellings that resolve here. Matched loosely, so a quantized copy
   *  (`GLM-4.6-FP8`) needs no alias of its own. */
  aliases: string[]
  usd: CurrencyPrices | null
  cny: CurrencyPrices | null
  cache_hit_percent: number
  display: 'usd' | 'cny' | 'both'
  source: string
  notes: string
  /** Still exactly as the platform seeded it — nobody has checked this number
   *  against the vendor since. */
  seeded: boolean
  created_at: string | null
  updated_at: string | null
  /** Track slugs priced from this row. */
  used_by: string[]
}

/** A scenario with what its tokens are worth: a day at list price on one
 *  8-card machine, per currency the model is priced in. */
export interface RevenueScenario extends TrackScenario {
  revenue: Partial<Record<'usd' | 'cny', number | null>>
}

/** One track's winner, priced — the row of the revenue board. */
export interface TrackRevenueRow {
  track_id: number
  track_slug: string
  track_name: string
  track_status: 'draft' | 'open' | 'retired'
  model_name: string
  served_model_name: string
  precision: string
  gpu_type: string
  gpu_count: number
  measurement_id: number
  submission_id: number
  name: string
  version: number
  engine: string
  engine_version: string
  submitted_by: string
  value: number | null
  ranking_metric: string
  measured_at: string | null
  pricing: TrackPricing
  pricing_source: TrackPricingSource
  scenarios: RevenueScenario[]
  /** The scenario the board ranks by — the benchmark's first. */
  primary_key: string
  revenue: Partial<Record<'usd' | 'cny', number | null>>
}

/** A track that could not be priced, and which half was missing. */
export interface TrackRevenueSkipped {
  track_slug: string
  track_name: string
  model_name: string
  gpu_type: string
  reason: 'no_winner' | 'no_prices'
}

/** Every track's winner in one table, ranked by what a day of it is worth. */
export interface TrackRevenueBoard {
  rows: TrackRevenueRow[]
  skipped: TrackRevenueSkipped[]
  models: string[]
  gpu_types: string[]
  scenario_labels: string[]
  currencies: ('usd' | 'cny')[]
}

/** What one track's tokens are worth, and where that number came from. */
export interface TrackPricingOut {
  track_slug: string
  pricing: TrackPricing
  pricing_source: TrackPricingSource
  /** The price row this track is pinned to; "" = resolved by name. */
  price_model_key: string
}
