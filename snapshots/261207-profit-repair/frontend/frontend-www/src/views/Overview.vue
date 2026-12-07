<template>
  <div class="pb-20 md:pb-6">
    <!-- Header -->
    <header class="hidden md:flex bg-dark-100 border-b border-border-primary px-6 py-3 items-center justify-between sticky top-0 z-40">
      <div class="flex items-center gap-3">
        <img src="/logo.png" alt="HustleXAU" class="w-8 h-8 object-contain" />
        <span class="font-semibold">HustleXAU · 我的收益</span>
      </div>
      <div class="flex items-center gap-4">
        <span class="text-sm text-text-secondary">{{ auth.user?.username }}</span>
        <select v-if="viewOptions.length > 1" v-model="activeView"
          class="text-sm bg-dark-200 border border-border-primary rounded px-2 py-1">
          <option v-for="o in viewOptions" :key="o.val" :value="o.val">{{ o.label }}</option>
        </select>
        <div class="w-2 h-2 rounded-full animate-pulse" :class="wsConnected ? 'bg-green-500' : 'bg-red-500'"></div>
        <span class="text-xs text-text-tertiary">{{ lastUpdate }}</span>
        <button @click="doLogout" class="text-sm text-text-tertiary hover:text-danger transition-colors">退出</button>
      </div>
    </header>
    <div class="md:hidden bg-dark-100 border-b border-border-primary px-4 py-3 flex items-center justify-between">
      <div class="flex items-center gap-2 min-w-0">
        <span class="font-semibold text-sm flex-shrink-0">我的收益</span>
        <span class="text-xs text-text-secondary truncate">{{ auth.user?.username || '--' }}</span>
        <select v-if="viewOptions.length > 1" v-model="activeView"
          class="text-xs bg-dark-200 border border-border-primary rounded px-1.5 py-0.5 flex-shrink-0 max-w-[40vw]">
          <option v-for="o in viewOptions" :key="o.val" :value="o.val">{{ o.label }}</option>
        </select>
      </div>
      <div class="flex items-center gap-2 flex-shrink-0">
        <div class="w-2 h-2 rounded-full animate-pulse" :class="wsConnected ? 'bg-green-500' : 'bg-red-500'"></div>
        <span class="text-xs text-text-tertiary">{{ lastUpdate }}</span>
      </div>
    </div>

    <div v-if="maintenanceActive" class="px-4 py-16 md:px-6 md:py-24 max-w-3xl mx-auto text-center"><div class="text-6xl mb-4">🛠</div><div class="text-xl font-semibold mb-2">系统维护中</div><div class="text-sm text-text-tertiary">{{ maintenanceReason || '统计数据暂不可用' }}</div><div v-if="maintenanceResume" class="text-sm text-text-tertiary mt-1">预计 {{ new Date(maintenanceResume).toLocaleString('zh-CN', { hour12: false }) }} 恢复</div></div><div v-show="!maintenanceActive" class="px-4 py-4 md:px-6 md:py-6 max-w-3xl mx-auto space-y-5">

      <div v-if="trendAccountScope === 'active' && !loading" class="px-3 py-2 text-xs border border-primary/30 bg-primary/10 text-primary rounded-lg">
        当前启用账户收益（不含停用历史账户）；今日、本周、本月及趋势按此口径，累计收益仍为全部历史账户。
        <button @click="retryFullHistory" class="ml-2 text-primary underline">查询全部历史账户</button>
      </div>
      <!-- 核心四宫格: 今日 / 本周 / 本月 / 累计 -->
      <div class="grid grid-cols-2 gap-3">
        <div class="bg-dark-100 rounded-2xl border border-border-primary p-4 min-w-0">
          <div class="text-xs text-text-tertiary mb-1">今日收益</div>
          <div v-if="trendAccountScope === 'active'" class="text-[10px] text-primary mb-1">仅当前启用账户</div>
          <template v-if="loading">
            <div class="text-base font-mono text-text-tertiary leading-tight">计算中 {{ trendPct }}%</div>
            <div class="h-1 mt-2 rounded-full bg-dark-200 overflow-hidden"><div class="h-full bg-primary/70 transition-all duration-200" :style="{ width: trendPct + '%' }"></div></div>
          </template>
          <template v-else-if="todayPnl == null">
            <div class="text-base font-semibold text-text-tertiary">暂不可用</div>
            <div class="text-[10px] text-text-tertiary mt-1">收益数据待确认</div>
          </template>
          <template v-else>
            <div class="font-bold font-mono leading-tight whitespace-nowrap" :class="[pnlColor(todayPnl), fitFont(todayPnl)]">{{ fmtPnl(todayPnl) }}</div>
            <div class="text-[10px] text-text-tertiary mt-1">{{ trendVerifiedCutoff || 'USDT' }}</div>
          </template>
        </div>
        <div class="bg-dark-100 rounded-2xl border border-border-primary p-4 min-w-0">
          <div class="text-xs text-text-tertiary mb-1">本周收益</div>
          <div v-if="trendAccountScope === 'active'" class="text-[10px] text-primary mb-1">仅当前启用账户</div>
          <template v-if="loading">
            <div class="text-base font-mono text-text-tertiary leading-tight">计算中 {{ trendPct }}%</div>
            <div class="h-1 mt-2 rounded-full bg-dark-200 overflow-hidden"><div class="h-full bg-primary/70 transition-all duration-200" :style="{ width: trendPct + '%' }"></div></div>
          </template>
          <template v-else-if="thisWeekPnl == null">
            <div class="text-base font-semibold text-text-tertiary">暂不可用</div>
            <div class="text-[10px] text-text-tertiary mt-1">本周一至今</div>
          </template>
          <template v-else>
            <div class="font-bold font-mono leading-tight whitespace-nowrap" :class="[pnlColor(thisWeekPnl), fitFont(thisWeekPnl)]">{{ fmtPnl(thisWeekPnl) }}</div>
            <div class="text-[10px] text-text-tertiary mt-1">{{ trendVerifiedCutoff || '本周一至今' }}</div>
          </template>
        </div>
        <div class="bg-dark-100 rounded-2xl border border-border-primary p-4 min-w-0">
          <div class="text-xs text-text-tertiary mb-1">本月收益</div>
          <div v-if="trendAccountScope === 'active'" class="text-[10px] text-primary mb-1">仅当前启用账户</div>
          <template v-if="loading">
            <div class="text-base font-mono text-text-tertiary leading-tight">计算中 {{ trendPct }}%</div>
            <div class="h-1 mt-2 rounded-full bg-dark-200 overflow-hidden"><div class="h-full bg-primary/70 transition-all duration-200" :style="{ width: trendPct + '%' }"></div></div>
          </template>
          <template v-else-if="thisMonthPnl == null">
            <div class="text-base font-semibold text-text-tertiary">暂不可用</div>
            <div class="text-[10px] text-text-tertiary mt-1">本月1日至今</div>
          </template>
          <template v-else>
            <div class="font-bold font-mono leading-tight whitespace-nowrap" :class="[pnlColor(thisMonthPnl), fitFont(thisMonthPnl)]">{{ fmtPnl(thisMonthPnl) }}</div>
            <div class="text-[10px] text-text-tertiary mt-1">{{ trendVerifiedCutoff || '本月1日至今' }}</div>
          </template>
        </div>
        <div class="bg-dark-100 rounded-2xl border border-border-primary p-4 min-w-0">
          <div class="text-xs text-text-tertiary mb-1">累计收益</div>
          <template v-if="cumLoading">
            <div class="text-base font-mono text-text-tertiary leading-tight">计算中 {{ cumPct }}%</div>
            <div class="h-1 mt-2 rounded-full bg-dark-200 overflow-hidden"><div class="h-full bg-primary/70 transition-all duration-200" :style="{ width: cumPct + '%' }"></div></div>
          </template>
          <template v-else-if="cumulativePnl == null">
            <div class="text-base font-semibold text-text-tertiary">暂不可用</div>
            <div class="flex items-center gap-2 text-[10px] text-text-tertiary mt-1">
              <span>累计收益待确认</span>
              <button @click="fetchCumulative" class="text-primary hover:underline">重试</button>
            </div>
          </template>
          <template v-else>
            <div class="font-bold font-mono leading-tight whitespace-nowrap" :class="[pnlColor(cumulativePnl), fitFont(cumulativePnl)]">{{ fmtPnl(cumulativePnl) }}</div>
            <div class="text-[10px] text-text-tertiary mt-1">{{ cumCoveredEnd ? '已核实至 ' + cumCoveredEnd : '开户至今' }}<span v-if="cumInception" class="ml-1 text-text-tertiary/80">({{ cumInception }} 起)</span></div>
            <div v-if="cumFreshness" class="text-[10px] text-text-tertiary mt-1">{{ cumFreshness }}</div>
          </template>
        </div>
      </div>

      <!-- 收益趋势(日/周/月切换, 不发新请求) -->
      <div class="bg-dark-100 rounded-2xl border border-border-primary p-4">
        <div class="flex items-center justify-between mb-3">
          <span class="text-sm font-bold">收益趋势<span v-if="trendAccountScope === 'active'" class="ml-1 text-[10px] text-primary">仅当前启用账户</span></span>
          <div class="flex gap-1">
            <button v-for="g in grans" :key="g.val" @click="activeGran = g.val"
              :class="['px-3 py-1 rounded text-xs border transition-colors',
                activeGran===g.val ? 'bg-primary text-dark-300 border-primary' : 'bg-dark-200 text-text-secondary border-border-primary']">
              {{ g.label }}
            </button>
          </div>
        </div>
        <div class="h-56 md:h-64">
          <Bar v-if="chartData.labels.length" :data="chartData" :options="chartOpts" :key="chartKey" />
          <div v-else class="h-full flex flex-col items-center justify-center text-text-tertiary text-sm gap-2">
            <template v-if="loading">
              <span>加载中 {{ trendPct }}%</span>
              <div class="w-40 h-1.5 rounded-full bg-dark-200 overflow-hidden"><div class="h-full bg-primary/70 transition-all duration-200" :style="{ width: trendPct + '%' }"></div></div>
            </template>
            <template v-else-if="trendError">
              <span>收益数据暂不可用</span>
              <button @click="setRange(activeRange)" class="text-primary hover:underline">重试</button>
            </template>
            <span v-else>暂无数据</span>
          </div>
        </div>
        <!-- 取数范围切换(只影响趋势图与累计的窗口) -->
        <div class="flex items-center justify-end gap-1 mt-3">
          <span class="text-[10px] text-text-tertiary mr-1">范围</span>
          <button v-for="r in ranges" :key="r.val" @click="setRange(r.val)"
            :class="['px-2 py-0.5 rounded text-[11px] border transition-colors',
              activeRange===r.val ? 'bg-primary/10 text-primary border-primary' : 'bg-dark-200 text-text-secondary border-border-primary']">
            {{ r.label }}
          </button>
        </div>
        <div v-if="trendFreshness" class="text-[10px] text-text-tertiary text-right mt-1">{{ trendFreshness }}</div>
      </div>

      <!-- 账户资金(一行弱化) -->
      <div class="bg-dark-100 rounded-2xl border border-border-primary px-4 py-3">
        <div class="flex items-center justify-between mb-2">
          <span class="text-xs font-bold text-text-secondary">账户资金</span>
          <span class="text-[10px]" :class="fundError ? 'text-[#f6465d]' : 'text-text-tertiary'">{{ fundError ? '资金数据暂不可用' : (fundFreshness || 'WS 数据') }}</span>
        </div>
        <div class="grid grid-cols-2 md:grid-cols-3 gap-x-4 gap-y-2 text-sm">
          <div class="flex items-center justify-between gap-1 min-w-0">
            <span class="text-text-tertiary text-xs flex-shrink-0">总资产</span>
            <span class="font-mono font-semibold whitespace-nowrap text-right text-xs">{{ fmtNum(fundTotals.total_assets) }} U</span>
          </div>
          <div class="flex items-center justify-between gap-1 min-w-0">
            <span class="text-text-tertiary text-xs flex-shrink-0">净资产</span>
            <span class="font-mono font-semibold whitespace-nowrap text-right text-xs">{{ fmtNum(fundTotals.net_assets) }} U</span>
          </div>
          <div class="flex items-center justify-between gap-1 min-w-0">
            <span class="text-text-tertiary text-xs flex-shrink-0">浮动盈亏</span>
            <span class="font-mono font-semibold whitespace-nowrap text-right text-xs" :class="pnlColor(fundTotals.unrealized_pnl)">{{ fmtPnl(fundTotals.unrealized_pnl) }} U</span>
          </div>
        </div>
      </div>

      <p class="text-[10px] text-text-tertiary text-center leading-relaxed">
        收益 = 主账号已实现盈亏 + 对冲账号已实现盈亏 + 资金费 − 手续费(已剔除平台间划转/出入金)。
      </p>
    </div>
  </div>
