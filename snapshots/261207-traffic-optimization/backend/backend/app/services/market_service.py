"""Market data service for aggregating quotes from Binance and Bybit"""
import asyncio
import time
import logging
from typing import Dict, Any, Optional
import redis.asyncio as redis
import json
from app.core.config import settings
from app.services.binance_client import BinanceFuturesClient
from app.services.binance_ws_client import binance_ws
from app.services.mt5_http_client import get_mt5_http_client
from app.schemas.market import MarketQuote, SpreadData

logger = logging.getLogger(__name__)


class MarketDataService:
    """Service for fetching and aggregating market data"""

    def __init__(self):
        # Initialize clients with credentials from settings
        self.binance_client = BinanceFuturesClient(
            api_key=settings.BINANCE_API_KEY,
            api_secret=settings.BINANCE_API_SECRET
        )
        # MT5 通过 HTTP Bridge 获取行情（支持远程服务器，无需本地 MT5 终端）
        self.mt5_client = get_mt5_http_client()
        self.redis_client: Optional[redis.Redis] = None
        self.cache_ttl = 1  # Cache TTL in seconds

    async def _get_redis(self) -> redis.Redis:
        """Get or create Redis connection"""
        if self.redis_client is None:
            self.redis_client = await redis.from_url(settings.REDIS_URL)
        return self.redis_client

    async def close(self):
        """Close all connections"""
        await self.binance_client.close()
        await self.mt5_client.close()
        for client in getattr(self, '_alt_clients', {}).values():
            await client.close()
        if self.redis_client:
            await self.redis_client.close()

    async def get_binance_quote(self, symbol: str = "XAUUSDT") -> MarketQuote:
        """Get a fresh Binance quote without falling back to an account REST call.

        The Rust engine subscribes to the same public book-ticker stream and keeps
        a local last-value cache.  It is a safe, low-latency read-only fallback
        when the Python WS is reconnecting; it never uses account credentials or
        the Binance request-weight gate.
        """
        now_ms = int(time.time() * 1000)
        max_age_ms = self._binance_quote_max_age_ms()

        def _fresh(ts: Any) -> bool:
            try:
                age = now_ms - int(ts or 0)
            except (TypeError, ValueError):
                return False
            return 0 <= age <= max_age_ms

        # Try multi-symbol get_quote() first
        quote = binance_ws.get_quote(symbol)
        if (quote and quote.get("bid", 0) > 0 and quote.get("ask", 0) > 0
                and _fresh(quote.get("ts"))):
            return MarketQuote(
                symbol=symbol,
                bid_price=quote["bid"],
                bid_qty=quote.get("bid_qty", 0),
                ask_price=quote["ask"],
                ask_qty=quote.get("ask_qty", 0),
                timestamp=quote["ts"] or int(time.time() * 1000),
                src_ms=quote.get("src_event_ms"),   # M1续: 交易所事件时间
                recv_ms=quote.get("ts"),
            )
        # Backward compat: try old .bid/.ask (single-symbol mode)
        # 20260707修: 仅当请求的正是首选symbol才允许此回退 — 否则等于"拿别的品种
        # 价格冒充"(BTC对实证: BTCUSDT未订阅时此回退返回XAUUSDT金价并贴上BTC标签,
        # 前端主账号显示金价、点差-59103)。宁可抛错让上层跳过本对, 错值比空值危险。
        _primary_sym = (getattr(binance_ws, "_symbols", None) or ["xauusdt"])[0]
        if (binance_ws.connected and binance_ws.bid and binance_ws.ask
                and symbol.lower() == _primary_sym
                and _fresh(binance_ws.timestamp)):
            legacy_quote = binance_ws.get_quote(symbol.lower()) or {}
            return MarketQuote(
                symbol=symbol,
                bid_price=binance_ws.bid,
                bid_qty=legacy_quote.get("bid_qty", 0),
                ask_price=binance_ws.ask,
                ask_qty=legacy_quote.get("ask_qty", 0),
                timestamp=binance_ws.timestamp,
                src_ms=legacy_quote.get("src_event_ms"),
                recv_ms=binance_ws.timestamp,
            )

        if quote:
            logger.debug(
                "Binance WS quote stale/unusable for %s (connected=%s)",
                symbol, binance_ws.connected,
            )
        fallback = await self._get_rust_binance_quote(symbol, max_age_ms)
        if fallback is not None:
            return fallback
        logger.warning(
            "Binance quote unavailable for %s (ws_connected=%s)",
            symbol, binance_ws.connected,
        )
        raise Exception(f"Binance market data unavailable for {symbol}")

    @staticmethod
    def _binance_quote_max_age_ms() -> int:
        """Return the bounded age accepted for public Binance quotes."""
        import os

        try:
            value = int(os.getenv("BINANCE_QUOTE_MAX_AGE_MS", "5000"))
        except (TypeError, ValueError):
            value = 5000
        return max(500, min(30000, value))

    async def _get_rust_binance_quote(
        self, symbol: str, max_age_ms: int
    ) -> Optional[MarketQuote]:
        """Read one fresh quote from the local Rust engine cache.

        Rust's endpoint already rejects stale A-side ticks.  We validate the
        response and symbol again here so a missing/unknown pair can never be
        relabelled as another Binance instrument.
        """
        import os

        normalized = str(symbol or "").strip().upper()
        if not normalized:
            return None
        pair_candidates = {
            "XAUUSDT": "XAU",
            "CLUSDT": "CL",
        }
        # Retired products must never be queried through the Rust feed.
        if normalized in {"XAGUSDT", "BZUSDT", "NGUSDT", "NATGASUSDT"}:
            return None
        pair_code = pair_candidates.get(normalized)
        if pair_code is None and normalized.endswith("USDT"):
            pair_code = normalized[:-4]
        if not pair_code:
            return None

        base_url = os.getenv("RUST_ENGINE_URL", "http://127.0.0.1:8090").rstrip("/")
        url = f"{base_url}/api/v1/market/binance/quote"
        try:
            import aiohttp

            timeout = aiohttp.ClientTimeout(total=0.20, connect=0.05, sock_read=0.15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, params={"pair_code": pair_code}) as response:
                    if response.status != 200:
                        return None
                    payload = await response.json(content_type=None)
            if payload.get("error"):
                return None
            returned_symbol = str(payload.get("symbol") or "").upper()
            if returned_symbol != normalized:
                return None
            bid = float(payload.get("bid", 0) or 0)
            ask = float(payload.get("ask", 0) or 0)
            tick_ms = int(payload.get("timestamp", 0) or 0)
            received_ms = int(time.time() * 1000)
            age = received_ms - tick_ms
            if bid <= 0 or ask <= 0 or tick_ms <= 0 or age < 0 or age > max_age_ms:
                return None
            return MarketQuote(
                symbol=symbol,
                bid_price=bid,
                bid_qty=float(payload.get("bid_qty", 0) or 0),
                ask_price=ask,
                ask_qty=float(payload.get("ask_qty", 0) or 0),
                timestamp=tick_ms,
                src_ms=tick_ms,
                recv_ms=received_ms,
            )
        except Exception as exc:
            # This is a read-only local fallback; keep transient failures quiet
            # so a reconnect does not flood the service log at 4Hz.
            logger.debug("Rust Binance quote fallback failed for %s: %s", symbol, exc)
            return None

    async def get_bybit_quote(
        self,
        symbol: str = "XAUUSDT",
        category: str = "linear",
        preferred_platform_id: Optional[int] = None,
        preferred_account_id: Optional[str] = None,
        fast_fail: bool = False,
    ) -> MarketQuote:
        """Get Bybit/MT5 market quote via MT5 Bridge.

        Supports multi-bridge: if the default bridge (MT5_BRIDGE_URL) doesn't have
        the symbol, tries other active bridges from mt5_clients table.
        """
        # Bybit's MT5 symbol is XAUUSD+, while IC uses XAUUSD.  Some quote
        # callers provide the canonical XAUUSD name; resolve the alias only
        # when the selected quote platform is Bybit (or when no platform was
        # supplied and the default bridge is the Bybit bridge).
        if symbol == "XAUUSDT" or (symbol == "XAUUSD" and preferred_platform_id != 3):
            mt5_symbol = "XAUUSD+"
        else:
            mt5_symbol = symbol

        # Resolve system quote bridges by platform. Streaming callers provide the
        # hedge platform so they do not wait on the unrelated default bridge.
        try:
            # Initialize each cache independently so a partially initialized
            # singleton (e.g. after a hot reload) cannot silently skip the
            # platform map and fall back to the dead default bridge.
            if not hasattr(self, '_alt_clients'):
                self._alt_clients = {}
            if not hasattr(self, '_system_clients_by_platform'):
                self._system_clients_by_platform = {}
            if not hasattr(self, '_clients_by_platform'):
                self._clients_by_platform = {}
            if not hasattr(self, '_clients_by_account'):
                self._clients_by_account = {}
            if not hasattr(self, '_bridge_unhealthy_until'):
                # Keep this circuit breaker local to the read-only quote path;
                # trading bridge selection is unchanged.
                self._bridge_unhealthy_until = {}
            # Lazy-load alternative bridge URLs from mt5_clients
            if not self._alt_clients or not self._clients_by_platform:
                from app.services.mt5_http_client import MT5HttpClient
                import os
                default_url = os.getenv("MT5_BRIDGE_URL", "http://172.31.5.62:8002")
                from sqlalchemy import text as _text
                from app.core.database import AsyncSessionLocal
                async with AsyncSessionLocal() as _db:
                    result = await _db.execute(_text(
                        "SELECT a.platform_id, mc.account_id, mc.bridge_url, mc.bridge_service_port, mc.is_system_service, mc.bridge_health_status "
                        "FROM mt5_clients mc JOIN accounts a ON a.account_id=mc.account_id "
                        "WHERE mc.is_active=true "
                        "ORDER BY a.platform_id, "
                        "CASE WHEN mc.bridge_health_status IN ('connected', 'healthy', 'ok') THEN 0 ELSE 1 END, "
                        "CASE WHEN mc.is_system_service=true THEN 0 ELSE 1 END, "
                        "mc.priority ASC, mc.client_id"
                    ))
                    for row in result.fetchall():
                        platform_id, account_id, bridge_url, bridge_port, is_system, health_status = row
                        url = bridge_url or (f"http://172.31.5.62:{bridge_port}" if bridge_port else None)
                        if url and url != default_url and url not in self._alt_clients:
                            self._alt_clients[url] = MT5HttpClient(base_url=url)
                        if url:
                            _client = self.mt5_client if url == default_url else self._alt_clients[url]
                            self._clients_by_platform.setdefault(int(platform_id), []).append(_client)
                            self._clients_by_account.setdefault(str(account_id), []).append(_client)
                        _healthy = str(health_status or '').lower() in {'connected', 'healthy', 'ok'}
                        if url and is_system and _healthy and platform_id not in self._system_clients_by_platform:
                            self._system_clients_by_platform[platform_id] = (
                                self.mt5_client if url == default_url else self._alt_clients[url]
                            )
        except Exception:
            pass

        clients_to_try = []
        preferred = getattr(self, '_system_clients_by_platform', {}).get(preferred_platform_id)
        if preferred_account_id is not None:
            clients_to_try.extend(
                getattr(self, '_clients_by_account', {}).get(str(preferred_account_id), [])
            )
        elif preferred is not None:
            clients_to_try.append(preferred)
        # ``fast_fail`` means no retry delay, not "use only the dead system
        # bridge".  For a platform-scoped quote (notably ICXAU), try another
        # active bridge of the same platform, e.g. wade's healthy 8024.
        if preferred_account_id is None and preferred_platform_id is not None:
            clients_to_try.extend(
                getattr(self, '_clients_by_platform', {}).get(preferred_platform_id, [])
            )
        if preferred_account_id is None and not fast_fail:
            clients_to_try.append(self.mt5_client)
            clients_to_try.extend(getattr(self, '_alt_clients', {}).values())

        # Keep bridge URLs unique while preserving preferred-first order.
        seen_urls = set()
        unique_clients = []
        for client in clients_to_try:
            if client.base_url not in seen_urls:
                seen_urls.add(client.base_url)
                unique_clients.append(client)
        clients_to_try = unique_clients

        # A bridge can be healthy for one broker symbol and unavailable for
        # another (for example IC 8024 serves XAUUSD while it does not expose
        # the Bybit alias XAUUSD+).  Scope the read-only circuit breaker by
        # bridge *and symbol*; a failed XAUUSD+ probe must never suppress the
        # healthy ICXAU/XAUUSD route.
        def _bridge_available(client) -> bool:
            unhealthy = getattr(self, '_bridge_unhealthy_until', {})
            until = unhealthy.get((client.base_url, mt5_symbol), 0.0)
            # Backward compatibility for an in-process map populated by an
            # older release: do not treat a URL-only entry as a symbol outage.
            return until <= time.monotonic()

        clients_to_try = [c for c in clients_to_try if _bridge_available(c)]
        if preferred_account_id is not None and not clients_to_try:
            raise Exception(
                f"account-scoped MT5 bridge unavailable: account={preferred_account_id} "
                f"platform={preferred_platform_id} symbol={mt5_symbol}"
            )

        last_error = None
        # Quote reads are background market telemetry. Keep one bounded retry
        # with a 2s backoff and rely on the per-bridge/symbol circuit breaker
        # above for repeated failures. Order execution retries are separate.
        max_retries = 0 if fast_fail else 1
        for attempt in range(max_retries + 1):
            got_zero_tick = False
            for mt5_client in clients_to_try:
                try:
                    tick = await mt5_client.get_tick(mt5_symbol)

                    if tick and tick.get("bid", 0) > 0 and tick.get("ask", 0) > 0:
                        _recv_ms = int(time.time() * 1000)
                        _src_ms = int(tick.get("time_msc") or 0) or None
                        if _src_ms:
                            # M1续时区自校(20260716实测): MT5 time_msc是broker服务器
                            # 时区的epoch(IC=UTC+3, 实测快10800s), 直接用会把行情闸
                            # skew打爆拦死全部开仓。偏移按30min取整就地剥离(覆盖各
                            # broker时区+DST), 剩余残差=真实tick年龄。
                            _off = round((_src_ms - _recv_ms) / 1800000.0) * 1800000
                            _src_ms -= _off
                            _age_ms = _recv_ms - _src_ms
                            if _age_ms < -5000 or _age_ms > self._mt5_quote_max_age_ms():
                                logger.debug(
                                    "Skip stale MT5 tick %s age=%sms bridge=%s",
                                    mt5_symbol, _age_ms, mt5_client.base_url,
                                )
                                continue
                        getattr(self, '_bridge_unhealthy_until', {}).pop(
                            (mt5_client.base_url, mt5_symbol), None
                        )
                        return MarketQuote(
                            symbol=symbol,
                            bid_price=float(tick["bid"]),
                            bid_qty=0,
                            ask_price=float(tick["ask"]),
                            ask_qty=0,
                            timestamp=_recv_ms,
                            src_ms=_src_ms,  # M1续: MT5 tick源时间(桥一直有返回, 旧代码丢弃)
                            recv_ms=_recv_ms,
                        )
                    if tick is not None:
                        got_zero_tick = True
                    else:
                        # A transport timeout/503 on a quote bridge is a
                        # read-only health failure.  Bypass it briefly so a
                        # healthy account bridge can continue publishing data.
                        getattr(self, '_bridge_unhealthy_until', {})[
                            (mt5_client.base_url, mt5_symbol)
                        ] = time.monotonic() + 30.0
                except Exception:
                    getattr(self, '_bridge_unhealthy_until', {})[
                        (mt5_client.base_url, mt5_symbol)
                    ] = time.monotonic() + 30.0
            last_error = f"No valid ticker data for {mt5_symbol} (tick=None)"

            # At least one bridge returned tick with bid=0 → market closed, skip retries
            if got_zero_tick:
                break

            if attempt < max_retries:
                logger.warning(
                    f"Bybit/MT5 quote attempt {attempt + 1}/{max_retries + 1} failed: {last_error}, "
                    "retrying after bounded backoff"
                )
                await asyncio.sleep(2.0)

        raise Exception(f"Failed to fetch Bybit quote: {last_error}")

    @staticmethod
    def _mt5_quote_max_age_ms() -> int:
        """Return the bounded age accepted for a live MT5 quote."""
        import os

        try:
            value = int(os.getenv("MT5_QUOTE_MAX_AGE_MS", "15000"))
        except (TypeError, ValueError):
            value = 15000
        return max(1000, min(300000, value))

    def calculate_spread(
        self,
        binance_quote: MarketQuote,
        bybit_quote: MarketQuote,
    ) -> SpreadData:
        """Calculate arbitrage spreads

        新公式：
        正向开仓 (binance做多点差): bybit_bid - binance_bid
        正向平仓 (binance平仓点差): bybit_ask - binance_ask
        反向开仓 (bybit做多点差): binance_ask - bybit_ask
        反向平仓 (bybit平仓点差): binance_bid - bybit_bid
        """
        # 正向套利
        forward_entry_spread = bybit_quote.bid_price - binance_quote.bid_price  # 正向开仓
        forward_exit_spread = bybit_quote.ask_price - binance_quote.ask_price   # 正向平仓

        # 反向套利
        reverse_entry_spread = binance_quote.ask_price - bybit_quote.ask_price  # 反向开仓
        reverse_exit_spread = binance_quote.bid_price - bybit_quote.bid_price   # 反向平仓

        return SpreadData(
            binance_quote=binance_quote,
            bybit_quote=bybit_quote,
            forward_entry_spread=forward_entry_spread,
            forward_exit_spread=forward_exit_spread,
            reverse_entry_spread=reverse_entry_spread,
            reverse_exit_spread=reverse_exit_spread,
            timestamp=int(time.time() * 1000),
        )

    async def get_gateio_quote(self, symbol: str = "XAU_USDT") -> MarketQuote:
        """Get Gate.io Futures quote via REST API (no WS yet)."""
        try:
            from app.services.gateio_client import GateioFuturesClient
            client = GateioFuturesClient("", "")  # Public endpoint, no auth
            try:
                ticker = await client.get_ticker(symbol)
                bid = float(ticker.get("highest_bid", 0))
                ask = float(ticker.get("lowest_ask", 0))
                if bid > 0 and ask > 0:
                    return MarketQuote(
                        symbol=symbol, bid_price=bid, bid_qty=0,
                        ask_price=ask, ask_qty=0,
                        timestamp=int(time.time() * 1000),
                    )
            finally:
                await client.close()
        except Exception as e:
            logger.warning(f"Gate.io quote failed for {symbol}: {e}")
        raise Exception(f"Gate.io quote not available for {symbol}")

    async def get_current_spread(
        self,
        binance_symbol: str = None,
        bybit_symbol: str = None,
        bybit_category: str = "linear",  # Not used for MT5
        use_cache: bool = True,
        mt5_platform_id: Optional[int] = None,
        preferred_account_id: Optional[str] = None,
        fast_fail: bool = False,
    ) -> SpreadData:
        """Get current spread data with caching"""
        # Auto-resolve symbols from hedging pair config
        if binance_symbol is None or bybit_symbol is None:
            try:
                from app.services.hedging_pair_service import hedging_pair_service
                pair = hedging_pair_service.get_pair("XAU")
                if pair:
                    binance_symbol = binance_symbol or pair.symbol_a.symbol
                    bybit_symbol = bybit_symbol or pair.symbol_b.symbol
            except Exception:
                pass
            binance_symbol = binance_symbol or "XAUUSDT"
            bybit_symbol = bybit_symbol or "XAUUSD+"
        cache_key = (
            f"spread:{binance_symbol}:{bybit_symbol}:p{mt5_platform_id or 0}:"
            f"a{preferred_account_id or 'global'}"
        )

        # Try to get from cache
        if use_cache:
            redis_client = await self._get_redis()
            cached_data = await redis_client.get(cache_key)

            if cached_data:
                data = json.loads(cached_data)
                return SpreadData(**data)

        # Binance is an in-memory WS lookup. Resolve it first so unsupported
        # venue symbols fail immediately without starting slow MT5 retries.
        try:
            binance_quote = await self.get_binance_quote(binance_symbol)
        except Exception as exc:
            raise Exception(f"Binance: {exc}") from exc
        try:
            bybit_quote = await self.get_bybit_quote(
                bybit_symbol,
                bybit_category,
                preferred_platform_id=mt5_platform_id,
                preferred_account_id=preferred_account_id,
                fast_fail=fast_fail,
            )
        except Exception as exc:
            raise Exception(f"Bybit/MT5: {exc}") from exc

        # Calculate spread
        spread_data = self.calculate_spread(binance_quote, bybit_quote)

        # Cache the result
        if use_cache:
            redis_client = await self._get_redis()
            await redis_client.setex(
                cache_key,
                self.cache_ttl,
                spread_data.model_dump_json(),
            )

        return spread_data

    async def get_spread_history(
        self,
        limit: int = 100,
        binance_symbol: str = None,
        bybit_symbol: str = None,
        start_time: Optional[str] = None,
        end_time: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ):
        """Get historical spread data from PostgreSQL database.

        Two modes:
        - Legacy (page is None): returns a plain list — backward compatible with
          existing callers. ``limit`` caps results when no time filter given.
        - Paginated (page >= 1): returns
          ``{"data": [...], "pagination": {"page", "page_size", "total", "total_pages"}}``.
          Always honours time filters and applies OFFSET/LIMIT on the server.

        Args:
            limit: max records in legacy mode (ignored if time filters set or paginated)
            binance_symbol: Binance trading symbol (default resolved from XAU pair)
            bybit_symbol: Bybit trading symbol (currently informational only)
            start_time: ISO timestamp lower bound
            end_time: ISO timestamp upper bound
            page: 1-based page index; enables paginated response shape
            page_size: records per page (1..500, default 50) — only used with page
        """
        from app.core.database import AsyncSessionLocal
        from app.models.market_data import SpreadRecord
        from sqlalchemy import select, func
        from datetime import datetime

        if binance_symbol is None:
            try:
                from app.services.hedging_pair_service import hedging_pair_service
                pair = hedging_pair_service.get_pair("XAU")
                if pair:
                    binance_symbol = pair.symbol_a.symbol
            except Exception:
                pass
            binance_symbol = binance_symbol or "XAUUSDT"

        paginated = page is not None
        if paginated:
            page = max(1, int(page))
            page_size = max(1, min(500, int(page_size or 50)))

        def _apply_filters(q):
            q = q.where(SpreadRecord.symbol == binance_symbol)
            if start_time:
                start_dt = datetime.fromisoformat(start_time.replace('Z', '+00:00')).replace(tzinfo=None)
                q = q.where(SpreadRecord.timestamp >= start_dt)
            if end_time:
                end_dt = datetime.fromisoformat(end_time.replace('Z', '+00:00')).replace(tzinfo=None)
                q = q.where(SpreadRecord.timestamp <= end_dt)
            return q

        async with AsyncSessionLocal() as session:
            base = _apply_filters(select(SpreadRecord))
            base = base.order_by(SpreadRecord.timestamp.desc())

            if paginated:
                count_q = _apply_filters(select(func.count(SpreadRecord.id)))
                total = (await session.execute(count_q)).scalar_one() or 0
                page_q = base.offset((page - 1) * page_size).limit(page_size)
                records = (await session.execute(page_q)).scalars().all()
                return {
                    "data": [self._spread_record_to_dict(r) for r in records],
                    "pagination": {
                        "page": page,
                        "page_size": page_size,
                        "total": int(total),
                        "total_pages": max(1, (int(total) + page_size - 1) // page_size),
                    },
                }

            # Legacy mode — list response
            if not start_time and not end_time:
                base = base.limit(limit)
            records = (await session.execute(base)).scalars().all()
            return [self._spread_record_to_dict(r) for r in records]

    @staticmethod
    def _spread_record_to_dict(record) -> dict:
        return {
            "id": str(record.id),
            "timestamp": record.timestamp.isoformat(),
            "binance_quote": {"bid": record.binance_bid, "ask": record.binance_ask},
            "bybit_quote": {"bid": record.bybit_bid, "ask": record.bybit_ask},
            "forward_spread": record.forward_spread,
            "reverse_spread": record.reverse_spread,
        }

    async def store_spread_history(
        self,
        spread_data: SpreadData,
        binance_symbol: str = "XAUUSDT",
        bybit_symbol: str = "XAUUSDT",
    ):
        """Store a spread sample in Redis only when both legs are fresh.

        Redis history is consumed by fallback/chart tooling, so accepting an old
        MT5 tick would make a weekend quote look like a live opportunity.  The
        PostgreSQL sampler applies the same policy; keeping the guard here also
        covers the 4Hz broadcaster path.
        """
        import os

        try:
            max_age_ms = int(os.getenv("SPREAD_MAX_TICK_AGE_MS", "15000"))
        except (TypeError, ValueError):
            max_age_ms = 15000
        max_age_ms = max(1000, min(300000, max_age_ms))
        now_ms = int(time.time() * 1000)
        stale = []
        for label, quote in (
            ("binance", getattr(spread_data, "binance_quote", None)),
            ("mt5", getattr(spread_data, "bybit_quote", None)),
        ):
            source_ms = getattr(quote, "src_ms", None) if quote is not None else None
            if source_ms is None:
                stale.append(f"{label}:missing_source_time")
                continue
            try:
                age_ms = now_ms - int(source_ms)
            except (TypeError, ValueError):
                stale.append(f"{label}:invalid_source_time")
                continue
            # Permit a small clock skew, but never persist a future or old tick.
            if age_ms < -5000 or age_ms > max_age_ms:
                stale.append(f"{label}:{age_ms}ms")
        if stale:
            logger.debug(
                "[SpreadHistory] skipped stale sample pair=%s/%s (%s)",
                binance_symbol, bybit_symbol, ",".join(stale),
            )
            return False

        redis_client = await self._get_redis()
        history_key = f"spread_history:{binance_symbol}:{bybit_symbol}"

        # Add to sorted set with timestamp as score
        await redis_client.zadd(
            history_key,
            {spread_data.model_dump_json(): spread_data.timestamp},
        )

        # Keep only last 1000 entries
        await redis_client.zremrangebyrank(history_key, 0, -1001)

        # Set expiry on the key (24 hours)
        await redis_client.expire(history_key, 86400)
        return True

    async def sync_server_time(self) -> Dict[str, int]:
        """Synchronize server time with Binance"""
        try:
            binance_time_data = await self.binance_client.get_server_time()
            binance_time = binance_time_data["serverTime"]
            local_time = int(time.time() * 1000)
            offset = binance_time - local_time

            # Store offset in Redis
            redis_client = await self._get_redis()
            await redis_client.set("time_offset", offset)

            return {
                "binance_time": binance_time,
                "local_time": local_time,
                "offset": offset,
            }
        except Exception as e:
            raise Exception(f"Failed to sync server time: {str(e)}")

    async def get_time_offset(self) -> int:
        """Get stored time offset"""
        redis_client = await self._get_redis()
        offset = await redis_client.get("time_offset")
        return int(offset) if offset else 0

    async def get_order_book(self) -> Dict[str, Any]:
        """
        Get order book data from both Binance and Bybit

        Returns:
            Dict with binance and bybit order book data
        """
        try:
            _sym_a = "XAUUSDT"
            try:
                from app.services.hedging_pair_service import hedging_pair_service
                pair = hedging_pair_service.get_pair("XAU")
                if pair:
                    _sym_a = pair.symbol_a.symbol
            except Exception:
                pass
            binance_book = await self._get_binance_order_book(_sym_a)
            bybit_book = await self._get_bybit_order_book(_sym_a)

            return {
                "binance": binance_book or {},
                "bybit": bybit_book or {},
                "timestamp": int(time.time() * 1000)
            }
        except Exception as e:
            logger.error(f"Failed to get order book: {e}")
            return {
                "binance": {},
                "bybit": {},
                "timestamp": int(time.time() * 1000),
                "error": str(e)
            }

    async def _get_binance_order_book(self, symbol: str = "XAUUSDT") -> Optional[Dict[str, Any]]:
        """
        Get Binance order book ticker (best bid/ask with volumes)

        Args:
            symbol: Trading symbol

        Returns:
            Dict with bid_price, bid_volume, ask_price, ask_volume
        """
        try:
            url = f"https://fapi.binance.com/fapi/v1/ticker/bookTicker?symbol={symbol}"
            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return {
                            'symbol': symbol,
                            'bid_price': round(float(data["bidPrice"]), 3),
                            'bid_volume': round(float(data["bidQty"]), 2),
                            'ask_price': round(float(data["askPrice"]), 3),
                            'ask_volume': round(float(data["askQty"]), 2),
                            'timestamp': int(time.time() * 1000)
                        }
                    else:
                        logger.error(f"Binance API error: {resp.status}")
                        return None
        except Exception as e:
            logger.error(f"Failed to get Binance order book: {e}")
            return None

    async def _get_bybit_order_book(self, symbol: str = "XAUUSDT") -> Optional[Dict[str, Any]]:
        """
        Get Bybit order book ticker (best bid/ask with volumes)

        Args:
            symbol: Trading symbol

        Returns:
            Dict with bid_price, bid_volume, ask_price, ask_volume
        """
        try:
            url = f"https://api.bybit.com/v5/market/orderbook?category=linear&symbol={symbol}&limit=1"
            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if data.get("retCode") == 0 and data.get("result"):
                            result = data["result"]
                            bids = result.get("b", [])
                            asks = result.get("a", [])

                            if bids and asks:
                                # bids and asks are arrays of [price, size]
                                return {
                                    'symbol': symbol,
                                    'bid_price': round(float(bids[0][0]), 3),
                                    'bid_volume': round(float(bids[0][1]), 2),
                                    'ask_price': round(float(asks[0][0]), 3),
                                    'ask_volume': round(float(asks[0][1]), 2),
                                    'timestamp': int(time.time() * 1000)
                                }
                        logger.error(f"Bybit API returned error: {data}")
                        return None
                    else:
                        logger.error(f"Bybit API error: {resp.status}")
                        return None
        except Exception as e:
            logger.error(f"Failed to get Bybit order book: {e}")
            return None


# Global instance
market_data_service = MarketDataService()
