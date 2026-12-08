/** What a track's throughput would be worth.
 *
 *  Display only, and deliberately simple arithmetic: a day of running at the
 *  reported concurrency level, on one machine of 8 cards, billed at the list
 *  price an admin typed. Nothing here ranks anything.
 *
 *  The input side takes the scenario's `input_tpm_card_norm`, which the
 *  platform derives as total minus output — the sweep's own input rate is a
 *  mean over prefill windows and counts overlapping requests twice.
 *
 *  A cache hit rate splits the input tokens and nothing else: x% of them bill
 *  at the cached price. It never touches the throughput — what a cache hit
 *  would do to TPM is a measurement, not an assumption to make here.
 */
import type { TrackScenario } from '../../hub/public'
import { type TrackPricing } from '../types'

export type Currency = 'usd' | 'cny'

export const CURRENCIES: Record<Currency, { symbol: string; code: string }> = {
  usd: { symbol: '$', code: 'USD' },
  cny: { symbol: '¥', code: 'CNY' },
}

const MINUTES_PER_DAY = 1440
const PER = 1_000_000

/** Which currencies this track actually has prices for. */
export function pricedIn(pricing: TrackPricing | null | undefined): Currency[] {
  if (!pricing) return []
  return (['usd', 'cny'] as Currency[]).filter((c) => pricing[c] != null)
}

/** Revenue for 24 h at this scenario's reported level, per 8-card machine. */
export function revenuePerDay(
  scenario: Pick<TrackScenario, 'input_tpm_card_norm' | 'output_tpm_card_norm'> | null | undefined,
  pricing: TrackPricing | null | undefined,
  currency: Currency,
): number | null {
  const prices = pricing?.[currency]
  const input = scenario?.input_tpm_card_norm
  const output = scenario?.output_tpm_card_norm
  if (!prices || input == null || output == null) return null
  const share = Math.min(Math.max(pricing?.cache_hit_percent ?? 0, 0), 100) / 100
  const perMinute =
    (input * (1 - share) * prices.input +
      input * share * prices.cached_input +
      output * prices.output) /
    PER
  return perMinute * MINUTES_PER_DAY
}

/** Money as people read it: no cents once the number is big enough that they
 *  stop mattering, always the symbol, always grouped. */
export function money(value: number | null | undefined, currency: Currency): string {
  if (value == null) return '—'
  const { symbol } = CURRENCIES[currency]
  const digits = Math.abs(value) >= 100 ? 0 : 2
  return `${symbol}${value.toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`
}
