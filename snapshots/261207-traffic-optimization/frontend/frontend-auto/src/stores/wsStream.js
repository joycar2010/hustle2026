// frontend-auto wsStream pinia store — single WS connection, channel subs.
import { defineStore } from 'pinia'
import { ref, reactive } from 'vue'

const WS_URL = (() => {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${location.host}/api/v1/ws`
})()

export const useWsStream = defineStore('wsStream', () => {
  const connected = ref(false)
  const lastError = ref('')
  const channels = reactive({})         // channel -> latest payload
  const receivedAt = reactive({})
  const subs = new Set()                // channel names subscribed
  let socket = null
  let reconnectAttempts = 0
  let reconnectTimer = null
  let pingTimer = null
  let deadTimer = null
  let enabled = false

  function _scheduleReconnect() {
    if (!enabled || document.visibilityState === 'hidden' || reconnectTimer) return
    const wait = Math.min(30000, 1000 * Math.pow(2, reconnectAttempts)) * (0.8 + Math.random() * 0.4)
    reconnectAttempts++
    reconnectTimer = setTimeout(() => { reconnectTimer = null; connect() }, wait)
  }

  // 数据活性看门狗:Rust Hub 对每个连接无条件每≤3.5s 推一帧;静默 >20s 即判半开假死 → 主动 close 触发重连。
  // (服务端不回应用层 pong,故以"入站消息活性"判活,而非等 pong。)
  function _armDead() {
    if (deadTimer) clearTimeout(deadTimer)
    deadTimer = setTimeout(() => { try { socket && socket.close() } catch (_) {} }, 20000)
  }
  function _clearDead() { if (deadTimer) { clearTimeout(deadTimer); deadTimer = null } }

  // 聚焦/联网自愈:回前台或网络恢复时,已断则立即重连(清退避),仍连着则补探一次活性。
  function _wake() {
    if (!enabled || document.visibilityState === 'hidden') return
    if (!socket || socket.readyState === WebSocket.CLOSED || socket.readyState === WebSocket.CLOSING) {
      reconnectAttempts = 0
      if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null }
      connect()
    } else if (socket.readyState === WebSocket.OPEN) {
      _armDead()
      try { socket.send(JSON.stringify({ type: 'ping', t: Date.now() })) } catch (_) {}
    }
  }

  function connect() {
    if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) return
    const token = localStorage.getItem('access_token')
    if (!token) { lastError.value = 'no_token'; return }
    enabled = true
    if (document.visibilityState === 'hidden') return
    try { socket = new WebSocket(`${WS_URL}?token=${encodeURIComponent(token)}`) }
    catch (e) { lastError.value = String(e); _scheduleReconnect(); return }

    const connection = socket
    socket.onopen = () => {
      if (socket !== connection || !enabled || localStorage.getItem('access_token') !== token) return
      connected.value = true
      reconnectAttempts = 0
      _armDead()
      lastError.value = ''
      // Re-subscribe all desired channels after reconnect
      for (const ch of subs) socket.send(JSON.stringify({ type: 'subscribe', channel: ch }))
      // Heartbeat
      if (pingTimer) clearInterval(pingTimer)
      pingTimer = setInterval(() => {
        if (socket && socket.readyState === WebSocket.OPEN) {
          try { socket.send(JSON.stringify({ type: 'ping', t: Date.now() })) } catch (_) {}
        }
      }, 25000)
    }

    socket.onmessage = (ev) => {
      if (socket !== connection || !enabled || localStorage.getItem('access_token') !== token) return
      _armDead()
      let m
      try { m = JSON.parse(ev.data) } catch (_) { return }
      // Python stream 格式（兼容旧协议）
      if (m.type === 'stream' && m.channel) {
        channels[m.channel] = m.payload
        receivedAt[m.channel] = Date.now()
        return
      }
      // Rust Hub 格式：type 字段即为频道名，data 为 payload
      if (m.type && m.data !== undefined &&
          m.type !== 'connection' && m.type !== 'pong') {
        channels[m.type] = m.data
        receivedAt[m.type] = Date.now()
        return
      }
      if (m.type === 'error') {
        lastError.value = `${m.channel || ''}:${m.message || 'error'}`
      }
    }

    socket.onclose = () => {
      if (socket !== connection) return
      connected.value = false
      if (pingTimer) { clearInterval(pingTimer); pingTimer = null }
      _clearDead()
      _scheduleReconnect()
    }

    socket.onerror = () => { /* close handler will trigger reconnect */ }
  }

  function subscribe(channel) {
    if (!channel || subs.has(channel)) return
    subs.add(channel)
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: 'subscribe', channel }))
    }
  }

  function unsubscribe(channel) {
    subs.delete(channel)
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: 'unsubscribe', channel }))
    }
  }

  function suspendTransport() {
    if (pingTimer) { clearInterval(pingTimer); pingTimer = null }
    _clearDead()
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null }
    const previous = socket
    socket = null
    if (previous) { try { previous.close() } catch (_) {} }
    connected.value = false
    for (const ch of Object.keys(receivedAt)) delete receivedAt[ch]
  }

  function disconnect() {
    enabled = false
    suspendTransport()
    subs.clear()
    for (const ch of Object.keys(channels)) delete channels[ch]
    for (const ch of Object.keys(receivedAt)) delete receivedAt[ch]
  }

  function isFresh(channel, maxAge = 120000) {
    return connected.value && !!receivedAt[channel] && Date.now() - receivedAt[channel] < maxAge
  }

  // 聚焦/联网自愈监听(store 单例,仅注册一次)
  if (typeof window !== 'undefined') {
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'hidden') suspendTransport()
      else _wake()
    })
    window.addEventListener('online', _wake)
  }

  return { connected, lastError, channels, receivedAt, isFresh, connect, subscribe, unsubscribe, disconnect }
})
