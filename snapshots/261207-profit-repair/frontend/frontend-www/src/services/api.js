import axios from 'axios'
import router from '@/router/index.js'
import { readUserData, rpcError } from '@/services/userDataRpc.js'

// 使用相对路径（空 baseURL），让请求走 www.hustle2026.xyz/api/...
// nginx 已配置将 /api/ 代理到后端，无跨域问题
const api = axios.create({ baseURL: '', timeout: 60000 })

api.interceptors.request.use(config => {
  const token = localStorage.getItem('www_token')
  if (token) config.headers.Authorization = `Bearer ${token}`
  return config
})

const AUTH_ENDPOINTS = ['/api/v1/users/me', '/api/v1/auth/']

api.interceptors.response.use(
  res => res,
  error => {
    const url = error.config?.url || ''
    const isAuthEndpoint = AUTH_ENDPOINTS.some(e => url.includes(e))
    if (error.response?.status === 401 && isAuthEndpoint && window.location.pathname !== '/login') {
      localStorage.removeItem('www_token')
      import('@/stores/auth.js').then(({ useAuthStore }) => { useAuthStore().logout(); router.push('/login') })
    }
    return Promise.reject(error)
  }
)

export default api

// Only the listed read operations are supported. No REST fallback: user
// pages must not repeat data requests through the REST gateway.
const readOps = {
  '/api/v1/site-status': 'site_status',
  '/api/v1/users/me': 'me',
  '/api/v1/me/subaccount': 'subaccount',
  '/api/v1/pnl/link-options': 'link_options',
  '/api/v1/pnl/daily': 'daily_pnl',
  '/api/v1/pnl/cumulative': 'cumulative_pnl',
  '/api/v1/accounts/dashboard/aggregated': 'fund',
  '/api/v1/accounts/me/fund-flow': 'fund_flow',
  '/api/v1/manual-ledger/entries': 'manual_entries',
}
api.get = async (path, config = {}) => {
  const [pathname, query = ''] = path.split('?')
  const op = Object.hasOwn(readOps, pathname) ? readOps[pathname] : null
  if (!op) throw rpcError(400, '未配置的数据读取操作')
  const params = { ...Object.fromEntries(new URLSearchParams(query)), ...config.params }
  const token = localStorage.getItem('www_token')
  try { return await readUserData(op, params) }
  catch (error) {
    // Preserve the existing expiry behavior only for an authenticated
    // session, never redirect the anonymous site-status request.
    if (op === 'me' && error.response?.status === 401 && token && token === localStorage.getItem('www_token') && location.pathname !== '/login') {
      import('@/stores/auth.js').then(({ useAuthStore }) => {
        if (token === localStorage.getItem('www_token')) { useAuthStore().logout(); router.push('/login') }
      })
    }
    throw error
  }
}
