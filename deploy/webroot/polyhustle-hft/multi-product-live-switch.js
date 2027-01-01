(() => {
  'use strict';
  const ORDER = ['btc5m_a_v2', 'eth5m', 'btc15m_le', 'sol5m', 'xrp5m', 'bnb5m'];
  const PRODUCT_COLORS = { btc5m_a_v2:'#f4b942', eth5m:'#4ec0ff', btc15m_le:'#c084fc', sol5m:'#22d3ee', xrp5m:'#ff5fb1', bnb5m:'#4ade80' };
  function productColor(id) { return PRODUCT_COLORS[String(id || '').toLowerCase()] || '#9aa0a8'; }
  const HIDDEN = ['天气', '体育', 'WEATHER', 'SPORTS'];
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const num = (v) => { const n = Number(v); return Number.isFinite(n) ? n : null; };
  const money = (v, zero = true) => { const n = num(v); if (n == null) return '--'; if (!zero && Math.abs(n) < 0.0005) return '--'; return `${n >= 0 ? '+' : '-'}$${Math.abs(n).toFixed(2)}`; };
  // Fees are expenses. Keep stored values positive for accounting, but always render them with a minus sign.
  const feeMoney = (v, zero = true) => { const n = num(v); if (n == null) return '--'; if (!zero && Math.abs(n) < 0.0005) return '--'; return Math.abs(n) < 0.0005 ? '$0.00' : `-$${Math.abs(n).toFixed(2)}`; };
  const pct = (v) => { const n = num(v); return n == null ? '--' : `${n >= 0 ? '+' : ''}${n.toFixed(2)}%`; };
  const integer = (v) => { const n = num(v); return n == null ? '--' : n.toLocaleString('zh-CN'); };
  const time = (v) => { const n = num(v); if (n == null) return '--'; try { return new Date(n * 1000).toLocaleString('zh-CN', {timeZone:'Asia/Shanghai', hour12:false}); } catch (_) { return '--'; } };
  const laneName = (lane) => lane === 'live' ? '实盘' : 'PAPER';
  let latest = null;
  let selected = 'all';
  let root = null;
  let detailState = {kind: 'pnl', page: 0, month: ''};
  let strategyConfig = null;
  let strategyToken = '';
  let strategyMessage = '';
  let strategyMount = null;
  let productDailyModal = null;
  let stateSnapshot = null;
  let fundingSnapshot = null;
  function activeLane(data) { const lane = data && data.active_lane === 'live' ? 'live' : 'paper'; return {lane, label: laneName(lane), agg: (data && data.lanes && data.lanes[lane]) || (data && data.aggregate) || {}}; }
  function rowData(data, p, lane) { if (lane === 'live') return p && (p.live || p.live_data || (p.lanes && p.lanes.live)) || null; return p || null; }
  function rowsFor(data, lane) { const products = Array.isArray(data && data.products) ? data.products : []; return ORDER.map((id) => products.find((p) => p.product_id === id)).filter(Boolean).map((p) => ({...p, lane_data: rowData(data, p, lane)})); }
  // Live dashboard data is scoped to products whose Live worker is both armed and running.
  // Strategy management and the status bar intentionally keep all products visible.
  function displayRows(data, lane) { const rows = rowsFor(data, lane); if (lane !== 'live' || !(data && data.router && data.router.live_enabled)) return rows; return rows.filter((p) => p.live_enabled === true && p.lane_data && p.lane_data.running === true); }
  function metricValue(p, key) { const d = p && p.lane_data; return d && Object.prototype.hasOwnProperty.call(d, key) ? d[key] : null; }
  function productMarket(p) { const d = p && p.lane_data; return (d && (d.market_windows || d.market)) || {}; }
  function windowText(m, key) { const v = m && m[key]; if (!v) return '--'; if (typeof v === 'object') { const up = num(v.up_ask), down = num(v.down_ask), samples = num(v.samples); return `${up == null ? '--' : up.toFixed(3)} / ${down == null ? '--' : down.toFixed(3)}${samples == null ? '' : ` · ${samples}条`}`; } return String(v); }
  function productRowsHtml(data, lane) { return displayRows(data, lane).map((p) => { const d = p.lane_data; const running = lane === 'paper' ? !!p.running : !!(d && d.running); const pnl = metricValue(p, 'pnl_usd'), roi = metricValue(p, 'roi_pct'), wins = metricValue(p, 'wins'), losses = metricValue(p, 'losses'), wr = metricValue(p, 'win_rate'); return `<button type="button" class="mp-card ${running ? 'is-running' : 'is-stopped'}" data-product="${esc(p.product_id)}" style="--product-accent:${productColor(p.product_id)}"><span class="mp-card-head"><strong class="product-name">${esc(p.label)}</strong><em>${running ? laneName(lane) + '·运行' : laneName(lane) + '·停止'}</em></span><span class="mp-card-series">${esc(p.series || '')}</span><b class="${num(pnl) != null && pnl < 0 ? 'neg' : 'pos'}">${money(pnl, false)}</b><span class="mp-card-meta">净收益率 ${pct(roi)} · 胜率 ${wr == null ? '--' : Number(wr).toFixed(1) + '%'} · ${integer(wins)}胜/${integer(losses)}负</span><span class="mp-card-meta">持仓 ${money(metricValue(p, 'hold_cost_usd'))} · 待结算 ${integer(metricValue(p, 'pending'))} · 手续费 ${feeMoney(metricValue(p, 'fees_usd'))}</span></button>`; }).join(''); }
  function selectedProducts(data, lane) { const all = displayRows(data, lane); return selected === 'all' ? all : all.filter((p) => p.product_id === selected); }
  function decisionView(r) {
    const signal = String(r && r.signal || '');
    const side = r.side || r.direction || r.position_side || ((signal.match(/\bside=([A-Za-z_]+)/i) || [])[1]) || '--';
    const action = r.action || r.decision || r.status || '--';
    const rawProbability = r.probability ?? r.prob_up ?? r.p_up ?? r.predicted_probability ?? r.confidence;
    let probability = rawProbability;
    if (probability == null) {
      const match = signal.match(/\b(?:probability|prob|p_up|confidence)=([0-9]+(?:\.[0-9]+)?)%?/i);
      if (match) probability = Number(match[1]) > 1 ? Number(match[1]) / 100 : Number(match[1]);
    }
    if (probability == null) {
      const hold = signal.match(/\bhold=([0-9]+(?:\.[0-9]+)?)%/i);
      if (hold) probability = `confidence ${hold[1]}%`;
    }
    const market = r.market_slug || r.market || r.market_id || r.slug || ({btc5m_a_v2:'BTC 5m', eth5m:'ETH 5m', btc15m_le:'BTC 15m LE', sol5m:'SOL 5m', xrp5m:'XRP 5m', bnb5m:'BNB 5m'}[String(r.product_id || '').toLowerCase()]) || '--';
    const remaining = r.t_remaining ?? r.t_left ?? r.remaining_seconds ?? r.seconds_left;
    return {side, action, probability, market, remaining};
  }
  function decisionsHtml(data, lane) { const rows = (Array.isArray(data && data.decisions) ? data.decisions : []).filter((r) => lane === 'paper' ? r.lane !== 'live' : r.lane === 'live'); const filtered = selected === 'all' ? rows : rows.filter((r) => r.product_id === selected); if (!filtered.length) return '<div class="mp-empty">暂无该通道决策记录</div>'; return `<div class="mp-table-wrap"><table><thead><tr><th>时间</th><th>产品</th><th>方向</th><th>动作</th><th>概率</th><th>市场</th><th>剩余</th></tr></thead><tbody>${filtered.slice(0, 20).map((r) => { const v = decisionView(r); return `<tr data-product="${esc(r.product_id || '')}" style="--product-accent:${productColor(r.product_id)}"><td>${esc(time(r.ts))}</td><td class="product-cell" style="color:var(--product-accent)">${esc(r.label || r.product_id || '--')}</td><td>${esc(v.side)}</td><td>${esc(v.action)}</td><td>${v.probability == null ? '--' : esc(typeof v.probability === 'number' ? (v.probability * 100).toFixed(1) + '%' : v.probability)}</td><td>${esc(v.market)}</td><td>${v.remaining == null ? '--' : esc(Number(v.remaining).toFixed ? Number(v.remaining).toFixed(1) : v.remaining) + 's'}</td></tr>`; }).join('')}</tbody></table></div>`; }
  function ordersHtml(data, lane) { const rows = (Array.isArray(data && data.orders_rows) ? data.orders_rows : []).filter((r) => lane === 'paper' ? r.lane !== 'live' : r.lane === 'live'); const filtered = selected === 'all' ? rows : rows.filter((r) => r.product_id === selected); if (!filtered.length) return '<div class="mp-empty">暂无该通道订单记录</div>'; return `<div class="mp-table-wrap"><table><thead><tr><th>时间</th><th>产品</th><th>通道</th><th>方向</th><th>数量</th><th>价格</th><th>状态</th><th>净盈亏</th></tr></thead><tbody>${filtered.slice(0, 20).map((r) => { const p = num(r.pnl_net_usd != null ? r.pnl_net_usd : r.pnl_usd); return `<tr data-product="${esc(r.product_id || '')}" style="--product-accent:${productColor(r.product_id)}"><td>${esc(time(r.opened_ts || r.ts))}</td><td class="product-cell" style="color:var(--product-accent)">${esc(r.label || r.product_id || '--')}</td><td>${esc(laneName(r.lane || lane))}</td><td>${esc(r.side || '--')}</td><td>${r.size == null ? '--' : esc(Number(r.size).toFixed(2))}</td><td>${r.entry_price == null ? '--' : esc(Number(r.entry_price).toFixed(3))}</td><td>${esc(r.status || '--')}</td><td class="${p != null && p < 0 ? 'neg' : 'pos'}">${money(p, false)}</td></tr>`; }).join('')}</tbody></table></div>`; }
  function ensureTokenInput() {
    const inputs = document.querySelectorAll('input.live-token-input, input[placeholder*="令牌"], input[aria-label*="令牌"], input[name*="token" i]');
    inputs.forEach((input) => {
      // Token entry remains available for preflight/configuration. Live order submission stays server-gated.
      input.disabled = false;
      input.readOnly = false;
      input.removeAttribute('disabled');
      input.removeAttribute('readonly');
      input.setAttribute('aria-disabled', 'false');
      input.style.setProperty('pointer-events', 'auto', 'important');
      input.style.setProperty('position', 'relative', 'important');
      input.style.setProperty('z-index', '100', 'important');
      if (!input.getAttribute('title')) input.setAttribute('title', '请输入实盘操作令牌');
    });
  }
  function operatorToken() {
    if (strategyToken) return strategyToken;
    const input = document.querySelector('input[placeholder*="令牌"], input[aria-label*="令牌"], input[name*="token" i]');
    return input && input.value ? input.value.trim() : '';
  }
  function updateTopbarLiveBadge(config) {
    const locked = !config || config.live_locked !== false;
    const label = locked ? 'PAPER · LIVE待预检' : 'LIVE · 受控待启动';
    document.querySelectorAll('.terminal-topbar *').forEach((node) => {
      if (node.children.length === 0 && String(node.textContent || '').trim() === 'PAPER ONLY') {
        node.textContent = label;
      }
    });
  }
  function configProducts(data) {
    const rows = strategyConfig && Array.isArray(strategyConfig.products) ? strategyConfig.products : [];
    if (rows.length) return rows;
    const cfg = data && data.config && data.config.products;
    return cfg && typeof cfg === 'object' ? Object.entries(cfg).map(([product_id, v]) => ({product_id, ...v})) : [];
  }
  function configNumber(v, fallback) { const n = Number(v); return Number.isFinite(n) ? n : fallback; }
  function renderStrategyPanel(data, mount = null) {
    const host = mount || root;
    if (!host) return;
    strategyMount = mount || null;
    let panel = mount ? host.querySelector('.mp-strategy-config') : document.getElementById('mp-strategy-config');
    if (!panel) { panel = document.createElement('section'); panel.id = mount ? '' : 'mp-strategy-config'; panel.className = 'mp-strategy-config'; host.appendChild(panel); }
    const products = configProducts(data);
    if (!products.length) { panel.innerHTML = '<div class="mp-empty">六产品配置尚未加载</div>'; return; }
    const readiness = strategyConfig && strategyConfig.live_preflight ? strategyConfig.live_preflight : null;
    const liveReady = !!(readiness && readiness.ok);
    const blockers = readiness && Array.isArray(readiness.missing) && readiness.missing.length ? readiness.missing.join('、') : '签名、结算和兑换预检已通过';
    panel.innerHTML = `<div class="mp-strategy-head"><div><b>策略管理 · 六产品</b><span>Paper 与 Live 配置按产品隔离。Live 开关代表该产品是否纳入受控实盘。</span></div><span class="mp-config-msg">${esc(strategyMessage || (liveReady ? 'Live 预检通过，可进入受控启动' : `Live 待预检：${blockers}`))}</span></div><div class="mp-config-list">${products.map((p) => { const liveMode = data && data.mode === 'live'; const paper = !liveMode && p.paper_enabled !== false; const armed = p.live_enabled === true; const live = armed && liveReady; return `<div class="mp-config-row" data-config-product="${esc(p.product_id)}"><div class="mp-config-product"><strong>${esc(p.label || p.product_id)}</strong><small>${esc(p.asset || '')} · ${paper ? 'PAPER运行开' : 'PAPER已关'} · ${armed ? (live ? 'LIVE开' : 'LIVE开·待预检') : 'LIVE关'}</small></div><div class="mp-config-modes"><button type="button" class="mp-config-toggle ${paper ? 'active' : ''}" data-config-action="paper" data-product="${esc(p.product_id)}" ${liveMode ? 'disabled title="Live模式下 Paper 已统一关闭"' : ''}>${paper ? 'PAPER 开' : 'PAPER 关'}</button><button type="button" class="mp-config-toggle live ${armed ? 'active' : ''}" data-config-action="live" data-product="${esc(p.product_id)}" title="${esc(blockers)}">${armed ? 'LIVE开' : 'LIVE关'}</button></div><label>下单金额 <input type="number" min="1" max="10000" step="0.01" data-config-field="order_amount_usd" value="${configNumber(p.order_amount_usd, 15).toFixed(2)}"></label><label>日亏损 <input type="number" min="0.1" max="100" step="0.1" data-config-field="daily_loss_fraction" value="${(configNumber(p.daily_loss_fraction, .20) * 100).toFixed(2)}"><em>%</em></label><label>日止盈 <input type="number" min="0" max="100" step="0.1" data-config-field="daily_profit_fraction" value="${(configNumber(p.daily_profit_fraction, 0) * 100).toFixed(2)}"><em>%</em></label><label>模拟本金 <input type="number" min="1" max="1000000000" step="1" data-config-field="capital_base_usd" value="${configNumber(p.capital_base_usd, 200).toFixed(2)}"></label><button type="button" class="mp-config-save" data-config-action="save" data-product="${esc(p.product_id)}">保存</button></div>`; }).join('')}</div>`;
    panel.querySelectorAll('[data-config-action="paper"]').forEach((button) => button.addEventListener('click', async () => { if (latest && latest.mode === 'live') return; const product = button.dataset.product; const row = products.find((p) => p.product_id === product); await saveProductConfig(product, {paper_enabled: !(row && row.paper_enabled !== false)}); }));
    panel.querySelectorAll('[data-config-action="live"]').forEach((button) => button.addEventListener('click', async () => { const product = button.dataset.product; const row = products.find((p) => p.product_id === product); await saveProductConfig(product, {live_enabled: !(row && row.live_enabled === true)}); }));
    panel.querySelectorAll('[data-config-action="save"]').forEach((button) => button.addEventListener('click', async () => { const product = button.dataset.product; const row = button.closest('[data-config-product]'); const source = products.find((p) => p.product_id === product) || {}; const patch = {live_enabled: source.live_enabled === true}; row.querySelectorAll('[data-config-field]').forEach((input) => { const key = input.dataset.configField; const value = Number(input.value); if (key === 'daily_loss_fraction' || key === 'daily_profit_fraction') patch[key] = value / 100; else patch[key] = value; }); await saveProductConfig(product, patch); }));
  }
  async function saveProductConfig(productId, patch) {
    const token = operatorToken();
    strategyMessage = '保存中…'; renderStrategyPanel(latest, strategyMount);
    try {
      const headers = {'content-type': 'application/json'};
      if (token) headers['X-Operator-Token'] = token;
      const response = await fetch('/api/multiproduct/config', {method: 'PUT', headers, body: JSON.stringify({products: {[productId]: patch}})});
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.detail || '保存失败');
      strategyConfig = payload; strategyMessage = payload.live_locked ? (payload.restart_required ? '已保存 · 重启对应 Paper Worker 后生效 · Live 已配置但执行门禁未通过' : '已保存 · Live 执行门禁未通过') : '已保存 · Live 预检通过，仍需受控启动';
      renderStrategyPanel(latest, strategyMount);
    } catch (error) { strategyMessage = `保存失败：${error.message || error}`; renderStrategyPanel(latest, strategyMount); }
  }
  function setProductStatusBar(data) {
    const bar = document.querySelector('.service-switches');
    if (!bar || !data) return;
    const products = rowsFor(data, 'paper');
    if (!products.length) return;
    bar.classList.add('mp-six-statuses');
    bar.innerHTML = products.map((p) => {
      const live = p.live_enabled === true && data.router && data.router.live_enabled === true && (p.live && p.live.running);
      const paper = !live && p.paper_enabled !== false && p.running;
      const mode = live ? 'LIVE' : paper ? 'PAPER' : '停止';
      const cls = live ? 'live' : paper ? 'paper' : 'stopped';
      return `<span class="mp-status-chip ${cls}" title="${esc(p.label)} · ${mode}" aria-label="${esc(p.label)} · ${mode}">${esc(p.label)}</span>`;
    }).join('');
  }
  function patchLegacyStrategy(data) {
    const popover = document.querySelector('.strategy-menu-popover');
    if (!popover) return;
    popover.classList.add('mp-six-popover');
    let host = popover.querySelector('.mp-legacy-six-host');
    if (!host) {
      popover.innerHTML = '';
      host = document.createElement('div');
      host.className = 'mp-legacy-six-host';
      popover.appendChild(host);
    }
    renderStrategyPanel(data, host);
  }
  function showProductDaily(product, lane) {
    if (!product) return;
    const d = product.lane_data || product;
    const rows = Array.isArray(d.daily) ? d.daily : [];
    const capital = configNumber(product.config && product.config.capital_base_usd, 200);
    if (!productDailyModal) {
      productDailyModal = document.createElement('div');
      productDailyModal.className = 'mp-product-daily-overlay';
      document.body.appendChild(productDailyModal);
      productDailyModal.addEventListener('click', (event) => { if (event.target === productDailyModal || event.target.closest('.mp-product-daily-close')) productDailyModal.classList.remove('is-open'); });
    }
    const totalNet = rows.reduce((sum, r) => sum + _number(r.net_pnl_usd, _number(r.pnl_usd)), 0);
    const totalFees = rows.reduce((sum, r) => sum + _number(r.fees_usd), 0);
    const totalWins = rows.reduce((sum, r) => sum + _number(r.wins), 0);
    const totalLosses = rows.reduce((sum, r) => sum + _number(r.losses), 0);
    const totalOrders = rows.reduce((sum, r) => sum + _number(r.orders), 0);
    const wr = totalWins + totalLosses ? totalWins / (totalWins + totalLosses) * 100 : null;
    const mode = lane === 'live' ? '实盘' : 'PAPER';
    productDailyModal.innerHTML = `<div class="mp-product-daily-dialog" role="dialog" aria-modal="true"><div class="mp-product-daily-head"><div><b>${esc(product.label || product.product_id)} · 每日已结算收益</b><span>${mode} · 北京时间 · 数据来自该产品独立账本</span></div><button type="button" class="mp-product-daily-close">×</button></div><div class="mp-product-daily-summary"><span><i>累计净盈亏</i><b class="${totalNet < 0 ? 'neg' : 'pos'}">${money(totalNet, false)}</b></span><span><i>累计手续费</i><b class="fee">${feeMoney(totalFees)}</b></span><span><i>累计收益率</i><b class="${totalNet < 0 ? 'neg' : 'pos'}">${pct(capital ? totalNet / capital * 100 : null)}</b></span><span><i>累计胜率</i><b>${wr == null ? '--' : wr.toFixed(1) + '%'}</b></span><span><i>订单</i><b>${integer(totalOrders)}</b></span></div><div class="mp-table-wrap mp-product-daily-table"><table><thead><tr><th>北京时间日期</th><th>毛盈亏</th><th>手续费</th><th>净盈亏</th><th>收益率</th><th>胜</th><th>负</th><th>订单</th></tr></thead><tbody>${rows.length ? rows.map((r) => { const net = _number(r.net_pnl_usd, _number(r.pnl_usd)); const gross = _number(r.gross_pnl_usd, _number(r.pnl_usd)); const fee = _number(r.fees_usd); const dayWr = _number(r.wins) + _number(r.losses) ? _number(r.wins) / (_number(r.wins) + _number(r.losses)) * 100 : null; return `<tr><td>${esc(r.day || '--')}</td><td class="${gross < 0 ? 'neg' : 'pos'}">${money(gross, false)}</td><td class="fee">${feeMoney(fee)}</td><td class="${net < 0 ? 'neg' : 'pos'}">${money(net, false)}</td><td class="${net < 0 ? 'neg' : 'pos'}">${pct(capital ? net / capital * 100 : null)}</td><td class="metric-win">${integer(r.wins)}</td><td class="metric-loss">${integer(r.losses)}</td><td>${integer(r.orders)}</td></tr>`; }).join('') : '<tr><td colspan="8" class="mp-empty">暂无已完成的每日收益记录</td></tr>'}</tbody></table></div></div>`;
    productDailyModal.classList.add('is-open');
  }
  function bindProductCards(data, lane) {
    if (!root) return;
    root.querySelectorAll('.mp-card').forEach((card) => card.addEventListener('click', () => {
      const product = displayRows(data, lane).find((p) => p.product_id === card.dataset.product);
      showProductDaily(product, lane);
    }));
  }
  function closeModuleDetail() { const node = document.querySelector('.mp-module-detail-overlay'); if (node) node.remove(); }
  function orderRowsHtml(rows, lane) {
    return rows.slice(0, 100).map((r) => {
      const gross = num(r.pnl_usd);
      const fee = num(r.fee_usd);
      const net = num(r.pnl_net_usd != null ? r.pnl_net_usd : r.pnl_usd);
      return `<tr data-product="${esc(r.product_id || '')}"><td>${esc(time(r.opened_ts || r.ts))}</td><td class="product-cell">${esc(r.label || r.product_id || '--')}</td><td>${esc(laneName(r.lane || lane))}</td><td>${esc(r.side || '--')}</td><td>${r.size == null ? '--' : esc(Number(r.size).toFixed(2))}</td><td>${r.entry_price == null ? '--' : esc(Number(r.entry_price).toFixed(3))}</td><td>${esc(r.status || '--')}</td><td class="${gross != null && gross < 0 ? 'neg' : 'pos'}">${money(gross, false)}</td><td class="fee">${feeMoney(fee)}</td><td class="${net != null && net < 0 ? 'neg' : 'pos'}">${money(net, false)}</td></tr>`;
    }).join('') || '<tr><td colspan="10" class="mp-empty">暂无订单历史</td></tr>';
  }
  function openModuleDetail(data, lane, kind) {
    closeModuleDetail();
    const rows = displayRows(data, lane);
    const selectedRows = selected === 'all' ? rows : rows.filter((p) => p.product_id === selected);
    const titleMap = {market:'实时行情详情', risk:'风险与订单统计详情', decisions:'决策日志历史', orders:'全部订单历史'};
    const sectionColor = {market:'#4ec0ff', risk:'#f8c15c', decisions:'#c084fc', orders:'#fb923c'}[kind] || '#72b7ff';
    let body = '';
    if (kind === 'market') {
      body = `<div class="mp-table-wrap"><table><thead><tr><th>产品</th><th>15分钟</th><th>1小时</th><th>今日</th></tr></thead><tbody>${selectedRows.map((p) => { const m = productMarket(p); return `<tr data-product="${esc(p.product_id)}"><td class="product-cell">${esc(p.label)}</td><td>${windowText(m,'15m')}</td><td>${windowText(m,'1h')}</td><td>${windowText(m,'today')}</td></tr>`; }).join('') || '<tr><td colspan="4" class="mp-empty">暂无行情详情</td></tr>'}</tbody></table></div>`;
    } else if (kind === 'risk') {
      body = `<div class="mp-table-wrap"><table><thead><tr><th>产品</th><th>状态</th><th>持仓成本</th><th>待结算</th><th>订单</th><th>手续费</th><th>净盈亏</th></tr></thead><tbody>${selectedRows.map((p) => { const d=p.lane_data||{}; const pnl=metricValue(p,'pnl_usd'); return `<tr data-product="${esc(p.product_id)}"><td class="product-cell">${esc(p.label)}</td><td>${d.running === false || p.running === false ? '已停止' : '运行中'}</td><td>${money(metricValue(p,'hold_cost_usd'))}</td><td>${integer(metricValue(p,'pending'))}</td><td>${integer(metricValue(p,'orders'))}</td><td>${feeMoney(metricValue(p,'fees_usd'))}</td><td class="${num(pnl)!=null && pnl<0?'neg':'pos'}">${money(pnl,false)}</td></tr>`; }).join('') || '<tr><td colspan="7" class="mp-empty">暂无风险统计</td></tr>'}</tbody></table></div>`;
    } else if (kind === 'decisions') {
      const all = (Array.isArray(data && data.decisions) ? data.decisions : []).filter((r) => lane === 'paper' ? r.lane !== 'live' : r.lane === 'live').filter((r) => selected === 'all' || r.product_id === selected);
      body = `<div class="mp-table-wrap"><table><thead><tr><th>时间</th><th>产品</th><th>方向</th><th>动作</th><th>概率</th><th>市场</th><th>剩余</th></tr></thead><tbody>${all.slice(0,100).map((r) => { const v=decisionView(r); return `<tr data-product="${esc(r.product_id || '')}" style="--product-accent:${productColor(r.product_id)}"><td>${esc(time(r.ts))}</td><td class="product-cell" style="color:var(--product-accent)">${esc(r.label || r.product_id || '--')}</td><td>${esc(v.side)}</td><td>${esc(v.action)}</td><td>${v.probability == null ? '--' : esc(typeof v.probability === 'number' ? (v.probability*100).toFixed(1)+'%' : v.probability)}</td><td>${esc(v.market)}</td><td>${v.remaining == null ? '--' : esc(Number(v.remaining).toFixed ? Number(v.remaining).toFixed(1) : v.remaining)+'s'}</td></tr>`; }).join('') || '<tr><td colspan="8" class="mp-empty">暂无决策历史</td></tr>'}</tbody></table></div>`;
    } else {
      const all = (Array.isArray(data && data.orders_rows) ? data.orders_rows : []).filter((r) => lane === 'paper' ? r.lane !== 'live' : r.lane === 'live').filter((r) => selected === 'all' || r.product_id === selected);
      const productOptions = [...new Set(all.map((r) => String(r.product_id || '')).filter(Boolean))].map((id) => { const row = all.find((r) => String(r.product_id) === id); return `<option value="${esc(id)}">${esc(row && (row.label || id) || id)}</option>`; }).join('');
      body = `<div class="mp-order-filters"><label>产品 <select data-order-filter="product"><option value="">全部产品</option>${productOptions}</select></label><label>开始日期 <input type="date" data-order-filter="from"></label><label>结束日期 <input type="date" data-order-filter="to"></label><button type="button" data-order-reset>重置</button></div><div class="mp-table-wrap" data-order-table><table><thead><tr><th>时间</th><th>产品</th><th>通道</th><th>方向</th><th>数量</th><th>价格</th><th>状态</th><th>毛盈亏</th><th>手续费</th><th>净盈亏</th></tr></thead><tbody>${orderRowsHtml(all, lane)}</tbody></table></div>`;
    }
    const overlay=document.createElement('div'); overlay.className='mp-module-detail-overlay'; overlay.innerHTML=`<div class="mp-module-detail-dialog" role="dialog" aria-modal="true" style="--module-color:${sectionColor}"><div class="mp-module-detail-head"><div><b>${titleMap[kind] || '模块详情'}</b><span>${laneName(lane)} · 北京时间 · 支持 WS 实时更新</span></div><button type="button" class="mp-module-detail-close" aria-label="关闭">×</button></div>${body}</div>`; document.body.appendChild(overlay); overlay.querySelectorAll('[data-product]').forEach((el) => el.style.setProperty('--product-color', productColor(el.dataset.product))); overlay.querySelector('.mp-module-detail-close').addEventListener('click', closeModuleDetail); overlay.addEventListener('mousedown',(event)=>{if(event.target===overlay)closeModuleDetail();});
    if (kind === 'orders') {
      const baseRows = (Array.isArray(data && data.orders_rows) ? data.orders_rows : []).filter((r) => lane === 'paper' ? r.lane !== 'live' : r.lane === 'live').filter((r) => selected === 'all' || r.product_id === selected);
      const tableBody = overlay.querySelector('[data-order-table] tbody');
      const refresh = () => {
        const product = overlay.querySelector('[data-order-filter="product"]')?.value || '';
        const from = overlay.querySelector('[data-order-filter="from"]')?.value || '';
        const to = overlay.querySelector('[data-order-filter="to"]')?.value || '';
        const rows = baseRows.filter((r) => {
          if (product && String(r.product_id || '') !== product) return false;
          const day = time(r.opened_ts || r.ts).slice(0, 10);
          if (from && day < from) return false;
          if (to && day > to) return false;
          return true;
        });
        if (tableBody) tableBody.innerHTML = orderRowsHtml(rows, lane);
      };
      overlay.querySelectorAll('[data-order-filter]').forEach((el) => el.addEventListener('change', refresh));
      overlay.querySelector('[data-order-reset]')?.addEventListener('click', () => { overlay.querySelectorAll('[data-order-filter]').forEach((el) => { el.value = ''; }); refresh(); });
    }
    applyModuleColors();
  }
  function bindModuleDetails(data, lane) { if (!root) return; root.querySelectorAll('.mp-grid section[data-module-kind]').forEach((section) => { const kind=section.dataset.moduleKind; const open=()=>openModuleDetail(data,lane,kind); section.onclick=(event)=>{ if (event.target.closest('a,button,select')) return; open(); }; section.onkeydown=(event)=>{ if (event.key==='Enter' || event.key===' ') { event.preventDefault(); open(); } }; }); }
  function render(data) { if (!data || !Array.isArray(data.products)) return; latest = data; const {lane, label, agg} = activeLane(data); const activeCount = Number(data && data.aggregation_scope && data.aggregation_scope.active_product_count); const scopeLabel = activeCount > 0 ? `当前启用 ${activeCount} 个产品` : '当前启用产品'; ensureRoot(); hideLegacy(); patchKpi(data, lane, label, agg); patchAccountSummary(); const scrollState = {}; root.querySelectorAll('.mp-grid section[data-module-kind]').forEach((section) => { const wrap = section.querySelector('.mp-table-wrap'); if (wrap) { const key = `polyhustle.scroll.${section.dataset.moduleKind}`; scrollState[section.dataset.moduleKind] = {left: wrap.scrollLeft, top: wrap.scrollTop}; try { sessionStorage.setItem(key, JSON.stringify(scrollState[section.dataset.moduleKind])); } catch (e) {} } }); const cards = productRowsHtml(data, lane), products = selectedProducts(data, lane), selectedLabel = selected === 'all' ? '全部产品' : (products[0] && products[0].label) || selected, marketRows = products.map((p) => { const m = productMarket(p); return `<tr data-product="${esc(p.product_id)}"><td class="product-cell">${esc(p.label)}</td><td>${windowText(m, '15m')}</td><td>${windowText(m, '1h')}</td><td>${windowText(m, 'today')}</td></tr>`; }).join(''); root.innerHTML = `<div class="mp-title"><div><b>组合净值 · 六产品重点组合</b><span>当前通道：${label} · ${scopeLabel} · 产品隔离 · WS 实时同步</span></div><div class="mp-badge">${data.paper_only ? 'PAPER_ONLY' : label}</div></div><div class="mp-cards">${cards || '<div class="mp-empty">暂无产品数据</div>'}</div><div class="mp-tabs"><button type="button" data-select="all" class="${selected === 'all' ? 'active' : ''}">全部产品</button>${displayRows(data, lane).map((p) => `<button type="button" data-select="${esc(p.product_id)}" class="${selected === p.product_id ? 'active' : ''}" data-product="${esc(p.product_id)}" style="--product-accent:${productColor(p.product_id)}">${esc(p.label)}</button>`).join('')}</div><div class="mp-grid"><section data-module-kind="market" role="button" tabindex="0" aria-label="查看实时行情详情"><h3>实时行情 · ${esc(selectedLabel)}</h3><div class="mp-table-wrap"><table><thead><tr><th>产品</th><th>15 分钟</th><th>1 小时</th><th>今日</th></tr></thead><tbody>${marketRows || '<tr><td colspan="4">暂无行情样本</td></tr>'}</tbody></table></div></section><section data-module-kind="risk" role="button" tabindex="0" aria-label="查看风险与订单统计详情"><h3>风险与订单统计 · ${scopeLabel}</h3><div class="mp-risk"><div class="mp-risk-products">${products.map((p) => `<span data-product="${esc(p.product_id)}"><b class="product-cell">${esc(p.label)}</b> · 持仓 ${money(metricValue(p, 'hold_cost_usd'))} · 待结算 ${integer(metricValue(p, 'pending'))} · 订单 ${integer(metricValue(p, 'orders'))} · 手续费 ${feeMoney(metricValue(p, 'fees_usd'))} · 净盈亏 ${money(metricValue(p, 'pnl_usd'), false)}</span>`).join('')}</div><span>日亏损熔断 <b>按当前生产配置</b></span><span>总敞口 <b>${money(agg.hold_cost_usd)}</b></span><span>滑点容差 <b>按产品配置</b></span><span>订单 <b>${integer(agg.orders)}</b> · 决策 <b>${integer(agg.decisions)}</b> · 手续费 <b>${feeMoney(agg.fees_usd)}</b></span></div></section></div><div class="mp-grid"><section data-module-kind="decisions" role="button" tabindex="0" aria-label="查看决策日志详情"><h3>决策日志 // 实时 · 概率预测 / 策略信号</h3>${decisionsHtml(data, lane)}</section><section data-module-kind="orders" role="button" tabindex="0" aria-label="查看全部订单详情"><h3>全部订单 · ${label}</h3>${ordersHtml(data, lane)}</section></div><div class="mp-foot">数据时间 ${esc(time(data.generated_at))} · 已关闭天气、体育轮询与产品展示，历史数据保留</div>`; requestAnimationFrame(() => { root.querySelectorAll('.mp-grid section[data-module-kind]').forEach((section) => { const wrap = section.querySelector('.mp-table-wrap'); let saved = scrollState[section.dataset.moduleKind]; if (!saved) { try { saved = JSON.parse(sessionStorage.getItem(`polyhustle.scroll.${section.dataset.moduleKind}`) || "null"); } catch (e) { saved = null; } } if (wrap && saved) { wrap.scrollLeft = Number(saved.left) || 0; wrap.scrollTop = Number(saved.top) || 0; } }); }); applyModuleColors(); patchLegacyStrategy(data); setProductStatusBar(data); bindProductCards(data, lane); bindModuleDetails(data, lane); decorateDetails(data, lane, detailState.kind); root.querySelectorAll('[data-select]').forEach((el) => el.addEventListener('click', () => { selected = el.getAttribute('data-select') || 'all'; render(latest); })); }
  function dailyRows(data) { return Array.isArray(data && data.daily_history) ? data.daily_history : []; }
  function detailKindTitle(kind, label) {
    const names = {pnl: '累计净盈亏详情', roi: '每日收益率', win: '每日已结算胜率', today: '每日损益'};
    return `${names[kind] || names.pnl} / ${label}`;
  }
  function detailValue(kind, row, capital) {
    if (kind === 'roi') return capital ? _number(row.pnl_usd) / capital * 100 : null;
    if (kind === 'win') { const total = _number(row.wins) + _number(row.losses); return total ? _number(row.wins) / total * 100 : null; }
    return _number(row.pnl_usd);
  }
  function _number(value, fallback = 0) { const n = Number(value); return Number.isFinite(n) ? n : fallback; }
  function renderDetailModal(data, lane, kind, dialog) {
    const content = dialog.querySelector('.data-modal-content');
    const header = dialog.querySelector('.data-modal-header span');
    if (!content) return;
    const {label, agg} = activeLane(data);
    const rowsAll = dailyRows(data);
    const month = detailState.month || '';
    const rows = month ? rowsAll.filter((row) => String(row.day || '').startsWith(month)) : rowsAll;
    const pageSize = 15;
    const pages = Math.max(1, Math.ceil(rows.length / pageSize));
    detailState.page = Math.max(0, Math.min(detailState.page, pages - 1));
    const pageRows = rows.slice(detailState.page * pageSize, (detailState.page + 1) * pageSize);
    const capital = _number(agg.capital_base_usd, 0);
    const totalNet = rowsAll.reduce((sum, row) => sum + _number(row.net_pnl_usd, _number(row.pnl_usd)), 0);
    const totalGross = rowsAll.reduce((sum, row) => sum + _number(row.gross_pnl_usd, _number(row.pnl_usd)), 0);
    const totalFees = rowsAll.reduce((sum, row) => sum + _number(row.fees_usd), 0);
    const monthNet = rows.reduce((sum, row) => sum + _number(row.net_pnl_usd, _number(row.pnl_usd)), 0);
    const monthGross = rows.reduce((sum, row) => sum + _number(row.gross_pnl_usd, _number(row.pnl_usd)), 0);
    const monthFees = rows.reduce((sum, row) => sum + _number(row.fees_usd), 0);
    const totalWins = rowsAll.reduce((sum, row) => sum + _number(row.wins), 0), totalLosses = rowsAll.reduce((sum, row) => sum + _number(row.losses), 0);
    const monthWins = rows.reduce((sum, row) => sum + _number(row.wins), 0), monthLosses = rows.reduce((sum, row) => sum + _number(row.losses), 0);
    const totalWinRate = totalWins + totalLosses ? totalWins / (totalWins + totalLosses) * 100 : null;
    const monthWinRate = monthWins + monthLosses ? monthWins / (monthWins + monthLosses) * 100 : null;
    const totalRoi = capital ? totalNet / capital * 100 : null, monthRoi = capital ? monthNet / capital * 100 : null;
    const months = [...new Set(rowsAll.map((row) => String(row.day || '').slice(0, 7)).filter(Boolean))];
    if (header) header.textContent = detailKindTitle(kind, label);
    let summary = '';
    let heads = '';
    if (kind === 'pnl') {
      summary = `<span><i>累计净盈亏</i><b class="${totalNet < 0 ? 'neg' : 'pos'}">${money(totalNet, false)}</b></span><span><i>累计手续费</i><b class="fee">${feeMoney(totalFees)}</b></span><span><i>累计毛盈亏</i><b class="${totalGross < 0 ? 'neg' : 'pos'}">${money(totalGross, false)}</b></span><span><i>本月净盈亏</i><b class="${monthNet < 0 ? 'neg' : 'pos'}">${money(monthNet, false)}</b></span>`;
      heads = '<th>日期</th><th>盈亏</th><th>手续费</th><th>净盈亏</th><th>胜</th><th>负</th>';
    } else if (kind === 'roi') {
      summary = `<span><i>累计收益率</i><b>${pct(totalRoi)}</b></span><span><i>本月收益率</i><b>${pct(monthRoi)}</b></span><span><i>累计净盈亏</i><b>${money(totalNet, false)}</b></span><span><i>收益率基数</i><b>${money(capital)}</b></span>`;
      heads = '<th>日期</th><th>每日收益率</th><th>当日净盈亏</th><th>累计收益率</th>';
    } else if (kind === 'win') {
      summary = `<span><i>累计已结算胜率</i><b>${totalWinRate == null ? '--' : totalWinRate.toFixed(1) + '%'}</b></span><span><i>本月已结算胜率</i><b>${monthWinRate == null ? '--' : monthWinRate.toFixed(1) + '%'}</b></span><span><i>累计胜 / 负</i><b>${integer(totalWins)} / ${integer(totalLosses)}</b></span><span><i>本月胜 / 负</i><b>${integer(monthWins)} / ${integer(monthLosses)}</b></span>`;
      heads = '<th>日期</th><th>每日已结算胜率</th><th>胜</th><th>负</th><th>当日净盈亏</th>';
    } else {
      summary = `<span><i>累计损益</i><b class="${totalNet < 0 ? 'neg' : 'pos'}">${money(totalNet, false)}</b></span><span><i>本月损益</i><b class="${monthNet < 0 ? 'neg' : 'pos'}">${money(monthNet, false)}</b></span><span><i>累计手续费</i><b class="fee">${feeMoney(totalFees)}</b></span><span><i>本月毛盈亏</i><b class="${monthGross < 0 ? 'neg' : 'pos'}">${money(monthGross, false)}</b></span>`;
      heads = '<th>日期</th><th>每日损益</th><th>手续费</th><th>净盈亏</th><th>订单</th>';
    }
    let runningNet = 0;
    const body = pageRows.map((row) => {
      const net = _number(row.net_pnl_usd, _number(row.pnl_usd)), gross = _number(row.gross_pnl_usd, _number(row.pnl_usd)), fee = _number(row.fees_usd), rate = capital ? net / capital * 100 : null;
      runningNet += net;
      if (kind === 'pnl') return `<tr><td>${esc(row.day)}</td><td class="${gross < 0 ? 'neg' : 'pos'}">${money(gross, false)}</td><td class="fee">${feeMoney(fee)}</td><td class="${net < 0 ? 'neg' : 'pos'}">${money(net, false)}</td><td>${integer(row.wins)}</td><td>${integer(row.losses)}</td></tr>`;
      if (kind === 'roi') return `<tr><td>${esc(row.day)}</td><td class="${rate != null && rate < 0 ? 'neg' : 'pos'}">${pct(rate)}</td><td class="${net < 0 ? 'neg' : 'pos'}">${money(net, false)}</td><td class="${capital && (rowsAll.filter((r) => String(r.day) <= String(row.day)).reduce((sum, r) => sum + _number(r.net_pnl_usd, _number(r.pnl_usd)), 0) / capital * 100) < 0 ? 'neg' : 'pos'}">${pct(capital ? (rowsAll.filter((r) => String(r.day) <= String(row.day)).reduce((sum, r) => sum + _number(r.net_pnl_usd, _number(r.pnl_usd)), 0) / capital * 100) : null)}</td></tr>`;
      if (kind === 'win') { const count = _number(row.wins) + _number(row.losses); return `<tr><td>${esc(row.day)}</td><td class="metric-win">${count ? (_number(row.wins) / count * 100).toFixed(1) + '%' : '--'}</td><td class="metric-win">${integer(row.wins)}</td><td class="metric-loss">${integer(row.losses)}</td><td class="${net < 0 ? 'neg' : 'pos'}">${money(net, false)}</td></tr>`; }
      return `<tr><td>${esc(row.day)}</td><td class="${gross < 0 ? 'neg' : 'pos'}">${money(gross, false)}</td><td class="fee">${feeMoney(fee)}</td><td class="${net < 0 ? 'neg' : 'pos'}">${money(net, false)}</td><td class="metric-neutral">${integer(row.orders)}</td></tr>`;
    }).join('');
    content.innerHTML = `<div class="mp-detail-toolbar"><span>北京时间 · 每页 ${pageSize} 天 · 共 ${rows.length} 天</span><label>月份 <select class="mp-detail-month"><option value="">全部月份</option>${months.map((m) => `<option value="${esc(m)}" ${m === month ? 'selected' : ''}>${esc(m)}</option>`).join('')}</select></label><button type="button" class="mp-detail-page" data-page="prev" ${detailState.page <= 0 ? 'disabled' : ''}>‹ 上一页</button><span>${detailState.page + 1} / ${pages}</span><button type="button" class="mp-detail-page" data-page="next" ${detailState.page + 1 >= pages ? 'disabled' : ''}>下一页 ›</button></div><div class="mp-detail-summary">${summary}</div><div class="mp-table-wrap"><table><thead><tr>${heads}</tr></thead><tbody>${body || `<tr><td colspan="6" class="mp-empty">暂无结算记录</td></tr>`}</tbody></table></div>`;
    content.querySelector('.mp-detail-month')?.addEventListener('change', (event) => { detailState.month = event.target.value; detailState.page = 0; renderDetailModal(data, lane, kind, dialog); });
    content.querySelectorAll('.mp-detail-page').forEach((button) => button.addEventListener('click', () => { detailState.page += button.dataset.page === 'next' ? 1 : -1; renderDetailModal(data, lane, kind, dialog); }));
  }
  function decorateDetails(data, lane, kind = detailState.kind) {
    const dialogs = document.querySelectorAll('.data-modal-overlay[role="dialog"]');
    if (!dialogs.length) return;
    const {label} = activeLane(data);
    dialogs.forEach((dialog) => {
      const title = dialog.querySelector('.data-modal-header span')?.textContent || '';
      if (kind === 'positions' || title.includes('当前持仓')) {
        const content = dialog.querySelector('.data-modal-content');
        if (!content) return;
        const products = displayRows(data, lane);
        let box = content.querySelector('.mp-detail-extension');
        if (!box) { box = document.createElement('div'); box.className = 'mp-detail-extension'; content.appendChild(box); }
        const aggregate = (data && data.aggregate) || {};
        content.querySelectorAll('*').forEach((node) => { if (node.children.length === 0 && /暂无持仓|暂无待结算/.test(String(node.textContent || ''))) node.style.display = 'none'; });
        box.innerHTML = `<div class="mp-detail-title">当前启用产品 ${label} 汇总</div><div class="mp-detail-summary"><span><i>总持仓订单数</i><b class="metric-hold">${integer(aggregate.open_position_count != null ? aggregate.open_position_count : aggregate.pending)}</b></span><span><i>持仓成本</i><b class="metric-hold">${money(aggregate.hold_cost_usd)}</b></span><span><i>待结算数量</i><b class="metric-pending">${integer(aggregate.pending)}</b></span><span><i>待结算金额</i><b class="metric-pending">${money(aggregate.pending_notional_usd)}</b></span></div><div class="mp-detail-grid">${products.map((p) => `<span><b>${esc(p.label)}</b><em><i class="metric-hold">持仓 ${money(metricValue(p, 'hold_cost_usd'))}</i> · <i class="metric-pending">待结算 ${integer(metricValue(p, 'pending'))}</i></em></span>`).join('')}</div>`;
        return;
      }
      renderDetailModal(data, lane, kind, dialog);
    });
  }
  function ensureRoot() { root = document.getElementById('polyhustle-multi-products'); if (root) return; root = document.createElement('section'); root.id = 'polyhustle-multi-products'; root.className = 'multi-product-panel'; const anchor = document.querySelector('.pencil-board-main') || document.querySelector('.terminal-shell') || document.querySelector('#root'); if (anchor && anchor.parentNode) anchor.parentNode.insertBefore(root, anchor); else document.body.prepend(root); }
  function hideLegacy() { document.querySelectorAll('.pencil-asset-card,.pencil-board-main').forEach((node) => { node.style.display = 'none'; }); document.querySelectorAll('.panel,.terminal-panel,section').forEach((node) => { const el = node.querySelector('h2,h3,.panel-title,.pencil-panel-title'); const text = el && el.textContent || ''; if (HIDDEN.some((x) => text.includes(x)) && !node.classList.contains('multi-product-panel')) node.style.display = 'none'; }); }
  function patchAccountSummary() {
    const wallet = stateSnapshot && stateSnapshot.wallet;
    if (!wallet) return;
    const username = wallet.username || wallet.user || 'joycar';
    const balance = _number(wallet.balance_pusd, 0) + _number(wallet.value_usd, 0);
    let box = document.querySelector('.mp-account-summary');
    const anchor = document.querySelector('.terminal-topbar') || document.querySelector('.topbar-controls');
    if (!box && anchor) { box = document.createElement('div'); box.className = 'mp-account-summary'; anchor.appendChild(box); }
    if (box) box.innerHTML = `<span>当前用户：<b>${esc(username)}</b></span><span>投资组合：<b>${money(balance)}</b></span>`;
    const cards = Array.from(document.querySelectorAll('.kpi-strip .kpi-card'));
    const balanceCard = cards[0];
    if (balanceCard) {
      balanceCard.dataset.kpiKind = 'balance';
      balanceCard.style.borderColor = '#d9a441';
      balanceCard.style.display = 'flex';
      balanceCard.style.flexDirection = 'column';
      balanceCard.style.alignItems = 'center';
      balanceCard.style.justifyContent = 'center';
      balanceCard.style.gap = '4px';
      balanceCard.style.textAlign = 'center';
      balanceCard.style.display = 'flex'; balanceCard.style.flexDirection = 'column'; balanceCard.style.alignItems = 'center'; balanceCard.style.justifyContent = 'center'; balanceCard.style.textAlign = 'center';
      balanceCard.style.boxShadow = 'inset 0 0 0 1px rgba(255,210,74,.28)';
      const mode = balanceCard.querySelector('.kpi-mode');
      const label = balanceCard.querySelector('.kpi-label');
      const value = balanceCard.querySelector('strong');
      const sub = balanceCard.querySelector('.kpi-sub');
      if (mode) { mode.textContent = '链上余额'; mode.style.color = '#ffd24a'; mode.style.textAlign = 'center'; }
      if (label) { label.textContent = '账户余额'; label.style.color = '#ffd24a'; label.style.textAlign = 'center'; label.style.fontWeight = '700'; }
      if (value) { value.textContent = money(balance); value.style.color = '#ffd24a'; value.style.fontSize = '28px'; value.style.fontWeight = '900'; value.style.textAlign = 'center'; }
      if (sub) { sub.textContent = ''; sub.style.display = 'none'; }
      balanceCard.setAttribute('role', 'button'); balanceCard.setAttribute('tabindex', '0'); balanceCard.setAttribute('aria-label', '查看充值与提现记录');
    }
    const roiCard = document.querySelector('.kpi-strip .kpi-card[data-kpi-kind="roi"]');
    if (roiCard) { roiCard.style.borderColor = '#a78bfa'; roiCard.style.boxShadow = 'inset 0 0 0 1px rgba(167,139,250,.35)'; const mode = roiCard.querySelector('.kpi-mode'); if (mode) mode.style.color = '#a78bfa'; }
    applyModuleColors();
  }
  function patchKpi(data, lane, label, agg) {
    const cards = Array.from(document.querySelectorAll('.kpi-strip .kpi-card'));
    if (!cards.length) return;
    const specs = [null,
      {kind:'hold', mode: lane === 'paper' ? '模拟持仓成本' : '持仓市值', value: agg.hold_cost_usd, heading: `${label} 持仓成本`, sub: `${label} 当前启用产品合计 · 点击查看持仓`},
      {kind:'pending', mode:'待结算 / 待兑换', value: agg.pending == null ? null : `${integer(agg.pending)} · ${money(agg.pending_notional_usd)}`, heading:`${label} 实时汇总`, sub:`${label} 当前启用产品合计 · 点击查看详情`},
      {kind:'pnl', mode:'累计净盈亏', value:agg.pnl_usd, heading:`${label} 净盈亏`, sub:`${label} 当前启用产品合计 · 点击查看每日详情`},
      {kind:'roi', mode:'每日收益率', value:pct(agg.today_roi_pct), heading:`${label} 每日收益率`, sub:`${label} 当前启用产品合计 · 点击查看每日收益率`},
      {kind:'win', mode:'每日已结算胜率', value:agg.today_win_rate == null ? null : `${Number(agg.today_win_rate).toFixed(1)}%`, heading:`${label} 已结算胜率`, sub:`${label} 当前启用产品合计 · 点击查看每日胜率`},
      {kind:'today', mode:'每日损益', value:agg.today_pnl_usd, heading:`${label} 每日损益`, sub:`${label} 当前启用产品合计 · 点击查看每日损益`}
    ];
    cards.forEach((card, i) => {
      const spec = specs[i]; if (!spec) return;
      const modeEl = card.querySelector('.kpi-mode'), labelEl = card.querySelector('.kpi-label'), valueEl = card.querySelector('strong'), subEl = card.querySelector('.kpi-sub');
      if (modeEl) modeEl.textContent = spec.mode;
      if (labelEl) { const rendered = typeof spec.value === 'number' ? money(spec.value, false) : (spec.value == null ? '--' : spec.value); labelEl.textContent = rendered; labelEl.classList.toggle('kpi-positive', num(spec.value) != null && num(spec.value) > 0); labelEl.classList.toggle('kpi-negative', num(spec.value) != null && num(spec.value) < 0); }
      if (valueEl) valueEl.textContent = spec.heading;
      if (subEl) subEl.textContent = spec.sub;
      card.dataset.kpiKind = spec.kind; card.dataset.lane = lane; card.dataset.source = 'products.aggregate'; card.style.minHeight = '108px'; card.style.overflow = 'visible'; if (modeEl) { modeEl.style.whiteSpace = 'nowrap'; modeEl.style.color = ({hold:'#72b7ff', pending:'#f8c15c', pnl:'#41d18b', roi:'#a78bfa', win:'#22d3ee', today:'#fb923c'})[spec.kind] || '#dbeafe'; modeEl.style.fontWeight = '800'; } if (labelEl) { const numeric = num(spec.value); const positive = spec.kind === 'pnl' || spec.kind === 'roi' || spec.kind === 'today' ? numeric > 0 : false; const negative = spec.kind === 'pnl' || spec.kind === 'roi' || spec.kind === 'today' ? numeric < 0 : false; labelEl.style.color = negative ? '#ff6f7d' : positive ? '#41d18b' : ({hold:'#72b7ff',pending:'#f8c15c',win:'#22d3ee'})[spec.kind] || '#e7edf7'; labelEl.style.fontWeight = '800'; labelEl.style.whiteSpace = spec.kind === 'pending' ? 'normal' : 'nowrap'; labelEl.style.lineHeight = '1.25'; labelEl.style.textShadow = '0 0 8px rgba(255,255,255,.12)'; } if (valueEl) { valueEl.style.color = '#dbeafe'; valueEl.style.fontWeight = '700'; } if (subEl) { subEl.style.color = '#cbd5e1'; subEl.style.opacity = '1'; subEl.style.fontWeight = '500'; }
    });
  }

  function applyModuleColors() {
    const colors = {hold:'#72b7ff', pending:'#f8c15c', pnl:'#41d18b', roi:'#a78bfa', win:'#22d3ee', today:'#fb923c'};
    document.querySelectorAll('.kpi-strip .kpi-card').forEach((card) => {
      const kind = card.dataset.kpiKind;
      const color = colors[kind];
      if (!color) return;
      card.style.borderColor = color;
      card.querySelectorAll('.kpi-mode,.kpi-sub').forEach((el) => { el.style.color = color; el.style.opacity = '1'; });
      const heading = card.querySelector('strong');
      if (heading) heading.style.color = color;
      const value = card.querySelector('.kpi-label');
      if (value) {
        const raw = String(value.textContent || '').replace(/[^0-9+-.]/g, '');
        const numeric = Number(raw);
        const signedKind = ['pnl','roi','today'].includes(kind);
        value.style.color = signedKind && Number.isFinite(numeric) ? (numeric < 0 ? '#ff6f7d' : '#41d18b') : color;
        value.style.opacity = '1';
      }
    });
    if (!root) return;
    const productElements = root.querySelectorAll('[data-product]');
    productElements.forEach((el) => { const c = productColor(el.dataset.product); el.style.setProperty('--product-color', c); if (el.matches('.mp-card')) { el.style.borderColor = c; el.style.boxShadow = `inset 3px 0 0 ${c}`; } else if (el.matches('.mp-tabs button')) { el.style.color = c; el.style.borderColor = c; } else if (el.matches('.product-cell,.mp-risk-products span')) { el.style.color = c; el.style.fontWeight = '700'; } });
    root.querySelectorAll('.mp-card .product-name').forEach((el) => { const p=el.closest('[data-product]'); if (p) el.style.color=productColor(p.dataset.product); });
    const moduleColors = {market:'#4ec0ff', risk:'#f8c15c', decisions:'#c084fc', orders:'#fb923c'};
    root.querySelectorAll('.mp-grid section[data-module-kind]').forEach((section) => { const c=moduleColors[section.dataset.moduleKind] || '#72b7ff'; section.style.borderColor=c; section.style.cursor='pointer'; section.style.setProperty('--module-color', c); section.querySelectorAll('h3').forEach((el)=>{el.style.color=c;}); section.querySelectorAll('.mp-table-wrap th').forEach((el)=>{el.style.color=c;}); });
    document.querySelectorAll('.mp-module-detail-dialog [data-product]').forEach((el)=>{const c=productColor(el.dataset.product); el.style.setProperty('--product-color',c); el.style.color=c;});
    const colorsBySection = ['market','risk','decisions','orders'];
    root.querySelectorAll('.mp-grid section').forEach((section, index) => {
      const kind = colorsBySection[index] || 'hold';
      const color = ({market:'#4ec0ff',risk:'#f8c15c',decisions:'#c084fc',orders:'#fb923c'})[kind] || colors[kind] || '#72b7ff';
      section.dataset.moduleKind = section.dataset.moduleKind || kind;
      section.style.borderColor = color;
      section.querySelectorAll('h3,.mp-risk,.mp-risk span,.mp-risk b,.mp-table-wrap th,.mp-table-wrap td').forEach((el) => {
        if (!el.classList.contains('pos') && !el.classList.contains('neg')) el.style.color = color;
      });
    });
  }
  function closeFundingModal() {
    const node = document.querySelector('.mp-funding-overlay');
    if (node) { try { node._fundingSocket?.close(); } catch (_) {} node.remove(); }
  }
  function showFundingModal(payload) {
    closeFundingModal();
    const rows = Array.isArray(payload && payload.records) ? payload.records : [];
    const body = rows.length ? rows.map((row) => {
      const direction = String(row.direction || '').toLowerCase();
      const incoming = direction === 'deposit';
      const amount = _number(row.amount_usd, _number(row.amount));
      const when = row.timestamp ? time(row.timestamp) : '--';
      const tx = String(row.tx_hash || '');
      const explorer = row.explorer_url || (tx ? `https://polygonscan.com/tx/${tx}` : '');
      const domain = String(row.domain || 'predictions').toLowerCase() === 'perps' ? 'Perps' : 'Predictions';
      const type = incoming ? '充值' : direction === 'withdrawal' ? '提现' : '划转';
      return `<tr><td>${esc(when)}</td><td>${esc(domain)}</td><td class="${incoming ? 'pos' : 'neg'}">${type}</td><td>${esc(row.asset || 'USDC')}</td><td class="${incoming ? 'pos' : 'neg'}">${incoming ? '+' : '-'}$${Math.abs(amount).toFixed(2)}</td><td>${explorer ? `<a href="${esc(explorer)}" target="_blank" rel="noopener">${esc(tx.slice(0,10) || '--')}…</a>` : '--'}</td></tr>`;
    }).join('') : `<tr><td colspan="6" class="mp-empty">${payload && payload.stale && payload.error ? esc(payload.error) : '暂无 Predictions 充值或提现记录'}</td></tr>`;
    const historyUrl = payload && payload.official_history_url || 'https://polymarket.com/zh/portfolio?tab=history';
    const perpsHistoryUrl = 'https://polymarket.com/zh/portfolio?view=perps&tab=history';
    const providers = payload && payload.providers || {};
    const perpsStatus = providers.perps && providers.perps.available ? '已接入' : '需官网会话授权';
    const predictionsStatus = providers.predictions && providers.predictions.available ? '已接入' : '暂不可用';
    const overlay = document.createElement('div');
    overlay.className = 'mp-funding-overlay';
    overlay.innerHTML = `<div class="mp-funding-dialog" role="dialog" aria-modal="true"><div class="mp-funding-head"><div><b>链上余额 · 充值与提现</b><span>仅显示官方明确标记的充值、提现和划转，不含开仓、平仓、兑换</span></div><button type="button" class="mp-funding-close" aria-label="关闭">×</button></div><div class="mp-funding-meta">钱包：${esc(payload && payload.wallet || '--')} · Predictions：${esc(predictionsStatus)} · Perps：${esc(perpsStatus)}${payload && payload.stale && payload.error ? ` · ${esc(payload.error)}` : ''}</div><div class="mp-funding-actions"><a href="${esc(historyUrl)}" target="_blank" rel="noopener">打开 Polymarket Predictions History</a><a href="${esc(perpsHistoryUrl)}" target="_blank" rel="noopener">打开 Polymarket Perps History</a></div><div class="mp-funding-note">${esc(payload && payload.note || 'Perps 充值、提现和划转需要官网登录会话，点击上方入口查看官方完整记录。')}</div><div class="mp-table-wrap mp-funding-table"><table><thead><tr><th>北京时间</th><th>域</th><th>类型</th><th>资产</th><th>金额</th><th>交易哈希</th></tr></thead><tbody>${body}</tbody></table></div></div>`;
    document.body.appendChild(overlay);
    overlay.querySelector('.mp-funding-close').addEventListener('click', closeFundingModal);
    overlay.addEventListener('mousedown', (event) => { if (event.target === overlay) closeFundingModal(); });
  }
  function openFundingModal() {
    if (fundingSnapshot && !fundingSnapshot.loading) {
      showFundingModal(fundingSnapshot);
      return;
    }
    const overlay = document.createElement('div');
    overlay.className = 'mp-funding-overlay';
    overlay.innerHTML = '<div class="mp-funding-dialog" role="dialog" aria-modal="true"><div class="mp-funding-head"><div><b>链上余额 · 充值与提现</b><span>正在读取链上记录，不含开仓、平仓、兑换</span></div><button type="button" class="mp-funding-close" aria-label="关闭">×</button></div><div class="mp-funding-meta">读取中…</div></div>';
    document.body.appendChild(overlay);
    overlay.querySelector('.mp-funding-close').addEventListener('click', closeFundingModal);
    overlay.addEventListener('mousedown', (event) => { if (event.target === overlay) closeFundingModal(); });
    fetch('/api/wallet/funding?limit=100', {cache:'no-store'}).then((response) => response.ok ? response.json() : response.json().then((x) => Promise.reject(new Error(x.detail || '读取失败')))).then((payload) => {
      if (payload && payload.loading) {
        const meta = document.querySelector('.mp-funding-meta');
        if (meta) meta.textContent = '链上查询进行中，等待 WebSocket 推送…';
        return null;
      }
      fundingSnapshot = payload;
      return payload;
    }).then((payload) => { if (payload) showFundingModal(payload); }).catch((error) => {
      const dialog = document.querySelector('.mp-funding-dialog');
      if (dialog) dialog.innerHTML = `<div class="mp-funding-head"><div><b>链上余额 · 充值与提现</b><span class="neg">读取失败：${esc(error.message || '链上接口不可用')}</span></div><button type="button" class="mp-funding-close" aria-label="关闭">×</button></div>`;
      document.querySelector('.mp-funding-close')?.addEventListener('click', closeFundingModal);
    });
  }
  function socketUrl(path) {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    return `${proto}://${location.host}${path}`;
  }
  function connectFunding() {
    try {
      const ws = new WebSocket(socketUrl('/api/ws/funding'));
      ws.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data);
          if (!payload || payload.loading) return;
          fundingSnapshot = payload;
          if (document.querySelector('.mp-funding-overlay')) showFundingModal(payload);
        } catch (_) {}
      };
      ws.onclose = () => setTimeout(connectFunding, 5000);
      ws.onerror = () => { try { ws.close(); } catch (_) {} };
    } catch (_) { setTimeout(connectFunding, 5000); }
  }
  function connectState() {
    try {
      const ws = new WebSocket(socketUrl('/api/ws/state'));
      ws.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data);
          if (payload) { stateSnapshot = payload; patchAccountSummary(); }
        } catch (_) {}
      };
      ws.onclose = () => { pull(); setTimeout(connectState, 5000); };
      ws.onerror = () => { try { ws.close(); } catch (_) {} };
    } catch (_) { setTimeout(connectState, 5000); }
  }
  function styleFunding() {
    if (document.getElementById('polyhustle-funding-style')) return;
    const s = document.createElement('style'); s.id = 'polyhustle-funding-style';
    s.textContent = `.terminal-topbar{position:relative}.mp-account-summary{pointer-events:none!important;position:absolute!important;right:10px;top:8px;margin:0!important;z-index:20;display:flex;align-items:center;gap:10px;color:#ffd24a;border:1px solid rgba(255,210,74,.65);background:rgba(9,16,28,.94);border-radius:6px;padding:6px 10px;font-size:10px;font-weight:700;white-space:nowrap}.mp-account-summary b{color:#ffd24a;font-size:12px}.mp-funding-overlay{position:fixed;inset:0;background:rgba(1,7,16,.75);z-index:10020;display:flex;align-items:center;justify-content:center;padding:16px}.mp-funding-dialog{width:min(900px,94vw);max-height:86vh;overflow:auto;background:#101827;border:1px solid #ffd24a;border-radius:12px;box-shadow:0 22px 70px rgba(0,0,0,.6);color:#e7edf7}.mp-funding-head{display:flex;align-items:center;justify-content:space-between;padding:14px 16px;border-bottom:1px solid #ffd24a}.mp-funding-head b{display:block;color:#ffd24a;font-size:15px}.mp-funding-head span{display:block;color:#ffd24a;font-size:10px;margin-top:4px}.mp-funding-close{background:transparent;color:#ffd24a;border:0;font-size:24px;cursor:pointer}.mp-funding-meta{padding:10px 16px;color:#ffd24a;font-size:10px;border-bottom:1px solid rgba(255,210,74,.35);word-break:break-all}.mp-funding-table{margin:0 16px 16px;max-height:55vh}.mp-funding-table th,.mp-funding-table td{color:#ffd24a}.mp-funding-table .pos{color:#41d18b!important}.mp-funding-table .neg{color:#ff6f7d!important}.mp-funding-table a{color:#ffd24a}.mp-funding-actions{display:flex;gap:10px;flex-wrap:wrap;padding:10px 16px 0}.mp-funding-actions a{color:#0b1220;background:#ffd24a;border:1px solid #ffd24a;border-radius:6px;padding:7px 10px;font-size:11px;font-weight:800;text-decoration:none}.mp-funding-actions a:hover{background:#ffe78a}.mp-funding-note{padding:8px 16px;color:#dbeafe;font-size:11px;line-height:1.45;border-bottom:1px solid rgba(255,210,74,.25)}.mp-grid section[data-module-kind="market"],.mp-grid section[data-module-kind="risk"],.mp-grid section[data-module-kind="decisions"],.mp-grid section[data-module-kind="orders"]{border-width:1px;transition:border-color .2s,box-shadow .2s}.mp-grid section[data-module-kind="market"]:hover,.mp-grid section[data-module-kind="risk"]:hover,.mp-grid section[data-module-kind="decisions"]:hover,.mp-grid section[data-module-kind="orders"]:hover{box-shadow:0 0 0 1px var(--module-color),0 8px 24px rgba(0,0,0,.2)}.mp-card .product-name,.mp-tabs button[data-product],.product-cell{color:var(--product-color)!important}.mp-risk-products{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px;margin-bottom:8px}.mp-risk-products span{display:block;padding:6px 8px;border:1px solid color-mix(in srgb,var(--product-color) 55%,#223653);border-radius:6px;background:#0b1220;font-size:11px}.mp-module-detail-overlay{position:fixed;inset:0;z-index:10030;display:flex;align-items:center;justify-content:center;background:rgba(1,7,16,.78);padding:16px}.mp-module-detail-dialog{width:min(1100px,95vw);max-height:88vh;overflow:auto;background:#101827;border:1px solid var(--module-color);border-radius:12px;box-shadow:0 22px 70px rgba(0,0,0,.6);color:#e7edf7}.mp-module-detail-head{display:flex;align-items:center;justify-content:space-between;padding:14px 16px;border-bottom:1px solid var(--module-color)}.mp-module-detail-head b{display:block;color:var(--module-color);font-size:15px}.mp-module-detail-head span{display:block;color:#cbd5e1;font-size:10px;margin-top:4px}.mp-module-detail-close{background:transparent;color:var(--module-color);border:0;font-size:24px;cursor:pointer}.mp-module-detail-dialog .mp-table-wrap{margin:12px 16px 16px;max-height:65vh}.mp-module-detail-dialog th{color:var(--module-color)}.mp-grid section[data-module-kind="hold"]{border-color:#72b7ff}.mp-grid section[data-module-kind="pending"]{border-color:#f8c15c}.mp-grid section[data-module-kind="roi"]{border-color:#a78bfa}.mp-grid section[data-module-kind="today"]{border-color:#fb923c}@media(max-width:900px){.mp-account-summary{position:relative!important;right:auto;top:auto;margin:6px 0 0!important;width:max-content;max-width:100%;white-space:normal}.terminal-topbar{display:flex;flex-wrap:wrap}}`;
    document.head.appendChild(s);
  }
  function style() { if (document.getElementById('polyhustle-multi-product-style')) return; const s = document.createElement('style'); s.id = 'polyhustle-multi-product-style'; s.textContent = `.multi-product-panel{margin:10px 16px;background:#101827;border:1px solid #29405b;border-radius:12px;padding:14px;color:#e7edf7;position:relative;z-index:2}.mp-title{display:flex;align-items:center;justify-content:space-between;gap:12px;border-bottom:1px solid #29405b;padding-bottom:9px}.mp-title b{display:block;color:#72b7ff;font-size:15px}.mp-title span,.mp-foot{display:block;color:#91a0b8;font-size:11px;margin-top:4px}.mp-badge{font-size:10px;color:#41d18b;border:1px solid #2b7657;border-radius:999px;padding:4px 8px}.pos{color:#41d18b}.neg{color:#ff6f7d!important}.mp-cards{display:grid;grid-template-columns:repeat(3,minmax(190px,1fr));gap:8px}.mp-card{appearance:none;text-align:left;color:#e7edf7;background:#0b1220;border:1px solid #263955;border-radius:8px;padding:10px;display:grid;gap:5px;cursor:pointer}.mp-card:hover,.mp-card:focus{border-color:#72b7ff;outline:none}.mp-card.is-stopped{opacity:.68}.mp-card-head{display:flex;justify-content:space-between;gap:8px}.mp-card-head strong{font-size:12px}.mp-card-head em{font-size:10px;color:#41d18b;font-style:normal;white-space:nowrap}.mp-card.is-stopped .mp-card-head em{color:#9ca3af}.mp-card-series,.mp-card-meta{font-size:10px;color:#91a0b8}.mp-card>b{font-size:19px}.mp-tabs{display:flex;flex-wrap:wrap;gap:6px;margin:12px 0}.mp-tabs button{background:#18263a;border:1px solid #2e4564;color:#b9c8de;border-radius:6px;padding:5px 9px;font-size:11px;cursor:pointer}.mp-tabs button.active{background:#27527c;color:#fff;border-color:#72b7ff}.mp-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-top:10px}.mp-grid section{background:#0b1220;border:1px solid #223653;border-radius:8px;padding:10px;min-width:0}.mp-grid h3{color:#a9cbf5;font-size:12px;margin:0 0 8px}.mp-table-wrap{overflow:auto;max-height:260px;overflow-anchor:none;overscroll-behavior:contain;scrollbar-gutter:stable both-edges}.mp-table-wrap table{min-width:max-content}.mp-order-filters{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:0 0 10px;color:#cbd5e1;font-size:11px}.mp-order-filters select,.mp-order-filters input,.mp-order-filters button{background:#18263a;border:1px solid #496b91;color:#dbeafe;border-radius:5px;padding:4px 7px;font-size:11px}.mp-order-filters button{cursor:pointer}.mp-table-wrap table{width:100%;border-collapse:collapse;font-size:10px}.mp-table-wrap th,.mp-table-wrap td{text-align:left;padding:5px 6px;border-bottom:1px solid rgba(255,255,255,.06);white-space:nowrap}.mp-table-wrap th{color:#91a0b8;font-weight:500;position:sticky;top:0;background:#0b1220}.mp-risk{display:grid;gap:8px;font-size:11px;color:#91a0b8}.mp-risk b{color:#e7edf7;font-weight:600}.mp-empty{padding:12px;color:#91a0b8;font-size:11px}.mp-foot{border-top:1px solid #223653;padding-top:8px}.mp-detail-extension{margin-top:12px;border-top:1px solid #223653;padding-top:10px}.mp-detail-title{color:#a9cbf5;font-size:12px;font-weight:600;margin-bottom:8px}.mp-detail-grid{display:grid;grid-template-columns:repeat(2,minmax(180px,1fr));gap:6px}.mp-detail-grid span{display:flex;justify-content:space-between;gap:8px;background:#0b1220;border:1px solid #223653;border-radius:6px;padding:6px;font-size:10px}.mp-detail-grid b{color:#e7edf7}.mp-detail-grid em{color:#91a0b8;font-style:normal}.mp-detail-toolbar{display:flex;align-items:center;gap:10px;flex-wrap:wrap;color:#91a0b8;font-size:11px;margin-bottom:10px}.mp-detail-toolbar select,.mp-detail-page{background:#18263a;border:1px solid #2e4564;color:#d8e4f5;border-radius:5px;padding:4px 7px;font-size:11px}.mp-detail-page:disabled{opacity:.45}.mp-detail-summary{display:grid;grid-template-columns:repeat(4,minmax(120px,1fr));gap:7px;margin-bottom:10px}.mp-detail-summary span{background:#0b1220;border:1px solid #223653;border-radius:6px;padding:7px}.mp-detail-summary i{display:block;color:#91a0b8;font-style:normal;font-size:10px}.mp-detail-summary b{display:block;margin-top:4px;font-size:14px}.mp-detail-grid b,.mp-detail-summary b{font-variant-numeric:tabular-nums}.fee{color:#fb923c!important}.metric-win{color:#22d3ee!important}.metric-loss{color:#ff6f7d!important}.metric-neutral{color:#cbd5e1!important}.metric-hold{color:#72b7ff!important;font-style:normal}.metric-pending{color:#f8c15c!important;font-style:normal}.kpi-strip .kpi-card:not(:first-child){display:flex;flex-direction:column;justify-content:center;gap:3px}.kpi-strip .kpi-card:not(:first-child) .kpi-mode{order:1;font-size:11px;font-weight:600;line-height:1.2}.kpi-strip .kpi-card:not(:first-child) .kpi-label{order:2;font-size:20px;line-height:1.1;font-weight:700}.kpi-strip .kpi-card:not(:first-child)>strong{order:3;font-size:10px;line-height:1.2;color:var(--txt-dim);font-weight:500}.kpi-strip .kpi-card:not(:first-child) .kpi-sub{order:4;font-size:9px;line-height:1.2}.kpi-strip .kpi-card[data-kpi-kind="hold"] .kpi-mode{color:#72b7ff}.kpi-strip .kpi-card[data-kpi-kind="pending"] .kpi-mode{color:#f8c15c}.kpi-strip .kpi-card[data-kpi-kind="pnl"] .kpi-mode{color:#41d18b}.kpi-strip .kpi-card[data-kpi-kind="roi"] .kpi-mode{color:#a78bfa}.kpi-strip .kpi-card[data-kpi-kind="win"] .kpi-mode{color:#22d3ee}.kpi-strip .kpi-card[data-kpi-kind="today"] .kpi-mode{color:#fb923c}.mp-strategy-config{margin-top:12px;background:#0b1220;border:1px solid #345276;border-radius:10px;padding:12px}.mp-strategy-head{display:flex;align-items:center;justify-content:space-between;gap:12px;border-bottom:1px solid #223653;padding-bottom:8px;margin-bottom:8px}.mp-strategy-head b{display:block;color:#f8c15c;font-size:14px}.mp-strategy-head span{display:block;color:#cbd5e1;font-size:10px;margin-top:3px}.mp-config-msg{color:#72b7ff!important;white-space:nowrap}.mp-config-list{display:grid;gap:7px}.mp-config-row{display:grid;grid-template-columns:minmax(150px,1fr) auto repeat(4,minmax(105px,1fr)) auto;align-items:center;gap:7px;background:#101827;border:1px solid #223653;border-radius:7px;padding:8px}.mp-config-product strong{display:block;color:#e7edf7;font-size:12px}.mp-config-product small{display:block;color:#cbd5e1;font-size:10px;margin-top:3px}.mp-config-modes{display:flex;gap:4px}.mp-config-toggle,.mp-config-save{border:1px solid #496b91;border-radius:5px;background:#18263a;color:#dbeafe;padding:5px 7px;font-size:10px;cursor:pointer;white-space:nowrap}.mp-config-toggle.active{background:#176b4d;border-color:#41d18b;color:#fff}.mp-config-toggle.live{background:#3a2830;color:#ffb4bb;border-color:#70424b}.mp-config-toggle:disabled{cursor:not-allowed;opacity:.8}.mp-config-save{background:#27527c;border-color:#72b7ff;color:#fff}.mp-config-row label{display:flex;align-items:center;gap:3px;color:#cbd5e1;font-size:10px;white-space:nowrap}.mp-config-row input{width:72px;min-width:0;background:#0b1220;border:1px solid #496b91;border-radius:4px;color:#fff;padding:5px 4px;font-size:11px}.mp-config-row em{font-style:normal;color:#f8c15c}@media(max-width:1100px){.mp-config-row{grid-template-columns:minmax(150px,1fr) auto repeat(2,minmax(105px,1fr))}.mp-config-row label:nth-of-type(n+3){grid-column:span 1}}@media(max-width:700px){.mp-strategy-head{align-items:flex-start;flex-direction:column}.mp-config-row{grid-template-columns:1fr 1fr}.mp-config-product{grid-column:1 / -1}.mp-config-modes{grid-column:1 / -1}.mp-config-row label{justify-content:space-between}.mp-config-save{grid-column:1 / -1}}.mp-account-summary{display:flex;align-items:center;gap:10px;color:#ffd24a;border:1px solid rgba(255,210,74,.55);border-radius:6px;padding:5px 9px;margin-left:8px;font-size:10px;font-weight:700;white-space:nowrap}.mp-account-summary b{color:#ffd24a;font-size:12px}.kpi-strip .kpi-card[data-kpi-kind="balance"]{border-color:#d9a441!important}.kpi-strip .kpi-card[data-kpi-kind="roi"]{border-color:#a78bfa!important;box-shadow:inset 0 0 0 1px rgba(167,139,250,.35)}.mp-six-statuses{display:flex!important;flex-wrap:wrap;gap:4px;align-items:center;max-width:760px!important}.mp-status-chip{display:inline-flex;align-items:center;border-radius:5px;padding:4px 6px;font-size:9px;font-weight:700;line-height:1.1;white-space:nowrap}.mp-status-chip.paper{color:#d7ffe8;background:#12643f;border:1px solid #31d68b}.mp-status-chip.stopped{color:#cbd5e1;background:#252c36;border:1px solid #657180}.mp-status-chip.live{color:#e0efff;background:#164c87;border:1px solid #55a7ff}.mp-six-popover{position:fixed!important;left:50%!important;top:50%!important;right:auto!important;transform:translate(-50%,-50%)!important;width:min(1050px,94vw)!important;max-height:90vh!important;overflow:auto!important;z-index:10000!important}.mp-six-popover .mp-legacy-six-host{width:100%}.mp-six-popover .mp-strategy-config{margin:0;background:#101827;border:0;width:100%}.mp-six-popover .mp-config-row{grid-template-columns:minmax(180px,1.6fr) auto repeat(4,minmax(110px,1fr)) auto}.mp-product-daily-overlay{display:none;position:fixed;inset:0;background:rgba(1,7,16,.72);z-index:10001;align-items:center;justify-content:center;padding:16px}.mp-product-daily-overlay.is-open{display:flex}.mp-product-daily-dialog{width:min(980px,94vw);max-height:88vh;overflow:auto;background:#101827;border:1px solid #496b91;border-radius:12px;box-shadow:0 22px 70px rgba(0,0,0,.55);color:#e7edf7}.mp-product-daily-head{display:flex;align-items:center;justify-content:space-between;padding:13px 16px;border-bottom:1px solid #29405b}.mp-product-daily-head b{display:block;color:#72b7ff;font-size:15px}.mp-product-daily-head span{display:block;color:#cbd5e1;font-size:10px;margin-top:4px}.mp-product-daily-close{background:transparent;color:#b9c8de;border:0;font-size:24px;cursor:pointer}.mp-product-daily-summary{display:grid;grid-template-columns:repeat(5,minmax(110px,1fr));gap:7px;padding:12px 16px}.mp-product-daily-summary span{background:#0b1220;border:1px solid #223653;border-radius:6px;padding:7px}.mp-product-daily-summary i{display:block;color:#cbd5e1;font-style:normal;font-size:10px}.mp-product-daily-summary b{display:block;margin-top:4px;font-size:14px}.mp-product-daily-table{margin:0 16px 16px;max-height:440px}.mp-product-daily-table th{color:#dbeafe}.mp-product-daily-table td{font-size:11px}.mp-card{border-color:var(--product-accent)!important;box-shadow:inset 3px 0 0 var(--product-accent)}.mp-card-head strong,.mp-card-series{color:var(--product-accent)}.mp-tabs button{border-color:var(--product-accent);color:var(--product-accent)}.mp-tabs button.active{background:color-mix(in srgb,var(--product-accent) 18%,#18263a);border-color:var(--product-accent);color:#fff}.mp-module-clickable{cursor:pointer;transition:box-shadow .15s ease,transform .15s ease}.mp-module-clickable:hover,.mp-module-clickable:focus-visible{box-shadow:0 0 0 1px currentColor,0 8px 24px rgba(0,0,0,.28);transform:translateY(-1px);outline:none}.mp-module-detail-overlay{position:fixed;inset:0;z-index:10005;background:rgba(1,7,16,.78);display:flex;align-items:center;justify-content:center;padding:16px}.mp-module-detail-dialog{width:min(1080px,94vw);max-height:88vh;overflow:auto;background:#101827;border:1px solid #496b91;border-radius:12px;box-shadow:0 22px 70px rgba(0,0,0,.6);color:#e7edf7}.mp-module-detail-content{padding:12px 16px 16px}.mp-product-cell{font-weight:800}.mp-account-summary{pointer-events:none!important}.live-token-input{pointer-events:auto!important;position:relative!important;z-index:100!important;width:180px!important;min-width:180px!important}@media(max-width:900px){.mp-six-popover .mp-config-row{grid-template-columns:1fr 1fr}.mp-product-daily-summary{grid-template-columns:repeat(2,minmax(110px,1fr))}}.pencil-asset-card,.pencil-board-main{display:none!important}@media(max-width:1100px){.mp-cards{grid-template-columns:repeat(2,minmax(180px,1fr))}}@media(max-width:700px){.mp-detail-summary{grid-template-columns:repeat(2,minmax(120px,1fr))}.mp-grid{grid-template-columns:1fr}.mp-cards{grid-template-columns:1fr}.mp-title{align-items:flex-start;flex-direction:column}}`; document.head.appendChild(s); }
  function pull() { Promise.all([fetch('/api/products', {cache:'no-store'}), fetch('/api/multiproduct/config', {cache:'no-store'}), fetch('/api/state', {cache:'no-store'})]).then(async ([productsResponse, configResponse, stateResponse]) => { const d = productsResponse.ok ? await productsResponse.json() : null; if (configResponse.ok) strategyConfig = await configResponse.json(); updateTopbarLiveBadge(strategyConfig); if (stateResponse.ok) stateSnapshot = await stateResponse.json(); if (d) render(d); }).catch(() => {}); }
  function connect() { try { const proto = location.protocol === 'https:' ? 'wss' : 'ws'; const ws = new WebSocket(`${proto}://${location.host}/api/ws/products`); ws.onmessage = (e) => { try { render(JSON.parse(e.data)); } catch (_) {} }; ws.onclose = () => { pull(); setTimeout(connect, 5000); }; ws.onerror = () => { try { ws.close(); } catch (_) {} }; } catch (_) { pull(); setTimeout(connect, 5000); } }
  style();
  styleFunding();
  ensureTokenInput();
  setInterval(ensureTokenInput, 1000);


  // KPI cards keep their historical detail overlays, while product modules
  // use bindModuleDetails above for product-scoped history.
  document.addEventListener('click', (event) => {
    const card = event.target && event.target.closest ? event.target.closest('.kpi-strip .kpi-card') : null;
    if (!card || !latest) return;
    const cards = Array.from(document.querySelectorAll('.kpi-strip .kpi-card'));
    const index = cards.indexOf(card);
    if (index === 0) { openFundingModal(); return; }
    detailState.kind = index === 3 ? 'pnl' : index === 4 ? 'roi' : index === 5 ? 'win' : index === 6 ? 'today' : 'positions';
    detailState.page = 0; detailState.month = '';
    const a = activeLane(latest);
    let tries = 0;
    const timer = setInterval(() => { decorateDetails(latest, a.lane, detailState.kind); if (++tries >= 12) clearInterval(timer); }, 250);
  }, true);
  pull(); connect(); connectState(); connectFunding();
})();