</template>

<script setup>
import { useMaintenance } from '@/composables/useMaintenance.js'
const { maintenanceActive, maintenanceReason, maintenanceResume } = useMaintenance()
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { Bar } from 'vue-chartjs'
import { Chart as ChartJS, CategoryScale, LinearScale, BarElement, Tooltip } from 'chart.js'
import ChartDataLabels from 'chartjs-plugin-datalabels'
import { useAuthStore } from '@/stores/auth.js'
import { useWsStream } from '@/stores/wsStream.js'
import { fetchDailyPnl, aggregateWeekly, aggregateMonthly, fmtPnl, fmtNum, pnlColor, clearPnlCache, freshnessLabel } from '@/utils/pnlUtils.js'
import api from '@/services/api.js'
import dayjs from 'dayjs'
import utc from 'dayjs/plugin/utc'
import timezone from 'dayjs/plugin/timezone'
dayjs.extend(utc)
dayjs.extend(timezone)

ChartJS.register(CategoryScale, LinearScale, BarElement, Tooltip, ChartDataLabels)

const router = useRouter()
const auth = useAuthStore()
const pushStream = useWsStream()
const wsConnected = computed(() => pushStream.connected)

const loading = ref(true)
const lastUpdate = ref('--')
const dailyList = ref([])
const trendError = ref(false)
const trendFreshness = ref('')
const trendVerifiedCutoff = ref('')
const trendAccountScope = ref('all')
const cumFreshness = ref('')
const fundFreshness = ref('')

