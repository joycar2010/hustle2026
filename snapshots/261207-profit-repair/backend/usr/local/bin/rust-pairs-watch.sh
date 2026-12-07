#!/bin/bash
# rust-pairs-watch (2026-07-07): hedging_pairs 配置变更时自动重启 hustle-rust-engine。
# 背景: rust 行情引擎的交易对清单仅启动时 load_pairs 一次(BTC/PAXG两次实证新建对
# 无行情), 本定时器每5分钟对配置做哈希, 变更即重启(约2秒, 前端WS自动重连)。
# Python 侧已有进程内热重载(binance_ws _symbol_watch), 无需重启。
set -u
STATE=/var/tmp/rust_pairs.hash
HASH=$(PGPASSWORD=Lk106504 psql -h 127.0.0.1 -U postgres -d postgres -Atc "
  SELECT md5(string_agg(hp.pair_code||':'||sa.symbol||':'||sb.symbol||':'||hp.is_active||':'||hp.conversion_factor, ',' ORDER BY hp.pair_code))
  FROM hedging_pairs hp
  JOIN platform_symbols sa ON hp.symbol_a_id=sa.id
  JOIN platform_symbols sb ON hp.symbol_b_id=sb.id" 2>/dev/null)
[ -z "$HASH" ] && exit 0   # DB不可达: 静默跳过, 绝不重启
if [ -f "$STATE" ]; then
  OLD=$(cat "$STATE")
  if [ "$HASH" != "$OLD" ]; then
    logger -t rust-pairs-watch "hedging_pairs changed ($OLD -> $HASH), restarting hustle-rust-engine"
    systemctl restart hustle-rust-engine
  fi
fi
echo "$HASH" > "$STATE"
