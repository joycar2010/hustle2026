import { createApp, watch } from 'vue'
import { createPinia } from 'pinia'
import '@src/assets/main.css'
import App from './App.vue'
import router from './router/index.js'

const app = createApp(App)
app.use(createPinia())
app.use(router)
app.mount('#app')

import { useWsStream } from './stores/wsStream.js'
import { useAuthStore } from './stores/auth.js'
const _ws = useWsStream()
function syncWs(token) {
  if (token) { _ws.subscribe('site.status'); _ws.connect() }
  else _ws.disconnect()
}
watch(() => useAuthStore().token, syncWs, { immediate: true })
window.addEventListener('storage', e => { if (e.key === 'admin_token') syncWs(e.newValue) })
