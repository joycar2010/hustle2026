"""Read-only capital allocator for the isolated multi-product live preflight.

This module deliberately does not submit orders or mutate product settings. It
provides one deterministic allocation calculation shared by the dashboard
preflight and future live executor.
"""
from __future__ import annotations

import math
import os
from typing import Any, Iterable

PRODUCTS = ("btc5m_a_v2", "eth5m", "sol5m")
RESERVE_FRACTION = 0.20
GLOBAL_EXPOSURE_FRACTION = 0.30
LIVE_DAILY_LOSS_FRACTION = 0.01
DEFAULT_ORDER_NOTIONAL_USD = 15.0
MIN_SHARES = 5
TICK_SIZE = 0.01
TAKER_FEE_RATE = 0.07
SLIPPAGE_TICKS = 1.0

def _number(value: Any, default: float = 0.0) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default

def _positive(value: Any, default: float = 0.0) -> float:
    return max(_number(value, default), 0.0)

def _ask_price(asks: dict[str, Any] | None, product_id: str) -> float | None:
    if not isinstance(asks, dict):
        return None
    value = asks.get(product_id)
    if isinstance(value, dict):
        value = value.get("ask") or value.get("price") or value.get("up_ask")
    price = _number(value, 0.0)
    return price if 0.0 < price <= 1.0 else None

def _cost_estimate(price: float | None, notional: float) -> dict[str, Any]:
    if price is None or price <= 0.0:
        return {"price": None, "shares": None, "fee_usd": None, "slippage_usd": None, "net_cost_usd": None, "eligible": False, "reason": "等待有效盘口价格"}
    shares = math.floor(notional / price)
    if shares < MIN_SHARES:
        return {"price": round(price, 6), "shares": shares, "fee_usd": round(shares * TAKER_FEE_RATE * price * (1.0 - price), 6), "slippage_usd": round(shares * TICK_SIZE * SLIPPAGE_TICKS, 6), "net_cost_usd": round(notional, 6), "eligible": False, "reason": f"低于最低 {MIN_SHARES} 张"}
    fee = shares * TAKER_FEE_RATE * price * (1.0 - price)
    slippage = shares * TICK_SIZE * SLIPPAGE_TICKS
    return {"price": round(price, 6), "shares": shares, "fee_usd": round(fee, 6), "slippage_usd": round(slippage, 6), "net_cost_usd": round(shares * price + fee + slippage, 6), "eligible": True, "reason": "通过最低数量、费用和滑点预检"}

def build_allocation(balance_usd: Any, *, position_value_usd: Any = 0.0, open_order_notional_usd: Any = 0.0, asks: dict[str, Any] | None = None, products: Iterable[str] = PRODUCTS) -> dict[str, Any]:
    balance = _positive(balance_usd)
    position_value = _positive(position_value_usd)
    open_orders = _positive(open_order_notional_usd)
    reserve = round(balance * RESERVE_FRACTION, 6)
    reserved = round(position_value + open_orders, 6)
    free_after_reserve = round(max(balance - reserve - reserved, 0.0), 6)
    global_cap = round(min(balance * GLOBAL_EXPOSURE_FRACTION, free_after_reserve), 6)
    product_ids = [str(x) for x in products if str(x)]
    per_product_cap = round(global_cap / len(product_ids), 6) if product_ids else 0.0
    daily_loss_cap = round(balance * LIVE_DAILY_LOSS_FRACTION, 6)
    rows = []
    for product_id in product_ids:
        target = round(min(DEFAULT_ORDER_NOTIONAL_USD, per_product_cap), 6)
        quote = _cost_estimate(_ask_price(asks, product_id), target)
        rows.append({"product_id": product_id, "max_notional_usd": per_product_cap, "proposed_order_notional_usd": target, "min_shares": MIN_SHARES, "quote": quote})
    return {"balance_usd": round(balance, 6), "reserve_fraction": RESERVE_FRACTION, "reserve_usd": reserve, "position_value_usd": round(position_value, 6), "open_order_notional_usd": round(open_orders, 6), "reserved_usd": reserved, "free_after_reserve_usd": free_after_reserve, "global_exposure_fraction": GLOBAL_EXPOSURE_FRACTION, "global_exposure_cap_usd": global_cap, "per_product_cap_usd": per_product_cap, "daily_loss_fraction": LIVE_DAILY_LOSS_FRACTION, "daily_loss_cap_usd": daily_loss_cap, "products": rows, "mode": "dry_run", "submits_orders": False}

def preflight(*, balance_usd: Any, position_value_usd: Any = 0.0, open_order_notional_usd: Any = 0.0, paper_only: bool = True, live_trading_enabled: bool = False, asks: dict[str, Any] | None = None) -> dict[str, Any]:
    allocation = build_allocation(balance_usd, position_value_usd=position_value_usd, open_order_notional_usd=open_order_notional_usd, asks=asks)
    checks = {
        "balance_available": allocation["balance_usd"] > 0,
        "reserve_applied": allocation["reserve_usd"] > 0,
        "global_exposure_cap": allocation["global_exposure_cap_usd"] <= allocation["balance_usd"] * GLOBAL_EXPOSURE_FRACTION + 1e-6,
        "minimum_five_shares": all(row["quote"]["shares"] is None or row["quote"]["shares"] >= MIN_SHARES for row in allocation["products"]),
        "live_executor_enabled": bool(live_trading_enabled and not paper_only),
    }
    blockers = []
    if paper_only: blockers.append("PAPER_ONLY=true")
    if not live_trading_enabled: blockers.append("LIVE_TRADING_ENABLED=false")
    blockers.append("多产品 Live executor 尚未接通签名与结算链路")
    return {"ok": bool(checks["balance_available"]), "phase": "P0-P2 complete / P3 canary gated", "checks": checks, "blockers": blockers, "allocation": allocation, "canary_enabled": False, "submits_orders": False}
