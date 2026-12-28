/** A readable line from a FastAPI error response.
 *
 *  `detail` is a string for HTTPException — but for schema validation it is an
 *  ARRAY of {loc, msg} objects, and feeding that to ElMessage renders an empty
 *  red toast: the error existed, the user saw nothing. This flattens both
 *  shapes; the fallback covers network failures with no response at all.
 */
export function apiErrorText(error: unknown, fallback: string): string {
  let data = (error as any)?.response?.data
  // Log downloads request text even when the server returns a JSON refusal.
  // Never show the raw body of a proxy error or an arbitrary text response.
  if (typeof data === 'string') {
    try { data = JSON.parse(data) } catch { return fallback }
  }
  // /api/v1 returns the refusal and any field-level guidance under error.
  // Display only those public fields, never the submitted value or raw details.
  const refusal = data?.error
  if (refusal && typeof refusal === 'object') {
    const parts = new Set<string>()
    if (typeof refusal.message === 'string' && refusal.message.trim()) parts.add(refusal.message.trim())
    if (Array.isArray(refusal.problems)) {
      for (const problem of refusal.problems) {
        if (typeof problem?.message !== 'string' || !problem.message.trim()) continue
        const path = typeof problem.path === 'string' ? problem.path.trim() : ''
        parts.add([path, problem.message.trim()].filter(Boolean).join(' · '))
      }
    }
    if (parts.size) return [...parts].join(' · ')
  }
  const detail = data?.detail
  if (typeof detail === 'string' && detail) return detail
  // A structured refusal carries its sentence as `message`, next to the data
  // a dialog shows (the runs in the way, a probe's findings).
  if (typeof detail?.message === 'string' && detail.message) return detail.message
  if (Array.isArray(detail)) {
    const lines = detail
      .map((d: any) => {
        const loc = Array.isArray(d?.loc)
          ? d.loc.filter((part: unknown) => part !== 'body').join('.')
          : ''
        // A model-level check arrives as "Value error, <what we said>".
        const msg = String(d?.msg ?? '').replace(/^Value error, /, '')
        return loc ? `${loc}: ${msg}` : msg
      })
      .filter(Boolean)
    if (lines.length) return lines.join('; ')
  }
  return fallback
}
