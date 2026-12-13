<template>
  <div class="pb-20 md:pb-6">
    <header class="hidden md:flex border-b border-border-primary px-6 py-3 items-center justify-between sticky top-0 z-40" style="background-color: #16181F">
      <span class="font-semibold">HustleXAU · 资金流向</span>
      <div class="flex items-center gap-4">
        <span class="text-sm text-text-secondary">{{ auth.user?.username || '--' }}</span>
        <button @click="$router.push('/')" class="text-sm text-text-tertiary hover:text-text-primary">返回总览</button>
      </div>
    </header>
    <div class="md:hidden bg-dark-100 border-b border-border-primary px-4 py-3 flex items-center justify-between">
      <span class="font-semibold text-sm flex-shrink-0">资金流向</span>
      <span class="text-xs text-text-secondary truncate">{{ auth.user?.username || '--' }}</span>
    </div>

    <div v-if="maintenanceActive" class="px-4 py-16 md:px-6 md:py-24 max-w-5xl mx-auto text-center">
      <div class="text-6xl mb-4">🛠</div>
      <div class="text-xl font-semibold mb-2">系统维护中</div>
      <div class="text-sm text-text-tertiary">{{ maintenanceReason || '资金数据暂不可用' }}</div>
      <div v-if="maintenanceResume" class="text-sm text-text-tertiary mt-1">预计 {{ new Date(maintenanceResume).toLocaleString('zh-CN', { hour12: false }) }} 恢复</div>
    </div>

    <div v-else-if="!permAllowed" class="px-4 py-16 md:px-6 md:py-24 max-w-5xl mx-auto text-center">
      <div class="text-6xl mb-4">🔒</div>
      <div class="text-xl font-semibold mb-2">查看资金权限未开启</div>
      <div class="text-sm text-text-tertiary">请联系管理员在用户管理中为您开启「查看资金」权限。</div>
    </div>

    <div v-else class="px-4 py-4 md:px-6 md:py-6 max-w-5xl mx-auto">
      <div class="bg-dark-100 rounded-2xl border border-border-primary p-3 md:p-4">
        <div class="flex flex-wrap items-center justify-between gap-2 mb-3">
          <span class="text-sm font-bold">资金流向</span>
          <div class="flex items-center gap-1.5 flex-shrink-0">
            <select v-if="viewOptions.length > 1" v-model="activeView"
              class="bg-dark-200 border border-border-primary rounded text-xs px-2 py-1 max-w-[40vw]">
              <option v-for="o in viewOptions" :key="o.val" :value="o.val">{{ o.label }}</option>
            </select>
            <select v-model.number="fundFlowDays" @change="loadFundFlow"
              class="bg-dark-200 border border-border-primary rounded text-xs px-2 py-1">
              <option :value="7">7 天</option>
              <option :value="30">30 天</option>
              <option :value="90">90 天</option>
            </select>
            <button @click="loadFundFlow" :disabled="fundFlowLoading"
              class="text-xs px-2 py-1 bg-dark-200 border border-border-primary rounded hover:border-primary disabled:opacity-40 whitespace-nowrap">
              {{ fundFlowLoading ? '刷新中' : '🔄 刷新' }}
            </button>
          </div>
        </div>
        <div v-if="fundFlowLoading" class="py-8 flex flex-col items-center justify-center text-text-tertiary text-sm gap-2">
          <span>加载中 {{ ffPct }}%</span>
          <div class="w-40 h-1.5 rounded-full bg-dark-200 overflow-hidden"><div class="h-full bg-primary/70 transition-all duration-200" :style="{ width: ffPct + '%' }"></div></div>
        </div>
        <div v-else-if="fetchFailed" class="py-8 text-center text-text-tertiary text-sm">资金流水暂不可用，请刷新重试</div>
        <div v-else-if="!fundFlows.length && !fundFlowErrors" class="py-8 text-center text-text-tertiary text-sm">近 {{ fundFlowDays }} 天无划转 / 充值 / 提现记录</div>
        <div v-else>
          <div class="hidden md:block max-h-[70vh] overflow-y-auto">
            <table class="w-full text-xs">
              <thead class="text-text-tertiary">
                <tr class="text-left border-b border-border-primary">
                  <th class="py-2 pr-2">时间</th>
                  <th class="py-2 pr-2">平台</th>
                  <th class="py-2 pr-2">账户</th>
                  <th class="py-2 pr-2">类型</th>
                  <th class="py-2 pr-2 text-right">金额</th>
                  <th class="py-2 text-right">币种</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="(f, i) in fundFlows" :key="i" class="border-b border-border-secondary hover:bg-dark-50">
                  <td class="py-1.5 pr-2 text-text-tertiary whitespace-nowrap">{{ fmtFlowTime(f.timestamp) }}</td>
                  <td class="py-1.5 pr-2 text-text-secondary">{{ f.platform }}</td>
                  <td class="py-1.5 pr-2 text-text-primary truncate max-w-[200px]">{{ f.account_name }}</td>
                  <td class="py-1.5 pr-2">
                    <span class="px-1 py-0.5 rounded text-[10px]"
                      :class="f.direction === 'in' ? 'bg-[#0ecb81]/20 text-[#0ecb81]' : 'bg-[#f6465d]/20 text-[#f6465d]'">
                      {{ flowTypeLabel(f.type) }}
                    </span>
                  </td>
                  <td class="py-1.5 pr-2 text-right font-mono"
                    :class="f.direction === 'in' ? 'text-[#0ecb81]' : 'text-[#f6465d]'">
                    {{ f.direction === 'in' ? '+' : '' }}{{ parseFloat(f.amount).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) }}
                  </td>
                  <td class="py-1.5 text-right text-text-tertiary">{{ f.asset }}</td>
                </tr>
              </tbody>
            </table>
          </div>

          <div class="md:hidden max-h-[80vh] overflow-y-auto space-y-2">
            <div v-for="(f, i) in fundFlows" :key="i"
              class="bg-dark-200 rounded-lg p-2.5 border border-border-secondary">
              <div class="flex items-center justify-between mb-1">
                <div class="flex items-center gap-1.5 min-w-0 flex-1">
                  <span class="px-1.5 py-0.5 rounded text-[10px] flex-shrink-0"
                    :class="f.direction === 'in' ? 'bg-[#0ecb81]/20 text-[#0ecb81]' : 'bg-[#f6465d]/20 text-[#f6465d]'">
                    {{ flowTypeLabel(f.type) }}
                  </span>
                  <span class="text-[10px] text-text-tertiary flex-shrink-0">{{ f.platform }}</span>
                </div>
                <span class="font-mono text-sm font-semibold flex-shrink-0 ml-2"
                  :class="f.direction === 'in' ? 'text-[#0ecb81]' : 'text-[#f6465d]'">
                  {{ f.direction === 'in' ? '+' : '' }}{{ parseFloat(f.amount).toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) }}
                  <span class="text-[10px] text-text-tertiary font-normal">{{ f.asset }}</span>
                </span>
              </div>
              <div class="flex items-center justify-between text-[10px]">
                <span class="text-text-secondary truncate pr-2 min-w-0 flex-1">{{ f.account_name }}</span>
                <span class="text-text-tertiary whitespace-nowrap flex-shrink-0">{{ fmtFlowTime(f.timestamp) }}</span>
              </div>
            </div>
          </div>
        </div>
        <div v-if="fundFlowErrors" class="mt-2 text-[10px] text-[#f0b90b]">查询提示：{{ fundFlowErrors }}</div>
        <div v-if="flowFreshness" class="mt-1 text-[10px] text-text-tertiary">{{ flowFreshness }}</div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, watch, onMounted, onUnmounted } from 'vue'
