<template>
  <div class="admin-shell" :class="[`layout-${layoutMode}`, { dark }]">
    <button v-if="isMobile && mobileOpen && layoutMode !== 'top'" class="sidebar-mask" :aria-label="tr('collapse')" @click="mobileOpen = false" />
    <aside class="sidebar" :class="{ collapsed: compact, 'mobile-open': mobileOpen }">
      <div class="brand"><img src="/logo.png" alt="HustleXAU"><span v-if="!compact">HustleXAU Admin</span></div>
      <nav>
        <div v-for="group in groups" :key="group.key">
          <div v-if="!compact" class="group-title">{{ tr(group.label) }}</div>
          <button v-for="item in group.items" :key="item.path" class="nav-item" :class="{ active: route.path === item.path }" :title="tr(item.label)" @click="go(item.path)">
            <span class="icon">{{ item.icon }}</span><span v-if="!compact">{{ tr(item.label) }}</span>
          </button>
        </div>
      </nav>
      <button class="collapse" :title="sidebarToggleLabel" @click="toggleSidebar">{{ compact ? '»' : '«' }}<span v-if="!compact">{{ tr('collapse') }}</span></button>
    </aside>
    <main class="main">
      <header class="topbar">
        <button v-if="layoutMode !== 'top'" class="sidebar-toggle" :aria-label="sidebarToggleLabel" :title="sidebarToggleLabel" :aria-expanded="isMobile ? mobileOpen : !compact" @click="toggleSidebar">
          <svg v-if="isMobile" aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><path d="M4 6h16M4 12h16M4 18h16" /></svg>
          <svg v-else aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 4h18v16H3zM9 4v16"/><path :d="compact ? 'm13 9 3 3-3 3' : 'm16 9-3 3 3 3'" /></svg>
        </button>
        <span class="spacer" />
        <select v-model="layoutMode" class="control"><option value="side">{{ tr('sideLayout') }}</option><option value="top">{{ tr('topLayout') }}</option><option value="mix">{{ tr('mixLayout') }}</option><option value="column">{{ tr('columnLayout') }}</option></select>
        <button class="control" @click="locale = locale === 'zh' ? 'en' : 'zh'">{{ locale === 'zh' ? 'EN' : '中' }}</button>
        <button class="control" @click="toggleTheme">{{ dark ? '☀' : '☾' }}</button>
        <span class="operator">{{ username }}<small>{{ role }}</small></span><button class="control" @click="logout">⎋</button>
      </header>
      <div v-if="layoutMode === 'top'" class="top-menu"><button v-for="item in flatItems" :key="item.path" :class="{ active: route.path === item.path }" @click="go(item.path)">{{ tr(item.label) }}</button></div>
      <div class="tabs"><button v-for="tab in tabs" :key="tab.path" :class="{ active: route.path === tab.path }" @click="go(tab.path)">{{ tr(tab.label) }}<i v-if="tabs.length > 1" @click.stop="closeTab(tab.path)">×</i></button></div>
      <div class="crumb">{{ tr('home') }} <b>›</b> {{ tr(currentLabel) }}</div>
      <section class="page"><router-view /></section>
    </main>
  </div>
</template>