// 进度条(20260621): 后端取数(打桥+币安分段)无真实进度回调, 用【基于经验耗时的模拟进度】——
// 平滑推进到90%封顶, 数据返回时跳100%再淡出。避免布尔loading的"不知还要多久"焦虑。
// merged视图慢(~35s)给长曲线, 单视图/资金快给短曲线。startProgress 返回 stop 函数。
const trendPct = ref(0)
const cumPct = ref(0)
let _trendTimer = null, _cumTimer = null
function _animate(setter, expectMs) {
  let p = 0; const t0 = Date.now()
  const tick = () => {
    const elapsed = Date.now() - t0
    // 指数逼近90%: 经验耗时内走到~85%, 之后极缓慢爬向90%(永不到100, 完成时才跳)
    p = 90 * (1 - Math.exp(-elapsed / (expectMs * 0.55)))
    setter(Math.min(90, Math.round(p)))
  }
  tick()
  return setInterval(tick, 200)
}
function startTrendProgress(ms) { clearInterval(_trendTimer); trendPct.value = 1; _trendTimer = _animate(v => trendPct.value = v, ms) }
function doneTrendProgress() { clearInterval(_trendTimer); trendPct.value = 100; setTimeout(() => { if (!loading.value) trendPct.value = 0 }, 400) }
function startCumProgress(ms) { clearInterval(_cumTimer); cumPct.value = 1; _cumTimer = _animate(v => cumPct.value = v, ms) }
function doneCumProgress() { clearInterval(_cumTimer); cumPct.value = 100; setTimeout(() => { if (!cumLoading.value) cumPct.value = 0 }, 400) }
// 预期耗时: 合并视图(有关联且非单用户)慢, 否则快
function expectMs() { return (viewOptions.value.length > 1 && activeView.value === 'merged') ? 32000 : 14000 }

