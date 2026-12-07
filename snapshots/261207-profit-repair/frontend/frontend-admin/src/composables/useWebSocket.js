import { ref, computed, onUnmounted } from 'vue'
import { useWsStream } from '../stores/wsStream.js'

export function useWebSocket() {
  const stream = useWsStream()
  const active = ref(false)
  const connected = computed(() => active.value && stream.connected)
  const lastMessage = ref(null)
  const messageCount = ref(0)
  const pairs = new Set()
  let remove = null
  function connect() {
    if (!remove) remove = stream.onFrame(msg => { lastMessage.value = msg; messageCount.value++ })
    active.value = true
    stream.connect()
  }
  function disconnect() {
    if (remove) { remove(); remove = null }
    stream.unsubscribePairs([...pairs]); pairs.clear()
    active.value = false
  }
  function send(data) {
    if (data?.type === 'subscribe' && Array.isArray(data.pairs)) {
      for (const code of data.pairs) pairs.add(code)
      stream.subscribePairs(data.pairs)
    } else if (data?.type === 'unsubscribe' && Array.isArray(data.pairs)) {
      for (const code of data.pairs) pairs.delete(code)
      stream.unsubscribePairs(data.pairs)
    } else stream.send(data)
  }
  function getUptime() {
    if (!connected.value || !stream.connectedAt) return '--'
    const sec = Math.floor((Date.now() - stream.connectedAt) / 1000)
    if (sec < 60) return sec + 's'
    if (sec < 3600) return Math.floor(sec / 60) + 'm' + sec % 60 + 's'
    return Math.floor(sec / 3600) + 'h' + Math.floor(sec % 3600 / 60) + 'm'
  }
  onUnmounted(disconnect)
  return { connected, lastMessage, messageCount, connect, disconnect, send, getUptime }
}
