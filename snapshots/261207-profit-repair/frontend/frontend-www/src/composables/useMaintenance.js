// composable for www maintenance state
import { computed } from 'vue'
import { useWsStream } from '@/stores/wsStream.js'
import api from '@/services/api.js'

let _token = null
let _sitePromise = null

export function refreshSiteStatus(ws) {
  const token = localStorage.getItem('www_token') || ''
  if (_token === token && _sitePromise) return _sitePromise
  _token = token
  const promise = api.get('/api/v1/site-status').then(r => {
    if (token === (localStorage.getItem('www_token') || '')) ws.channels['site.status'] = r.data
  }).catch(() => {}).finally(() => { if (_sitePromise === promise) _sitePromise = null })
  _sitePromise = promise
  return promise
}

export function useMaintenance() {
  const ws = useWsStream()
  ws.subscribe('site.status')
  if (!ws.channels['site.status']) refreshSiteStatus(ws)
  const site = computed(() => ws.channels['site.status'] || { announcements: [], maintenance: {} })
  const maintenanceActive = computed(() => !!site.value.maintenance?.is_active)
  const maintenanceReason = computed(() => site.value.maintenance?.reason || '')
  const maintenanceResume = computed(() => site.value.maintenance?.scheduled_resume_at || null)
  return { site, maintenanceActive, maintenanceReason, maintenanceResume }
}