const emptyFund = () => ({ total_assets: null, available: null, net_assets: null, unrealized_pnl: null })
const fundTotals = ref(emptyFund())
const fundError = ref(false)
let lastFundPush = 0
const activeRange = ref('30d')
const activeGran = ref('day')   // day | week | month
const chartKey = ref(0)
let _trendSeq = 0   // setRange 请求序号: 并发(切view+切范围)时只采用最新一次结果, 防旧请求覆盖
let _cumSeq = 0
let _fundSeq = 0
let _viewOptionsSeq = 0
let _mountedReady = false
let fundPollTimer = null

// 收益视图(20260620): merged=合并全部关联用户; <user_id>=只看某个用户
const activeView = ref('merged')
const viewOptions = ref([])  // [{label,val}], 仅当有关联用户时长度>1
const viewOptionsReady = ref(false)
const authScope = () => auth.token || null
const requestScope = () => JSON.stringify([authScope(), activeView.value])
async function loadViewOptions() {
  const seq = ++_viewOptionsSeq
  const user = authScope()
  try {
    const r = await api.get('/api/v1/pnl/link-options')
    if (seq !== _viewOptionsSeq || user !== authScope() || !_mountedReady) return
    const linked = r.data?.linked || []
    viewOptionsReady.value = true
    if (linked.length === 0) { viewOptions.value = []; return }  // 无关联→不显示下拉
    const self = r.data?.self
    viewOptions.value = [
      { label: '合并全部数据', val: 'merged' },
      ...(self ? [{ label: self.username + '(本人)', val: self.user_id }] : []),
      ...linked.map(u => ({ label: u.username, val: u.user_id })),
    ]
  } catch (e) { if (seq === _viewOptionsSeq && user === authScope() && _mountedReady) { viewOptions.value = []; viewOptionsReady.value = false } }
}
async function onViewChange() {
  // 切换视图: 清缓存 + 立即清旧值并置 loading(让四宫格/累计显示"计算中"而非滞留上个view的旧数),
  // 三者独立刷新(收益四宫格/累计/资金)。
  clearPnlCache()
  loading.value = true; cumLoading.value = true
  dailyList.value = []          // 清旧, 四宫格立即变"计算中"
  cumulativePnl.value = null
  cumInception.value = ''
  fundTotals.value = emptyFund()
  fundError.value = false
  lastFundPush = 0
  trendFreshness.value = ''; trendVerifiedCutoff.value = ''; cumFreshness.value = ''; fundFreshness.value = ''
  setRange(activeRange.value)   // 内部置 loading
  fetchCumulative()             // 内部置 cumLoading
  fetchFund()                   // 资金也随 view 切换刷新(20260621)
}
// 兜底: watch activeView 变化也触发刷新(防 select @change 在个别端不触发)
watch(activeView, () => { if (_mountedReady && authScope()) onViewChange() })