<script setup>
import { computed, ref, watch, onMounted, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useAuthStore } from '@/stores/auth.js'
const route = useRoute(); const router = useRouter(); const auth = useAuthStore()
const layoutMode = ref(localStorage.getItem('admin_shell_layout') || 'side')
const savedCollapse = localStorage.getItem('admin_shell_collapsed')
const collapsed = ref(savedCollapse === null ? layoutMode.value === 'column' : savedCollapse === '1')
const mobileQuery = window.matchMedia('(max-width: 800px)')
const isMobile = ref(mobileQuery.matches)
const mobileOpen = ref(false)
const compact = computed(() => !isMobile.value && collapsed.value)
function updateMobile(event) { isMobile.value = event.matches; mobileOpen.value = false }
onMounted(() => mobileQuery.addEventListener('change', updateMobile))
onUnmounted(() => mobileQuery.removeEventListener('change', updateMobile))
// Match the dark business cards by default; setting 0 explicitly opts into light mode.
const dark = ref(localStorage.getItem('admin_shell_dark') !== '0')
const locale = ref(localStorage.getItem('admin_shell_locale') || 'zh')
const words = { zh: { home:'首页',collapse:'收起菜单',sideLayout:'侧栏布局',topLayout:'顶栏布局',mixLayout:'混合布局',columnLayout:'分栏布局',dashboard:'总控面板',monitor:'WS监控',strategies:'策略配置',guard:'Guard规则',processes:'策略进程',hedge:'对冲管理',ai:'AI套利分析',ledger:'手工对账',users:'用户管理',system:'系统管理',overview:'总控',trading:'交易',admin:'管理' }, en: { home:'Home',collapse:'Collapse',sideLayout:'Side',topLayout:'Top',mixLayout:'Mix',columnLayout:'Column',dashboard:'Dashboard',monitor:'WS Monitor',strategies:'Strategies',guard:'Guard',processes:'Processes',hedge:'Hedging',ai:'AI Analysis',ledger:'Ledger',users:'Users',system:'System',overview:'Overview',trading:'Trading',admin:'Admin' } }
const tr = key => words[locale.value]?.[key] || key
const sidebarToggleLabel = computed(() => {
  const opening = isMobile.value ? !mobileOpen.value : compact.value
  return opening ? (locale.value === 'zh' ? '展开菜单' : 'Expand menu') : tr('collapse')
})
function toggleSidebar() {
  if (isMobile.value) { mobileOpen.value = !mobileOpen.value; return }
  collapsed.value = !collapsed.value
}
const groups = [
  { key:'overview', label:'overview', items:[{path:'/',label:'dashboard',icon:'⌂'},{path:'/ws-monitor',label:'monitor',icon:'◌'}] },
  { key:'trading', label:'trading', items:[{path:'/strategies',label:'strategies',icon:'⚙'},{path:'/guard-rules',label:'guard',icon:'◈'},{path:'/strategy-processes',label:'processes',icon:'▥'},{path:'/hedging',label:'hedge',icon:'⇄'}] },
  { key:'admin', label:'admin', items:[{path:'/ai-arb',label:'ai',icon:'✦'},{path:'/ledger-summary',label:'ledger',icon:'▤'},{path:'/users',label:'users',icon:'♙'},{path:'/system',label:'system',icon:'⚑'}] }
]
const flatItems = computed(() => groups.flatMap(g => g.items)); const currentLabel = computed(() => flatItems.value.find(i => i.path === route.path)?.label || 'dashboard')
const tabs = ref([{ path:'/', label:'dashboard' }]); const username = computed(() => auth.user?.username || 'admin'); const role = computed(() => auth.userRole || 'admin')
function go(path) {
  mobileOpen.value = false
  router.push(path)
}
function closeTab(path) { if (tabs.value.length < 2) return; const i = tabs.value.findIndex(t => t.path === path); tabs.value = tabs.value.filter(t => t.path !== path); if (route.path === path) go(tabs.value[Math.max(0, i - 1)].path) }
function toggleTheme() { dark.value = !dark.value; document.documentElement.classList.toggle('admin-shell-dark', dark.value) }
function logout() { auth.logout(); router.push('/login') }
watch(() => route.path, path => { mobileOpen.value = false; const item = flatItems.value.find(i => i.path === path); if (item && !tabs.value.some(t => t.path === path)) tabs.value.push({ path, label:item.label }) }, { immediate:true })
watch(collapsed, v => localStorage.setItem('admin_shell_collapsed', v ? '1' : '0')); watch(layoutMode, v => { mobileOpen.value = false; if (v === 'column') collapsed.value = true; localStorage.setItem('admin_shell_layout', v) }); watch(locale, v => localStorage.setItem('admin_shell_locale', v)); watch(dark, v => { localStorage.setItem('admin_shell_dark', v ? '1' : '0'); document.documentElement.classList.toggle('admin-shell-dark', v) }, { immediate:true })
</script>

