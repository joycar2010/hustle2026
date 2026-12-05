#!/usr/bin/env python3
"""Small read-only dashboard for the isolated PolyDex P2/P3 test lane."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from typing import Any

P1 = Path(os.getenv("P1_STATE_DIR", "/var/lib/poly-dex-test/p1")) / "state.json"
P2P3 = Path(os.getenv("P2P3_STATE_DIR", "/var/lib/poly-dex-test/p2-p3")) / "state.json"
P1_DB = Path(os.getenv("P1_DB_PATH", "/var/lib/poly-dex-test/p1/crypto-paper.db"))
P2P3_DB = Path(os.getenv("P2P3_DB_PATH", "/var/lib/poly-dex-test/p2-p3/p2-p3.db"))
PAPER_ONLY = True

# The production console consumes a single state document.  This adapter keeps
# that contract while making the test lane's paper ledger the sole source of
# truth.  No private account, wallet, or L2 credential is read here.
AGENTS = (
    ("desk", "台长调度", ("desk", "head_of_desk", "台长调度")),
    ("search", "机会猎手", ("search", "机会猎手")),
    ("whale", "聪明钱跟踪", ("whale", "聪明钱跟踪")),
    ("shill", "舆情验证", ("shill", "舆情验证")),
    ("risk", "风控合规", ("risk", "风控合规")),
    ("sniper", "订单执行", ("sniper", "订单执行")),
    ("exit", "仓位管理", ("exit", "仓位管理")),
    ("rug", "熔断兜底", ("rug", "熔断兜底")),
)

HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>PolyDexTest · P2/P3 Paper 控制台</title>
<style>
body{margin:0;background:#080b12;color:#e7edf7;font:14px system-ui,-apple-system,"Segoe UI",sans-serif}main{max-width:1180px;margin:0 auto;padding:24px}h1{font-size:22px;margin:0 0 4px}.sub{color:#8290a8;margin-bottom:20px}.kpis{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}.card{background:#111827;border:1px solid #263349;border-radius:10px;padding:14px}.label{color:#91a0b8;font-size:12px}.value{font-size:23px;font-weight:700;margin-top:6px}.ok{color:#41d18b}.warn{color:#f8c15c}.bad{color:#ff6675}.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:14px}.row{display:flex;justify-content:space-between;padding:8px 0;border-bottom:1px solid #1e293b}.row:last-child{border:0}.pill{padding:2px 7px;border-radius:99px;font-size:11px;background:#25324a}.paper{color:#72b7ff}.muted{color:#8290a8}table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:7px;border-bottom:1px solid #1e293b;font-size:12px}th{color:#91a0b8;font-weight:500}@media(max-width:750px){main{padding:14px}.kpis,.grid{grid-template-columns:1fr 1fr}.grid{display:block}.card{margin-bottom:12px}}
</style></head><body><main>
<h1>PolyDexTest · P2/P3 Paper 控制台</h1><div class="sub">公共行情只读 · 所有资产 Paper / Watch-only · <span id="updated">加载中</span></div>
<div class="kpis"><div class="card"><div class="label">运行模式</div><div id="mode" class="value paper">PAPER</div></div><div class="card"><div class="label">P1 有效市场</div><div id="markets" class="value">-</div></div><div class="card"><div class="label">P2 风控资产</div><div id="risk" class="value">-</div></div><div class="card"><div class="label">P3 Paper 观察市场</div><div id="p3" class="value">-</div></div></div>
<div class="grid"><section class="card"><h3>P2 风控快照</h3><div id="riskRows" class="muted">加载中…</div></section><section class="card"><h3>P3 资产适配</h3><div id="p3Rows" class="muted">加载中…</div></section></div>
<section class="card" style="margin-top:14px"><h3>Paper 运行边界</h3><div class="row"><span>钱包私钥 / L2 凭证</span><b class="ok">未加载</b></div><div class="row"><span>真实下单路径</span><b class="ok">禁用</b></div><div class="row"><span>结算源</span><span class="muted">仅记录公开来源，逐资产审核</span></div></section>
</main><script>
const esc=x=>String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function refresh(){try{const [a,b]=await Promise.all([fetch('/api/p1').then(r=>r.json()),fetch('/api/p2-p3').then(r=>r.json())]);const assets=a.assets||{};const valid=Object.values(assets).reduce((n,x)=>n+(x.markets||0),0);const risk=b.p2?.assets||{};const p3=b.p3||{};const p3n=Object.values(p3).reduce((n,x)=>n+(x.markets||0),0);document.querySelector('#markets').textContent=valid;document.querySelector('#risk').textContent=Object.keys(risk).length;document.querySelector('#p3').textContent=p3n;document.querySelector('#updated').textContent='更新 '+new Date().toLocaleTimeString();document.querySelector('#riskRows').innerHTML=Object.entries(risk).map(([k,v])=>`<div class="row"><span>${esc(k)} <small class="muted">波动 ${Number(v.volatility||0).toFixed(4)} · 点差 ${Number(v.spread||0).toFixed(3)}</small></span><b class="${v.status==='ALLOW'?'ok':v.status==='BLOCK'?'bad':'warn'}">${esc(v.status)}</b></div>`).join('')||'<span class="muted">等待 P1 数据</span>';document.querySelector('#p3Rows').innerHTML=Object.entries(p3).filter(([,v])=>v.markets).map(([k,v])=>`<div class="row"><span>${esc(k)} <small class="muted">${esc(v.category)}</small></span><b class="paper">${v.markets} · PAPER</b></div>`).join('')||'<span class="muted">暂无匹配的资产市场</span>';}catch(e){document.querySelector('#updated').textContent='数据暂不可用'}}refresh();setInterval(refresh,15000);
</script></body></html>"""