import { useMaintenance } from '@/composables/useMaintenance.js'
import { useAuthStore } from '@/stores/auth.js'
import api from '@/services/api.js'
import { fetchFundFlow, freshnessLabel } from '@/utils/pnlUtils.js'
import dayjs from 'dayjs'

const { maintenanceActive, maintenanceReason, maintenanceResume } = useMaintenance()
const auth = useAuthStore()

const permAllowed = ref(true)
const fundFlows = ref([])
const fundFlowLoading = ref(false)
const fundFlowDays = ref(30)
const fundFlowErrors = ref('')
const fetchFailed = ref(false)
const flowFreshness = ref('')
let loadSeq = 0
let viewSeq = 0
let pageActive = false

// 进度条(20260621): 资金流向取数无真实进度回调, 用基于经验耗时(合并视图打多账号桥~20s,
// 单账号~8s)的模拟进度: 平滑爬到90%, 数据返回跳100%淡出。
const ffPct = ref(0)
let _ffTimer = null
function startFfProgress() {
  clearInterval(_ffTimer); ffPct.value = 1
  const expect = (viewOptions.value.length > 1 && activeView.value === 'merged') ? 20000 : 8000
  const t0 = Date.now()
  _ffTimer = setInterval(() => {
    const p = 90 * (1 - Math.exp(-(Date.now() - t0) / (expect * 0.55)))
    ffPct.value = Math.min(90, Math.round(p))
  }, 200)
}
function doneFfProgress() { clearInterval(_ffTimer); ffPct.value = 100; setTimeout(() => { if (!fundFlowLoading.value) ffPct.value = 0 }, 400) }

