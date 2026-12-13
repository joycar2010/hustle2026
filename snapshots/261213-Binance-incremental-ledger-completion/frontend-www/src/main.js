import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'
import router from './router/index.js'
import '@src/assets/main.css'

const app = createApp(App)
app.use(createPinia())
app.use(router)
app.mount('#app')

import { useWsStream } from './stores/wsStream.js'
const _ws = useWsStream()
if (localStorage.getItem('www_token')) _ws.connect()
_ws.subscribe('site.status')
// A different tab may change the authenticated identity. Reset all
// per-user state before rendering any data for that identity.
window.addEventListener('storage', e => {
  if (e.key === 'www_token' || e.key === null) { _ws.disconnect(); window.location.reload() }
})
