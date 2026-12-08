"""Market data API endpoints"""
from fastapi import APIRouter, HTTPException, Query
from typing import List, Optional
from datetime import timedelta
import math
from app.services.market_service import market_data_service
from app.services.realtime_market_service import market_data_service as realtime_service
from app.schemas.market import MarketQuote, SpreadData

router = APIRouter()


@router.get("/connection/status")
async def get_connection_status():
    """Get MT5 connection status and health information"""
    try:
        # 真实健康以 HTTP 桥 /health 为准(SDK直连版 realtime_service.mt5_client 在Linux恒false)
        from app.api.v1.system_monitor import mt5_overall_online
        _online = await mt5_overall_online()
        return {
            "mt5": {"connected": _online, "healthy": _online, "connection_failures": 0},
            "service_running": realtime_service.running,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/connection/reset")
async def reset_connection():
    """Reset MT5 connection failure counter"""
    try:
        mt5_client = realtime_service.mt5_client
        mt5_client.reset_connection_failures()

        return {
            "message": "Connection failure counter reset successfully",
            "status": mt5_client.get_connection_status()
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/connection/reconnect")
async def force_reconnect():
    """Force MT5 reconnection"""
    try:
        mt5_client = realtime_service.mt5_client

        # Disconnect if connected
        if mt5_client.connected:
            mt5_client.disconnect()

        # Reset failure counter
        mt5_client.reset_connection_failures()

        # Attempt to reconnect
        success = mt5_client.connect()

        return {
            "success": success,
            "message": "Reconnection successful" if success else "Reconnection failed",
            "status": mt5_client.get_connection_status()
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/quotes/binance", response_model=MarketQuote)
async def get_binance_quote(
    symbol: str = Query(default="XAUUSDT", description="Trading symbol"),
):
    """Get current Binance market quote"""
    try:
        return await market_data_service.get_binance_quote(symbol)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/quotes/bybit", response_model=MarketQuote)
async def get_bybit_quote(
    symbol: str = Query(default="XAUUSDT", description="Trading symbol"),
    category: str = Query(default="linear", description="Product category"),
):
    """Get current Bybit market quote"""
    try:
        return await market_data_service.get_bybit_quote(symbol, category)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/spread", response_model=SpreadData)
async def get_current_spread(
    binance_symbol: str = Query(default="XAUUSDT", description="Binance symbol"),
    bybit_symbol: str = Query(default="XAUUSDT", description="Bybit symbol"),
    bybit_category: str = Query(default="linear", description="Bybit category"),
    pair_code: Optional[str] = Query(default=None, description="Hedging pair code"),
    pair: Optional[str] = Query(default=None, description="Legacy hedging pair alias"),
    use_cache: bool = Query(default=True, description="Use cached data"),
):
    """Get current spread data between Binance and Bybit"""
    try:
        mt5_platform_id = None
        pair_code = pair_code or pair
        if pair_code:
            try:
                from app.services.hedging_pair_service import hedging_pair_service
                pair = hedging_pair_service.get_pair(pair_code)
                if not pair or not pair.symbol_a or not pair.symbol_b:
                    raise HTTPException(status_code=404, detail=f"交易对 {pair_code} 未启用")
                binance_symbol = pair.symbol_a.symbol
                bybit_symbol = pair.symbol_b.symbol
                mt5_platform_id = pair.symbol_b.platform_id
            except Exception:
                if isinstance(locals().get("pair"), type(None)):
                    raise HTTPException(status_code=404, detail=f"交易对 {pair_code} 未启用")
                raise
        return await market_data_service.get_current_spread(
            binance_symbol=binance_symbol,
            bybit_symbol=bybit_symbol,
            bybit_category=bybit_category,
            use_cache=use_cache,
            mt5_platform_id=mt5_platform_id,
            fast_fail=bool(pair_code),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/spread/history")
async def get_spread_history(
    limit: int = Query(default=100, ge=1, le=1000, description="Max records in legacy (non-paginated) mode"),
    binance_symbol: str = Query(default="XAUUSDT", description="Binance symbol"),
    bybit_symbol: str = Query(default="XAUUSDT", description="Bybit symbol"),
    start_time: str = Query(default=None, description="Start time in ISO format"),
    end_time: str = Query(default=None, description="End time in ISO format"),
    page: int = Query(default=None, ge=1, description="1-based page index; enables paginated response"),
    page_size: int = Query(default=50, ge=1, le=500, description="Records per page (paginated mode only)"),
):
    """Get historical spread data.

    - Without ``page``: returns a plain list (backward compatible).
    - With ``page``: returns ``{data, pagination: {page, page_size, total, total_pages}}``.
    """
    try:
        return await market_data_service.get_spread_history(
            limit=limit,
            binance_symbol=binance_symbol,
            bybit_symbol=bybit_symbol,
            start_time=start_time,
            end_time=end_time,
            page=page,
            page_size=page_size,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/spread/chart")
async def get_spread_chart(
    start_time: Optional[str] = Query(default=None, description="ISO format start time"),
    end_time: Optional[str] = Query(default=None, description="ISO format end time"),
    interval: int = Query(60, ge=1, description="Downsample interval in seconds"),
    pair_code: str = Query("XAU", description="Hedging pair code (XAU/ICXAU/BXAU/...)"),
    hours: Optional[float] = Query(default=None, ge=0.0167, le=744, description="Legacy lookback window in hours"),
):
    """Return downsampled spread history in compact format expected by SpreadChart.vue.

    Output shape: [{t: <iso>, fs: <forward_spread>, rs: <reverse_spread>}, ...]
    """
    try:
        # 20260706 多对化: 直接按 pair_code 过滤 spread_records(记录器已按对写入,
        # 存量行已回填 pair_code='XAU')。不再走 symbol 口径 — 同A腿品种的两个对
        # (XAU/ICXAU 均 XAUUSDT)在 symbol 口径下无法区分。
        from datetime import datetime as _dt, timezone as _tz
        from sqlalchemy import text as _sct
        from app.core.database import AsyncSessionLocal as _SASL

        def _naive_utc(s: str):
            t = _dt.fromisoformat(s.replace("Z", "+00:00"))
            return t.astimezone(_tz.utc).replace(tzinfo=None) if t.tzinfo else t

        # Keep the current start/end contract, while accepting the legacy
        # ``?hours=1``/``?hours=2`` callers used by older testgo bundles.
        if start_time is None or end_time is None:
            if hours is None:
                hours = 1.0
            _et_dt = _dt.now(_tz.utc)
            _st_dt = _et_dt - timedelta(hours=float(hours))
            _st, _et = _st_dt.replace(tzinfo=None), _et_dt.replace(tzinfo=None)
        else:
            _st, _et = _naive_utc(start_time), _naive_utc(end_time)
        if _et <= _st:
            raise HTTPException(status_code=400, detail="end_time must be after start_time")
        if (_et - _st).total_seconds() > 31 * 86400:
            raise HTTPException(status_code=400, detail="spread chart range cannot exceed 31 days")
        # Sampling runs at sub-second cadence.  Never materialize an entire
        # multi-day raw series in the API worker: choose one representative
        # row per database-time bucket and cap the returned point count.
        range_seconds = (_et - _st).total_seconds()
        effective_interval = max(int(interval), int(math.ceil(range_seconds / 20000.0)))
        async with _SASL() as _db:
            _bucket_sql = (
                "floor(extract(epoch from timestamp) / "
                "CAST(:bucket AS double precision))"
            )
            _rows = (await _db.execute(_sct(
                "SELECT DISTINCT ON (" + _bucket_sql + ") "
                "timestamp, forward_spread, reverse_spread FROM spread_records "
                "WHERE (pair_code = :pc OR (pair_code IS NULL AND :pc = 'XAU')) "
                "AND timestamp >= :st AND timestamp < :et "
                "ORDER BY " + _bucket_sql + ", timestamp ASC"),
                {"pc": pair_code, "st": _st, "et": _et,
                 "bucket": effective_interval})).all()

        result = []
        last_t = None
        for ts, fs, rs in _rows:
            t_sec = int(ts.timestamp())
            if last_t is not None and (t_sec - last_t) < effective_interval:
                continue
            last_t = t_sec
            result.append({"t": ts.isoformat(), "fs": fs, "rs": rs})
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/rates/chart")
async def get_rates_chart(
    start_time: str = Query(..., description="ISO format start time"),
    end_time: str = Query(..., description="ISO format end time"),
    interval: int = Query(60, ge=1, description="Downsample interval in seconds"),
    pair_code: str = Query("XAU", description="Hedging pair code"),
):
    """按产品对返回资金费率/过夜费采样走势(pair_rate_records, 采样器约60s写入, 14天保留)。

    Output: [{t, fr(币安lastFundingRate原始小数), mp(标记价),
              ls/ss(过夜费 多/空, 每0.01手USD — 与控制面板顶栏口径一致)}]
    """
    try:
        from datetime import datetime as _dt, timezone as _tz
        from sqlalchemy import text as _sct
        from app.core.database import AsyncSessionLocal as _SASL

        def _naive_utc(s: str):
            t = _dt.fromisoformat(s.replace("Z", "+00:00"))
            return t.astimezone(_tz.utc).replace(tzinfo=None) if t.tzinfo else t

        _st, _et = _naive_utc(start_time), _naive_utc(end_time)
        async with _SASL() as _db:
            _rows = (await _db.execute(_sct(
                "SELECT timestamp, funding_rate, mark_price, long_swap_per_lot, short_swap_per_lot "
                "FROM pair_rate_records WHERE pair_code = :pc "
                "AND timestamp >= :st AND timestamp < :et ORDER BY timestamp ASC"),
                {"pc": pair_code, "st": _st, "et": _et})).all()
        out = []
        last_t = None
        for ts, fr, mp, ls, ss in _rows:
            t_sec = int(ts.timestamp())
            if last_t is not None and (t_sec - last_t) < interval:
                continue
            last_t = t_sec
            out.append({"t": ts.isoformat(), "fr": fr, "mp": mp, "ls": ls, "ss": ss})
        return out
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/data/latest")
async def get_latest_market_data(
    symbol: str = Query(default="XAUUSDT", description="Trading symbol"),
):
    """Get latest market data from database"""
    try:
        data = await realtime_service.get_latest_market_data(symbol)
        if not data:
            raise HTTPException(status_code=404, detail="No market data available")
        return data
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/data/{symbol}")
async def get_market_data(symbol: str = "XAUUSDT"):
    """Get combined market data for a symbol"""
    try:
        # Use the realtime service to get data from database
        data = await realtime_service.get_latest_market_data(symbol)
        if not data:
            raise HTTPException(status_code=404, detail="No market data available")
        return data
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/time/sync")
async def sync_server_time():
    """Synchronize server time with Binance"""
    try:
        return await market_data_service.sync_server_time()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/time/offset")
async def get_time_offset():
    """Get current time offset"""
    try:
        offset = await market_data_service.get_time_offset()
        return {"offset": offset}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/orderbook")
async def get_order_book():
    """Get real-time order book data from Binance and Bybit MT5"""
    try:
        return await market_data_service.get_order_book()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


_FUNDING_RATE_CACHE = {}  # pair_code -> (ts, result)


@router.get("/funding-rate")
async def get_binance_funding_rate(pair_code: str = Query("XAU")):
    """
    Get real-time Binance XAUUSDT funding rate and convert to per-lot cost.

    Returns:
        funding_rate: Current funding rate (e.g. 0.0001 = 0.01%)
        next_funding_time: Next settlement timestamp (ms)
        mark_price: Current mark price (USD)
        long_cost_per_lot: Amount LONG pays per lot (100 XAU) at next settlement (USDT)
                           Positive = long pays short; Negative = short pays long
        short_cost_per_lot: Amount SHORT pays per lot (100 XAU) at next settlement (USDT)
                            Opposite sign of long_cost_per_lot
    """
    try:
        # 20260707 按对修复: 旧版①硬编码XAUUSDT忽略pair_code ②nginx曾把本路径交给
        # Rust(不认识ICXAG等新对, 返回error且HTTP200→前端??0吞成"费率0.0000%")
        # ③WS广播只推XAUUSDT全站覆盖 → 白银/油/气资金费恒显示0。30s进程内缓存。
        import time as _time_fr
        _now_fr = _time_fr.time()
        _c_fr = _FUNDING_RATE_CACHE.get(pair_code)
        if _c_fr and _now_fr - _c_fr[0] < 30.0:
            return _c_fr[1]
        _fr_sym_a = "XAUUSDT"
        try:
            from app.services.hedging_pair_service import hedging_pair_service as _hps_fr
            _pair_fr = _hps_fr.get_pair(pair_code)
            if _pair_fr and _pair_fr.symbol_a:
                _fr_sym_a = _pair_fr.symbol_a.symbol
        except Exception:
            pass
        from app.services.binance_client import BinanceFuturesClient
        # Use anonymous client — premiumIndex is a public endpoint, no auth needed
        client = BinanceFuturesClient("", "")
        try:
            data = await client.get_premium_index(_fr_sym_a)
        finally:
            await client.close()

        funding_rate = float(data.get("lastFundingRate", 0))
        mark_price = float(data.get("markPrice", 0))
        next_funding_time = int(data.get("nextFundingTime", 0))

        # 1 XAU; cost = funding_rate × mark_price × 1
        # Positive funding_rate: longs pay shorts
        # Negative funding_rate: shorts pay longs
        cost_per_lot = round(funding_rate * mark_price, 6)  # 每1个A腿单位(=每系统手); 6位防NG级小值被舍零

        result = {
            "symbol": _fr_sym_a,
            "pair_code": pair_code,
            "funding_rate": funding_rate,
            "funding_rate_pct": round(funding_rate * 100, 6),  # percentage display
            "mark_price": mark_price,
            "next_funding_time": next_funding_time,
            "long_cost_per_lot": cost_per_lot,    # >0 long pays, <0 long receives
            "short_cost_per_lot": -cost_per_lot,  # opposite direction
        }
        _FUNDING_RATE_CACHE[pair_code] = (_now_fr, result)
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


_SWAP_RATE_CACHE = {}  # pair_code -> (ts, result); swap为broker日级参数, 30s缓存足够


@router.get("/bybit-swap-rate")
async def get_bybit_swap_rate(pair_code: str = Query("XAU")):
    """
    对冲腿(MT5)过夜费 — 按交易对取其 B 侧品种所在 broker 桥的实时 swap。

    20260706修(ICXAU两组数据事故): 旧版①硬编码 XAUUSD+ 且完全忽略 pair_code;
    ②`import MetaTrader5` 仅Windows可用, 本机Linux恒 ModuleNotFoundError→500,
    前端 catch 静默吞掉 → 本端点从未产出过数据; 显示位实际被 MarketRateStreamer
    全站WS广播占据(硬编码8001桥XAUUSD+ = XAU对的broker), 于是 ICXAU 页面显示的
    是别家broker的过夜费(-0.79/+0.27)而非 IC Markets 的(-0.56/+0.39)。
    现: pair_code → hedging_pairs 解析 sym_b → 该对任一活跃账户的 MT5 桥实查
    symbol_info(swap为broker级参数, 同broker同品种各账户一致, 取哪个账户都对);
    无账户配置时回退8001旧桥保XAU默认可用。30s进程内缓存。

    Returns:
        long_swap_per_lot:  多头日过夜费/手 (负=付费)
        short_swap_per_lot: 空头日过夜费/手 (正=收费)
    """
    import os as _os
    import time as _time
    _now = _time.time()
    _c = _SWAP_RATE_CACHE.get(pair_code)
    if _c and _now - _c[0] < 30.0:
        return _c[1]
    try:
        from sqlalchemy import text as _text
        from app.core.database import AsyncSessionLocal as _ASL
        async with _ASL() as _db:
            rows = (await _db.execute(_text("""
                SELECT ps.symbol,
                       COALESCE(mc.bridge_url,
                                'http://172.31.5.62:' || mc.bridge_service_port::text) AS bridge
                FROM hedging_pairs hp
                JOIN platform_symbols ps ON hp.symbol_b_id = ps.id
                JOIN user_pair_accounts upa ON upa.pair_code = hp.pair_code
                JOIN mt5_clients mc ON mc.account_id = upa.account_b_id
                     AND mc.is_active AND NOT mc.is_system_service
                WHERE hp.pair_code = :pc
                ORDER BY mc.priority NULLS LAST, mc.bridge_service_port
            """), {"pc": pair_code})).all()
            if not rows:
                rows = (await _db.execute(_text("""
                    SELECT ps.symbol, 'http://172.31.5.62:8002' AS bridge
                    FROM hedging_pairs hp
                    JOIN platform_symbols ps ON hp.symbol_b_id = ps.id
                    WHERE hp.pair_code = :pc
                """), {"pc": pair_code})).all()
        if not rows:
            raise HTTPException(status_code=404, detail=f"pair {pair_code} not found")

        from app.core.shared_http import get_shared_async_client
        _client = get_shared_async_client()
        _key = _os.getenv("MT5_API_KEY", "")
        _hdrs = {"X-API-Key": _key} if _key else {}
        # 20260706b 候选桥逐个后备: 同一对不同用户的对冲账户可能在不同 broker 上,
        # 个别 broker 无此品种(实证: BZ 第一候选 hcz987@8002 无 XBRUSD → 404 → 整个
        # 端点503, 前端静默留上一对的残影值)。swap 是 broker 级参数, 同 broker 同品种
        # 各账户一致, 任取一个能报出该品种的桥即为真值; 404/超时/连接失败换下一候选,
        # 全败才 503。候选≤5个且有30s缓存, 开销可忽略。
        sym_b = rows[0][0]
        info = None
        _tried = []
        for _sym, _bridge in rows:
            if _bridge in _tried:
                continue
            _tried.append(_bridge)
            try:
                _resp = await _client.get(f"{_bridge}/mt5/symbol_info/{_sym}",
                                          headers=_hdrs, timeout=5.0)
                if _resp.status_code == 200:
                    info = _resp.json()
                    sym_b = _sym
                    break
            except Exception:
                continue
        if info is None:
            raise HTTPException(status_code=503,
                                detail=f"no bridge served {sym_b} ({len(_tried)} bridges tried)")

        # 20260707 按 swap_mode 折算为 USD/手/日(此前一律按点模式÷100, 对利率模式品种失真):
        #   mode1=点模式:   usd/lot = 点数 × point × contract(现有金/银/油/气 point×contract==1, 数值不变)
        #   mode5=利率模式: usd/lot = 现价 × contract × 年化%/100 ÷ 360 (IC BTCUSD: -20%年化 ≈ -35 USD/手/日)
        #   其它(2/3/4=货币计): 数值即 usd/lot
        # API 输出口径维持"每0.01手"(÷100), 前端再 ×100÷conversion_factor 得每系统手, 链路不变。
        _mode = int(info.get("swap_mode", 1) or 1)
        _raw_l = float(info.get("swap_long", 0) or 0)
        _raw_s = float(info.get("swap_short", 0) or 0)
        _point = float(info.get("point", 0) or 0)
        _contract = float(info.get("trade_contract_size", 0) or 0)
        if _mode == 1 and _point > 0 and _contract > 0:
            _usd_l, _usd_s = _raw_l * _point * _contract, _raw_s * _point * _contract
        elif _mode == 5:
            _mid = 0.0
            try:
                _tick_r = await _client.get(f"{_bridge}/mt5/tick/{sym_b}", headers=_hdrs, timeout=5.0)
                if _tick_r.status_code == 200:
                    _td = _tick_r.json()
                    _mid = (float(_td.get("bid", 0)) + float(_td.get("ask", 0))) / 2
            except Exception:
                pass
            if _mid <= 0:
                raise HTTPException(status_code=503, detail=f"no tick for interest-mode swap ({sym_b})")
            _usd_l = _mid * _contract * _raw_l / 100.0 / 360.0
            _usd_s = _mid * _contract * _raw_s / 100.0 / 360.0
        else:
            _usd_l, _usd_s = _raw_l, _raw_s
        result = {
            "symbol": sym_b,
            "pair_code": pair_code,
            "long_swap_per_lot": round(_usd_l / 100, 6),
            "short_swap_per_lot": round(_usd_s / 100, 6),
            "swap_mode": info.get("swap_mode"),
            "rollover_day": info.get("swap_rollover3days"),
            "contract_size": info.get("trade_contract_size"),
        }
        _SWAP_RATE_CACHE[pair_code] = (_now, result)
        return result
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/exchange-rate")
async def get_exchange_rate():
    """Get USDC/USDT exchange rate (cached, proxied through backend to avoid frontend IP exposure)"""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get("https://api.binance.com/api/v3/ticker/price?symbol=USDCUSDT")
            data = resp.json()
            return {"price": data.get("price", "1.0000"), "symbol": "USDCUSDT"}
    except Exception:
        return {"price": "1.0000", "symbol": "USDCUSDT"}
