from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from datetime import datetime, time as dt_time, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ROOT = Path(os.getenv("POLYHUSTLE_ROOT", "/home/ec2-user/polyhustle-hft"))
DATA_DIR = Path(os.getenv("POLYHUSTLE_PRODUCT_DATA", str(ROOT / "multiproduct" / "data")))
BEIJING = ZoneInfo("Asia/Shanghai")
PAPER_BANKROLL = float(os.getenv("PAPER_BANKROLL_USD", "200"))

PRODUCTS: tuple[dict[str, Any], ...] = (
    {"product_id": "btc5m_a_v2", "label": "BTC5M A-late-edge-v2", "asset": "BTC", "series": "btc-up-or-down-5m", "db": "paper_btc5m_a_v2.db", "service": "polyhustle-product-btc5m-a.service"},
    {"product_id": "eth5m", "label": "ETH5M", "asset": "ETH", "series": "eth-up-or-down-5m", "db": "paper_eth5m.db", "service": "polyhustle-product-eth5m.service"},
    {"product_id": "btc15m_le", "label": "BTC15M LE", "asset": "BTC", "series": "btc-up-or-down-15m", "db": "paper_btc15m.db", "service": "polyhustle-product-btc15m-le.service"},
    {"product_id": "sol5m", "label": "SOL5M", "asset": "SOL", "series": "sol-up-or-down-5m", "db": "paper_sol5m.db", "service": "polyhustle-product-sol5m.service"},
    {"product_id": "xrp5m", "label": "XRP5M", "asset": "XRP", "series": "xrp-up-or-down-5m", "db": "paper_xrp5m.db", "service": "polyhustle-product-xrp5m.service"},
    {"product_id": "bnb5m", "label": "BNB5M", "asset": "BNB", "series": "bnb-up-or-down-5m", "db": "paper_bnb5m.db", "service": "polyhustle-product-bnb5m.service"},
)

CONFIG_PATH = DATA_DIR.parent / "config.json"

# Product controls are kept separately from worker environment variables.  The
# dashboard can safely persist Paper switches and sizing without exposing any
# wallet or execution secret.  Live remains hard-locked by the instance gate.
_DEFAULT_PRODUCT_CONFIG: dict[str, dict[str, Any]] = {
    profile["product_id"]: {
        "paper_enabled": True,
        "live_enabled": False,
        "order_amount_usd": 15.0,
        "daily_loss_fraction": 0.20,
        "daily_profit_fraction": 0.0,
        "capital_base_usd": PAPER_BANKROLL,
        # Live lane is explicit and remains conservative until an operator
        # changes it through the authenticated dashboard.
        "live_order_amount_usd": 5.0,
        "live_daily_loss_fraction": 0.015,
        "live_daily_profit_fraction": 0.03,
        "live_max_orders": 1,
        "live_max_shares": 5.0,
        "live_max_notional_usd": 5.0,
    }
    for profile in PRODUCTS
}

def load_product_config() -> dict[str, Any]:
    current: dict[str, Any] = {k: dict(v) for k, v in _DEFAULT_PRODUCT_CONFIG.items()}
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        items = raw.get("products", raw) if isinstance(raw, dict) else {}
        if isinstance(items, dict):
            for product_id, values in items.items():
                if product_id in current and isinstance(values, dict):
                    current[product_id].update(values)
    except (FileNotFoundError, OSError, ValueError, TypeError):
        pass
    for product_id, values in current.items():
        values["paper_enabled"] = bool(values.get("paper_enabled", True))
        # ``live_enabled`` is an operator intent flag only.  The execution
        # worker still requires the independent global preflight gates
        # (PAPER_ONLY=false, LIVE_TRADING_ENABLED, LIVE_EXECUTION_ENABLED,
        # credentials, canary and signed adapters) before it can submit.
        values["live_enabled"] = bool(values.get("live_enabled", False))
        for key, default, low, high in (("order_amount_usd", 15.0, 1.0, 10000.0), ("daily_loss_fraction", 0.20, 0.001, 1.0), ("daily_profit_fraction", 0.0, 0.0, 1.0), ("capital_base_usd", PAPER_BANKROLL, 1.0, 1000000000.0),
                                      ("live_order_amount_usd", 5.0, 1.0, 10000.0), ("live_daily_loss_fraction", 0.015, 0.001, 1.0),
                                      ("live_daily_profit_fraction", 0.03, 0.0, 1.0), ("live_max_orders", 1, 1, 5),
                                      ("live_max_shares", 5.0, 5.0, 5.0), ("live_max_notional_usd", 5.0, 1.0, 10000.0)):
            try:
                number = float(values.get(key, default))
            except (TypeError, ValueError):
                number = default
            values[key] = max(low, min(high, number))
    return {"products": current, "updated_at": time.time()}

