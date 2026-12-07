// Global target context store — shared across all pages
import { ref, computed } from 'vue'
import { defineStore } from 'pinia'
import { readSnapshot } from '@/api/snapshot.js'

export const useTargetStore = defineStore('target', () => {
  const selectedTargetId = ref(null)
  const targets = ref([])
  const comparison = ref([])
  const loading = ref(false)
  const alerts = ref({ items: [], unacked_count: 0, by_level: {} })
  let epoch = 0

  const selectedTarget = computed(() =>
    comparison.value.find(t => t.target_id === selectedTargetId.value) || null
  )

  function select(tid) {
    selectedTargetId.value = tid
  }

  async function loadTargets(maxAge = 0) {
    const e = epoch
    try {
      const r = await readSnapshot('/api/v1/agent/scope/targets', maxAge)
      if (e === epoch) targets.value = r.data?.items?.filter(t => t.enabled) || []
    } catch {}
  }

  async function loadComparison(maxAge = 0) {
    const e = epoch
    loading.value = true
    try {
      const r = await readSnapshot('/api/v1/agent/targets/comparison', maxAge)
      if (e === epoch) comparison.value = r.data?.items || []
    } catch { /* fallback: keep existing */ }
    finally { if (e === epoch) loading.value = false }
  }

  async function loadAlerts(maxAge = 0) {
    const e = epoch
    try {
      const r = await readSnapshot('/api/v1/agent/alerts/active', maxAge)
      if (e === epoch) alerts.value = r.data || { items: [], unacked_count: 0, by_level: {} }
    } catch {}
  }

  async function refresh(maxAge = 0) {
    await Promise.all([loadTargets(maxAge), loadComparison(maxAge), loadAlerts(maxAge)])
  }
  function reset() {
    epoch++; selectedTargetId.value = null; targets.value = []; comparison.value = []
    alerts.value = { items: [], unacked_count: 0, by_level: {} }; loading.value = false
  }

  return {
    selectedTargetId, targets, comparison, loading, alerts,
    selectedTarget, select, loadTargets, loadComparison, loadAlerts, refresh, reset,
  }
})
