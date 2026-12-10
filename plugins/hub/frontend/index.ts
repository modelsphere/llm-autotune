/** The Baseline Hub's frontend: tracks, entries, boards, the contest token on
 *  the account page, and the way out to the TuningAgent console.
 *
 *  Slots it fills: `account.cards` (the contest token) and
 *  `campaign-detail.sections` (enter a tuning winner in a track).
 *
 *  Slots its pages place for other plugins (props in brackets):
 *  - `hub.tabs` — a tab on the Hub's index [isAdmin]
 *  - `hub.track.tabs` — a tab on a track page [track, board, isAdmin]
 *  - `hub.track.winner` — a line under a track's winner [track, row]
 *  What another plugin may import from here is `public.ts`.
 *
 *  The backend half is the `autotune_hub` package.
 */
import { defineAsyncComponent } from 'vue'

import type { FrontendPlugin } from '@/plugins/api'

import en from './messages/en'
import zh from './messages/zh'

// Slot components load when a page shows them, not with the app: each pulls in
// the plugin API, and on a slow link that delayed every page's first paint.
const ContestTokenCard = defineAsyncComponent(() => import('./components/ContestTokenCard.vue'))

const plugin: FrontendPlugin = {
  name: 'hub',
  routes: [
    { path: '/baseline-hub', component: () => import('./views/BaselineHubView.vue') },
    { path: '/baseline-hub/tracks/:slug', component: () => import('./views/BaselineTrackView.vue') },
    { path: '/baseline-hub/:id', component: () => import('./views/BaselineHubDetailView.vue') },
    { path: '/tuning-agent', component: () => import('./views/TuningAgentView.vue') },
  ],
  nav: [
    { path: '/baseline-hub', label: 'nav.baselineHub', group: 'top', order: 10 },
    // The agent console is a site of its own: the entry leads to a page that
    // hands the browser over to wherever this install says it is.
    { path: '/tuning-agent', label: 'nav.tuningAgent', group: 'top', order: 15 },
  ],
  messages: { en, zh },
  slots: {
    'account.cards': ContestTokenCard,
  },
}

export default plugin
