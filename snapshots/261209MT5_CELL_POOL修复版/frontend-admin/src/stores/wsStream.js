// wsStream pinia store — channel-based WS subscriber.
// Token key is injected by each site (go/www/auto) via param.
import { defineStore } from 'pinia'
import { ref, reactive } from 'vue'

const TOKEN_KEY = 'admin_token'

function wsUrl() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${location.host}/api/v1/ws`
}

export const useWsStream = defineStore('wsStream', () => {
  const connected = ref(false)
  const channels = reactive({})
  const receivedAt = reactive({})
  const lastMessage = ref(null)
  const connectedAt = ref(0)
  const observers = new Set()
  const pairs = new Set()
  const subs = new Set()
  let socket = null
  let reconnectAttempts = 0
  let reconnectTimer = null
  let pingTimer = null
  let deadTimer = null
  let tokenInUse = null

  function _reconnect() {
    if (reconnectTimer || document.hidden || !localStorage.getItem(TOKEN_KEY)) return
    const wait = Math.min(30000, 1000 * Math.pow(2, reconnectAttempts)) * (0.8 + Math.random() * 0.4)
    reconnectAttempts++
    reconnectTimer = setTimeout(() => { reconnectTimer = null; connect() }, wait)
  }

  // 数据活性看门狗:Rust Hub 对每个连接无条件每≤3.5s 推一帧;静默 >20s 即判半开假死 → 主动 close 触发重连。
  // (服务端不回应用层 pong,故以"入站消息活性"判活,而非等 pong。)
  function _armDead() {
    if (deadTimer) clearTimeout(deadTimer)
    deadTimer = setTimeout(() => { try { socket && socket.close() } catch (_) {} }, 60000)
  }
  function _clearDead() { if (deadTimer) { clearTimeout(deadTimer); deadTimer = null } }

  // 聚焦/联网自愈:回前台或网络恢复时,已断则立即重连(清退避),仍连着则补探一次活性。
  function _wake() {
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
    const token = localStorage.getItem(TOKEN_KEY)
    if (!token || document.hidden) return
    if (tokenInUse && tokenInUse !== token) { stopTransport(); clearSnapshots() }
    tokenInUse = token
    if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) return
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null }
    try { socket = new WebSocket(`${wsUrl()}?token=${encodeURIComponent(token)}`) }
    catch (e) { _reconnect(); return }

    const current = socket
    socket.onopen = () => {
      if (socket !== current) return
      connected.value = true
      connectedAt.value = Date.now()
      reconnectAttempts = 0
      _armDead()
      for (const ch of subs) socket.send(JSON.stringify({ type: 'subscribe', channel: ch }))
      if (pairs.size) send({ type: 'subscribe', pairs: [...pairs] })
      send({ type: 'request_snapshot' })
      if (pingTimer) clearInterval(pingTimer)
      pingTimer = setInterval(() => {
        if (socket && socket.readyState === WebSocket.OPEN) {
          try { socket.send(JSON.stringify({ type: 'ping', t: Date.now() })) } catch (_) {}
        }
      }, 25000)
    }
    socket.onmessage = (ev) => {
      if (socket !== current || tokenInUse !== localStorage.getItem(TOKEN_KEY)) return
      _armDead()
      let m; try { m = JSON.parse(ev.data) } catch (_) { return }
      if (m.type) receivedAt[m.type] = Date.now()
      if (m.type === 'stream' && m.channel) {
        channels[m.channel] = m.payload
        receivedAt[m.channel] = Date.now()
      }
      lastMessage.value = m
      for (const listener of [...observers]) { try { listener(m, ev.data.length) } catch (_) {} }
    }
    socket.onclose = () => {
      if (socket !== current) return
      socket = null
      connected.value = false
      if (pingTimer) { clearInterval(pingTimer); pingTimer = null }
      _clearDead()
      _reconnect()
    }
    socket.onerror = () => {}
  }

  function subscribe(channel) {
    if (!channel || subs.has(channel)) return
    subs.add(channel)
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: 'subscribe', channel }))
    }
  }
  function unsubscribe(channel) {
    if (!subs.delete(channel)) return
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ type: 'unsubscribe', channel }))
    }
  }
  function send(data) {
    if (socket?.readyState === WebSocket.OPEN) {
      try { socket.send(typeof data === 'string' ? data : JSON.stringify(data)) } catch (_) {}
    }
  }
  function subscribePairs(codes) {
    const added = codes.filter(code => !pairs.has(code))
    for (const code of added) pairs.add(code)
    if (added.length) send({ type: 'subscribe', pairs: added })
  }
  function unsubscribePairs(codes) {
    const removed = codes.filter(code => pairs.delete(code))
    if (removed.length) send({ type: 'unsubscribe', pairs: removed })
  }
  function onFrame(listener) { observers.add(listener); return () => observers.delete(listener) }
  function isFresh(key, maxAge) { return !!receivedAt[key] && Date.now() - receivedAt[key] <= maxAge }
  function clearSnapshots() {
    for (const key of Object.keys(channels)) delete channels[key]
    for (const key of Object.keys(receivedAt)) delete receivedAt[key]
    lastMessage.value = null
  }
  function stopTransport() {
    if (pingTimer) { clearInterval(pingTimer); pingTimer = null }
    _clearDead()
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null }
    const current = socket; socket = null
    if (current) { try { current.close() } catch (_) {} }
    connected.value = false
    connectedAt.value = 0
  }
  function disconnect() {
    stopTransport(); clearSnapshots()
    tokenInUse = null; reconnectAttempts = 0
    subs.clear(); pairs.clear()
  }

  // 聚焦/联网自愈监听(store 单例,仅注册一次)
  if (typeof window !== 'undefined') {
    document.addEventListener('visibilitychange', () => { if (document.hidden) stopTransport(); else _wake() })
    window.addEventListener('online', _wake)
  }

  return { connected, connectedAt, lastMessage, channels, receivedAt, connect, subscribe, unsubscribe, disconnect, send, subscribePairs, unsubscribePairs, onFrame, isFresh }
})
