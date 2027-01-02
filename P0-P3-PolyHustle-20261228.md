# PolyHustle P0-P3 多产品 Paper 改造记录

- 时间：2026-12-28 UTC
- 域名：polyhustle.hustle2026.xyz
- 模式：PAPER_ONLY=true，LIVE_TRADING_ENABLED=false
- P0 回滚快照：/home/ec2-user/polyhustle-backups/p0-20261228T113544Z

## 产品白名单

- BTC5M A-late-edge-v2
- ETH5M
- BTC15M LE
- SOL5M
- XRP5M
- BNB5M

天气和体育产品入口已关闭，原源码和历史数据保留，未删除。

## 执行层

- BTC 主 Paper 服务已切换到 polytest 的 btc5m_a_v2 late_edge 配置。
- 其余五个产品使用独立 Paper Worker 和独立 SQLite ledger。
- mixed_order_router.py 提供共享 Paper 混合订单审计路由，所有记录以 product_id 隔离。
- 未启用真实签名、真实 CLOB 下单或钱包资金操作。

## Dashboard 与前端

- /api/products 返回产品列表、产品级收益、胜率、手续费、决策数、成交数、运行状态和总计。
- /api/ws/products 每秒推送同一产品状态，前端通过 multi-product.js 订阅。
- 前端新增多产品组合净值、产品卡片、Paper 状态、总计和天气/体育关闭提示。

## 验证

- 六个产品 API 条目均返回 running=true。
- 产品 WebSocket 返回 6 个产品，mode=paper，paper_only=true。
- BTC 主 Paper Worker 日志确认 product=btc5m_a_v2。
- 其他 Worker 日志均为对应系列，未发现真实订单调用。
- P0 快照可用于回滚。

## 运行限制

本次完成的是 Paper 多产品接入和共享审计路由。真实混合签名下单仍保持关闭。需要先运行 48–72 小时，核对成交、手续费、滑点、最低下单量、结算源 freshness、产品级日亏损和全局敞口，再单独确认实盘切换。
