/** The Baseline Hub's frontend: tracks, entries, boards, and the contest
 *  token on the account page.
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
const EnterWinnerInTrack = defineAsyncComponent(() => import('./components/EnterWinnerInTrack.vue'))

const plugin: FrontendPlugin = {
  name: 'hub',
  routes: [
    { path: '/baseline-hub', component: () => import('./views/BaselineHubView.vue') },
    { path: '/baseline-hub/tracks/:slug', component: () => import('./views/BaselineTrackView.vue') },
    { path: '/baseline-hub/:id', component: () => import('./views/BaselineHubDetailView.vue') },
  ],
  nav: [{ path: '/baseline-hub', label: 'nav.baselineHub', group: 'top', order: 10 }],
  messages: { en, zh },
  slots: {
    'account.cards': ContestTokenCard,
    'campaign-detail.sections': EnterWinnerInTrack,
  },
}

export default plugin
