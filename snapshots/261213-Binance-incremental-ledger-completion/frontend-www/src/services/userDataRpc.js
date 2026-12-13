// Private, same-origin read RPC. Authentication is sent in a frame rather
// than in the URL; the socket is never reused across identity changes.
export function rpcError(status, detail) {
  const err = new Error(typeof detail === 'string' && detail ? detail : '数据暂不可用')
  err.response = { status, data: { detail: err.message } }
  return err
}

export function createUserDataClient({ getToken, makeSocket, url, timeoutMs = 20000, authTimeoutMs = 8000 }) {
  let connection = null
  let sequence = 0

  function close(conn, reason = rpcError(503, '数据连接已断开，请重试'), closeSocket = true) {
    if (!conn || conn.closed) return
    conn.closed = true
    if (connection === conn) connection = null
    clearTimeout(conn.authTimer)
    conn.rejectReady(reason)
    for (const entry of conn.pending.values()) {
      clearTimeout(entry.timer)
      entry.reject(reason)
    }
    conn.pending.clear()
    conn.inflight.clear()
    if (closeSocket) { try { conn.socket.close() } catch {} }
  }

  function current() {
    const token = getToken() || ''
    if (connection && token !== connection.token) close(connection, rpcError(409, '登录状态已变更'))
    if (connection && !connection.closed) return connection

    const socket = makeSocket(url())
    const conn = { socket, token, pending: new Map(), inflight: new Map(), authed: false, closed: false }
    conn.ready = new Promise((resolve, reject) => { conn.resolveReady = resolve; conn.rejectReady = reject })
    // A disconnect before the first caller awaits ready must not become an
    // unhandled rejection.
    conn.ready.catch(() => {})
    connection = conn
    conn.authTimer = setTimeout(() => close(conn, rpcError(503, '数据连接认证超时，请重试')), authTimeoutMs)
    socket.onopen = () => {
      if (conn.closed) return
      try { socket.send(JSON.stringify({ type: 'auth', token })) }
      catch { close(conn) }
    }
    socket.onmessage = event => {
      if (conn.closed || connection !== conn) return
      if ((getToken() || '') !== conn.token) {
        close(conn, rpcError(409, '登录状态已变更'))
        return
      }
      let msg
      try { msg = JSON.parse(event.data) } catch { return }
      if (!conn.authed) {
        if (msg.type !== 'auth') return
        if (msg.ok !== true) { close(conn, rpcError(msg.status || 401, msg.error || '登录已失效')); return }
        conn.authed = true
        clearTimeout(conn.authTimer)
        conn.resolveReady()
        return
      }
      const entry = conn.pending.get(msg.id)
      if (!entry) return
      clearTimeout(entry.timer)
      conn.pending.delete(msg.id)
      if (msg.ok === true) entry.resolve({ data: msg.data, status: 200 })
      else entry.reject(rpcError(msg.status || 503, msg.error))
    }
    socket.onclose = event => close(conn, rpcError(event.code === 1008 ? 401 : 503, '数据连接已断开，请重试'), false)
    socket.onerror = () => close(conn)
    return conn
  }

  async function read(op, params = {}) {
    const conn = current()
    const key = JSON.stringify([op, Object.entries(params).sort(([a], [b]) => a.localeCompare(b))])
    // Multiple components asking for identical startup data share one RPC.
    if (conn.inflight.has(key)) return conn.inflight.get(key)
    const promise = (async () => {
      await conn.ready
      if (conn.closed || connection !== conn || (getToken() || '') !== conn.token) throw rpcError(409, '登录状态已变更')
      const id = String(++sequence)
      return new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          conn.pending.delete(id)
          reject(rpcError(503, '数据请求超时，请重试'))
        }, timeoutMs)
        conn.pending.set(id, { resolve, reject, timer })
        try { conn.socket.send(JSON.stringify({ id, op, params })) }
        catch { clearTimeout(timer); conn.pending.delete(id); reject(rpcError(503, '数据连接已断开，请重试')); close(conn) }
      })
    })()
    conn.inflight.set(key, promise)
    try { return await promise }
    finally { if (conn.inflight.get(key) === promise) conn.inflight.delete(key) }
  }

  function disconnect() { close(connection, rpcError(409, '登录状态已变更')) }
  return { read, disconnect }
}

const client = createUserDataClient({
  getToken: () => localStorage.getItem('www_token'),
  makeSocket: path => new WebSocket(path),
  url: () => `${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/ws/user-data`,
})

export const readUserData = client.read
export const disconnectUserData = client.disconnect
if (typeof window !== 'undefined') {
  window.addEventListener('storage', event => {
    if (event.key === 'www_token' || event.key === null) disconnectUserData()
  })
}
