export interface BuildInfo {
  version: string
  git_sha: string | null
}

export interface ApiBuildInfo extends BuildInfo {
  image_tag: string | null
  dist_sha: string | null
}

export function commitId(value: unknown): string | null {
  return typeof value === 'string' && /^[a-f0-9]{7,40}$/i.test(value) ? value.toLowerCase() : null
}

// A missing or abbreviated SHA cannot establish a mismatch by itself.
export function buildsDiffer(web: BuildInfo, api: BuildInfo): boolean {
  if (web.version !== api.version) return true
  const a = commitId(web.git_sha)
  const b = commitId(api.git_sha)
  return !!(a && b && !a.startsWith(b) && !b.startsWith(a))
}