def save_product_config(products: dict[str, dict[str, Any]]) -> dict[str, Any]:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    normalized = load_product_config()["products"]
    for product_id, values in products.items():
        if product_id in normalized and isinstance(values, dict):
            normalized[product_id].update(values)
    payload = {"version": 1, "updated_at": time.time(), "products": normalized}
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
    return {"products": normalized, "updated_at": payload["updated_at"]}



def _active(service: str) -> bool:
    try:
        return subprocess.run(["systemctl", "is-active", "--quiet", service], timeout=1).returncode == 0
    except Exception:
        return False


def _live_unit_active(product_id: str) -> bool:
    """Return the systemd state for an isolated Live product worker."""
    return _active(f"polyhustle-live@{product_id}.service")


def _control_env() -> dict[str, str]:
    """Read the mode gate from .env without relying on dashboard process env."""
    values: dict[str, str] = {}
    try:
        for raw in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return values


def _live_mode() -> tuple[bool, set[str]]:
    env = _control_env()
    gates = all(str(env.get(key, "")).lower() in {"1", "true", "yes", "on"}
                for key in ("LIVE_TRADING_ENABLED", "LIVE_EXECUTION_ENABLED"))
    paper_only = str(env.get("PAPER_ONLY", "true")).lower() in {"1", "true", "yes", "on"}
    active_live = {p["product_id"] for p in PRODUCTS if _live_unit_active(p["product_id"])}
    return bool(gates and not paper_only and active_live), active_live


def _lane_projection(data: dict[str, Any], *, running: bool) -> dict[str, Any]:
    """Keep only the metrics that the UI uses for a product lane."""
    return {**data, "running": bool(running), "status": "running" if running else "stopped"}


