"""Fail closed for cq002 XAU without changing other users' order paths."""

import math
import os
from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import text


CQ002_USER_ID = "860c1dbd-565c-42c1-a0a4-83120f856c4a"


def applies(user_id, pair_code):
    return str(user_id) == CQ002_USER_ID and str(pair_code).upper() == "XAU"


@dataclass(frozen=True)
class HedgeRoute:
    url: str
    login: str


async def require_hedge_route(db, user_id, account_id, *, bound=True):
    """Validate the actual first eligible route, not just any client on the account."""
    if not account_id:
        raise HTTPException(409, "cq002 的 XAU 未绑定专属可交易 Bybit MT5 账户")
    row = (await db.execute(text("""
        SELECT mc.bridge_url, mc.mt5_login, mc.role, mc.password_type
        FROM accounts a
        JOIN LATERAL (
            SELECT bridge_url, mt5_login, role, password_type
            FROM mt5_clients
            WHERE account_id = a.account_id AND is_active AND NOT is_system_service
            ORDER BY priority, client_id LIMIT 1
        ) mc ON true
        WHERE a.account_id::text = :aid AND a.user_id::text = :uid
          AND a.platform_id = 2 AND a.is_active
          AND COALESCE(a.status, 'active') = 'active'
          AND (NOT :bound OR EXISTS (
              SELECT 1 FROM user_pair_accounts upa
              WHERE upa.user_id = a.user_id AND upa.pair_code = 'XAU'
                AND upa.account_b_id = a.account_id
          ))
          AND NOT EXISTS (
              SELECT 1 FROM user_pair_accounts other
              WHERE other.user_id <> a.user_id
                AND (other.account_a_id = a.account_id OR other.account_b_id = a.account_id)
          )
        """), {"aid": str(account_id), "uid": str(user_id), "bound": bound})).one_or_none()
    if not row or not row[0] or not row[1] or row[2] != "trading" or row[3] != "primary":
        raise HTTPException(409, "cq002 的 XAU 仅可绑定自有、未被其他用户绑定的交易桥；行情只读桥不可用于交易")
    return HedgeRoute(row[0].rstrip("/"), str(row[1]))


async def require_runtime(route, client, *, opening):
    api_key = os.getenv("MT5_API_KEY") or os.getenv("MT5_BRIDGE_API_KEY", "")
    headers = {"X-Api-Key": api_key} if api_key else {}
    try:
        response = await client.get(f"{route.url}/mt5/runtime/trade-capability",
                                    headers=headers, timeout=1.5)
        capability = response.json() if response.status_code == 200 else {}
        flags = {
            "bridge_trade_enabled": True,
            "terminal_connected": True,
            "terminal_trade_allowed": True,
            "terminal_tradeapi_disabled": False,
            "account_trade_allowed": True,
            "account_trade_expert": True,
        }
        if str(capability.get("login", "")) != route.login or any(
            capability.get(name) is not expected for name, expected in flags.items()
        ):
            raise HTTPException(409, "cq002 的 XAU 对冲桥登录或交易权限未通过核验")
        if opening:
            response = await client.get(f"{route.url}/mt5/account/info",
                                        headers=headers, timeout=1.5)
            info = response.json() if response.status_code == 200 else {}
            if str(info.get("login", "")) != route.login:
                raise HTTPException(409, "cq002 的 XAU 对冲账户保证金无法核验")
            value = info.get("margin_free")
            if isinstance(value, bool) or value is None:
                raise HTTPException(409, "cq002 的 XAU 对冲账户保证金无法核验")
            free_margin = float(value)
            if not math.isfinite(free_margin) or free_margin <= 0:
                raise HTTPException(409, "cq002 的 XAU 对冲账户无可用保证金，禁止开仓")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(409, "cq002 的 XAU 对冲账户暂无法完成交易能力核验") from exc


async def check_execution(db, user_id, account_id, client, *, opening):
    from app.core.shared_http import get_mt5_bridge_url

    route = await require_hedge_route(db, user_id, account_id)
    if get_mt5_bridge_url(str(account_id)).rstrip("/") != route.url:
        raise HTTPException(409, "cq002 的 XAU 对冲桥交易路由尚未同步")
    await require_runtime(route, client, opening=opening)
