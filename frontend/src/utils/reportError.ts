import { isAxiosError } from 'axios'

/** Report downloads request blobs, even when the agent API returns a JSON
 *  refusal. Read only the known codes. Renderer diagnostics include host paths. */
export async function reportErrorCode(error: unknown) {
  if (!isAxiosError(error) || !error.response) return
  const { status } = error.response
  if (status !== 404 && status !== 503) return
  let data = error.response.data
  if (data instanceof Blob) {
    if (!data.type.startsWith('application/json')) return
    try {
      data = JSON.parse(await data.text())
    } catch {
      return
    }
  }
  const code = data?.detail?.error
  if (status === 404 && code === 'no_such_report') return 'no_such_report'
  if (status === 503 && code === 'renderer_not_built') return 'renderer_not_built'
}
