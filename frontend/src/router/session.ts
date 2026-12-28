import type { RouteLocationNormalized, Router } from 'vue-router'
import type { useAuthStore } from '../stores/auth'

/** Resolve a stored session against the requested URL before loading its lazy
 * component. During the first navigation currentRoute can still point at /. */
export async function guardSession(
  router: Router,
  to: RouteLocationNormalized,
  auth: ReturnType<typeof useAuthStore>,
) {
  if (auth.isAuthenticated && !auth.user) {
    const token = auth.token
    try {
      await auth.fetchMe()
    } catch {
      if (token !== auth.token) return false
      auth.logout()
    }
  }
  if (!auth.isAuthenticated) {
    if (to.path !== '/login') return { path: '/login', query: { redirect: to.fullPath } }
    return
  }
  if (auth.user?.role === 'contestant' && to.path !== '/account' &&
      to.path !== '/arena' && !to.path.startsWith('/arena/') &&
      router.resolve('/arena').matched.length) return '/arena'
  if (to.path === '/about' && auth.user?.role !== 'admin') return '/account'
  if (to.path === '/login') return '/runs'
}
