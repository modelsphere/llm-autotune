/** TuningAgent Arena frontend plugin: Tournaments, Agent Registry & 0-GPU
 *  Smoke Checks, Pluggable Leaderboard & Convergence, Pin & Sync Track
 *  Evolution, and Enrollments/Runs console.
 *
 *  The backend half is the `autotune_arena` package.
 */
import type { FrontendPlugin } from '@/plugins/api'

import en from './messages/en'
import zh from './messages/zh'

const plugin: FrontendPlugin = {
  name: 'arena',
  routes: [
    { path: '/arena', component: () => import('./views/ArenaHomeView.vue') },
    { path: '/arena/agents', component: () => import('./views/ArenaAgentsView.vue') },
    {
      path: '/arena/tournaments/:slug',
      component: () => import('./views/TournamentDetailView.vue'),
    },
  ],
  nav: [{
    path: '/arena', label: 'nav.arena', group: 'top', order: 15,
    children: [
      { path: '/arena', label: 'arena.home.title' },
      { path: '/arena/agents', label: 'arena.agents.title' },
    ],
  }],
  messages: { en, zh },
}

export default plugin
