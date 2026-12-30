/** Everything a frontend plugin may import from the app, and nothing else.
 *
 *  A plugin that imports only from here keeps working across releases with
 *  the same plugin API version (see the backend's PLUGIN_API_VERSION and
 *  docs/plugins.md); the rest of `src/` is private to the app and can change
 *  in any release.
 */
export { api, downloadText, fetchRunLog, postLines } from '../api/client'
export type * from '../api/client'
export { useI18n, type Locale } from '../i18n'
export { useAuthStore } from '../stores/auth'
export { usePoll } from '../utils/poll'
export { all, useFirstLoad } from '../utils/load'
export { navigate, useLinkTo, useRowLink, wantsNewTab } from '../utils/nav'
export { apiErrorText } from '../utils/apiError'
export { copyText } from '../utils/clipboard'
export { failureLabel, isLive, runLabel, runStatus, type StatusLook } from '../utils/status'
export { absoluteTime, clockTime, duration, exactTime, relativeTime } from '../utils/time'
export { countOptions, useQueryFilters } from '../utils/queryFilters'
export {
  agentKey, agentParams, invalidParam, type AgentKind, type AgentPreset, type Scalar,
} from '../utils/workspace'
export { default as AgentParamFields } from '../components/AgentParamFields.vue'
export { fromYaml, toYaml, YamlError } from '../utils/yaml'
export { renderReport, type ReportInput } from '../report/render'

// The building blocks of the platform's own pages, so a plugin's pages look
// and behave like them: at-a-glance tiles, list filters, dialogs.
export { default as BackLink } from '../components/BackLink.vue'
// The runs of a job (or an old campaign) with their drawer; CampaignRuns is
// the name plugins knew it by, and takes the same props it always did.
export { default as RunList, default as CampaignRuns } from '../components/RunList.vue'
export { default as RunDrawer } from '../components/RunDrawer.vue'
export { default as CatalogExportDialog } from '../components/CatalogExportDialog.vue'
export type { CatalogCandidate } from '../components/CatalogExportDialog.vue'
export { default as ConfigChips } from '../components/ConfigChips.vue'
export { default as CopyButton } from '../components/CopyButton.vue'
export { default as FactTile } from '../components/FactTile.vue'
export { default as FlagChips } from '../components/FlagChips.vue'
export { default as InfoHint } from '../components/InfoHint.vue'
export { default as SettingsRow } from '../components/SettingsRow.vue'
export { default as LinkButton } from '../components/LinkButton.vue'
export { default as ListFilters } from '../components/ListFilters.vue'
export type { FilterField, FilterOption } from '../components/ListFilters.vue'
export { default as LogDialog } from '../components/LogDialog.vue'
export { default as PageLoading } from '../components/PageLoading.vue'
export { default as PluginSlot } from '../components/PluginSlot.vue'

export type { Extensions, FrontendPlugin, NavItem } from './index'