<style scoped>
.admin-shell {
  --bg:#f1f3f5; --panel:#fff; --surface:#f5f5f5; --hover:#eaecef;
  --border:#d8dce1; --text:#1e2329; --muted:#707a8a; --secondary:#474d57;
  --primary:#b88600; --active:rgba(240,185,11,.12);
  display:flex; min-height:100vh; background:var(--bg); color:var(--text);
}
.admin-shell.dark {
  --bg:#181a20; --panel:#1e2329; --surface:#181a20; --hover:#2b3139;
  --border:#2b3139; --text:#fff; --muted:#848e9c; --secondary:#b7bdc6;
  --primary:#f0b90b; --active:rgba(240,185,11,.10);
}
.sidebar {
  width:218px; flex:0 0 218px; position:sticky; top:0; align-self:flex-start;
  height:100vh; height:100dvh; background:var(--panel); color:var(--text);
  border-right:1px solid var(--border); display:flex; flex-direction:column;
  transition:width .2s, flex-basis .2s; overflow:hidden;
}
.sidebar.collapsed {width:66px; flex-basis:66px}
.brand {
  height:58px; flex:0 0 58px; display:flex; align-items:center; justify-content:center;
  gap:8px; font-weight:700; font-size:14px; color:var(--text); border-bottom:1px solid var(--border); white-space:nowrap;
}
.brand img {width:32px; height:32px; flex-shrink:0; object-fit:contain}
.sidebar nav {padding:10px 8px; flex:1; min-height:0; overflow:auto; scrollbar-width:thin}
.group-title {padding:13px 10px 5px; color:var(--muted); font-size:11px; letter-spacing:.08em}
.nav-item {
  width:100%; border:1px solid transparent; background:transparent; color:var(--secondary);
  text-align:left; padding:10px; margin:2px 0; border-radius:8px; display:flex; align-items:center;
  gap:10px; cursor:pointer; font-size:13px; white-space:nowrap;
}
.nav-item:hover {background:var(--hover); color:var(--text)}
.nav-item.active {background:var(--active); border-color:var(--border); color:var(--primary); font-weight:600}
.icon {width:22px; flex:0 0 22px; text-align:center; font-size:16px}
.sidebar.collapsed .nav-item {justify-content:center; padding:10px 4px}
.collapse {flex-shrink:0; border:0; border-top:1px solid var(--border); padding:13px; background:transparent; color:var(--muted); cursor:pointer}
.collapse:hover {background:var(--hover); color:var(--primary)}
.main {flex:1; min-width:0; display:flex; flex-direction:column}
.topbar {height:54px; flex-shrink:0; display:flex; align-items:center; gap:9px; padding:0 16px; background:var(--panel); border-bottom:1px solid var(--border)}
.spacer {flex:1}
.sidebar-toggle {width:34px; height:32px; flex-shrink:0; border:1px solid var(--border); border-radius:6px; background:var(--surface); color:var(--text); display:inline-flex; align-items:center; justify-content:center; cursor:pointer}
.sidebar-toggle:hover, .control:hover {border-color:var(--primary); color:var(--primary)}
.control {border:1px solid var(--border); background:var(--surface); color:var(--text); border-radius:6px; padding:6px 9px; font-size:12px; cursor:pointer}
.operator {font-size:12px; font-weight:600; display:flex; flex-direction:column; align-items:flex-end}
.operator small {font-size:10px; color:var(--muted); font-weight:400}
.top-menu,.tabs {display:flex; gap:6px; padding:7px 10px; background:var(--panel); border-bottom:1px solid var(--border); overflow:auto; scrollbar-width:thin}
.top-menu button,.tabs button {border:1px solid var(--border); background:var(--surface); color:var(--secondary); border-radius:7px; padding:7px 12px; white-space:nowrap; cursor:pointer}
.top-menu button:hover,.tabs button:hover {background:var(--hover); color:var(--text)}
.top-menu button.active,.tabs button.active {background:var(--active); border-color:var(--primary); color:var(--primary); font-weight:600}
.tabs i {margin-left:7px; font-style:normal; color:var(--muted)}
.tabs i:hover {color:var(--primary)}
.crumb {padding:9px 17px; font-size:12px; color:var(--muted); background:var(--bg); border-bottom:1px solid var(--border)}
.crumb b {padding:0 7px; color:var(--muted)}
.page {flex:1; min-width:0; overflow:auto}
.layout-top .sidebar {display:none}
.layout-mix .sidebar:not(.collapsed) {width:180px; flex-basis:180px}
.layout-column .sidebar:not(.collapsed) {width:196px; flex-basis:196px}
.sidebar-mask {display:none}
@media(max-width:800px) {
  .sidebar {position:fixed; inset:0 auto 0 0; z-index:1000; visibility:hidden; transform:translateX(-100%); width:min(218px,80vw)!important; transition:transform .2s, visibility .2s; box-shadow:0 10px 28px #0004}
  .sidebar.mobile-open {visibility:visible; transform:translateX(0)}
  .sidebar-mask {display:block; position:fixed; inset:0; z-index:999; background:#0008; border:0}
  .topbar {padding:0 10px; gap:6px}
  .control {padding:5px 7px}
  .operator {display:none}
}
</style>
