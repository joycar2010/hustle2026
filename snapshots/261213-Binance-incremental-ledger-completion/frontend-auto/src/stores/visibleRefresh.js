// One non-overlapping task per view. A hidden page schedules no network work;
// returning to it does not cause a burst if its last refresh is still fresh.
export function startVisibleRefresh(task, interval, options = {}) {
  const doc = options.document || document
  const now = options.now || Date.now
  let last = options.initialAt ?? now()
  let stopped = false, running = false, timer = null
  function clear() { if (timer !== null) clearTimeout(timer); timer = null }
  function schedule() {
    clear()
    if (stopped || running || doc.visibilityState === 'hidden') return
    timer = setTimeout(run, Math.max(0, interval - (now() - last)))
  }
  async function run() {
    clear()
    if (stopped || running || doc.visibilityState === 'hidden') return
    running = true
    try { await task() } catch (_) {}
    finally { last = now(); running = false; schedule() }
  }
  doc.addEventListener('visibilitychange', schedule)
  schedule()
  return () => { stopped = true; clear(); doc.removeEventListener('visibilitychange', schedule) }
}
