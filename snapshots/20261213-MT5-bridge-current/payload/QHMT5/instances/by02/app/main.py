"""
MT5 Bridge Microservice  v2.0
Windows Server 2025 专用 — 支持多终端实例、完整14端点
端口: 8001（系统主账户）| 8002（用户账户，可选）

端点清单 (对应 Go mt5/handler.go 12条路由 + 额外交易端点):
  GET  /health
  GET  /mt5/connection/status
  POST /mt5/connection/reconnect
  GET  /mt5/positions
  GET  /mt5/account/balance
  GET  /mt5/account/info
  GET  /mt5/symbols
  GET  /mt5/tick/{symbol}
  GET  /mt5/history/deals
  GET  /mt5/history/orders
  POST /mt5/order
  POST /mt5/position/close
  POST /mt5/position/close-all
  POST /mt5/cancel-all
"""

import asyncio
import functools
import os
import threading
import time
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any

import MetaTrader5 as mt5
from fastapi import FastAPI, HTTPException, Depends, Header, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dotenv import load_dotenv

load_dotenv()

# ─── 日志 ────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("mt5-bridge")

# ─── 配置（从 .env 读取）────────────────────────────────────────────────────
API_KEY        = os.getenv("API_KEY",           "").strip()
if not API_KEY:
    raise RuntimeError("API_KEY is required")