const ranges = [
  { label: '30天', val: '30d' }, { label: '90天', val: '90d' },
  { label: '半年', val: '180d' }, { label: '全部', val: '365d' },
]
const grans = [
  { label: '日', val: 'day' }, { label: '周', val: 'week' }, { label: '月', val: 'month' },
]
const rangeLabel = computed(() => (ranges.find(r => r.val === activeRange.value) || {}).label || '')

// ── 四个核心数字: 今日/本周/本月由 dailyList 现算; 累计独立从 /pnl/cumulative 取 ──
const todayPnl = computed(() => {
  const today = dayjs().tz('Asia/Shanghai').format('YYYY-MM-DD')
  const d = dailyList.value.find(x => x.date === today)
  return !trendError.value && d ? d.net_pnl : null
})
const thisWeekPnl = computed(() => {
  const d = dayjs().tz('Asia/Shanghai')
  const ws = d.subtract((d.day() + 6) % 7, 'day').format('YYYY-MM-DD')  // 本周一
  const rows = dailyList.value.filter(x => x.date >= ws && x.date <= d.format('YYYY-MM-DD'))
  return !trendError.value && rows.length === ((d.day() + 6) % 7) + 1 ? rows.reduce((s, x) => s + x.net_pnl, 0) : null
})
const thisMonthPnl = computed(() => {
  const ms = dayjs().tz('Asia/Shanghai').format('YYYY-MM') + '-01'
  const today = dayjs().tz('Asia/Shanghai').format('YYYY-MM-DD')
  const rows = dailyList.value.filter(x => x.date >= ms && x.date <= today)
  return !trendError.value && rows.length === Number(today.slice(-2)) ? rows.reduce((s, x) => s + x.net_pnl, 0) : null
})
// 累计收益: 改为固定"开户至今"(后端 /pnl/cumulative, inception起算), 独立于上方范围,
// 不再随30天滚动窗/日期跳变。cumulativePnl 不再从 dailyList 求和。
const cumulativePnl = ref(null)
const cumInception = ref('')
const cumCoveredEnd = ref('')
const cumLoading = ref(false)
function verifiedCutoffLabel(data) {
  if (data?.stale !== true || !data?.as_of || !data?.covered_end_date ||
      !['verified_persisted_ledger', 'per_share_replay'].includes(data?.data_source)) return ''
  const dt = dayjs(data.as_of).tz('Asia/Shanghai')
  return dt.isValid() ? `已核实至 ${dt.format('MM-DD HH:mm:ss')}（北京时间，可能延迟）` : ''
}
async function fetchCumulative() {
  const seq = ++_cumSeq
  const scope = requestScope()
  const view = activeView.value
  cumLoading.value = true
  cumulativePnl.value = null
  cumInception.value = ''
  cumCoveredEnd.value = ''
  cumFreshness.value = ''
  startCumProgress(expectMs())
  try {
    const r = await api.get('/api/v1/pnl/cumulative', { params: { platform: 'all', view } })
    if (seq !== _cumSeq || scope !== requestScope() || !_mountedReady) return
    const data = r.data
    const raw = data?.cumulative_pnl
    const verifiedWindow = data?.stale === true && data?.covered_end_date && data?.as_of && ['verified_persisted_ledger', 'per_share_replay'].includes(data?.data_source)
    if (((data?.data_complete === false || data?.complete === false) && !verifiedWindow) || raw == null || raw === '' ||
        !Number.isFinite(Number(raw)) || !data?.inception_date) return
    cumulativePnl.value = Number(raw)
    cumInception.value = data.inception_date
    cumCoveredEnd.value = data?.data_complete === false ? data.covered_end_date : ''
    cumFreshness.value = verifiedCutoffLabel(data) || freshnessLabel(data)
  } catch (e) {
    if (seq === _cumSeq && scope === requestScope() && _mountedReady) console.error('cumulative fetch error:', e)
  } finally {
    if (seq === _cumSeq && scope === requestScope() && _mountedReady) { cumLoading.value = false; doneCumProgress() }
  }
}

