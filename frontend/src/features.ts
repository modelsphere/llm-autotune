import { api } from './api/client'

/** What this install serves of the deprecated parts, read once at start from
 *  GET /api/auth/options. Campaigns, policies, search spaces and objectives
 *  are on unless the server says otherwise (Settings.legacy_campaigns). */
export const features = { campaigns: true }

/** The pages that go when campaigns are switched off. */
export const LEGACY_PAGES = ['/campaigns', '/search-spaces', '/objectives', '/policies']

export function isLegacyPage(path: string): boolean {
  return LEGACY_PAGES.some((p) => path === p || path.startsWith(p + '/'))
}

/** Where people land: the campaigns list while there are campaigns, else runs. */
export function home(): string {
  return features.campaigns ? '/campaigns' : '/runs'
}

export async function loadFeatures(): Promise<void> {
  try {
    const { data } = await api.get('/auth/options')
    features.campaigns = data?.campaigns !== false
  } catch {
    // An older server, or one not reachable yet: keep everything on.
  }
}
