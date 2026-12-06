"""AiCoin K-line and coin search proxy endpoints.

Credentials are loaded from DB (table: aicoin_config, single row id=1).
Cached in memory for 60s to avoid repeated DB hits.
"""
import logging
import time as _time
from typing import Optional
from fastapi import APIRouter, HTTPException, Query

from app.services.aicoin_client import AiCoinClient
from sqlalchemy import text
from app.core.database import AsyncSessionLocal

logger = logging.getLogger(__name__)

router = APIRouter()

_PERIOD_TO_SECONDS = {"1": "60", "5": "300", "15": "900", "30": "1800",
                      "60": "3600", "240": "14400", "1440": "86400"}

# In-memory cache for credentials and the independent K-line feature flag.
_client_cache: dict = {"client": None, "key": "", "secret": "", "ts": 0,
                       "kline_enabled": True}
_CACHE_TTL = 60


async def _load_credentials() -> tuple[str, str, bool, bool]:
    """Load credentials and the K-line flag; old schemas default to enabled."""
    try:
        async with AsyncSessionLocal() as db:
            try:
                row = (await db.execute(text(
                    "SELECT api_key, api_secret, enabled, kline_enabled "
                    "FROM aicoin_config WHERE id=1"
                ))).first()
            except Exception:
                await db.rollback()
                row = (await db.execute(text(
                    "SELECT api_key, api_secret, enabled FROM aicoin_config WHERE id=1"
                ))).first()
            if row:
                return (row[0] or "", row[1] or "",
                        bool(row[2]) if row[2] is not None else True,
                        bool(row[3]) if len(row) > 3 and row[3] is not None else True)
    except Exception as e:
        logger.warning(f"AiCoin: failed to read config from DB: {e}")
    return ("", "", False, False)


async def _load_kline_enabled() -> bool:
    """Read only the feature flag for frontend gating."""
    try:
        async with AsyncSessionLocal() as db:
            try:
                row = (await db.execute(text(
                    "SELECT kline_enabled FROM aicoin_config WHERE id=1"
                ))).first()
            except Exception:
                await db.rollback()
                row = (await db.execute(text(
                    "SELECT enabled FROM aicoin_config WHERE id=1"
                ))).first()
            return bool(row[0]) if row and row[0] is not None else True
    except Exception as e:
        logger.warning("AiCoin: failed to read K-line flag: %s", e)
        return True


async def _get_client() -> Optional[AiCoinClient]:
    """Get (cached) AiCoin client. Returns None if credentials missing/disabled."""
    now = _time.time()
    # Refresh cache after TTL or on first call
    if _client_cache["client"] is None or now - _client_cache["ts"] > _CACHE_TTL:
        key, secret, enabled, kline_enabled = await _load_credentials()
        _client_cache["kline_enabled"] = kline_enabled
        if not enabled or not key or not secret:
            _client_cache.update({"client": None, "key": "", "secret": "", "ts": now,
                                  "kline_enabled": kline_enabled})
            return None
        if key != _client_cache["key"] or secret != _client_cache["secret"]:
            _client_cache.update({
                "client": AiCoinClient(key, secret),
                "key": key, "secret": secret,
            })
        _client_cache["ts"] = now
    return _client_cache["client"]


@router.get("/kline")
async def get_kline(
    symbol: str = Query(..., description="AiCoin dbKeys, e.g. btcswapusdt:binance"),
    period: str = Query("60", description="Period in minutes: 1,5,15,30,60,240,1440"),
    size: int = Query(300, ge=1, le=500),
):
    if not await _load_kline_enabled():
        raise HTTPException(status_code=503, detail="K线功能已由管理员关闭")
    ac = await _get_client()
    if ac is None:
        raise HTTPException(
            status_code=503,
            detail="AiCoin 未配置或已禁用, 请在系统管理 → AiCoin 配置中填入 AccessKeyId 和 Secret",
        )
    api_period = _PERIOD_TO_SECONDS.get(period, period)
    try:
        data = await ac.get_kline(symbol, api_period, size)
        return {"data": data}
    except Exception as e:
        logger.warning(f"AiCoin kline error: {e}")
        raise HTTPException(status_code=502, detail=f"AiCoin API error: {e}")


@router.get("/kline-status")
async def get_kline_status():
    return {"enabled": await _load_kline_enabled()}


@router.get("/coin-search")
async def search_coin(
    q: str = Query(..., description="Search keyword"),
):
    ac = await _get_client()
    if ac is None:
        raise HTTPException(
            status_code=503,
            detail="AiCoin 未配置或已禁用, 请在系统管理 → AiCoin 配置中填入 AccessKeyId 和 Secret",
        )
    try:
        data = await ac.search_coin(q)
        return data if isinstance(data, list) else []
    except Exception as e:
        logger.warning(f"AiCoin search error: {e}")
        raise HTTPException(status_code=502, detail=f"AiCoin API error: {e}")