// 数字自适应字号(完整显示不截断): 按格式化后字符串长度选 Tailwind 字号档, 字号下探更小,
// 保证半屏卡片宽度内最长金额也能整行放下(无 overflow-hidden, 永不出现 "..." 截断)。
// 参考: 半屏卡片(grid-cols-2, p-4)内容宽约 130-150px。
function fitFont(v) {
  const len = String(fmtPnl(v)).length
  if (len <= 7) return 'text-2xl'      // +137.16
  if (len <= 9) return 'text-xl'       // +1,622.36
  if (len <= 11) return 'text-base'    // +9,209.10 / +12,345.67
  if (len <= 13) return 'text-sm'      // +123,456.78
  return 'text-xs'                      // 更长极端值, 仍完整显示
}

// ── 趋势图: 日/周/月 三种粒度, 纯前端切换, 不发请求 ──
const chartData = computed(() => {
  const list = dailyList.value
  if (!list.length) return { labels: [], datasets: [] }
  let rows
  if (activeGran.value === 'week') {
    rows = aggregateWeekly(list).map(w => ({ label: w.week.substring(5), v: w.net_pnl }))
  } else if (activeGran.value === 'month') {
    rows = aggregateMonthly(list).map(m => ({ label: m.month, v: m.net_pnl }))
  } else {
    rows = list.map(d => ({ label: d.date.substring(5), v: d.net_pnl }))
  }
  return {
    labels: rows.map(r => r.label),
    datasets: [{
      label: '收益',
      data: rows.map(r => parseFloat(r.v.toFixed(2))),
      backgroundColor: rows.map(r => r.v >= 0 ? 'rgba(14,203,129,0.75)' : 'rgba(246,70,93,0.75)'),
      borderRadius: 3,
      maxBarThickness: 28,
    }]
  }
})

const chartOpts = computed(() => {
  const data = (chartData.value.datasets[0] && chartData.value.datasets[0].data) || []
  const n = data.length
  // 标注(20260621修): 去掉"隔根标"密度过滤——它按序号跳柱, 恰好把大跌负柱(在被跳序号上)
  // 全跳过, 只剩零轴附近小柱有数字, 造成"红字没落到负柱底"的假象。改为【每柱都标】: 正柱标
  // 柱顶上方、负柱标柱底下方(anchor=end+align正top/负bottom)。正负标签天然分居上下半区不互撞;
  // 同符号相邻靠小字号(7-9px)+offset错开。大跌柱的数字即落在其深底处。
  return {
    responsive: true, maintainAspectRatio: false, animation: false,
    layout: { padding: { top: 20, bottom: 20 } },
    plugins: {
      legend: { display: false },
      tooltip: { backgroundColor: 'rgba(0,0,0,0.85)' },
      datalabels: {
        display: true,                  // 每根柱都标(含大跌负柱)
        // 根因修(20260621): chartjs-datalabels 的 anchor 按"元素边界高低"定义, 非数据值!
        // anchor:'end'=最高边界→负柱是【柱顶(零轴侧)】(之前红字一直贴零轴的真因);
        // anchor:'start'=最低边界→负柱才是【柱底尖端】。故: 正柱 anchor=end(柱顶)+align=top;
        // 负柱 anchor=start(柱底)+align=bottom → 数字落到大跌柱深底外侧。
        anchor: (c) => (c.dataset.data[c.dataIndex] >= 0 ? 'end' : 'start'),
        align: (c) => (c.dataset.data[c.dataIndex] >= 0 ? 'top' : 'bottom'),
        rotation: 0,                    // 横排
        offset: 3,
        clamp: false,
        color: (c) => (c.dataset.data[c.dataIndex] >= 0 ? '#0ecb81' : '#f6465d'),
        font: { size: n > 30 ? 7 : (n > 16 ? 8 : 9), weight: '600' },
        formatter: (v) => {
          const a = Math.abs(v)
          if (a < 0.005) return ''                            // 0 不标
          if (a >= 1000) return (v / 1000).toFixed(1) + 'k'   // 紧凑: 9209→9.2k
          return v.toFixed(0)
        },
      },
    },
    scales: {
      x: { grid: { display: false }, ticks: { color: '#666', maxTicksLimit: 8, font: { size: 10 } } },
      y: { grid: { color: 'rgba(255,255,255,0.04)' }, ticks: { color: '#666', font: { size: 10 } } }
    }
  }
})