def _beijing_day_start() -> float:
    now = datetime.now(BEIJING)
    return datetime.combine(now.date(), dt_time.min, tzinfo=BEIJING).timestamp()


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _market_windows(events: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Expose the latest observed asks for the dashboard's three time windows.

    The worker event stream is the source of truth for Paper quotes.  A missing
    quote remains null so the UI can show ``--`` instead of manufacturing a
    zero-priced market.
    """
    now = time.time()
    out: dict[str, dict[str, Any]] = {}
    # Keep the dashboard's short-window quote aligned with the worker's
    # five-minute markets.  The UI reads ``market_windows['5m']`` directly.
    # Omitting this key made the 5-minute column render ``--`` even while
    # decision events contained valid bid/ask observations.
    for name, seconds in (("5m", 300), ("15m", 900), ("1h", 3600), ("today", None)):
        if seconds is None:
            day_start = _beijing_day_start()
            rows = [r for r in events if _number(r.get("ts")) >= day_start]
        else:
            rows = [r for r in events if now - _number(r.get("ts")) <= seconds]
        rows = [r for r in rows if r.get("up_ask") is not None or r.get("down_ask") is not None]
        latest = rows[0] if rows else {}
        out[name] = {
            "up_ask": latest.get("up_ask"),
            "down_ask": latest.get("down_ask"),
            "samples": len(rows),
            "last_ts": _number(latest.get("ts"), 0.0) if latest else None,
        }
    return out


def _event_rows(db: sqlite3.Connection, since: float | None = None, limit: int = 240) -> list[dict[str, Any]]:
    try:
        query = "select id,ts,kind,payload from events"
        args: tuple[Any, ...] = ()
        if since is not None:
            query += " where ts >= ?"
            args = (since,)
        query += " order by id desc limit ?"
        args = (*args, limit)
        out: list[dict[str, Any]] = []
        for row in db.execute(query, args).fetchall():
            try:
                payload = json.loads(row[3] or "{}")
            except (TypeError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            payload.update({"id": row[0], "ts": _number(row[1]), "kind": row[2]})
            out.append(payload)
        return out
    except sqlite3.Error:
        return []


def _unique_market_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Choose one canonical position per market for strategy statistics.

    Duplicate historical orders stay visible in detail rows. Statistics use
    one canonical row per market, preferring an open row over a settled row.
    """
    chosen: dict[str, dict[str, Any]] = {}
    settled = {"WON", "LOST", "SETTLED", "CLOSED", "EXPIRED", "RESOLVED", "REDEEMED", "REDEEMED_SUCCESS"}
    for row in reversed(rows):
        key = str(row.get("market_slug") or row.get("condition_id") or row.get("id") or "")
        if not key:
            key = f"row:{len(chosen)}"
        current = chosen.get(key)
        if current is None:
            chosen[key] = row
            continue
        cur_open = str(current.get("status") or "").upper() not in settled
        row_open = str(row.get("status") or "").upper() not in settled
        if row_open and not cur_open:
            chosen[key] = row
    return list(chosen.values())


def _read_db(path: Path) -> dict[str, Any]:
    empty = {"orders": 0, "decisions": 0, "wins": 0, "losses": 0, "pending": 0, "open_position_count": 0, "hold_cost_usd": 0.0, "pending_notional_usd": 0.0, "pnl_usd": 0.0, "settled_net_pnl_usd": 0.0, "economic_net_pnl_usd": 0.0, "display_net_pnl_usd": 0.0, "pending_fee_usd": 0.0, "expected_payout_usd": 0.0, "settlement_status": "none", "economic_pnl_estimate": False, "fees_usd": 0.0, "today_pnl_usd": 0.0, "today_wins": 0, "today_losses": 0, "last_ts": None, "history": [], "daily": [], "decisions_rows": [], "orders_rows": []}
    if not path.exists():
        return empty
    db: sqlite3.Connection | None = None
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        db.row_factory = sqlite3.Row
        tables = {str(r[0]) for r in db.execute("select name from sqlite_master where type='table'")}
        day_start = _beijing_day_start()
        positions: list[dict[str, Any]] = []
        if "positions" in tables:
            cols = {str(r[1]) for r in db.execute("pragma table_info(positions)")}
            select_cols = [c for c in ("id", "opened_ts", "closed_ts", "market_slug", "condition_id", "side", "token_id", "size", "entry_price", "exit_price", "pnl_usd", "pnl_net_usd", "fee_usd", "status", "strategy") if c in cols]
            if select_cols:
                positions = [dict(r) for r in db.execute(f"select {','.join(select_cols)} from positions order by id desc limit 5000").fetchall()]
        settled_statuses = {"WON", "LOST", "SETTLED", "CLOSED", "EXPIRED", "RESOLVED", "REDEEMED", "REDEEMED_SUCCESS"}
        stats_positions = _unique_market_rows(positions)
        settled = [r for r in stats_positions if str(r.get("status") or "").upper() in settled_statuses]
        pending_rows = [r for r in stats_positions if str(r.get("status") or "").upper() not in settled_statuses]
        def pnl(row: dict[str, Any]) -> float:
            return _number(row.get("pnl_net_usd"), _number(row.get("pnl_usd")))
        def cost(row: dict[str, Any]) -> float:
            return _number(row.get("size")) * _number(row.get("entry_price"))
        def won(row: dict[str, Any]) -> bool:
            status = str(row.get("status") or "").upper()
            return status == "WON" or (status in settled_statuses and pnl(row) > 0)
        def lost(row: dict[str, Any]) -> bool:
            status = str(row.get("status") or "").upper()
            return status == "LOST" or (status in settled_statuses and pnl(row) < 0)
        wins = sum(won(r) for r in settled)
        losses = sum(lost(r) for r in settled)
        realized = sum(pnl(r) for r in settled)
        fees = sum(_number(r.get("fee_usd")) for r in stats_positions)
        hold_cost = sum(cost(r) for r in pending_rows)
        pending_fee = sum(_number(r.get("fee_usd")) for r in pending_rows)
        events = _event_rows(db, limit=5000)
        resolution_by_position = {}
        for event in events:
            if str(event.get("kind")) != "resolve_pending_redeem":
                continue
            try:
                event_position = int(event.get("position_id"))
            except (TypeError, ValueError):
                continue
            winner = str(event.get("winner") or "").upper()
            if winner:
                resolution_by_position[event_position] = winner
        expected_payout = 0.0
        resolved_pending = 0
        for pending in pending_rows:
            try:
                position_key = int(pending.get("id"))
            except (TypeError, ValueError):
                position_key = -1
            winner = resolution_by_position.get(position_key, "")
            if winner:
                resolved_pending += 1
                if winner == str(pending.get("side") or "").upper():
                    expected_payout += _number(pending.get("size"))
        economic_net = realized + expected_payout - hold_cost - pending_fee
        settlement_status = ("redeem_pending" if resolved_pending else ("open" if pending_rows else "settled"))
        economic_estimate = bool(pending_rows)
        today_rows = [r for r in settled if _number(r.get("closed_ts")) >= day_start]
        today_pnl = sum(pnl(r) for r in today_rows)
        today_wins = sum(won(r) for r in today_rows)
        today_losses = sum(lost(r) for r in today_rows)
        daily_map: dict[str, dict[str, Any]] = {}
        for row in settled:
            closed_ts = _number(row.get("closed_ts"), _number(row.get("opened_ts"), 0.0))
            if not closed_ts:
                continue
            day = datetime.fromtimestamp(closed_ts, BEIJING).date().isoformat()
            item = daily_map.setdefault(day, {"day": day, "gross_pnl_usd": 0.0, "pnl_usd": 0.0, "net_pnl_usd": 0.0, "fees_usd": 0.0, "wins": 0, "losses": 0, "orders": 0})
            item["gross_pnl_usd"] += _number(row.get("pnl_usd"), pnl(row))
            item["pnl_usd"] += pnl(row)
            item["net_pnl_usd"] += pnl(row)
            item["fees_usd"] += _number(row.get("fee_usd"))
            item["wins"] += int(won(row))
            item["losses"] += int(lost(row))
            item["orders"] += 1
        daily = sorted(daily_map.values(), key=lambda item: item["day"], reverse=True)
        events = events[:300]
        decisions_rows = [r for r in events if str(r.get("kind")) == "decision"][:120]
        history = []
        for row in decisions_rows[:180]:
            if row.get("up_ask") is None and row.get("down_ask") is None:
                continue
            history.append({"ts": _number(row.get("ts")), "market_slug": row.get("market_slug") or row.get("slug"), "up_ask": row.get("up_ask"), "down_ask": row.get("down_ask"), "side": row.get("side"), "action": row.get("action"), "t_remaining": row.get("t_remaining")})
        order_rows = []
        for r in positions[:120]:
            item = {k: r.get(k) for k in ("id", "opened_ts", "closed_ts", "market_slug", "side", "size", "entry_price", "exit_price", "status", "pnl_net_usd", "pnl_usd", "fee_usd")}
            try:
                row_id = int(r.get("id"))
            except (TypeError, ValueError):
                row_id = -1
            winner = resolution_by_position.get(row_id, "")
            row_cost = cost(r)
            row_fee = _number(r.get("fee_usd"))
            row_expected = _number(r.get("size")) if winner and winner == str(r.get("side") or "").upper() else 0.0
            row_settled = str(r.get("status") or "").upper() in settled_statuses
            duplicate_market = sum(1 for q in positions if str(q.get("market_slug") or q.get("condition_id") or "") == str(r.get("market_slug") or r.get("condition_id") or "")) > 1
            item.update({
                "duplicate_market": duplicate_market,
                "settled_net_pnl_usd": round(pnl(r), 6) if row_settled else None,
                "economic_net_pnl_usd": round(pnl(r) if row_settled else row_expected - row_cost - row_fee, 6),
                "settlement_status": "settled" if row_settled else ("redeem_pending" if winner else "open"),
                "economic_pnl_estimate": not row_settled,
            })
            order_rows.append(item)
        last_ts = max([_number(r.get("ts")) for r in events] + [_number(r.get("opened_ts")) for r in positions] + [0])
        return {"orders": len(stats_positions), "order_count": len(positions), "market_count": len(stats_positions), "duplicate_orders": max(0, len(positions) - len(stats_positions)), "decisions": len(decisions_rows), "wins": wins, "losses": losses, "pending": len(pending_rows), "open_position_count": len(pending_rows), "hold_cost_usd": round(hold_cost, 6), "pending_notional_usd": round(hold_cost, 6), "pending_fee_usd": round(pending_fee, 6), "expected_payout_usd": round(expected_payout, 6), "pnl_usd": round(realized, 6), "settled_net_pnl_usd": round(realized, 6), "economic_net_pnl_usd": round(economic_net, 6), "display_net_pnl_usd": round(economic_net if pending_rows else realized, 6), "settlement_status": settlement_status, "economic_pnl_estimate": economic_estimate, "fees_usd": round(fees, 6), "today_pnl_usd": round(today_pnl, 6), "today_wins": today_wins, "today_losses": today_losses, "last_ts": last_ts, "history": history, "daily": daily, "market_windows": _market_windows(events), "decisions_rows": decisions_rows, "orders_rows": order_rows}
    except Exception as exc:
        empty["error"] = str(exc)
        return empty
    finally:
        if db is not None:
            db.close()


_LIVE_CAPITAL_CACHE: dict[str, Any] = {"ts": 0.0, "value": 0.0}

def _live_wallet_capital_base(default: float = 0.0) -> float:
    """Read the current pUSD wallet balance with a short cache.

    Live ROI must use one wallet-level denominator. Product capital settings
    remain sizing controls and are never summed as if they were separate cash.
    """
    now = time.time()
    cached = _number(_LIVE_CAPITAL_CACHE.get("value"), 0.0)
    if cached > 0 and now - _number(_LIVE_CAPITAL_CACHE.get("ts"), 0.0) < 10.0:
        return cached
    explicit = _number(os.getenv("LIVE_CAPITAL_BASE_USD"), 0.0)
    if explicit > 0:
        _LIVE_CAPITAL_CACHE.update(ts=now, value=explicit)
        return explicit
    url = str(os.getenv("CAPITAL_STATE_URL") or "").strip()
    if url:
        try:
            from urllib.request import urlopen
            with urlopen(url, timeout=0.6) as response:
                payload = json.loads(response.read().decode("utf-8"))
            wallet = payload.get("wallet") if isinstance(payload, dict) else {}
            value = _number((wallet or {}).get("balance_pusd"), _number(payload.get("balance_pusd") if isinstance(payload, dict) else None, 0.0))
            if value > 0:
                _LIVE_CAPITAL_CACHE.update(ts=now, value=value)
                return value
        except Exception:
            pass
    configured = _number(os.getenv("LIVE_CONFIGURED_CAPITAL_USD"), 0.0)
    value = configured if configured > 0 else default
    if value > 0:
        _LIVE_CAPITAL_CACHE.update(ts=now, value=value)
    return value


def _lane(rows: list[dict[str, Any]], *, shared_capital_base: bool = False) -> dict[str, Any]:
    aggregate = {"orders": sum(r["orders"] for r in rows), "order_count": sum(r.get("order_count", r["orders"]) for r in rows), "market_count": sum(r.get("market_count", r["orders"]) for r in rows), "duplicate_orders": sum(r.get("duplicate_orders", 0) for r in rows), "decisions": sum(r["decisions"] for r in rows), "wins": sum(r["wins"] for r in rows), "losses": sum(r["losses"] for r in rows), "pending": sum(r["pending"] for r in rows), "open_position_count": sum(r.get("open_position_count", r["pending"]) for r in rows), "hold_cost_usd": round(sum(r["hold_cost_usd"] for r in rows), 6), "pending_notional_usd": round(sum(r["pending_notional_usd"] for r in rows), 6), "pnl_usd": round(sum(r["pnl_usd"] for r in rows), 6), "settled_net_pnl_usd": round(sum(_number(r.get("settled_net_pnl_usd"), r.get("pnl_usd")) for r in rows), 6), "economic_net_pnl_usd": round(sum(_number(r.get("economic_net_pnl_usd"), r.get("pnl_usd")) for r in rows), 6), "display_net_pnl_usd": round(sum(_number(r.get("display_net_pnl_usd"), r.get("pnl_usd")) for r in rows), 6), "pending_fee_usd": round(sum(_number(r.get("pending_fee_usd")) for r in rows), 6), "expected_payout_usd": round(sum(_number(r.get("expected_payout_usd")) for r in rows), 6), "fees_usd": round(sum(r["fees_usd"] for r in rows), 6), "today_pnl_usd": round(sum(r["today_pnl_usd"] for r in rows), 6), "today_wins": sum(r["today_wins"] for r in rows), "today_losses": sum(r["today_losses"] for r in rows), "capital_base_usd": round((_live_wallet_capital_base(max((_number(r.get("capital_base_usd"), PAPER_BANKROLL) for r in rows), default=PAPER_BANKROLL)) if shared_capital_base else sum(_number(r.get("capital_base_usd"), PAPER_BANKROLL) for r in rows)), 6)}
    total = aggregate["wins"] + aggregate["losses"]
    aggregate["win_rate"] = round(aggregate["wins"] / total * 100, 4) if total else None
    aggregate["today_win_rate"] = round(aggregate["today_wins"] / (aggregate["today_wins"] + aggregate["today_losses"]) * 100, 4) if aggregate["today_wins"] + aggregate["today_losses"] else None
    aggregate["roi_pct"] = round(aggregate["pnl_usd"] / aggregate["capital_base_usd"] * 100, 4) if aggregate["capital_base_usd"] else None
    aggregate["today_roi_pct"] = round(aggregate["today_pnl_usd"] / aggregate["capital_base_usd"] * 100, 4) if aggregate["capital_base_usd"] else None
    return aggregate



def snapshot() -> dict[str, Any]:
    """Return Paper and Live lanes, selecting the active lane atomically.

    Paper history remains available under ``paper`` for audit, while the
    dashboard's aggregate and detailed rows switch to Live only after the
    coordinator has started at least one gated Live worker.
    """
    live_mode, active_live_ids = _live_mode()
    product_config = load_product_config()["products"]
    rows: list[dict[str, Any]] = []
    lane_rows: dict[str, list[dict[str, Any]]] = {"paper": [], "live": []}
    lane_history: dict[str, list[dict[str, Any]]] = {"paper": [], "live": []}
    lane_decisions: dict[str, list[dict[str, Any]]] = {"paper": [], "live": []}
    lane_orders: dict[str, list[dict[str, Any]]] = {"paper": [], "live": []}
    lane_daily: dict[str, dict[str, dict[str, Any]]] = {"paper": {}, "live": {}}

    def add_daily(lane: str, items: list[dict[str, Any]]) -> None:
        target = lane_daily[lane]
        for item in items:
            day = str(item.get("day"))
            agg = target.setdefault(day, {"day": day, "gross_pnl_usd": 0.0, "pnl_usd": 0.0, "net_pnl_usd": 0.0, "fees_usd": 0.0, "wins": 0, "losses": 0, "orders": 0})
            for key in ("gross_pnl_usd", "pnl_usd", "net_pnl_usd", "fees_usd"):
                agg[key] += _number(item.get(key))
            for key in ("wins", "losses", "orders"):
                agg[key] += int(_number(item.get(key)))

    for profile in PRODUCTS:
        product_id = profile["product_id"]
        controls = product_config.get(product_id, _DEFAULT_PRODUCT_CONFIG[product_id])
        paper_running = bool(_active(profile["service"]) and controls.get("paper_enabled", True))
        live_running = bool(product_id in active_live_ids and controls.get("live_enabled", False))
        paper_data = _read_db(DATA_DIR / profile["db"])
        # Prefer the product-isolated Live ledger. Keep a read-only fallback
        # for the pre-fix BTC worker ledger so a controlled migration cannot
        # hide historical decisions.
        live_path = DATA_DIR / f"live_{product_id}.db"
        if product_id == "btc5m_a_v2" and not live_path.exists():
            legacy_path = DATA_DIR / "live_btc5m.db"
            if legacy_path.exists():
                live_path = legacy_path
        live_data = _read_db(live_path)
        capital = _number(controls.get("capital_base_usd"), PAPER_BANKROLL)

        def decorate(data: dict[str, Any], *, running: bool, lane: str) -> dict[str, Any]:
            out = dict(data)
            out.update({"product_id": product_id, "label": profile["label"], "asset": profile["asset"], "series": profile["series"], "mode": lane, "running": running, "status": "running" if running else ("stopped" if out.get("error") is None else "error"), "capital_base_usd": capital})
            total = out["wins"] + out["losses"]
            out["win_rate"] = round(out["wins"] / total * 100, 4) if total else None
            today_total = out["today_wins"] + out["today_losses"]
            out["today_win_rate"] = round(out["today_wins"] / today_total * 100, 4) if today_total else None
            out["roi_pct"] = round(out["pnl_usd"] / capital * 100, 4) if capital else None
            out["today_roi_pct"] = round(out["today_pnl_usd"] / capital * 100, 4) if capital else None
            return out

        paper = decorate(paper_data, running=paper_running, lane="paper")
        live = decorate(live_data, running=live_running, lane="live")
        # In Live mode the Paper coordinator is intentionally stopped, so its
        # event stream is stale.  Keep the top-level product row's quote
        # windows sourced from the active Live ledger.  The UI reads
        # ``product.market_windows`` from this row, while the Paper and Live
        # accounting fields remain isolated below.
        if live_running:
            live_windows = live.get("market_windows")
            if isinstance(live_windows, dict) and any(
                isinstance(item, dict) and item.get("last_ts")
                for item in live_windows.values()
            ):
                paper["market_windows"] = live_windows
        # P3 shadow lanes are isolated from the active Paper aggregate.  They
        # are exposed for comparison only and can never enable Live routing.
        shadow_service = {
            "btc15m_le": "polyhustle-shadow-btc15m-le.service",
            "sol5m": "polyhustle-shadow-sol5m.service",
            "xrp5m": "polyhustle-shadow-xrp5m.service",
            "bnb5m": "polyhustle-shadow-bnb5m.service",
        }.get(product_id)
        shadow = None
        if shadow_service:
            shadow_path = DATA_DIR / f"shadow_{product_id}.db"
            shadow_data = _read_db(shadow_path)
            shadow = decorate(shadow_data, running=_active(shadow_service), lane="paper_shadow")
            shadow["shadow"] = True
            shadow["baseline_db"] = profile["db"]
            shadow["db"] = shadow_path.name
        paper["paper_enabled"] = bool(controls.get("paper_enabled", True))
        paper["live_enabled"] = bool(controls.get("live_enabled", False))
        paper["config"] = dict(controls)
        live["paper_enabled"] = bool(controls.get("paper_enabled", True))
        live["live_enabled"] = bool(controls.get("live_enabled", False))
        live["config"] = dict(controls)
        paper["paper"] = {k: paper[k] for k in ("hold_cost_usd", "pending_notional_usd", "pnl_usd", "fees_usd", "roi_pct", "win_rate", "today_pnl_usd", "today_roi_pct", "today_wins", "today_losses", "today_win_rate")}
        # ``live`` is explicit so the browser never has to infer a source from
        # the global mode or accidentally mix Paper rows into Live details.
        paper["live"] = live
        if shadow is not None:
            paper["shadow"] = shadow
        rows.append(paper)

        for lane, data, running in (("paper", paper, paper_running), ("live", live, live_running)):
            for item in data.get("history", []):
                item = dict(item); item.update({"product_id": product_id, "label": profile["label"], "lane": lane}); lane_history[lane].append(item)
            for item in data.get("decisions_rows", []):
                item = dict(item); item.update({"product_id": product_id, "label": profile["label"], "lane": lane}); lane_decisions[lane].append(item)
            for item in data.get("orders_rows", []):
                item = dict(item); item.update({"product_id": product_id, "label": profile["label"], "lane": lane}); lane_orders[lane].append(item)
            if running:
                lane_rows[lane].append(data)
                add_daily(lane, data.get("daily", []))

    for lane in ("paper", "live"):
        lane_history[lane].sort(key=lambda x: _number(x.get("ts")), reverse=True)
        lane_decisions[lane].sort(key=lambda x: _number(x.get("ts")), reverse=True)
        lane_orders[lane].sort(key=lambda x: _number(x.get("opened_ts")), reverse=True)

    paper_aggregate = _lane(lane_rows["paper"])
    live_aggregate = _lane(lane_rows["live"], shared_capital_base=True)
    lane = "live" if live_mode else "paper"
    aggregate = live_aggregate if lane == "live" else paper_aggregate
    active_ids = sorted(active_live_ids if live_mode else {r["product_id"] for r in lane_rows["paper"]})
    inactive_ids = sorted(str(r.get("product_id")) for r in rows if str(r.get("product_id")) not in set(active_ids))
    daily = sorted(lane_daily[lane].values(), key=lambda item: item["day"], reverse=True)
    return {
        "mode": lane,
        "active_lane": lane,
        "paper_only": not live_mode,
        "generated_at": time.time(),
        "products": rows,
        "by_product": {r["product_id"]: (r["live"] if live_mode else r["paper"]) for r in rows},
        "aggregate": aggregate,
        "lanes": {"paper": paper_aggregate, "live": live_aggregate},
        "portfolio": {"hold_cost_usd": aggregate["hold_cost_usd"], "pending_notional_usd": aggregate["pending_notional_usd"], "pnl_usd": aggregate["pnl_usd"], "settled_net_pnl_usd": aggregate.get("settled_net_pnl_usd", aggregate["pnl_usd"]), "economic_net_pnl_usd": aggregate.get("economic_net_pnl_usd", aggregate["pnl_usd"]), "display_net_pnl_usd": aggregate.get("display_net_pnl_usd", aggregate["pnl_usd"]), "pending_fee_usd": aggregate.get("pending_fee_usd", 0.0), "expected_payout_usd": aggregate.get("expected_payout_usd", 0.0), "roi_pct": aggregate["roi_pct"], "today_pnl_usd": aggregate["today_pnl_usd"], "win_rate": aggregate["win_rate"]},
        "history": lane_history[lane][:600],
        "daily_history": daily,
        "decisions": lane_decisions[lane][:300],
        "orders_rows": lane_orders[lane][:300],
        "disabled_products": ["WEATHER", "SPORTS"],
        "router": {"type": "coordinated-multiproduct-router", "live_enabled": live_mode, "product_isolation": True, "active_live_products": sorted(active_live_ids)},
        "config": {"products": product_config, "live_locked": not live_mode},
        "aggregation_scope": {"lane": lane, "active_product_ids": active_ids, "active_product_count": len(active_ids), "inactive_product_ids": inactive_ids, "capital_base_source": "active_running_live_products" if live_mode else "active_running_paper_products"},
    }

def state_json() -> str:
    return json.dumps(snapshot(), ensure_ascii=False, separators=(",", ":"))


