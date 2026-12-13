import api, { getMutationEpoch } from './index.js'

// Opt-in cache for dashboard snapshots, never mutations or on-demand history.
// Keep only one request in flight per session/URL and return independent data
// to consumers (some settings views edit their response objects locally).
export function createSnapshotReader(request, session, now = Date.now, generation = () => 0) {
  let owner, version, cache = new Map()
  const clone = data => JSON.parse(JSON.stringify(data))
  function clear() { cache = new Map(); owner = session(); version = generation() }
  async function read(url, maxAge = 0) {
    const token = session()
    const mutation = generation()
    if (owner !== token || version !== mutation) clear()
    const current = cache
    let entry = current.get(url)
    if (entry?.pending) return { data: clone(await entry.pending), startedAt: entry.startedAt }
    if (entry?.data !== undefined && now() - entry.at < maxAge) {
      return { data: clone(entry.data), startedAt: entry.startedAt }
    }
    entry = { ...entry }
    entry.startedAt = now()
    current.set(url, entry)
    entry.pending = Promise.resolve().then(() => request(url)).then(r => {
      if (session() !== token || generation() !== mutation || cache !== current) throw new Error('snapshot superseded')
      entry.data = r.data
      entry.at = now()
      return entry.data
    }).finally(() => { entry.pending = null })
    return { data: clone(await entry.pending), startedAt: entry.startedAt }
  }
  return { read, clear }
}

const snapshots = createSnapshotReader(url => api.get(url), () => localStorage.getItem('access_token'), Date.now, getMutationEpoch)
export const readSnapshot = snapshots.read
export const clearSnapshots = snapshots.clear