// 收益关联(20260621): 资金流向同收益页, 加视图下拉(合并全部/各用户)
const activeView = ref('merged')
const viewOptions = ref([])
// 切账号下拉即重拉(用 watch 比 select @change 可靠, 个别端 @change 不触发)
watch(activeView, () => { loadFundFlow() })
async function loadViewOptions() {
  const seq = ++viewSeq
  const token = auth.token
  try {
    const r = await api.get('/api/v1/pnl/link-options')
    if (!pageActive || seq !== viewSeq || token !== auth.token) return
    const linked = r.data?.linked || []
    if (linked.length === 0) { viewOptions.value = []; return }
    const self = r.data?.self
    viewOptions.value = [
      { label: '合并全部数据', val: 'merged' },
      ...(self ? [{ label: self.username + '(本人)', val: self.user_id }] : []),
      ...linked.map(u => ({ label: u.username, val: u.user_id })),
    ]
  } catch (e) { if (pageActive && seq === viewSeq && token === auth.token) viewOptions.value = [] }
}

async function loadFundFlow() {
  const seq = ++loadSeq
  const scope = JSON.stringify([auth.token, activeView.value, fundFlowDays.value])
  const isCurrent = () => pageActive && seq === loadSeq && scope === JSON.stringify([auth.token, activeView.value, fundFlowDays.value])
  fundFlowLoading.value = true
  fetchFailed.value = false
  flowFreshness.value = ''
  fundFlowErrors.value = ''
  fundFlows.value = []      // 清旧, 切账号/范围重拉时立即让位给进度条(不滞留上批记录)
  startFfProgress()
  try {
    const r = await fetchFundFlow(fundFlowDays.value, activeView.value)
    if (!isCurrent()) return
    fundFlows.value = r?.flows || []
    const errs = r?.errors || {}
    const errKeys = Object.keys(errs)
    fundFlowErrors.value = errKeys.length ? errKeys.map(k => errs[k]).join('; ') : ''
    const partial = r?.data_complete === false || r?.complete === false
    fetchFailed.value = partial && (!r?.as_of || !fundFlows.value.length)
    if (partial && r?.as_of) fundFlowErrors.value = [fundFlowErrors.value, '仅显示已核实历史流水，最新数据尚未同步'].filter(Boolean).join('；')
    flowFreshness.value = freshnessLabel(r)
    permAllowed.value = true
  } catch (e) {
    if (!isCurrent()) return
    fundFlows.value = []
    // Any non-2xx on this endpoint means we can't view → hide the module entirely.
    // Only "部分账户查询异常" (inline errors) ever fires from a successful 2xx response
    // that carries a per-account errors dict.
    const st = e.response?.status
    if (st === 401 || st === 403) {
      permAllowed.value = false
      fundFlowErrors.value = ''
    } else {
      fetchFailed.value = true
      fundFlowErrors.value = (e.response?.data?.detail || e.message || '').toString()
    }
  } finally {
    if (isCurrent()) { fundFlowLoading.value = false; doneFfProgress() }
  }
}

function flowTypeLabel(t) {
  const map = {
    transfer: '划转', transfer_in: '转入', transfer_out: '转出',
    internal_transfer: '内部划转', internal_deposit: '内部转入', internal_withdraw: '内部转出',
    deposit: '充值', withdraw: '提现', withdrawal: '提现',
    welcome_bonus: '赠金', bonus: '赠金', bonus_recollect: '赠金回收',
  }
  return map[t] || t
}
function fmtFlowTime(ts) {
  if (!ts) return '--'
  return dayjs(ts).format('MM-DD HH:mm')
}

onUnmounted(() => { pageActive = false; ++loadSeq; ++viewSeq; clearInterval(_ffTimer) })
onMounted(() => {
  pageActive = true
  loadViewOptions()   // 加载视图下拉(有关联用户才显示)
  loadFundFlow()
})
watch(() => auth.token, () => {
  ++loadSeq; ++viewSeq
  fundFlows.value = []; viewOptions.value = []
  if (!auth.token || !pageActive) return
  loadViewOptions()
  if (activeView.value !== 'merged') activeView.value = 'merged'
  else loadFundFlow()
})
</script>