TRADE_ENABLED   = os.getenv("TRADE_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
MT5_LOGIN      = int(os.getenv("MT5_LOGIN",     "0"))
MT5_PASSWORD   = os.getenv("MT5_PASSWORD",      "")
MT5_SERVER     = os.getenv("MT5_SERVER",        "Bybit-Live-2")
MT5_PATH       = os.getenv("MT5_PATH",          r"C:\Program Files\MetaTrader 5\terminal64.exe")
MT5_PORTABLE   = os.getenv("MT5_PORTABLE", "1").strip().lower() not in {"0", "false", "no", "off"}
SERVICE_PORT   = int(os.getenv("SERVICE_PORT",  "8001"))
INSTANCE_NAME  = os.getenv("INSTANCE_NAME",     "system")   # 'system' | 'cq987'

# ─── FastAPI ─────────────────────────────────────────────────────────────────
app = FastAPI(
    title=f"MT5 Bridge [{INSTANCE_NAME}]",
    version="2.0.0",
    description="Hustle2026 MT5 Windows Microservice",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── 安全 ─────────────────────────────────────────────────────────────────────
def verify_api_key(x_api_key: str = Header(...)):
    if x_api_key != API_KEY:
        raise HTTPException(status_code=403, detail="Invalid API Key")
    return x_api_key

def require_trade_enabled():
    if not TRADE_ENABLED:
        raise HTTPException(status_code=403, detail="Quote-only bridge: trading disabled")
    return True

# ────────────────────────────────────────────────────────────────────────────
# Pydantic 模型
# ────────────────────────────────────────────────────────────────────────────
class OrderRequest(BaseModel):
    symbol: str
    volume: float
    order_type: str          # "buy" | "sell" | "buy_limit" | "sell_limit"
    price: Optional[float]   = None
    sl:    Optional[float]   = None
    tp:    Optional[float]   = None
    deviation: int           = 10
    comment:   str           = ""
    position_ticket: Optional[int] = None  # 用于平仓
    request_id: Optional[str] = None  # M2幂等键(V1.1 §9.2): 同键重放只返回原结果

class ClosePositionRequest(BaseModel):
    symbol: str
    side:   str              # "buy"(平空) | "sell"(平多)
    volume: Optional[float] = None
    ticket: Optional[int]   = None

class CloseAllRequest(BaseModel):
    symbol: Optional[str] = None   # None = 全部品种

class CancelAllRequest(BaseModel):
    symbol: Optional[str] = None

# ────────────────────────────────────────────────────────────────────────────
# MT5 连接管理
# ────────────────────────────────────────────────────────────────────────────
class MT5Manager:
    def __init__(self):
        self.connected   = False
        self.failures    = 0
        self.last_ok_at: Optional[datetime] = None
        self.last_attempt: Optional[datetime] = None
        self.STALE_SEC   = 30   # 超过30s无请求算陈旧
        self.MAX_DELAY   = 60
        self.CONNECT_TIMEOUT_MS = 5000
        self.RETRY_DELAY_SEC = 1.0
        self.CONNECT_LOCK_WAIT_SEC = 0.12
        self._connect_lock = threading.Lock()
        self._next_attempt_mono = 0.0

    def _on_failure(self):
        self.connected = False
        self.failures += 1
        self._next_attempt_mono = time.monotonic() + self.RETRY_DELAY_SEC

    # ── 内部连接 ──────────────────────────────────────────────────────────
    def _do_connect(self) -> bool:
        self.last_attempt = datetime.utcnow()
        try:
            if not mt5.initialize(path=MT5_PATH, timeout=self.CONNECT_TIMEOUT_MS, portable=MT5_PORTABLE):
                # cold terminal fallback (post-reboot, no pre-running terminal): force login-on-init
                if not mt5.initialize(
                    path=MT5_PATH,
                    login=MT5_LOGIN,
                    password=MT5_PASSWORD,
                    server=MT5_SERVER,
                    timeout=self.CONNECT_TIMEOUT_MS,
                    portable=MT5_PORTABLE,
                ):
                    logger.error(f"mt5.initialize failed: {mt5.last_error()}")
                    self._on_failure()
                    return False

            # 已登录正确账户则跳过 login()
            info = mt5.account_info()
            if info and info.login == MT5_LOGIN:
                logger.info(f"MT5 already connected: {MT5_LOGIN}@{MT5_SERVER}")
                self._on_success()
                self._activate_symbols()
                return True

            if not mt5.login(MT5_LOGIN, password=MT5_PASSWORD,
                             server=MT5_SERVER, timeout=10000):
                logger.error(f"mt5.login failed: {mt5.last_error()}")
                mt5.shutdown()
                self._on_failure()
                return False

            self._on_success()
            self._activate_symbols()
            logger.info(f"MT5 connected: {MT5_LOGIN}@{MT5_SERVER}")
            return True

        except Exception as e:
            logger.error(f"MT5 connect exception: {e}")
            self._on_failure()
            return False

    def _on_success(self):
        self.connected  = True
        self.failures   = 0
        self.last_ok_at = datetime.utcnow()
        self._next_attempt_mono = 0.0

    def _activate_symbols(self):
        for sym in ["XAUUSD+", "XAUUSD.S", "XAUUSD"]:
            try:
                info = mt5.symbol_info(sym)
                if info and not info.visible:
                    mt5.symbol_select(sym, True)
                    logger.info(f"Activated symbol: {sym}")
            except Exception:
                pass

    # ── 健康检测 ─────────────────────────────────────────────────────────
    def is_healthy(self) -> bool:
        if not self.connected:
            return False
        if self.last_ok_at is None:
            return False
        stale = (datetime.utcnow() - self.last_ok_at).total_seconds() > self.STALE_SEC
        return not stale

    # ── 对外接口：确保已连接 ─────────────────────────────────────────────
    def ensure(self) -> bool:
        if self.is_healthy():
            return True

        # Only one request may touch MT5 initialization. Other reads fail fast
        # instead of creating an authorization storm or delaying the trade lane.
        if not self._connect_lock.acquire(timeout=self.CONNECT_LOCK_WAIT_SEC):
            return False
        try:
            if self.is_healthy():
                return True
            try:
                if self.connected and mt5.account_info() is not None:
                    self.last_ok_at = datetime.utcnow()
                    return True
            except Exception:
                pass

            self.connected = False
            if time.monotonic() < self._next_attempt_mono:
                return False
            return self._do_connect()
        finally:
            self._connect_lock.release()

    def ping(self):
        """刷新 last_ok_at，防止误判陈旧"""
        self.last_ok_at = datetime.utcnow()

    def disconnect(self):
        try:
            mt5.shutdown()
        except Exception:
            pass
        self.connected = False

    def reconnect(self) -> bool:
        if not self._connect_lock.acquire(timeout=self.CONNECT_LOCK_WAIT_SEC):
            return False
        try:
            self.disconnect()
            self._next_attempt_mono = 0.0
            return self._do_connect()
        finally:
            self._connect_lock.release()

    def get_status(self) -> Dict[str, Any]:
        return {
            "connected":  self.connected,
            "healthy":    self.is_healthy(),
            "failures":   self.failures,
            "last_ok_at": self.last_ok_at.isoformat() if self.last_ok_at else None,
            "account":    MT5_LOGIN,
            "server":     MT5_SERVER,
            "instance":   INSTANCE_NAME,
        }


mgr = MT5Manager()

# MT5's Python API is synchronous. Running it directly inside async route
# handlers blocks Uvicorn's event loop, so one slow terminal call can make the
# bridge keep LISTENING while every HTTP request times out. Read calls use
# FastAPI's worker pool; trade calls use a dedicated single worker so account
# polling cannot consume the execution slot.
_TRADE_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mt5-trade")
_ACTIVE_CALLS: Dict[int, tuple] = {}
_ACTIVE_CALLS_LOCK = threading.Lock()
_CALL_STUCK_SEC = float(os.getenv("MT5_CALL_STUCK_SEC", "15"))

# MetaTrader5's Python binding is process-global and is not safe to call from
# the read worker pool while order_send() is running on the trade worker.  A
# short, trade-priority IPC gate keeps reads from queueing in front of a hedge
# request.  Read callers fail fast and their upstream LKG/cache handles the
# transient gap; the order path waits for an already-running read to finish.
_MT5_IPC_LOCK = threading.Lock()
_MT5_TRADE_PENDING = threading.Event()
_MT5_TRADE_PENDING_LOCK = threading.Lock()
_MT5_TRADE_PENDING_COUNT = 0
_MT5_READ_WAIT_SEC = float(os.getenv("MT5_READ_WAIT_SEC", "0.08"))
_MT5_TRADE_WAIT_SEC = float(os.getenv("MT5_TRADE_WAIT_SEC", "9.0"))


def _trade_pending(delta: int) -> None:
    global _MT5_TRADE_PENDING_COUNT
    with _MT5_TRADE_PENDING_LOCK:
        _MT5_TRADE_PENDING_COUNT = max(0, _MT5_TRADE_PENDING_COUNT + delta)
        if _MT5_TRADE_PENDING_COUNT:
            _MT5_TRADE_PENDING.set()
        else:
            _MT5_TRADE_PENDING.clear()


def _acquire_mt5_read_slot() -> bool:
    """Take the MT5 IPC slot only when no trade is queued or in flight."""
    if _MT5_TRADE_PENDING.is_set():
        return False
    if not _MT5_IPC_LOCK.acquire(timeout=max(0.0, _MT5_READ_WAIT_SEC)):
        return False
    if _MT5_TRADE_PENDING.is_set():
        _MT5_IPC_LOCK.release()
        return False
    return True


def _run_tracked(call_name: str, fn, *args, **kwargs):
    thread_id = threading.get_ident()
    started = time.perf_counter()
    with _ACTIVE_CALLS_LOCK:
        _ACTIVE_CALLS[thread_id] = (call_name, started)
    try:
        return fn(*args, **kwargs)
    finally:
        with _ACTIVE_CALLS_LOCK:
            _ACTIVE_CALLS.pop(thread_id, None)


def _active_call_snapshot():
    now = time.perf_counter()
    with _ACTIVE_CALLS_LOCK:
        calls = list(_ACTIVE_CALLS.values())
    if not calls:
        return None, 0.0, 0
    name, started = min(calls, key=lambda item: item[1])
    return name, max(0.0, now - started), len(calls)


def mt5_read_call(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        if not _acquire_mt5_read_slot():
            # Do not let dashboard/position polling queue ahead of an order.
            # Callers already retain last-known-good state for this read path.
            raise HTTPException(503, "MT5 read deferred while trade lane is active")
        try:
            return _run_tracked(fn.__name__, fn, *args, **kwargs)
        finally:
            _MT5_IPC_LOCK.release()
    return wrapped


def mt5_trade_call(fn):
    @functools.wraps(fn)
    async def wrapped(*args, **kwargs):
        received = time.perf_counter()
        started = [received]
        ipc_wait = [0.0]
        _trade_pending(1)

        def invoke():
            started[0] = time.perf_counter()
            lock_started = time.perf_counter()
            acquired = _MT5_IPC_LOCK.acquire(timeout=max(0.0, _MT5_TRADE_WAIT_SEC))
            ipc_wait[0] = (time.perf_counter() - lock_started) * 1000.0
            if not acquired:
                raise HTTPException(503, "MT5 trade lane unavailable")
            try:
                return _run_tracked(fn.__name__, fn, *args, **kwargs)
            finally:
                _MT5_IPC_LOCK.release()

        try:
            result = await asyncio.get_running_loop().run_in_executor(
                _TRADE_EXECUTOR, invoke
            )
            finished = time.perf_counter()
            logger.info(
                "[MT5_TRADE_TIMING] call=%s queue_ms=%.1f ipc_wait_ms=%.1f "
                "exec_ms=%.1f total_ms=%.1f",
                fn.__name__,
                (started[0] - received) * 1000.0,
                ipc_wait[0],
                (finished - started[0]) * 1000.0,
                (finished - received) * 1000.0,
            )
            return result
        finally:
            _trade_pending(-1)
    return wrapped


_SYMBOLS_CACHE = {"at": 0.0, "value": None}
_SYMBOLS_CACHE_LOCK = threading.Lock()
_SYMBOLS_CACHE_TTL_SEC = float(os.getenv("MT5_SYMBOLS_CACHE_TTL_SEC", "3600"))
_HISTORY_SWAP_CACHE = {"at": 0.0, "value": 0.0}
_HISTORY_SWAP_CACHE_LOCK = threading.Lock()
_HISTORY_SWAP_CACHE_TTL_SEC = float(
    os.getenv("MT5_HISTORY_SWAP_CACHE_TTL_SEC", "300")
)

# ─── 生命周期 ─────────────────────────────────────────────────────────────────
@app.on_event("startup")
async def on_startup():
    logger.info(f"Starting MT5 Bridge [{INSTANCE_NAME}] port={SERVICE_PORT}")
    mgr.ensure()

@app.on_event("shutdown")
async def on_shutdown():
    mgr.disconnect()

# ────────────────────────────────────────────────────────────────────────────
# 辅助：标准化量和价格
# ────────────────────────────────────────────────────────────────────────────
def _normalize_volume(volume: float, sym_info) -> float:
    step = sym_info.volume_step
    vmin = sym_info.volume_min
    vmax = sym_info.volume_max
    v = round(round(volume / step) * step, 8)
    v = max(v, vmin)
    if v > vmax:
        logger.warning(f"Volume {v} > volume_max {vmax}, capping")
        v = vmax
    return v

def _normalize_price(price: float, digits: int) -> float:
    return round(price, digits)


# Market orders must carry the terminal's current executable side.  Without
# this field MT5 may fill against a later quote even when ``deviation`` is
# small.  Keep the age gate conservative and configurable so a stale terminal
# feed fails closed instead of creating an unbounded hedge price.
MT5_TRADE_TICK_MAX_AGE_MS = float(
    os.getenv("MT5_TRADE_TICK_MAX_AGE_MS", "2000")
)
_PRICE_REFRESH_RETCODES = {
    getattr(mt5, "TRADE_RETCODE_REQUOTE", 10004),
    getattr(mt5, "TRADE_RETCODE_PRICE_CHANGED", 10020),
    getattr(mt5, "TRADE_RETCODE_PRICE_OFF", 10021),
}
_TICK_OBSERVATIONS = {}
_TICK_OBSERVATIONS_LOCK = threading.Lock()
_TICK_EPOCH_HOUR_MS = 3_600_000
_TICK_EPOCH_MAX_OFFSET_HOURS = 14
_TICK_EPOCH_CALIBRATION_WINDOW_MS = 5000.0
_TICK_EPOCH_PROGRESS_TOLERANCE_MS = 5000.0
_TICK_EPOCH_OFFSET_MS = None


def _observe_tick_time(symbol: str, tick_time_msc: int) -> float:
    """Track quote age and automatically follow MT5 UTC/DST changes."""
    global _TICK_EPOCH_OFFSET_MS
    if tick_time_msc <= 0:
        return float("inf")
    now_wall_ms = time.time() * 1000.0
    now_mono = time.monotonic()
    with _TICK_OBSERVATIONS_LOCK:
        previous = _TICK_OBSERVATIONS.get(symbol)

        # A fresh broker tick gives us a safe whole-hour offset candidate.
        # Re-evaluating it on every call fixes a DST transition while this
        # process remains alive; the monotonic sample still detects freezes.
        raw_offset_ms = float(tick_time_msc) - now_wall_ms
        offset_hours = int(round(raw_offset_ms / _TICK_EPOCH_HOUR_MS))
        candidate_offset_ms = offset_hours * _TICK_EPOCH_HOUR_MS
        candidate_age_ms = now_wall_ms - (
            float(tick_time_msc) - candidate_offset_ms
        )
        candidate_valid = (
            abs(offset_hours) <= _TICK_EPOCH_MAX_OFFSET_HOURS
            and -_TICK_EPOCH_CALIBRATION_WINDOW_MS
            <= candidate_age_ms
            <= _TICK_EPOCH_CALIBRATION_WINDOW_MS
        )
        offset_change_observable = (
            _TICK_EPOCH_OFFSET_MS is None
            or (previous is not None and tick_time_msc != previous[0])
        )
        if (
            candidate_valid
            and offset_change_observable
            and _TICK_EPOCH_OFFSET_MS != candidate_offset_ms
        ):
            old_offset_ms = _TICK_EPOCH_OFFSET_MS
            _TICK_EPOCH_OFFSET_MS = candidate_offset_ms
            logger.info(
                "MT5 tick epoch offset recalibrated symbol=%s old_ms=%s new_ms=%s",
                symbol,
                old_offset_ms,
                candidate_offset_ms,
            )

        if previous is not None and tick_time_msc < previous[0]:
            _TICK_EPOCH_OFFSET_MS = candidate_offset_ms if candidate_valid else None
            _TICK_OBSERVATIONS.clear()
            _TICK_OBSERVATIONS[symbol] = (tick_time_msc, now_mono)
            return float("inf")
        if previous is not None and now_mono < previous[1]:
            _TICK_OBSERVATIONS[symbol] = (tick_time_msc, now_mono)
            return float("inf")
        if previous is not None and tick_time_msc > previous[0]:
            tick_delta_ms = float(tick_time_msc - previous[0])
            monotonic_delta_ms = (now_mono - previous[1]) * 1000.0
            if abs(tick_delta_ms - monotonic_delta_ms) > _TICK_EPOCH_PROGRESS_TOLERANCE_MS:
                _TICK_OBSERVATIONS[symbol] = (tick_time_msc, now_mono)
                return float("inf")

        if _TICK_EPOCH_OFFSET_MS is None:
            _TICK_OBSERVATIONS[symbol] = (tick_time_msc, now_mono)
            return float("inf")

        corrected_wall_age_ms = now_wall_ms - (
            float(tick_time_msc) - _TICK_EPOCH_OFFSET_MS
        )
        if corrected_wall_age_ms < -_TICK_EPOCH_CALIBRATION_WINDOW_MS:
            return float("inf")
        if previous is None or tick_time_msc > previous[0]:
            _TICK_OBSERVATIONS[symbol] = (tick_time_msc, now_mono)
            monotonic_age_ms = 0.0
        else:
            monotonic_age_ms = max(0.0, (now_mono - previous[1]) * 1000.0)
        return max(monotonic_age_ms, max(0.0, corrected_wall_age_ms))


def _market_reference_price(symbol: str, order_type: int, digits: int) -> Dict[str, Any]:
    """Return a fresh executable-side quote for a market order."""
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        if not mt5.symbol_select(symbol, True):
            raise HTTPException(503, f"Symbol unavailable: {symbol}: {mt5.last_error()}")
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise HTTPException(503, f"No current tick for {symbol}: {mt5.last_error()}")

    is_buy = order_type == mt5.ORDER_TYPE_BUY
    raw_price = getattr(tick, "ask" if is_buy else "bid", 0.0) or 0.0
    if raw_price <= 0.0:
        raise HTTPException(503, f"Invalid executable quote for {symbol}")

    tick_time_msc = int(getattr(tick, "time_msc", 0) or 0)
    age_ms = _observe_tick_time(symbol, tick_time_msc)
    if age_ms > MT5_TRADE_TICK_MAX_AGE_MS:
        raise HTTPException(
            503,
            f"Stale MT5 quote for {symbol}: {age_ms:.0f}ms "
            f"> {MT5_TRADE_TICK_MAX_AGE_MS:.0f}ms",
        )

    return {
        "price": _normalize_price(float(raw_price), digits),
        "time_msc": tick_time_msc,
        "age_ms": round(age_ms, 1) if age_ms is not None else None,
    }

ORDER_TYPE_MAP = {
    "buy":        mt5.ORDER_TYPE_BUY,
    "sell":       mt5.ORDER_TYPE_SELL,
    "buy_limit":  mt5.ORDER_TYPE_BUY_LIMIT,
    "sell_limit": mt5.ORDER_TYPE_SELL_LIMIT,
    "buy_stop":   mt5.ORDER_TYPE_BUY_STOP,
    "sell_stop":  mt5.ORDER_TYPE_SELL_STOP,
}

# ────────────────────────────────────────────────────────────────────────────
# 端点实现
# ────────────────────────────────────────────────────────────────────────────

# ── 1. Health ─────────────────────────────────────────────────────────────
@app.get("/health")
async def health():
    active_call, active_for, active_count = _active_call_snapshot()
    mt5_ok = bool(mgr.connected and active_for < _CALL_STUCK_SEC)
    return {
        "status":   "ok" if mt5_ok else "degraded",
        "service":  "mt5-bridge",
        "instance": INSTANCE_NAME,
        "mt5":      mt5_ok,
        "active_call": active_call,
        "active_call_ms": round(active_for * 1000.0, 1),
        "active_calls": active_count,
    }

# ── 2. Connection Status ──────────────────────────────────────────────────
@app.get("/mt5/connection/status", dependencies=[Depends(verify_api_key)])
@mt5_read_call
def connection_status():
    status = mgr.get_status()
    if mgr.connected:
        info = mt5.account_info()
        if info:
            mgr.ping()
            status.update({
                "balance": info.balance,
                "equity":  info.equity,
            })
    return status

@app.get("/mt5/runtime/trade-capability", dependencies=[Depends(verify_api_key)])
@mt5_read_call
def trade_capability():
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")
    terminal = mt5.terminal_info()
    account = mt5.account_info()
    if terminal is None or account is None:
        raise HTTPException(500, f"MT5 capability query failed: {mt5.last_error()}")
    mgr.ping()
    return {
        "login": int(account.login),
        "bridge_trade_enabled": TRADE_ENABLED,
        "terminal_connected": bool(getattr(terminal, "connected", False)),
        "terminal_trade_allowed": bool(getattr(terminal, "trade_allowed", False)),
        "terminal_tradeapi_disabled": bool(getattr(terminal, "tradeapi_disabled", True)),
        "account_trade_allowed": bool(getattr(account, "trade_allowed", False)),
        "account_trade_expert": bool(getattr(account, "trade_expert", False)),
        "terminal_path": str(getattr(terminal, "path", "") or ""),
        "terminal_data_path": str(getattr(terminal, "data_path", "") or ""),
    }

# ── 3. Reconnect ──────────────────────────────────────────────────────────
@app.post("/mt5/connection/reconnect", dependencies=[Depends(verify_api_key)])
@mt5_trade_call
def reconnect():
    ok = mgr.reconnect()
    return {"success": ok, "instance": INSTANCE_NAME}

# ── 4. Positions ──────────────────────────────────────────────────────────
@app.get("/mt5/positions", dependencies=[Depends(verify_api_key)])
@mt5_read_call
def get_positions(symbol: Optional[str] = Query(None)):
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")
    raw = mt5.positions_get(symbol=symbol) if symbol else mt5.positions_get()
    mgr.ping()
    if raw is None:
        return {"positions": []}
    positions = [
        {
            "ticket":          p.ticket,
            "symbol":          p.symbol,
            "type":            p.type,        # 0=BUY 1=SELL
            "volume":          p.volume,
            "price_open":      p.price_open,
            "price_current":   p.price_current,
            "profit":          p.profit,
            "swap":            p.swap,
            "sl":              p.sl,
            "tp":              p.tp,
            "margin":          getattr(p, "margin", 0.0),
            "price_liquidation": getattr(p, "price_liquidation", 0.0),
            "time":            p.time,
            "comment":         getattr(p, "comment", ""),
        }
        for p in raw
    ]
    return {"positions": positions}

# ── 5. Account Balance ────────────────────────────────────────────────────
@app.get("/mt5/account/balance", dependencies=[Depends(verify_api_key)])
@mt5_read_call
def account_balance():
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")
    info = mt5.account_info()
    if info is None:
        raise HTTPException(500, f"mt5.account_info() failed: {mt5.last_error()}")
    mgr.ping()
    return {
        "balance":       info.balance,
        "equity":        info.equity,
        "margin":        info.margin,
        "margin_free":   info.margin_free,
        "margin_level":  info.margin_level,
        "profit":        info.profit,
    }

# ── 6. Account Info（含历史换算 Swap）────────────────────────────────────
@app.get("/mt5/account/info", dependencies=[Depends(verify_api_key)])
@mt5_read_call
def account_info():
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")
    info = mt5.account_info()
    if info is None:
        raise HTTPException(500, f"mt5.account_info() failed: {mt5.last_error()}")
    mgr.ping()

    # Current-position swap is cheap. The 30-day history scan is cached because
    # doing it on every dashboard poll can delay the hedge execution process.
    position_swap = 0.0
    positions = mt5.positions_get() or []
    for p in positions:
        position_swap += p.swap

    now_mono = time.monotonic()
    if now_mono - _HISTORY_SWAP_CACHE["at"] >= _HISTORY_SWAP_CACHE_TTL_SEC:
        if _HISTORY_SWAP_CACHE_LOCK.acquire(blocking=False):
            try:
                from_date = datetime.utcnow() - timedelta(days=30)
                deals = mt5.history_deals_get(
                    from_date, datetime.utcnow() + timedelta(hours=6)
                ) or []
                _HISTORY_SWAP_CACHE["value"] = sum(
                    d.swap for d in deals
                    if hasattr(d, "swap") and d.swap != 0
                )
                _HISTORY_SWAP_CACHE["at"] = time.monotonic()
            finally:
                _HISTORY_SWAP_CACHE_LOCK.release()
    total_swap = position_swap + float(_HISTORY_SWAP_CACHE["value"] or 0.0)

    return {
        "login":         info.login,
        "balance":       info.balance,
        "equity":        info.equity,
        "margin":        info.margin,
        "margin_free":   info.margin_free,
        "margin_level":  info.margin_level,
        "profit":        info.profit,
        "swap":          round(total_swap, 2),
        "currency":      info.currency,
        "leverage":      info.leverage,
        "server":        info.server,
        "name":          info.name,
        "company":       info.company,
    }

# ── 7. Symbols ────────────────────────────────────────────────────────────
@app.get("/mt5/symbols", dependencies=[Depends(verify_api_key)])
@mt5_read_call
def get_symbols():
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")
    now_mono = time.monotonic()
    cached = _SYMBOLS_CACHE["value"]
    if cached is not None and now_mono - _SYMBOLS_CACHE["at"] < _SYMBOLS_CACHE_TTL_SEC:
        return cached
    if not _SYMBOLS_CACHE_LOCK.acquire(blocking=False):
        if cached is not None:
            return cached
        raise HTTPException(503, "MT5 symbol refresh already in progress")
    try:
        syms = mt5.symbols_get() or []
        mgr.ping()
        result = {
            "symbols": [
            {
                "name":         s.name,
                "description":  s.description,
                "digits":       s.digits,
                "volume_min":   s.volume_min,
                "volume_max":   s.volume_max,
                "volume_step":  s.volume_step,
                "visible":      s.visible,
            }
            for s in syms
            if s.visible
            ]
        }
        _SYMBOLS_CACHE["value"] = result
        _SYMBOLS_CACHE["at"] = time.monotonic()
        return result
    finally:
        _SYMBOLS_CACHE_LOCK.release()

# ── 8. Tick ───────────────────────────────────────────────────────────────
@app.get("/mt5/symbol_info/{symbol}", dependencies=[Depends(verify_api_key)])
@mt5_read_call
def get_symbol_info(symbol: str):
    """
    Return full MT5 symbol_info including swap_long/swap_short for overnight fee display.

    Critical for the StrategyPanel "Bybit 过夜费 多/空" widget — these values come from
    the broker's MT5 terminal symbol properties (NOT from any REST funding-rate API).
    """
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")
    info = mt5.symbol_info(symbol)
    if info is None:
        raise HTTPException(404, f"Symbol {symbol} not found: {mt5.last_error()}")
    mgr.ping()
    return {
        "symbol":              info.name,
        "description":         info.description,
        "digits":              info.digits,
        "point":               info.point,
        "volume_min":          info.volume_min,
        "volume_max":          info.volume_max,
        "volume_step":         info.volume_step,
        "trade_contract_size": info.trade_contract_size,
        "swap_long":           info.swap_long,
        "swap_short":          info.swap_short,
        "swap_mode":           info.swap_mode,
        "swap_rollover3days":  info.swap_rollover3days,
        "currency_base":       info.currency_base,
        "currency_profit":     info.currency_profit,
        "currency_margin":     info.currency_margin,
        "visible":             info.visible,
        # Trade-engine status: only TRADE_FULL (4) accepts both open+close.
        # Exposed for backend's first-trade-after-MT5-reopen preflight check.
        # MT5 ENUM_SYMBOL_TRADE_MODE: 0=DISABLED 1=LONGONLY 2=SHORTONLY 3=CLOSEONLY 4=FULL
        "trade_mode":          int(info.trade_mode),
        "trade_allowed":       int(info.trade_mode) == 4,
    }


@app.get("/mt5/tick/{symbol}", dependencies=[Depends(verify_api_key)])
@mt5_read_call
def get_tick(symbol: str):
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")
    # Ensure symbol is active in Market Watch (required for symbol_info_tick)
    if not mt5.symbol_select(symbol, True):
        raise HTTPException(404, f"Symbol not available: {symbol}: {mt5.last_error()}")
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        raise HTTPException(404, f"No tick for symbol {symbol}: {mt5.last_error()}")
    observed_age_ms = _observe_tick_time(symbol, int(getattr(tick, "time_msc", 0) or 0))
    mgr.ping()
    return {
        "symbol": symbol,
        "bid":    tick.bid,
        "ask":    tick.ask,
        "last":   tick.last,
        "volume": tick.volume,
        "time":   tick.time,
        "time_msc": tick.time_msc,
        "observed_age_ms": None if observed_age_ms == float("inf") else round(observed_age_ms, 1),
    }

# ── 9. History Deals ──────────────────────────────────────────────────────
@app.get("/mt5/history/deals", dependencies=[Depends(verify_api_key)])
@mt5_read_call
def history_deals(
    days:   int           = Query(7),
    symbol: Optional[str] = Query(None),
):
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")
    from_date = datetime.utcnow() - timedelta(days=days)
    deals = mt5.history_deals_get(from_date, datetime.utcnow() + timedelta(hours=6)) or []
    mgr.ping()
    result = []
    for d in deals:
        if symbol and d.symbol != symbol:
            continue
        result.append({
            "ticket":     d.ticket,
            "order":      d.order,
            "symbol":     d.symbol,
            "type":       d.type,
            "entry":      d.entry,
            "volume":     d.volume,
            "price":      d.price,
            "profit":     d.profit,
            "swap":       getattr(d, "swap", 0.0),
            "commission": d.commission,
            "comment":    d.comment,
            "time":       d.time,
        })
    return {"deals": result}

# ── 10. History Orders ────────────────────────────────────────────────────
@app.get("/mt5/history/orders", dependencies=[Depends(verify_api_key)])
@mt5_read_call
def history_orders(
    days:   int           = Query(7),
    symbol: Optional[str] = Query(None),
):
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")
    from_date = datetime.utcnow() - timedelta(days=days)
    orders = mt5.history_orders_get(from_date, datetime.utcnow()) or []
    mgr.ping()
    result = []
    for o in orders:
        if symbol and o.symbol != symbol:
            continue
        result.append({
            "ticket":      o.ticket,
            "symbol":      o.symbol,
            "type":        o.type,
            "volume_initial": o.volume_initial,
            "volume_current": o.volume_current,
            "price_open":  o.price_open,
            "price_current": o.price_current,
            "state":       o.state,
            "comment":     o.comment,
            "time_setup":  o.time_setup,
            "time_done":   o.time_done,
        })
    return {"orders": result}

# ── 11. Place Order ───────────────────────────────────────────────────────
# ── M2 幂等层(V1.1 §9.2): request_id → 结果, 本地SQLite(WAL) ────────────────
# 同一 request_id 重放只返回原结果, 绝不二次 order_send; SENDING=已进入
# order_send但结果未知(崩溃/超时中), 拒绝重发交由后端查询/人工对账。
import sqlite3 as _sq3
import threading as _thr
import json as _json_idem
_IDEM_LOCK = _thr.Lock()
_IDEM_CONN = None


def _idem_conn():
    global _IDEM_CONN
    if _IDEM_CONN is None:
        _IDEM_CONN = _sq3.connect("idempotency.db", check_same_thread=False)
        _IDEM_CONN.execute("PRAGMA journal_mode=WAL")
        _IDEM_CONN.execute(
            "CREATE TABLE IF NOT EXISTS order_requests ("
            "request_id TEXT PRIMARY KEY, state TEXT, result TEXT,"
            "created_at REAL, updated_at REAL)")
        _IDEM_CONN.commit()
    return _IDEM_CONN


def _idem_get(request_id):
    if not request_id:
        return None
    with _IDEM_LOCK:
        return _idem_conn().execute(
            "SELECT state, result FROM order_requests WHERE request_id=?",
            (request_id,)).fetchone()


def _idem_put(request_id, state, result=None):
    if not request_id:
        return
    import time as _t_idem
    _now = _t_idem.time()
    with _IDEM_LOCK:
        c = _idem_conn()
        c.execute(
            "INSERT INTO order_requests (request_id, state, result, created_at, updated_at)"
            " VALUES (?,?,?,?,?)"
            " ON CONFLICT(request_id) DO UPDATE SET state=excluded.state,"
            " result=excluded.result, updated_at=excluded.updated_at",
            (request_id, state,
             _json_idem.dumps(result) if result is not None else None, _now, _now))
        c.commit()


@app.post("/mt5/order", dependencies=[Depends(verify_api_key), Depends(require_trade_enabled)])
@mt5_trade_call
def place_order(req: OrderRequest):
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")

    # ── M2 幂等重放检查(V1.1 §9.2) ──
    if req.request_id:
        _prev = _idem_get(req.request_id)
        if _prev:
            _pstate, _pres = _prev
            if _pstate == "DONE" and _pres:
                _r = _json_idem.loads(_pres)
                _r["idempotency_hit"] = True
                return _r
            if _pstate == "FAILED":
                raise HTTPException(400, "idempotent-replay: previous attempt FAILED terminally")
            return {"success": False, "unknown": True, "state": _pstate,
                    "request_id": req.request_id, "idempotency_hit": True,
                    "error": "previous attempt outcome unknown (SENDING), refuse to resend"}

    ot_key = req.order_type.lower()
    if ot_key not in ORDER_TYPE_MAP:
        raise HTTPException(400, f"Invalid order_type: {req.order_type}")
    order_type = ORDER_TYPE_MAP[ot_key]

    # 获取品种信息
    sym_info = mt5.symbol_info(req.symbol)
    if sym_info is None:
        raise HTTPException(400, f"Symbol not found: {req.symbol} [{mt5.last_error()}]")
    if not sym_info.visible:
        mt5.symbol_select(req.symbol, True)
        sym_info = mt5.symbol_info(req.symbol)

    digits = sym_info.digits
    volume = _normalize_volume(req.volume, sym_info)

    # 确定 trade_action 和 filling
    pending_types = {
        mt5.ORDER_TYPE_BUY_LIMIT, mt5.ORDER_TYPE_SELL_LIMIT,
        mt5.ORDER_TYPE_BUY_STOP,  mt5.ORDER_TYPE_SELL_STOP,
    }
    if order_type in pending_types:
        trade_action = mt5.TRADE_ACTION_PENDING
        type_filling = mt5.ORDER_FILLING_RETURN
    else:
        trade_action = mt5.TRADE_ACTION_DEAL
        type_filling = mt5.ORDER_FILLING_IOC

    request = {
        "action":       trade_action,
        "symbol":       req.symbol,
        "volume":       volume,
        "type":         order_type,
        "deviation":    req.deviation,
        "magic":        MT5_LOGIN,
        "comment":      req.comment[:255],
        "type_time":    mt5.ORDER_TIME_GTC,
        "type_filling": type_filling,
    }
    if req.price is not None:
        request["price"] = _normalize_price(req.price, digits)
    if req.sl is not None:
        request["sl"] = _normalize_price(req.sl, digits)
    if req.tp is not None:
        request["tp"] = _normalize_price(req.tp, digits)
    if req.position_ticket is not None:
        request["position"] = req.position_ticket

    # For market execution, pin the request to the current executable side.
    # Pending orders retain the caller-supplied price unchanged.
    market_order = order_type in (mt5.ORDER_TYPE_BUY, mt5.ORDER_TYPE_SELL)
    reference_price = None
    reference_time_msc = None
    reference_age_ms = None
    if market_order:
        quote = _market_reference_price(req.symbol, order_type, digits)
        reference_price = quote["price"]
        reference_time_msc = quote["time_msc"]
        reference_age_ms = quote["age_ms"]
        request["price"] = (
            _normalize_price(req.price, digits)
            if req.price is not None else reference_price
        )

    # Mark the request only once all pre-send validation has passed.  A stale
    # quote therefore does not leave an idempotency key stuck in SENDING.
    if req.request_id:
        _idem_put(req.request_id, "SENDING")

    MAX_RETRY = 2
    for attempt in range(MAX_RETRY):
        result = mt5.order_send(request)
        if result is None:
            raise HTTPException(500, f"order_send returned None: {mt5.last_error()}")
        # 20260716 实际成交口径(V1.1 §7.1): 同时接受 DONE 和 DONE_PARTIAL(10010)。
        # 旧行为把部分成交抛400 → 后端当整单失败按全量重试, 已成交部分成双重敞口。
        # volume 字段语义升级为"实际成交量"(DONE时=请求量, 向后兼容), 并补
        # requested/normalized/filled/remaining 四量与 partial 标志。
        if result.retcode in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_DONE_PARTIAL):
            mgr.ping()
            _filled = float(result.volume or 0.0)
            _partial = (result.retcode == mt5.TRADE_RETCODE_DONE_PARTIAL)
            logger.info(f"Order OK{' (PARTIAL)' if _partial else ''} | sym={req.symbol} side={req.order_type} "
                        f"req_vol={volume} filled={_filled} price={result.price} order={result.order}")
            _resp = {
                "success":  True,
                "retcode":  result.retcode,
                "order":    result.order,
                "deal":     result.deal,
                "volume":   _filled,
                "price":    result.price,
                "comment":  result.comment,
                "requested_volume": req.volume,
                "normalized_volume": volume,
                "filled_volume": _filled,
                "remaining_volume": max(0.0, round(volume - _filled, 8)),
                "partial": _partial,
                "request_id": req.request_id,
                "reference_price": reference_price,
                "reference_tick_time_msc": reference_time_msc,
                "reference_age_ms": reference_age_ms,
                "price_delta": (
                    round(float(result.price) - reference_price, digits)
                    if reference_price is not None and result.price is not None
                    else None
                ),
            }
            _idem_put(req.request_id, "DONE", _resp)
            return _resp
        # 可重试错误（重新报价/流动性不足）
        if result.retcode in (10030, 10018) and attempt < MAX_RETRY - 1:
            logger.warning(f"Retrying order, retcode={result.retcode}")
            continue
        if result.retcode in _PRICE_REFRESH_RETCODES and attempt < MAX_RETRY - 1:
            if market_order:
                try:
                    quote = _market_reference_price(req.symbol, order_type, digits)
                except HTTPException as exc:
                    _idem_put(req.request_id, "FAILED", {"error": exc.detail})
                    raise
                reference_price = quote["price"]
                reference_time_msc = quote["time_msc"]
                reference_age_ms = quote["age_ms"]
                request["price"] = reference_price
            logger.warning(
                "Refreshing market quote after retcode=%s symbol=%s",
                result.retcode, req.symbol,
            )
            continue
        _idem_put(req.request_id, "FAILED", {"error": f"retcode={result.retcode} comment={result.comment}"})
        raise HTTPException(400, f"Order failed retcode={result.retcode} comment={result.comment}")

# ── 12. Close Specific Position ───────────────────────────────────────────
@app.post("/mt5/position/close", dependencies=[Depends(verify_api_key), Depends(require_trade_enabled)])
@mt5_trade_call
def close_position(req: ClosePositionRequest):
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")

    if req.ticket:
        positions = mt5.positions_get(ticket=req.ticket)
        if not positions:
            raise HTTPException(404, f"Position ticket {req.ticket} not found")
        pos = positions[0]
    else:
        # 按 symbol + side 找仓位
        all_pos = mt5.positions_get(symbol=req.symbol) if req.symbol else mt5.positions_get()
        if not all_pos:
            raise HTTPException(404, "No matching positions found")
        # side="sell" → 平多(type=0)，side="buy" → 平空(type=1)
        target_type = 0 if req.side.lower() == "sell" else 1
        matching = [p for p in all_pos if p.type == target_type]
        if not matching:
            raise HTTPException(404, f"No {req.side} positions for {req.symbol}")
        # 选最接近 req.volume 的仓位
        if req.volume:
            matching.sort(key=lambda p: abs(p.volume - req.volume))
        pos = matching[0]

    sym_info = mt5.symbol_info(pos.symbol)
    if sym_info is None:
        raise HTTPException(400, f"Symbol info not found for {pos.symbol}")

    close_type = mt5.ORDER_TYPE_SELL if pos.type == 0 else mt5.ORDER_TYPE_BUY
    close_vol  = _normalize_volume(req.volume or pos.volume, sym_info)
    quote = _market_reference_price(pos.symbol, close_type, sym_info.digits)

    request = {
        "action":       mt5.TRADE_ACTION_DEAL,
        "symbol":       pos.symbol,
        "volume":       close_vol,
        "type":         close_type,
        "position":     pos.ticket,
        "price":        quote["price"],
        "deviation":    10,
        "magic":        MT5_LOGIN,
        "comment":      "",
        "type_time":    mt5.ORDER_TIME_GTC,
        "type_filling": mt5.ORDER_FILLING_IOC,
    }
    result = None
    for attempt in range(2):
        result = mt5.order_send(request)
        if result is None:
            raise HTTPException(500, f"Close failed: {mt5.last_error()}")
        if result.retcode in (
            mt5.TRADE_RETCODE_DONE,
            mt5.TRADE_RETCODE_DONE_PARTIAL,
        ):
            break
        if result.retcode in _PRICE_REFRESH_RETCODES and attempt == 0:
            quote = _market_reference_price(pos.symbol, close_type, sym_info.digits)
            request["price"] = quote["price"]
            continue
        raise HTTPException(400, f"Close failed retcode={result.retcode}")
    mgr.ping()
    return {
        "success": True,
        "retcode": result.retcode,
        "order":   result.order,
        "volume":  result.volume,
        "price":   result.price,
        "comment": result.comment,
        "reference_price": quote["price"],
        "reference_tick_time_msc": quote["time_msc"],
        "reference_age_ms": quote["age_ms"],
        "price_delta": (
            round(float(result.price) - quote["price"], sym_info.digits)
            if result.price is not None else None
        ),
    }

# ── 13. Close All Positions ───────────────────────────────────────────────
@app.post("/mt5/position/close-all", dependencies=[Depends(verify_api_key), Depends(require_trade_enabled)])
@mt5_trade_call
def close_all_positions(req: CloseAllRequest):
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")

    positions = mt5.positions_get(symbol=req.symbol) if req.symbol else mt5.positions_get()
    if not positions:
        return {"closed": 0, "failed": 0, "results": []}

    results = []
    closed  = 0
    failed  = 0

    for pos in positions:
        sym_info = mt5.symbol_info(pos.symbol)
        if sym_info is None:
            failed += 1
            results.append({"ticket": pos.ticket, "success": False, "reason": "no sym_info"})
            continue
        close_type = mt5.ORDER_TYPE_SELL if pos.type == 0 else mt5.ORDER_TYPE_BUY
        vol = _normalize_volume(pos.volume, sym_info)
        try:
            quote = _market_reference_price(pos.symbol, close_type, sym_info.digits)
        except HTTPException as exc:
            failed += 1
            results.append({"ticket": pos.ticket, "success": False, "reason": exc.detail})
            continue
        request = {
            "action":       mt5.TRADE_ACTION_DEAL,
            "symbol":       pos.symbol,
            "volume":       vol,
            "type":         close_type,
            "position":     pos.ticket,
            "price":        quote["price"],
            "deviation":    10,
            "magic":        MT5_LOGIN,
            "comment":      "",
            "type_time":    mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        res = None
        for attempt in range(2):
            res = mt5.order_send(request)
            if res and res.retcode in (
                mt5.TRADE_RETCODE_DONE,
                mt5.TRADE_RETCODE_DONE_PARTIAL,
            ):
                break
            if res and res.retcode in _PRICE_REFRESH_RETCODES and attempt == 0:
                try:
                    quote = _market_reference_price(pos.symbol, close_type, sym_info.digits)
                except HTTPException:
                    break
                request["price"] = quote["price"]
                continue
            break
        if res and res.retcode in (
            mt5.TRADE_RETCODE_DONE,
            mt5.TRADE_RETCODE_DONE_PARTIAL,
        ):
            closed += 1
            results.append({
                "ticket": pos.ticket,
                "success": True,
                "order": res.order,
                "retcode": res.retcode,
                "volume": res.volume,
                "price": res.price,
                "reference_price": quote["price"],
                "reference_age_ms": quote["age_ms"],
                "price_delta": (
                    round(float(res.price) - quote["price"], sym_info.digits)
                    if res.price is not None else None
                ),
            })
        else:
            failed += 1
            rc = res.retcode if res else -1
            results.append({"ticket": pos.ticket, "success": False, "retcode": rc})

    mgr.ping()
    return {"closed": closed, "failed": failed, "results": results}

# ── 14. Cancel All Pending Orders ─────────────────────────────────────────
@app.post("/mt5/cancel-all", dependencies=[Depends(verify_api_key), Depends(require_trade_enabled)])
@mt5_trade_call
def cancel_all(req: CancelAllRequest):
    if not mgr.ensure():
        raise HTTPException(503, "MT5 not connected")

    orders = mt5.orders_get(symbol=req.symbol) if req.symbol else mt5.orders_get()
    if not orders:
        return {"cancelled": 0, "failed": 0}

    cancelled = 0
    failed    = 0

    for order in orders:
        request = {
            "action": mt5.TRADE_ACTION_REMOVE,
            "order":  order.ticket,
        }
        res = mt5.order_send(request)
        if res and res.retcode == mt5.TRADE_RETCODE_DONE:
            cancelled += 1
        else:
            failed += 1

    mgr.ping()
    return {"cancelled": cancelled, "failed": failed}


# ────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=SERVICE_PORT, reload=False)


# ── M2: 幂等状态查询(V1.1 §9.1) — 后端HTTP超时后按request_id查询, 禁止盲重发 ──
@app.get("/mt5/order-status/{request_id}", dependencies=[Depends(verify_api_key)])
def order_status(request_id: str):
    row = _idem_get(request_id)
    if not row:
        raise HTTPException(404, "unknown request_id")
    _state, _result = row
    out = {"request_id": request_id, "state": _state,
           "terminal": _state in ("DONE", "FAILED")}
    if _result:
        try:
            out["result"] = _json_idem.loads(_result)
        except Exception:
            pass
    return out
