/** The autoreport plugin's frontend, on the platform's Reports page: a
 *  "Write a report" button (and, for an admin, the model's settings) in its
 *  header, and the jobs writing reports above its list. The reports
 *  themselves are the platform's own.
 *
 *  The backend half is the `autotune_autoreport` package.
 */
import { defineAsyncComponent } from 'vue'

import type { FrontendPlugin } from '@/plugins/api'

import en from './messages/en'
import zh from './messages/zh'

// Loaded when the Reports page shows them, not with the app.
const ReportActions = defineAsyncComponent(() => import('./components/ReportActions.vue'))
const ReportJobs = defineAsyncComponent(() => import('./components/ReportJobs.vue'))

const plugin: FrontendPlugin = {
  name: 'autoreport',
  messages: { en, zh },
  slots: { 'reports.actions': ReportActions, 'reports.sections': ReportJobs },
}

export default plugin