watch(activeGran, () => { chartKey.value++ })

// WS for fund totals
const canUseSelfPush = () => viewOptionsReady.value && !!auth.user && !!auth.subBanner && !auth.isSubAccount &&
  (viewOptions.value.length <= 1 || activeView.value === auth.user?.user_id)
watch(() => pushStream.channels.account_balance, (data) => {
  if (!data || !_mountedReady || !authScope()) return
    // WS 推的是【登录者自己】名下账户的实时余额。只有当前展示口径==登录者自己时才可用:
    // 无关联用户(viewOptions 空, 恒为 merged=自己) 或 显式选了"本人"视图。其余(merged含
    // 关联、或选了别的关联用户)WS 会盖掉按 view 取的 REST 合并资金 → 跳过, 以 fetchFund 为准。
    const _selfOnly = canUseSelfPush()
    if (!_selfOnly) return
    const s = data.summary || {}
    // 修(20260620): WS 推空 summary(total_assets 缺失/0)时不覆盖已有资金值, 防把
    // REST 取到的正确资金(如96504)刷成0。仅当推送含有效总资产时才更新。
    const _ta = Number(s.total_assets || 0)
    if (_ta <= 0) return
    fundTotals.value = {
      total_assets: _ta,
      available: s.available_balance || 0,
      net_assets: s.net_assets || 0,
      unrealized_pnl: s.unrealized_pnl || 0,
    }
    fundError.value = false
    fundFreshness.value = freshnessLabel(data) || '实时推送'
    lastFundPush = Date.now()
    lastUpdate.value = dayjs().format('HH:mm:ss')
})

// One bounded query timer for the currently displayed view. Real-time self
// pushes suppress the query; merged/subaccount views always use the authorized
// snapshot RPC. Hidden tabs never request funds.
function refreshVisibleFund() {
  if (!_mountedReady || !authScope() || document.visibilityState !== 'visible' || maintenanceActive.value) return
  if (canUseSelfPush() && wsConnected.value && Date.now() - lastFundPush < 30000) return
  fetchFund()
}

function retryFullHistory() { clearPnlCache(); setRange(activeRange.value, false) }

async function setRange(val, allowActiveFallback = true) {
  activeRange.value = val
  const days = parseInt(val)
  const start = dayjs().tz('Asia/Shanghai').subtract(days, 'day').format('YYYY-MM-DD')
  const end = dayjs().tz('Asia/Shanghai').format('YYYY-MM-DD')
  const seq = ++_trendSeq          // 本次请求序号
  const scope = requestScope()
  const view = activeView.value
  loading.value = true
  trendError.value = false
  trendFreshness.value = ''
  trendVerifiedCutoff.value = ''
  trendAccountScope.value = 'all'
  dailyList.value = []             // 清旧, 切范围立即显进度条(不滞留上个范围的柱图)
  chartKey.value++
  startTrendProgress(expectMs())
  try {
    let data = null
    let fullError = null
    try { data = await fetchDailyPnl(start, end, view) }
    catch (e) { fullError = e }
    if (seq !== _trendSeq || scope !== requestScope() || !_mountedReady) return
    // If a retired historical leg cannot attest today's coverage, request the
    // *separate*, visibly labelled active-account view once. The all-account
    // query is always attempted first, and the cumulative query is unchanged.
    const hasToday = d => d?.daily_pnl?.some(row => row.date === end)
    const historicalIncomplete = data && !hasToday(data)
    const historicalUnavailable = fullError?.response?.status === 503
    if (allowActiveFallback && !auth.isSubAccount && (historicalIncomplete || historicalUnavailable)) {
      try {
        const activeData = await fetchDailyPnl(start, end, view, 'active')
        if (activeData?.account_scope === 'active' && activeData?.data_source === 'verified_persisted_ledger' &&
            activeData?.covered_end_date === end && hasToday(activeData)) {
          data = activeData
        }
      } catch { /* Keep the original full-ledger result or failure. */ }
    }
    if (seq !== _trendSeq || scope !== requestScope() || !_mountedReady) return
    if (!data) throw fullError || new Error('收益数据暂不可用')
    trendAccountScope.value = data.account_scope === 'active' ? 'active' : 'all'
    dailyList.value = data.daily_pnl || []
    trendVerifiedCutoff.value = verifiedCutoffLabel(data)
    trendFreshness.value = trendVerifiedCutoff.value || freshnessLabel(data)
    chartKey.value++               // 数据回来再remount一次, 确保柱图刷新
  } catch (e) {
    if (seq === _trendSeq && scope === requestScope() && _mountedReady) {
      trendError.value = true
      console.error('PnL fetch error:', e)
    }
  }
  finally {
    if (seq === _trendSeq && scope === requestScope() && _mountedReady) { loading.value = false; doneTrendProgress() }
  }
}

