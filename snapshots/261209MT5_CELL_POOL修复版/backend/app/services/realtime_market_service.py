"""
Real-time market data service
Fetches and stores real-time market data from Binance and Bybit
"""
import asyncio
import logging
import os
from datetime import datetime, time
from typing import Optional, Dict, Any, List
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.database import SessionLocal
from app.services.binance_client import BinanceFuturesClient
from app.services.binance_ws_client import binance_ws
from app.services.mt5_client import MT5Client
from app.models.market_data import MarketData, SpreadRecord
from app.models.account import Account
from app.core.platform import PlatformId
from app.models.platform import Platform

logger = logging.getLogger(__name__)


class RealTimeMarketDataService:
    """Service for fetching and storing real-time market data"""

    def __init__(self):
        # Initialize clients with credentials from settings
        self.binance_client = BinanceFuturesClient(
            api_key=settings.BINANCE_API_KEY,
            api_secret=settings.BINANCE_API_SECRET
        )
        self.mt5_client = MT5Client(
            login=int(settings.BYBIT_MT5_ID) if settings.BYBIT_MT5_ID else 0,
            password=settings.BYBIT_MT5_PASSWORD,
            server=settings.BYBIT_MT5_SERVER
        )
        self.running = False
        self.update_task: Optional[asyncio.Task] = None

    def check_active_accounts(self, db: Session) -> Dict[str, bool]:
        """Check if there are any enabled accounts for each platform

        Returns:
            Dict with platform names as keys and boolean values indicating if any account is enabled
        """
        try:
            # Query for enabled accounts grouped by platform
            # Join Account with Platform to filter by platform_name
            binance_enabled = db.query(Account).join(Platform).filter(
                Platform.platform_name == PlatformId.BINANCE.key,
                Account.is_active.is_(True)
            ).first() is not None

            bybit_enabled = db.query(Account).join(Platform).filter(
                Platform.platform_name == PlatformId.BYBIT.key,
                Account.is_active.is_(True)
            ).first() is not None

            return {
                "binance": binance_enabled,
                "bybit": bybit_enabled
            }
        except Exception as e:
            logger.error(f"Error checking active accounts: {e}")
            # Return False for both platforms on error to avoid unnecessary API calls
            return {"binance": False, "bybit": False}

    def is_mt5_market_open(self, pair_code: Optional[str] = None) -> bool:
        """Use the shared, DST-aware per-pair trading-hours authority."""
        try:
            from app.utils.trading_time import is_bybit_trading_hours
            is_open, message = is_bybit_trading_hours(pair_code=pair_code)
            if not is_open:
                logger.debug(f"MT5 market closed for {pair_code or 'XAU'}: {message}")
            return bool(is_open)
        except Exception as e:
            logger.error(f"Error checking MT5 market hours: {e}")
            return False

    @staticmethod
    def _max_spread_tick_age_ms() -> int:
        """Maximum source-tick age accepted for historical spread sampling."""
        try:
            value = int(os.getenv("SPREAD_MAX_TICK_AGE_MS", "15000"))
        except (TypeError, ValueError):
            value = 15000
        return max(1000, min(300000, value))

    @staticmethod
    def _quote_age_ms(quote: Any, now_ms: int) -> Optional[int]:
        """Return a conservative age from a quote envelope timestamp."""
        if quote is None:
            return None
        for field in ("src_ms", "recv_ms", "timestamp"):
            value = getattr(quote, field, None)
            try:
                value = int(value) if value is not None else 0
            except (TypeError, ValueError):
                value = 0
            if value > 0:
                # Broker clocks can be ahead of the host; such a tick is not
                # stale until its timestamp catches up with wall time.
                return max(0, now_ms - value)
        return None

    def _quotes_are_fresh(self, spread_data: Any) -> bool:
        """Reject rows built from a bridge/WS tick that is too old."""
        import time as _wall_time

        now_ms = int(_wall_time.time() * 1000)
        ages = [
            self._quote_age_ms(getattr(spread_data, "binance_quote", None), now_ms),
            self._quote_age_ms(getattr(spread_data, "bybit_quote", None), now_ms),
        ]
        known_ages = [age for age in ages if age is not None]
        if not known_ages:
            logger.warning("spread sample skipped: quote timestamps unavailable")
            return False
        max_age = self._max_spread_tick_age_ms()
        if any(age > max_age for age in known_ages):
            logger.warning(
                "spread sample skipped: stale quote age_ms=%s limit_ms=%s",
                max(known_ages), max_age,
            )
            return False
        return True

    async def start(self):
        """Start the real-time market data service"""
        if self.running:
            logger.warning("Market data service is already running")
            return

        self.running = True
        self.update_task = asyncio.create_task(self._update_loop())
        logger.info("Real-time market data service started")

    async def stop(self):
        """Stop the real-time market data service"""
        self.running = False
        if self.update_task:
            self.update_task.cancel()
            try:
                await self.update_task
            except asyncio.CancelledError:
                pass

        await self.binance_client.close()
        self.mt5_client.disconnect()
        logger.info("Real-time market data service stopped")

    async def _update_loop(self):
        """Main update loop for fetching market data"""
        while self.running:
            try:
                await self.fetch_and_store_all_pairs()
                await asyncio.sleep(settings.MARKET_DATA_UPDATE_INTERVAL)
            except Exception as e:
                logger.error(f"Error in market data update loop: {e}")
                await asyncio.sleep(5)  # Wait before retrying

    async def fetch_binance_ticker(self, symbol: str = "XAUUSDT") -> Optional[Dict[str, Any]]:
        """Fetch ticker data from Binance WebSocket stream (no REST call)"""
        if binance_ws.connected and binance_ws.bid and binance_ws.ask:
            return {
                "bid_price": binance_ws.bid,
                "ask_price": binance_ws.ask,
                "bid_qty": 0,
                "ask_qty": 0,
            }
        # Fallback to REST if WS not yet connected
        try:
            ticker = await self.binance_client.get_book_ticker(symbol)
            return {
                "bid_price": float(ticker.get("bidPrice", 0)),
                "ask_price": float(ticker.get("askPrice", 0)),
                "bid_qty": float(ticker.get("bidQty", 0)),
                "ask_qty": float(ticker.get("askQty", 0)),
            }
        except Exception as e:
            logger.error(f"Error fetching Binance ticker for {symbol}: {e}")
            return None

    async def fetch_bybit_ticker(self, symbol: str = "XAUUSD+") -> Optional[Dict[str, Any]]:
        """Fetch ticker data from Bybit MT5 (using XAUUSD+ for gold)"""
        try:
            # MT5 operations are synchronous, run in executor to avoid blocking
            loop = asyncio.get_event_loop()
            tick = await loop.run_in_executor(None, self.mt5_client.get_tick, symbol)

            if tick:
                return {
                    "bid_price": float(tick.get("bid", 0)),
                    "ask_price": float(tick.get("ask", 0)),
                    "bid_qty": 0,  # MT5 doesn't provide quantity in tick
                    "ask_qty": 0,
                    "last_price": float(tick.get("last", 0)),
                }
            return None
        except Exception as e:
            logger.error(f"Error fetching Bybit MT5 ticker for {symbol}: {e}")
            return None

    async def fetch_and_store_all_pairs(self):
        """20260706 多对化入口: 循环持久化全部「用户已绑定A+B账户」交易对的点差
        (原实现仅默认XAU对, 多对下图表被迫共用XAU数据)。行情走 get_current_spread
        (use_cache=True) — 1s广播器已在喂缓存, 本方法不新增上游行情压力。
        每12个周期(约60s)另采样一次资金费/过夜费到 pair_rate_records, 并做滚动清理。"""
        import time as _t
        from sqlalchemy import text as _sqt
        cache = getattr(self, "_bound_pairs_cache", None)
        now = _t.time()
        if not cache or now - cache.get("ts", 0) > 60:
            pairs = []
            db = SessionLocal()
            try:
                pairs = [r[0] for r in db.execute(_sqt(
                    "SELECT DISTINCT pair_code FROM user_pair_accounts "
                    "WHERE account_a_id IS NOT NULL AND account_b_id IS NOT NULL")).fetchall()]
            except Exception as e:
                logger.debug(f"bound pairs query failed: {e}")
            finally:
                db.close()
            cache = {"ts": now, "pairs": pairs or ["XAU"]}
            self._bound_pairs_cache = cache

        # 账户启用/休市闸(与原单对实现同语义, 每周期只判一次)
        db = SessionLocal()
        try:
            active_accounts = self.check_active_accounts(db)
        finally:
            db.close()
        if not (active_accounts.get("binance") and active_accounts.get("bybit")):
            return
        from app.services.hedging_pair_service import hedging_pair_service
        for pc in cache["pairs"]:
            try:
                pair = hedging_pair_service.get_pair(pc)
                if not pair or not pair.is_active or not pair.symbol_a or not pair.symbol_b:
                    continue
                # 统一复用交易门禁：黄金夏令时周一06:00、冬令时07:00；
                # 同时保留品种差异、节假日和加密品种7x24规则。
                if not self.is_mt5_market_open(pc):
                    continue
                # Keep the sampler on the pair's own MT5 bridge.  Without the
                # platform hint a multi-bridge deployment can read the default
                # bridge (for example XAU/Bybit) while persisting ICXAU data.
                await self._store_spread_for_pair(
                    pc,
                    pair.symbol_a.symbol,
                    pair.symbol_b.symbol,
                    mt5_platform_id=pair.symbol_b.platform_id,
                )
            except Exception as e:
                logger.debug(f"spread persist {pc} failed: {e}")

        self._rate_tick = getattr(self, "_rate_tick", 0) + 1
        if self._rate_tick % 12 == 0:
            db = SessionLocal()
            try:
                from datetime import timedelta
                cutoff = datetime.utcnow() - timedelta(days=7)
                db.query(SpreadRecord).filter(SpreadRecord.timestamp < cutoff).delete(synchronize_session=False)
                db.commit()
            except Exception:
                db.rollback()
            finally:
                db.close()
            try:
                await self._store_rate_samples(cache["pairs"])
            except Exception as e:
                logger.warning(f"rate sampling failed: {e}")

    async def _store_spread_for_pair(
        self,
        pair_code: str,
        sym_a: str,
        sym_b: str,
        mt5_platform_id: Optional[int] = None,
    ) -> bool:
        """单对点差落库(带pair_code)。行情读共享缓存, 失败静默跳过本轮。"""
        from app.services.market_service import market_data_service as _mds
        try:
            spread_data = await _mds.get_current_spread(
                binance_symbol=sym_a,
                bybit_symbol=sym_b,
                use_cache=True,
                mt5_platform_id=mt5_platform_id,
            )
        except Exception:
            return False
        if not spread_data or not getattr(spread_data, "binance_quote", None) or not getattr(spread_data, "bybit_quote", None):
            return False
        if not self._quotes_are_fresh(spread_data):
            return False
        bq, yq = spread_data.binance_quote, spread_data.bybit_quote
        db = SessionLocal()
        try:
            db.add(SpreadRecord(
                symbol=sym_a,
                pair_code=pair_code,
                binance_bid=bq.bid_price, binance_ask=bq.ask_price,
                bybit_bid=yq.bid_price, bybit_ask=yq.ask_price,
                forward_spread=yq.bid_price - bq.bid_price,
                reverse_spread=bq.ask_price - yq.ask_price,
                timestamp=datetime.utcnow(),
            ))
            db.commit()
            return True
        except Exception as e:
            logger.debug(f"spread row insert failed {pair_code}: {e}")
            db.rollback()
            return False
        finally:
            db.close()

    async def _store_rate_samples(self, pairs):
        """资金费(币安premiumIndex)+过夜费(桥swap, 复用API层实现含30s缓存与候选桥后备)
        按对采样落库(约60s一轮), pair_rate_records 保留14天。"""
        from sqlalchemy import text as _sqt
        from app.services.hedging_pair_service import hedging_pair_service
        rows = []
        for pc in pairs:
            pair = hedging_pair_service.get_pair(pc)
            if not pair or not pair.is_active or not pair.symbol_a:
                continue
            fr = mp = None
            try:
                from app.services.binance_client import BinanceFuturesClient as _BFC
                _c = _BFC("", "")
                try:
                    d = await asyncio.wait_for(_c.get_premium_index(pair.symbol_a.symbol), timeout=6.0)
                    fr = float(d.get("lastFundingRate", 0))
                    mp = float(d.get("markPrice", 0))
                finally:
                    await _c.close()
            except Exception:
                pass
            ls = ss = None
            try:
                # 懒导入避免模块级循环依赖
                from app.api.v1.market import get_bybit_swap_rate as _swap_ep
                sw = await _swap_ep(pair_code=pc)
                ls = sw.get("long_swap_per_lot")
                ss = sw.get("short_swap_per_lot")
            except Exception:
                pass
            if fr is None and ls is None:
                continue
            rows.append((pc, fr, mp, ls, ss))
        if not rows:
            return
        db = SessionLocal()
        try:
            for pc, fr, mp, ls, ss in rows:
                db.execute(_sqt(
                    "INSERT INTO pair_rate_records(pair_code, funding_rate, mark_price, "
                    "long_swap_per_lot, short_swap_per_lot, timestamp) "
                    "VALUES (:pc, :fr, :mp, :ls, :ss, (now() at time zone 'utc'))"),
                    {"pc": pc, "fr": fr, "mp": mp, "ls": ls, "ss": ss})
            db.execute(_sqt(
                "DELETE FROM pair_rate_records WHERE timestamp < (now() at time zone 'utc') - interval '14 days'"))
            db.commit()
        except Exception as e:
            logger.warning(f"rate sample persist failed: {e}")
            db.rollback()
        finally:
            db.close()

    async def fetch_and_store_market_data(self, symbol: str = "XAUUSDT"):
        """Fetch spread via the shared market_data_service (MT5 HTTP bridge path)
        and persist a ``SpreadRecord`` row.

        Previously this method rolled its own Binance WS + local MT5 DLL calls,
        which no longer works on the Linux host (no DLL). We now delegate to
        ``market_service.market_data_service.get_current_spread`` — the same
        path used by the WebSocket broadcaster, which already routes through
        the MT5 HTTP bridge with multi-bridge failover. The broadcast stream
        and the persisted history thus share one data source.

        Scope: only the default (XAU) pair is persisted, matching existing
        semantics. Other active pairs are broadcast live but not written here.
        """
        bybit_symbol = "XAUUSD+"
        try:
            from app.services.hedging_pair_service import hedging_pair_service
            pair = hedging_pair_service.get_default_pair()
            if pair and pair.is_active:
                symbol = pair.symbol_a.symbol
                bybit_symbol = pair.symbol_b.symbol
            elif pair and not pair.is_active:
                logger.debug("Default XAU pair is disabled; skipping spread persistence")
                return
            else:
                bybit_symbol = "XAUUSD+" if symbol == "XAUUSDT" else symbol
        except Exception:
            bybit_symbol = "XAUUSD+" if symbol == "XAUUSDT" else symbol

        db = SessionLocal()
        try:
            active_accounts = self.check_active_accounts(db)
            mt5_market_open = self.is_mt5_market_open("XAU")
            should_call_binance = active_accounts["binance"]
            should_call_bybit = active_accounts["bybit"] and mt5_market_open

            if not should_call_binance and not should_call_bybit:
                logger.debug("No API calls needed: no enabled accounts or market closed")
                return
            if active_accounts["bybit"] and not mt5_market_open:
                logger.debug("MT5 market closed; skipping spread persistence")
                return
            if not (should_call_binance and should_call_bybit):
                logger.debug("Only one side enabled; spread cannot be computed, skipping")
                return

            from app.services.market_service import market_data_service as _mds
            try:
                spread_data = await _mds.get_current_spread(
                    binance_symbol=symbol,
                    bybit_symbol=bybit_symbol,
                    use_cache=False,
                )
            except Exception as fetch_err:
                logger.warning(f"Spread fetch failed for {symbol}/{bybit_symbol}: {fetch_err}")
                return

            bq = spread_data.binance_quote
            yq = spread_data.bybit_quote
            forward_spread = yq.bid_price - bq.bid_price
            reverse_spread = bq.ask_price - yq.ask_price
            timestamp = datetime.utcnow()

            if not self._quotes_are_fresh(spread_data):
                return

            db.add(SpreadRecord(
                symbol=symbol,
                pair_code="XAU",
                binance_bid=bq.bid_price,
                binance_ask=bq.ask_price,
                bybit_bid=yq.bid_price,
                bybit_ask=yq.ask_price,
                forward_spread=forward_spread,
                reverse_spread=reverse_spread,
                timestamp=timestamp,
            ))

            from datetime import timedelta
            cutoff_time = timestamp - timedelta(days=7)
            deleted_count = db.query(SpreadRecord).filter(
                SpreadRecord.timestamp < cutoff_time
            ).delete(synchronize_session=False)
            if deleted_count > 0:
                logger.info(f"Cleaned up {deleted_count} old spread records (>7d)")

            db.commit()
            logger.debug(f"Spread data stored successfully for {symbol}")

        except Exception as e:
            logger.error(f"Error storing spread data: {e}")
            db.rollback()
        finally:
            db.close()

    async def get_latest_market_data(self, symbol: str = "XAUUSDT") -> Optional[Dict[str, Any]]:
        """Get the latest market data from database (spread records only)

        Note: Market data is no longer stored in database.
        This method now reads from spread_records table only.
        """
        db = SessionLocal()
        try:
            # Get latest spread record
            spread_record = db.query(SpreadRecord).filter(
                SpreadRecord.symbol == symbol
            ).order_by(SpreadRecord.timestamp.desc()).first()

            if not spread_record:
                return None

            # Calculate mid prices
            binance_mid = (spread_record.binance_bid + spread_record.binance_ask) / 2
            bybit_mid = (spread_record.bybit_bid + spread_record.bybit_ask) / 2

            return {
                "binance_bid": spread_record.binance_bid,
                "binance_ask": spread_record.binance_ask,
                "binance_mid": binance_mid,
                "bybit_bid": spread_record.bybit_bid,
                "bybit_ask": spread_record.bybit_ask,
                "bybit_mid": bybit_mid,
                "forward_spread": spread_record.forward_spread,
                "reverse_spread": spread_record.reverse_spread,
                "timestamp": spread_record.timestamp.isoformat()
            }

        except Exception as e:
            logger.error(f"Error getting latest market data: {e}")
            return None
        finally:
            db.close()


# Global instance
market_data_service = RealTimeMarketDataService()
