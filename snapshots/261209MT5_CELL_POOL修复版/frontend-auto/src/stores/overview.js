import { defineStore } from 'pinia'
import { ref, watch } from 'vue'
import { readSnapshot, clearSnapshots } from '@/api/snapshot.js'
import { useWsStream } from './wsStream.js'
import { useTargetStore } from './targetStore.js'
import { startVisibleRefresh } from './visibleRefresh.js'

export const useOverviewStore = defineStore('overview', () => {
  const status = ref(null), llm = ref(null), relayCost = ref(null)
  const ws = useWsStream(), targets = useTargetStore()
  let stop = null, unwatch = [], epoch = 0
  let statusVersion = 0, llmVersion = 0
  let lastStatusEvent = null
  async function loadStatus(maxAge = 0) {
    const version = statusVersion, e = epoch
    try {
      const r = await readSnapshot('/api/v1/agent/status', maxAge)
      if (e === epoch) status.value = version === statusVersion && !(ws.receivedAt['agent.status'] >= r.startedAt)
        ? r.data : { ...r.data, ...lastStatusEvent }
    } catch (_) {}
  }
  async function loadStats(maxAge = 0) {
    const version = llmVersion, e = epoch
    try {
      const r = await readSnapshot('/api/v1/agent/llm-stats', maxAge)
      if (e === epoch) llm.value = version === llmVersion && !(ws.receivedAt['agent.llm-stats'] >= r.startedAt)
        ? r.data : { ...r.data, balance: llm.value?.balance }
    } catch (_) {}
  }
  async function loadCost(maxAge = 0) {
    const e = epoch
    try { const r = await readSnapshot('/api/v1/agent/relay/cost-summary', maxAge); if (e === epoch) relayCost.value = r.data }
    catch (_) {}
  }
  async function refresh(maxAge = 0) {
    await Promise.all([loadStatus(maxAge), loadStats(maxAge), loadCost(Math.max(maxAge, 120000)), targets.loadAlerts(maxAge)])
  }
  function start() {
    if (stop) return
    ws.subscribe('agent.status')
    ws.subscribe('agent.llm-stats')
    unwatch = [
      watch(() => ws.channels['agent.status'], v => {
        // This channel is a partial state event, not the complete status REST payload.
        if (v) { statusVersion++; lastStatusEvent = v; status.value = { ...(status.value || {}), ...v } }
      }),
      watch(() => ws.channels['agent.llm-stats'], v => {
        // Only balance is pushed; token/model fields remain from the shared snapshot.
        if (v) { llmVersion++; llm.value = { ...(llm.value || {}), balance: v } }
      }),
      watch(() => ws.connected, (connected, wasConnected) => {
        if (connected && !wasConnected && document.visibilityState !== 'hidden') refresh(2000)
      }),
    ]
    ws.connect()
    refresh(2000)
    // Missing fields on the two partial channels still need a bounded REST
    // reconciliation; relay billing has its own two-minute freshness window.
    stop = startVisibleRefresh(() => refresh(55000), 60000)
  }
  function reset() {
    epoch++
    if (stop) stop(); stop = null
    unwatch.forEach(fn => fn()); unwatch = []
    status.value = null; llm.value = null; relayCost.value = null; lastStatusEvent = null
    targets.reset()
    clearSnapshots()
    ws.disconnect()
  }
  return { status, llm, relayCost, loadStatus, loadStats, loadCost, start, reset }
})