async function fetchFund() {
  const seq = ++_fundSeq
  const scope = requestScope()
  const view = activeView.value
  const sentAt = Date.now()
  try {
    // 资金随视图下拉变(20260621): 带 view, 与收益页下拉一致(merged/单用户)
    const r = await api.get('/api/v1/accounts/dashboard/aggregated', { params: { view } })
    if (seq !== _fundSeq || scope !== requestScope() || !_mountedReady) return
    if (canUseSelfPush() && lastFundPush >= sentAt) return
    const s = r.data?.summary || {}
    if (s.total_assets == null || r.data?.data_complete === false) throw new Error('资金数据暂不可用')
    fundTotals.value = { total_assets: s.total_assets, available: s.available_balance ?? null, net_assets: s.net_assets ?? null, unrealized_pnl: s.unrealized_pnl ?? null }
    fundError.value = false
    fundFreshness.value = freshnessLabel(r.data)
    lastUpdate.value = dayjs().format('HH:mm:ss')
  } catch { if (seq === _fundSeq && scope === requestScope() && _mountedReady) fundError.value = true }
}

function doLogout() { auth.logout(); router.push('/login') }

// 切户/重新登录后自动刷新: pnlUtils 的缓存键只按日期范围(不含user_id), 换用户后60s内会
// 命中上个用户的缓存→显示旧数据。故进入页面先 clearPnlCache 清缓存, 并 watch 当前用户变化
// (username 变即重新拉数), 保证切户后数据立即随当前账号刷新, 无需手动刷新。
watch(authScope, (nu, ou) => {
  if (_mountedReady && nu !== ou) {
    clearPnlCache()
    ++_trendSeq; ++_cumSeq; ++_fundSeq; ++_viewOptionsSeq
    dailyList.value = []; cumulativePnl.value = null; cumInception.value = ''
    viewOptions.value = []
    viewOptionsReady.value = false
    fundTotals.value = emptyFund(); lastFundPush = 0
    if (!nu) { loading.value = false; cumLoading.value = false; return }
    loadViewOptions()
    if (activeView.value !== 'merged') activeView.value = 'merged' // view watcher refreshes once
    else onViewChange()
  }
})

onMounted(() => {
  clearPnlCache()           // 进入页即清, 杜绝跨用户缓存串号
  _mountedReady = true
  pushStream.connect()
  pushStream.subscribe('account_balance')
  loadViewOptions()        // 加载收益视图下拉(有关联用户才显示)
  // 三者独立并发, 互不阻塞(此前 Promise.all 等 daily 33s, 拖累资金/累计"出不来"):
  // 资金 ~0.1s 先出; 累计独立(开户至今); daily(合并视图可达30s+)单独慢, 期间四宫格显"计算中"。
  fetchFund()
  fetchCumulative()
  setRange('30d')
  fundPollTimer = setInterval(refreshVisibleFund, 30000)
  document.addEventListener('visibilitychange', refreshVisibleFund)
})
onUnmounted(() => { _mountedReady = false; ++_trendSeq; ++_cumSeq; ++_fundSeq; ++_viewOptionsSeq; pushStream.unsubscribe('account_balance'); document.removeEventListener('visibilitychange', refreshVisibleFund); clearInterval(fundPollTimer); clearInterval(_trendTimer); clearInterval(_cumTimer) })
</script>
