import { ref } from 'vue'
import { WorkbenchSDK } from './workbench.js'

const hash = location.hash
const isReturn = hash === '#workbench-signed-in' || hash.startsWith('#resume=')
const failed = new URLSearchParams(location.search).get('error') === 'workbench'
const starting = hash === '#start' || isReturn || failed
const storageKey = 'shuzhi.workbench.tab'

// Keep BI accounts isolated between the original site and the workbench tab.
if (starting) sessionStorage.setItem(storageKey, '1')
export const workbenchTab = sessionStorage.getItem(storageKey) === '1'

export const loginProblem = ref('')
export const workbenchLaunch = starting

const returnKey = 'shuzhi.workbench.return'
const isAppRoute = (path: string) =>
  /^\/[a-z0-9_-]/i.test(path) &&
  !path.includes('\\') &&
  !/^\/(?:login|admin-login|callback|api)(?:[/?#]|$)/i.test(path)

export function rememberWorkbenchRedirect(path?: string) {
  sessionStorage.removeItem(returnKey)
  if (path && isAppRoute(path)) {
    sessionStorage.setItem(returnKey, JSON.stringify({ path, expires: Date.now() + 600_000 }))
  }
}

export function takeWorkbenchRedirect(): string {
  const raw = sessionStorage.getItem(returnKey)
  sessionStorage.removeItem(returnKey)
  if (raw && !loginProblem.value) {
    try {
      const { path, expires } = JSON.parse(raw)
      if (typeof path === 'string' && expires > Date.now() && isAppRoute(path)) return path
    } catch {
      // A stale tab must still be able to sign in.
    }
  }
  return '/'
}

export async function prepareWorkbench(user: {
  clear: () => void
  startAuthenticatedSession: (token: string) => void
}): Promise<boolean> {
  user.clear()
  try {
    if (failed) throw new Error('Elex AI 授权失败，请从工作台重新打开应用')
    // Hash history normalizes #start before the SDK can read it.
    history.replaceState(history.state, '', '/' + hash)
    if (!(await WorkbenchSDK.prepare())) return false
    history.replaceState(null, '', '/')
    const response = await WorkbenchSDK.fetch('/api/v1/auth/workbench/session', { method: 'POST' })
    const data = await response.json()
    if (!response.ok || !data.access_token) {
      throw new Error(typeof data.detail === 'string' ? data.detail : '工作台登录失败，请重新打开应用')
    }
    WorkbenchSDK.clear()
    user.startAuthenticatedSession(data.access_token)
    return true
  } catch (error) {
    loginProblem.value = error instanceof Error ? error.message : '工作台登录失败，请重新打开应用'
  }
  history.replaceState(null, '', '/#/login?view=account')
  return true
}