def read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"status": "stale", "error": "snapshot unavailable"}


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _rows(db_path: Path, query: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Read a bounded set of rows without creating or mutating a database."""
    if not db_path.exists():
        return []
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(query, args).fetchall()]
    except (OSError, sqlite3.Error):
        return []


def _p1_rows() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    decisions = _rows(P1_DB, """
        SELECT id,ts,asset,slug,condition_id,side,token_id,action,reason,
               t_remaining,ask,ask_size,dry_run
        FROM decisions ORDER BY id DESC LIMIT 250
    """)
    orders = _rows(P1_DB, """
        SELECT id,ts,asset,slug,condition_id,side,token_id,size,price,status,
               settled_ts,pnl,dry_run,settlement_source,settlement_verified
        FROM paper_orders ORDER BY id DESC LIMIT 250
    """)
    quotes = _rows(P1_DB, """
        SELECT asset,condition_id,token_id,ts,ask,ask_size,bid,bid_size
        FROM quotes ORDER BY id DESC LIMIT 2000
    """)
    return decisions, orders, quotes


def _market_slug(row: dict[str, Any]) -> str:
    return str(row.get("slug") or row.get("market_slug") or "")


def _decision_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row.get("id"), "ts": _number(row.get("ts")),
        "asset": row.get("asset"), "market_slug": _market_slug(row),
        "condition_id": row.get("condition_id"), "side": row.get("side"),
        "token_id": row.get("token_id"), "action": row.get("action") or "SKIP",
        "reason": row.get("reason") or "", "t_remaining": row.get("t_remaining"),
        "ask_price": row.get("ask"), "ask_size": row.get("ask_size"),
        "dry_run": 1,
    }


def _order_view(row: dict[str, Any]) -> dict[str, Any]:
    status = str(row.get("status") or "OPEN").lower()
    result = {"won": "WON", "lost": "LOST"}.get(status, "PENDING")
    if status == "open":
        result = "PENDING"
    size = _number(row.get("size"))
    return {
        "id": row.get("id"), "ts": _number(row.get("ts")),
        "asset": row.get("asset"), "market_slug": _market_slug(row),
        "condition_id": row.get("condition_id"), "side": row.get("side"),
        "token_id": row.get("token_id"), "size": size,
        "filled_size": size if status in {"won", "lost", "filled", "matched"} else 0.0,
        "price": _number(row.get("price")), "status": status,
        "result": result, "settled_ts": row.get("settled_ts"),
        "pnl": row.get("pnl"), "dry_run": 1,
        "settlement_source": row.get("settlement_source"),
        "settlement_verified": bool(row.get("settlement_verified")),
    }


def _latest_quotes(quotes: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    latest: dict[str, dict[str, float]] = {}
    for row in quotes:
        asset = str(row.get("asset") or "").upper()
        if not asset or asset in latest:
            continue
        bid, ask = row.get("bid"), row.get("ask")
        if bid is None and ask is None:
            continue
        bid_n, ask_n = _number(bid), _number(ask)
        latest[asset] = {
            "bid": bid_n, "ask": ask_n,
            "mid": (bid_n + ask_n) / 2 if bid is not None and ask is not None else _number(ask if ask is not None else bid),
        }
    return latest


def _price_history(quotes: list[dict[str, Any]], asset: str, limit: int = 180) -> list[dict[str, float]]:
    """Return a small midpoint series for the console's Paper charts."""
    rows = [row for row in quotes if str(row.get("asset") or "").upper() == asset.upper()]
    rows.sort(key=lambda row: _number(row.get("ts")))
    points: list[dict[str, float]] = []
    for row in rows[-limit:]:
        bid, ask = row.get("bid"), row.get("ask")
        if bid is None and ask is None:
            continue
        points.append({"ts": _number(row.get("ts")), "price": (_number(bid) + _number(ask)) / 2 if bid is not None and ask is not None else _number(ask if ask is not None else bid)})
    return points


def _pnl(orders: list[dict[str, Any]]) -> dict[str, Any]:
    settled = [r for r in orders if str(r.get("status") or "").upper() in {"WON", "LOST"}]
    wins = sum(str(r.get("status") or "").upper() == "WON" for r in settled)
    losses = sum(str(r.get("status") or "").upper() == "LOST" for r in settled)
    realized = sum(_number(r.get("pnl")) for r in settled)
    pending = sum(str(r.get("status") or "").upper() == "OPEN" for r in orders)
    # This is a Paper ledger metric.  The period is UTC midnight; the UI can
    # label it explicitly and must not mistake it for a production wallet PnL.
    now = datetime.now(timezone.utc)
    period = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    daily = sum(_number(r.get("pnl")) for r in settled if _number(r.get("settled_ts") or r.get("ts")) >= period)
    return {
        "realized_usd": realized, "daily_realized_usd": daily,
        "wins": wins, "losses": losses, "pending": pending,
        "period_start_ts": period, "mode": "paper",
    }


def _asset_registry(p1: dict, p2: dict, orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for asset, item in (p1.get("assets") or {}).items():
        result[str(asset).upper()] = {
            "asset": str(asset).upper(), "category": "crypto", "mode": "paper",
            "paper_only": True, "markets": int(item.get("markets") or 0),
            "orders": int(item.get("orders_new") or 0), "status": "PAPER",
        }
    for asset, item in (p2.get("p3") or {}).items():
        key = str(asset).upper()
        entry = result.setdefault(key, {"asset": key, "mode": "paper", "paper_only": True, "orders": 0})
        # P3 is a registry/watch layer.  It must not erase an active P1 Paper
        # market or its order count when the same symbol has no P3 match.
        entry.update({"category": item.get("category") or entry.get("category") or "watch",
                      "markets": max(int(entry.get("markets") or 0), int(item.get("markets") or 0)),
                      "status": "PAPER_WATCH" if item.get("paper_only", True) else "PAPER"})
    for row in orders:
        key = str(row.get("asset") or "").upper()
        if key:
            result.setdefault(key, {"asset": key, "category": "unknown", "mode": "paper", "paper_only": True, "markets": 0, "orders": 0})["orders"] += 1
    return sorted(result.values(), key=lambda x: x["asset"])


def _agent_status(p1: dict, p2: dict, decisions: list[dict[str, Any]], orders: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    heartbeat = max(_number(p1.get("heartbeat_ts")), _number(p2.get("heartbeat_ts")))
    age = time.time() - heartbeat if heartbeat else float("inf")
    running = bool(heartbeat and age < 600)
    queue = len([d for d in decisions if time.time() - _number(d.get("ts")) < 300])
    status = "running" if running else "offline"
    out: dict[str, dict[str, Any]] = {}
    for role, label, _keys in AGENTS:
        # No fabricated heartbeats: all cards share the actual Paper worker
        # heartbeat, while permissions remain role-specific and read-only.
        out[role] = {
            "status": status, "mode": "paper", "live_enabled": False,
            "heartbeat_ts": heartbeat or None, "queue_depth": queue if role in {"desk", "search", "risk"} else 0,
            "market": "多品类 Paper" if running else "未启用",
            "detail": f"{label}：测试实例 Paper-only；无私钥、无真实下单权限",
        }
    return out


def build_state() -> dict[str, Any]:
    p1 = read(P1)
    p2 = read(P2P3)
    decisions_raw, orders_raw, quotes = _p1_rows()
    decisions = [_decision_view(row) for row in decisions_raw]
    orders = [_order_view(row) for row in orders_raw]
    open_orders = [row for row in orders if row["status"] == "open"]
    positions = [{
        "id": row["id"], "title": row["market_slug"], "outcome": row.get("side"),
        "size": row["size"], "curPrice": row["price"],
        "currentValue": row["size"] * row["price"], "asset": row.get("asset"),
        "mode": "paper", "dry_run": 1,
    } for row in open_orders]
    pnl = _pnl(orders_raw)
    latest = _latest_quotes(quotes)
    btc_history = _price_history(quotes, "BTC")
    eth_history = _price_history(quotes, "ETH")
    risk_assets = (p2.get("p2") or {}).get("assets") or {}
    risk_state = "BLOCKED" if any(v.get("status") == "BLOCK" for v in risk_assets.values()) else ("OK" if risk_assets else "UNKNOWN")
    all_assets = _asset_registry(p1, p2, orders)
    heartbeat = max(_number(p1.get("heartbeat_ts")), _number(p2.get("heartbeat_ts")))
    return {
        "mode": "paper", "bot_mode": "paper", "paper_only": True, "live_enabled": False,
        "live_disabled_reason": "PolyDexTest 测试实例固定 Paper-only",
        "heartbeat_ts": heartbeat or None, "updated_ts": time.time(),
        "bot_running": bool(heartbeat and time.time() - heartbeat < 600),
        "wallet": {"balance_pusd": 0.0, "paper_balance_usd": 0.0, "source": "paper ledger"},
        "pnl": pnl, "orders": orders, "decisions": decisions, "positions": positions,
        "settled_positions": [], "pending": pnl["pending"],
        "risk_snapshot": {
            "state": risk_state, "position_count": len(positions),
            "position_value_usd": sum(x["currentValue"] for x in positions),
            "open_orders": len(open_orders), "open_order_notional_usd": sum(x.get("size", 0.0) * x.get("curPrice", x.get("price", 0.0)) for x in open_orders),
            "exposure_ratio": None, "daily_realized_usd": pnl["daily_realized_usd"],
            "max_daily_loss_fraction": None, "max_open_positions": 2,
            "mode": "paper", "assets": risk_assets,
        },
        "risk_state": risk_state, "service_modes": {key: {"enabled": True, "live_enabled": False, "mode": "paper"} for key in ("BTC", "ETH", "WEATHER", "SPORTS")},
        "agent_status": _agent_status(p1, p2, decisions, orders),
        "assets": all_assets, "asset_registry": all_assets,
        "p3": p2.get("p3") or {}, "p2": p2.get("p2") or {},
        "btc_signal": {"current_price": latest.get("BTC", {}).get("mid"), "delta_usd": None, "mode": "paper"},
        "eth_signal": {"current_price": latest.get("ETH", {}).get("mid"), "delta_usd": None, "mode": "paper"},
        "btc_price_history": btc_history, "eth_price_history": eth_history,
        "book_up": {}, "book_down": {}, "eth_book_up": {}, "eth_book_down": {}, "eth_market": {},
        "weather": [], "sports": [], "errors": list(p1.get("errors") or []) + list(p2.get("errors") or []),
        "config": {"min_entry_price": 0.0, "max_entry_price": 0.55, "max_orders_per_hour": 0,
                   "max_open_positions": 2, "one_side_per_market": True, "order_fixed_notional_usd": 2.0},
        "llm": {"usage": llm_usage(), "settings": {"enabled": False, "advisor_enabled": False}},
        "data_sources": {"p1_state": str(P1), "p2_p3_state": str(P2P3), "paper_db": str(P1_DB)},
    }


def llm_usage() -> dict[str, Any]:
    return {"enabled": False, "mode": "paper", "ts": time.time(), "models": [
        {"slot": "primary", "name": "GPT-6-Astra", "model": "GPT-6-Astra", "total_tokens": 0, "last_tokens": 0, "calls": 0, "configured": False},
        {"slot": "secondary", "name": "Grok", "model": "Grok", "total_tokens": 0, "last_tokens": 0, "calls": 0, "configured": False},
    ]}


def _query_values(raw_path: str) -> dict[str, str]:
    parsed = parse_qs(urlparse(raw_path).query, keep_blank_values=True)
    return {key: (values[-1] if values else "") for key, values in parsed.items()}


def _page(rows: list[dict[str, Any]], query: dict[str, str]) -> tuple[list[dict[str, Any]], int, int, int]:
    try:
        offset = max(0, int(query.get("offset", "0")))
    except ValueError:
        offset = 0
    try:
        limit = min(200, max(1, int(query.get("limit", "20"))))
    except ValueError:
        limit = 20
    return rows[offset:offset + limit], len(rows), offset, limit


def _orders_page(query: dict[str, str]) -> dict[str, Any]:
    state = build_state()
    lane = query.get("lane", "all").lower()
    asset = query.get("asset", "").upper()
    rows = list(state["orders"])
    if lane == "paper":
        rows = [row for row in rows if row.get("dry_run", 1) != 0]
    elif lane == "live":
        rows = [row for row in rows if row.get("dry_run", 1) == 0]
    if asset:
        rows = [row for row in rows if str(row.get("asset") or "").upper() == asset]
    rows, total, offset, limit = _page(rows, query)
    return {"mode": "paper", "live_enabled": False, "rows": rows,
            "orders": rows, "total": total, "offset": offset, "limit": limit,
            "lane": lane, "asset": asset or None}


def _daily_page(query: dict[str, str]) -> dict[str, Any]:
    state = build_state()
    lane = query.get("lane", "paper").lower()
    asset = query.get("asset", "").upper()
    # The test ledger is Paper-only.  A live query is valid but intentionally
    # returns an empty lane rather than mixing Paper results into it.
    rows = state["orders"] if lane != "live" else []
    if asset:
        rows = [row for row in rows if str(row.get("asset") or "").upper() == asset]
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        result = str(row.get("result") or "").upper()
        if result not in {"WON", "LOST"}:
            continue
        ts = _number(row.get("settled_ts") or row.get("ts"))
        # The display day follows the test's Beijing accounting convention.
        local_day = (datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=8)).date().isoformat()
        bucket = buckets.setdefault(local_day, {"day": local_day, "pnl_usd": 0.0, "wins": 0, "losses": 0})
        bucket["pnl_usd"] += _number(row.get("pnl"))
        bucket["wins" if result == "WON" else "losses"] += 1
    ordered = [buckets[key] for key in sorted(buckets, reverse=True)]
    page, total, offset, limit = _page(ordered, query)
    return {"mode": "paper", "live_enabled": False, "lane": lane, "asset": asset or None,
            "rows": page, "total_days": total, "offset": offset, "limit": limit,
            "capital_base_usd": 0.0, "trading_timezone": "Asia/Shanghai"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        return

    def send_json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def paper_only(self) -> None:
        self.send_json({
            "error": "paper_only",
            "detail": "PolyDexTest is a read-only Paper-only environment; live trading and configuration writes are disabled.",
            "mode": "paper", "live_enabled": False,
        }, 403)

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            body = HTML.encode()
            self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body); return
        if path == "/health":
            self.send_json({"status": "ok", "mode": "paper", "ts": time.time()}); return
        if path == "/api/p1":
            self.send_json(read(P1)); return
        if path == "/api/p2-p3":
            self.send_json(read(P2P3)); return
        if path == "/api/state":
            self.send_json(build_state()); return
        if path == "/api/orders":
            self.send_json(_orders_page(_query_values(self.path))); return
        if path == "/api/decisions":
            self.send_json({"mode": "paper", "decisions": build_state()["decisions"]}); return
        if path == "/api/pnl/daily":
            self.send_json(_daily_page(_query_values(self.path))); return
        if path == "/api/assets":
            state = build_state()
            self.send_json({"mode": "paper", "live_enabled": False, "assets": state["assets"], "asset_registry": state["asset_registry"], "p3": state["p3"]}); return
        if path == "/api/llm/usage":
            self.send_json(llm_usage()); return
        if path == "/api/settings":
            self.send_json({"enabled": False, "advisor_enabled": False, "paper_only": True,
                            "primary": {"enabled": False, "provider": "", "base_url": "", "model": "GPT-6-Astra", "api_key_configured": False},
                            "secondary": {"enabled": False, "provider": "", "base_url": "", "model": "Grok", "api_key_configured": False}}); return
        if path == "/api/settings/llm":
            self.send_json({"enabled": False, "advisor_enabled": False, "paper_only": True,
                            "primary": {"enabled": False, "provider": "", "base_url": "", "model": "GPT-6-Astra", "api_key_configured": False, "timeout_sec": 30, "max_tokens": 512, "temperature": 0.2, "system_prompt": ""},
                            "secondary": {"enabled": False, "provider": "", "base_url": "", "model": "Grok", "api_key_configured": False, "timeout_sec": 30, "max_tokens": 512, "temperature": 0.2, "system_prompt": ""}}); return
        self.send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        # This includes /api/live/{asset}, order actions, model settings,
        # operator-token writes, and every future mutating API by default.
        self.paper_only()

    def do_PUT(self) -> None:  # noqa: N802
        self.paper_only()

    def do_PATCH(self) -> None:  # noqa: N802
        self.paper_only()

    def do_DELETE(self) -> None:  # noqa: N802
        self.paper_only()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Operator-Token")
        self.end_headers()

    def do_HEAD(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/", "/index.html", "/health", "/api/p1", "/api/p2-p3", "/api/state", "/api/orders", "/api/decisions", "/api/pnl/daily", "/api/assets", "/api/llm/usage", "/api/settings", "/api/settings/llm"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8" if path in ("/", "/index.html") else "application/json; charset=utf-8")
            self.end_headers()
            return
        self.send_response(404); self.end_headers()


def main() -> None:
    import argparse
    parser = argparse.ArgumentParser(); parser.add_argument("--host", default=os.getenv("P2P3_DASHBOARD_HOST", "127.0.0.1")); parser.add_argument("--port", type=int, default=int(os.getenv("P2P3_DASHBOARD_PORT", "8787"))); args = parser.parse_args()
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
