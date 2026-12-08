/** One track's prices, shared by every piece of the track page that shows
 *  money, so pinning a price in the Pricing tab moves the winner's line too. */
import { reactive } from 'vue'

import { api } from '@/plugins/api'

import { type TrackPricingOut } from '../types'

const bySlug = reactive<Record<string, TrackPricingOut | null>>({})
const inFlight = new Map<string, Promise<void>>()

export function trackPricing(slug: string): TrackPricingOut | null {
  return bySlug[slug] ?? null
}

export function loadTrackPricing(slug: string, force = false): Promise<void> {
  if (!force && slug in bySlug) return Promise.resolve()
  const pending = inFlight.get(slug)
  if (pending && !force) return pending
  const request = api.get(`/pricing/tracks/${slug}`)
    .then((r) => { bySlug[slug] = r.data })
    .catch(() => { bySlug[slug] = null })
    .finally(() => inFlight.delete(slug))
  inFlight.set(slug, request)
  return request
}
