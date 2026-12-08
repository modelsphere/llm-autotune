/** The pricing plugin's frontend: the model price list, and what a Hub
 *  track's winner is worth (a tab and a line on the track page).
 *  Requires the Hub: it fills slots the Hub's pages place.
 *
 *  The backend half is the `autotune_pricing` package.
 */
import { defineAsyncComponent } from 'vue'

import type { FrontendPlugin } from '@/plugins/api'

import en from './messages/en'
import zh from './messages/zh'

// Slot components load when a page shows them, not with the app: each pulls in
// the plugin API, and on a slow link that delayed every page's first paint.
const TrackPricingTab = defineAsyncComponent(() => import('./components/TrackPricingTab.vue'))
const WinnerRevenue = defineAsyncComponent(() => import('./components/WinnerRevenue.vue'))

const plugin: FrontendPlugin = {
  name: 'pricing',
  routes: [{ path: '/model-prices', component: () => import('./views/ModelPricingView.vue') }],
  nav: [{ path: '/model-prices', label: 'nav.modelPricing', group: 'top', order: 40 }],
  messages: { en, zh },
  slots: {
    // The Hub revenue board is temporarily hidden; keep its component for restoration.
    'hub.track.tabs': TrackPricingTab,
    'hub.track.winner': WinnerRevenue,
  },
}

export default plugin
