"""Binance Futures API client"""
import hmac
import hashlib
import time
import re
import logging
from datetime import datetime
from typing import Dict, Any, Optional
import aiohttp
from app.core.config import settings

logger = logging.getLogger(__name__)

# 不可重试的终止性错误代码（继续重试只会浪费权重）
TERMINAL_ERROR_CODES = {
    -1111,   # Precision is over the maximum defined for this asset
    # -5022 removed: GTX Post-Only rejection is transient (price moved during flight).
    # The continuous_executor will retry on the next trigger cycle with fresh prices.
    -1100,   # Illegal characters in parameter
    -1102,   # Mandatory parameter missing
    -1106,   # Parameter too many values
    -2011,   # Unknown order sent (cancel)
    -2013,   # Order does not exist
    -2015,   # Invalid API-key, IP, or permissions for action
    # Account compliance errors — user must fix these on Binance side
    -4411,   # Please sign TradFi-Perps agreement contract fapi
    -4412,   # Please upgrade to new account type
    -4400,   # API account not allowed to trade
    -4401,   # Account blocked for futures
    -4402,   # Account blocked for margin
    -4410,   # Intermediate verification required
    -4413,   # KYC verification required for large orders
    -2019,   # Margin is insufficient
    -2018,   # Balance is insufficient
    -4046,   # No need to change position side
    -4047,   # Invalid margin asset
    -4051,   # Isolated balance insufficient
    -2027,   # Exceeded the maximum allowable position at current leverage
}


# ══════════════════════════════════════════════════════════════════
# 20260723 进程级 IP 封禁登记表 (跨所有 BinanceFuturesClient 实例共享)
# key = 代理主机标识(host:port 或 'direct'); value = ban 解禁的 Unix ms 时间戳。
# 币安限频/封禁是按【出口IP】计的 → 同一代理IP下的所有账户共享封禁。
# 命中封禁期时: 对【非交易关键】的后台读请求直接短路(不发网络请求),
# 让封禁自然到期; 交易关键操作(下单/撤单/查单)永不短路。
# ══════════════════════════════════════════════════════════════════
import threading as _threading
_IP_BAN_UNTIL: Dict[str, int] = {}
_IP_BAN_LOCK = _threading.Lock()

# Background account reads must not keep hammering a broken API key/proxy.
# This circuit is deliberately separate from the Binance IP rate-limit gate:
# it only short-circuits non-priority reads for the affected API key. Order,
# cancel and other critical paths still take their normal direct attempt so a
# repaired account is never held behind a background cooldown.
_API_TERMINAL_COOLDOWN: Dict[str, float] = {}
_API_TERMINAL_COOLDOWN_LOCK = _threading.Lock()
_API_TERMINAL_COOLDOWN_S = 300.0


def _proxy_ban_key(proxy_url: Optional[str]) -> str:
    """从代理URL提取 host:port 作为封禁登记键; 无代理→'direct'(本机出口IP)。"""
    if not proxy_url or proxy_url == 'direct':
        return 'direct'
    try:
        from urllib.parse import urlparse
        p = urlparse(proxy_url)
        return f"{p.hostname}:{p.port}" if p.hostname else 'direct'
    except Exception:
        return 'direct'


def _register_ip_ban(ban_key: str, ban_until_ms: int) -> None:
    with _IP_BAN_LOCK:
        prev = _IP_BAN_UNTIL.get(ban_key, 0)
        if ban_until_ms > prev:
            _IP_BAN_UNTIL[ban_key] = ban_until_ms


def _ip_ban_ms_left(ban_key: str) -> int:
    """返回该代理IP封禁剩余毫秒; <=0 表示未封禁/已过期。"""
    until = _IP_BAN_UNTIL.get(ban_key, 0)
    if not until:
        return 0
    now = int(time.time() * 1000)
    return max(0, until - now)


def _api_terminal_key(api_key: str, proxy_url: Optional[str]) -> str:
    """Keep cooldowns isolated when an API key is moved to another proxy."""
    return f"{api_key}|{_proxy_ban_key(proxy_url)}" if api_key else ""


def _api_terminal_cooldown_left(api_key: str, proxy_url: Optional[str]) -> float:
    key = _api_terminal_key(api_key, proxy_url)
    if not key:
        return 0.0
    now = time.monotonic()
    with _API_TERMINAL_COOLDOWN_LOCK:
        expiry = _API_TERMINAL_COOLDOWN.get(key, 0.0)
        if expiry <= now:
            _API_TERMINAL_COOLDOWN.pop(key, None)
            return 0.0
        return expiry - now


def _mark_api_terminal_cooldown(api_key: str, proxy_url: Optional[str]) -> None:
    key = _api_terminal_key(api_key, proxy_url)
    if not key:
        return
    with _API_TERMINAL_COOLDOWN_LOCK:
        _API_TERMINAL_COOLDOWN[key] = time.monotonic() + _API_TERMINAL_COOLDOWN_S


def _is_proxy_auth_failure(error: BaseException) -> bool:
    message = str(error).lower()
    return (
        "username and password authentication failure" in message
        or "proxy authentication required" in message
    )


class BinanceIPBanError(Exception):
    """Raised when Binance bans the server IP due to rate limit abuse.

    Attributes:
        ip: Banned IP address
        ban_until_ms: Unix timestamp (ms) when ban expires
        message: Human-readable formatted message
    """

    def __init__(self, ip: str, ban_until_ms: int, message: str):
        super().__init__(message)
        self.ip = ip
        self.ban_until_ms = ban_until_ms
        self.message = message


class BinanceTerminalError(Exception):
    """Raised on non-retryable Binance API errors (e.g. -1111 precision).

    Attributes:
        code: Binance error code (negative integer)
        message: Human-readable error message
    """

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class BinanceWeightGateTimeout(TimeoutError):
    """A background REST read exceeded its local weight-gate wait budget.

    This is intentionally separate from network/API errors so callers can
    return a partial result without retrying or touching the trade-priority
    lane.  Order and other priority requests do not use this deadline.
    """

    def __init__(self, ban_key: str, weight: int, timeout_s: float):
        self.ban_key = ban_key
        self.weight = int(weight)
        self.timeout_s = float(timeout_s)
        super().__init__(
            f"background Binance weight gate timeout after {timeout_s:.1f}s "
            f"(ip={ban_key}, weight={weight})"
        )


class BinanceIPWhitelistError(BinanceTerminalError):
    """Raised when API key has IP whitelist restriction and current IP is not whitelisted.

    This is error code -2015 with message containing 'IP' or 'whitelist'.
    The server IP must be added to Binance API key's IP whitelist.

    Attributes:
        code: -2015
        message: Human-readable error message with current server IP
        server_ip: Current server's public IP address (if detectable)
    """

    def __init__(self, code: int, message: str, server_ip: str = ""):
        super().__init__(code, message)
        self.server_ip = server_ip


def format_binance_error(error_data: Dict[str, Any]) -> str:
    """
    格式化Binance API错误信息为中文

    Args:
        error_data: Binance API返回的错误数据

    Returns:
        格式化后的中文错误信息
    """
    if not isinstance(error_data, dict):
        return str(error_data)

    code = error_data.get('code', '')
    msg = error_data.get('msg', '')

    # 错误代码映射
    error_messages = {
        -1003: "请求频率过高",
        -1021: "时间戳不同步",
        -2010: "余额不足",
        -2011: "订单不存在",
        -2013: "订单不存在",
        -2014: "API密钥无效",
        -2015: "API密钥/IP权限无效",
        -1022: "签名验证失败",
        -4000: "参数无效",
    }

    base_msg = error_messages.get(code, f"API错误 (代码: {code})")

    # 特殊处理IP封禁错误
    if code == -1003 and 'banned until' in msg:
        # 提取IP和解禁时间戳
        ip_match = re.search(r'IP\(([^)]+)\)', msg)
        timestamp_match = re.search(r'banned until (\d+)', msg)

        if ip_match and timestamp_match:
            ip = ip_match.group(1)
            ban_until_ms = int(timestamp_match.group(1))

            # 转换为北京时间
            ban_until_dt = datetime.fromtimestamp(ban_until_ms / 1000)
            beijing_time = ban_until_dt.strftime('%Y-%m-%d %H:%M:%S')

            # 计算剩余时间
            now_ms = int(time.time() * 1000)
            remaining_ms = ban_until_ms - now_ms

            if remaining_ms > 0:
                remaining_seconds = remaining_ms // 1000
                remaining_minutes = remaining_seconds // 60
                remaining_hours = remaining_minutes // 60

                if remaining_hours > 0:
                    time_str = f"{remaining_hours}小时{remaining_minutes % 60}分钟"
                elif remaining_minutes > 0:
                    time_str = f"{remaining_minutes}分钟{remaining_seconds % 60}秒"
                else:
                    time_str = f"{remaining_seconds}秒"

                return (
                    f"⚠️ IP地址 {ip} 因请求频率过高已被封禁\n"
                    f"📅 解禁时间: {beijing_time} (北京时间)\n"
                    f"⏱️ 剩余时间: {time_str}\n"
                    f"💡 建议: 请使用WebSocket获取实时数据以避免封禁"
                )
            else:
                return f"IP地址 {ip} 的封禁已解除，可以重新连接"

    # 其他错误
    if msg:
        return f"{base_msg}: {msg}"

    return base_msg



def _make_client_order_id(prefix: str) -> str:
    """Generate a unique newClientOrderId for Binance Futures.

    Binance constraints: 1-36 chars, allowed [a-zA-Z0-9_:./-].
    Layout: <prefix><base36(ms_timestamp)><4 random hex>
    Example: "s-l4m7n2pz1f9w8b3a"  (typically 16-22 chars)
    Prefix convention:
        "s-" = strategy-placed (auto cleanup target)
        "m-" = manual / emergency trading (NEVER auto-cancelled)
    """
    import time as _time, random as _random
    if not prefix:
        prefix = ""
    ts_ms = int(_time.time() * 1000)
    # Base36 timestamp keeps it short
    def _b36(n):
        chars = "0123456789abcdefghijklmnopqrstuvwxyz"
        out = ""
        while n > 0:
            out = chars[n % 36] + out
            n //= 36
        return out or "0"
    rand4 = f"{_random.randint(0, 0xFFFF):04x}"
    return f"{prefix}{_b36(ts_ms)}{rand4}"


import asyncio as _aio_thr
import time as _time_thr


class _BinanceRestThrottle:
    """后台币安 REST 权重令牌桶(P4)。交易关键 REST(下单/撤单/查单/撤全部/listenKey)不经此、直接放行;
    仅已知后台读(account/balance/positionRisk/openOrders/income/premium...)走此桶。
    正常用量远低于额度 -> 不触发;仅突发时排队后台读(永不拖延下单/成交确认 -> 不引入滑点)。
    额度 30 权重/秒 = 1800/分钟,留 600/分钟给交易+余量,总 < 币安 2400/分钟红线。"""
    __slots__ = ("_rate", "_cap", "_tokens", "_last", "_lock")

    def __init__(self, weight_per_sec: float = 30.0, burst: float = 400.0):
        self._rate = weight_per_sec
        self._cap = burst
        self._tokens = burst
        self._last = _time_thr.monotonic()
        self._lock = _aio_thr.Lock()

    async def acquire(self, weight: int = 5, deadline: Optional[float] = None) -> None:
        w = float(max(1, weight))
        while True:
            async with self._lock:
                now = _time_thr.monotonic()
                self._tokens = min(self._cap, self._tokens + (now - self._last) * self._rate)
                self._last = now
                if self._tokens >= w:
                    self._tokens -= w
                    return
                if deadline is not None and now >= deadline:
                    raise TimeoutError("local Binance weight bucket deadline exceeded")
                wait = (w - self._tokens) / self._rate
            if deadline is not None:
                remaining = deadline - _time_thr.monotonic()
                if remaining <= 0:
                    raise TimeoutError("local Binance weight bucket deadline exceeded")
                await _aio_thr.sleep(min(wait, 2.0, remaining))
            else:
                await _aio_thr.sleep(min(wait, 2.0))


_binance_rest_throttles = {}
_binance_total_throttles = {}
_weight_gate_log_at = {}


def _get_rest_throttle(key):
    # 20260723: per-EGRESS-IP token bucket (key=代理出口IP, 见_proxy_ban_key).
    # 纠正20260722的错误假设"每账户独立IP": 实际多个账户共享同一socks5出口IP
    # (如195被2账户共用). 按api_key分桶时N个账户各1800/min桶叠加打同一IP -> 破币安
    # 2400/IP限制致封禁复发. 改按出口IP分桶: 共享IP的账户共用一个桶, 叠加钉在1800<2400.
    t = _binance_rest_throttles.get(key)
    if t is None:
        t = _BinanceRestThrottle(weight_per_sec=22.0, burst=100.0)
        _binance_rest_throttles[key] = t
    return t


def _get_total_throttle(key):
    t = _binance_total_throttles.get(key)
    if t is None:
        t = _BinanceRestThrottle(weight_per_sec=35.0, burst=160.0)
        _binance_total_throttles[key] = t
    return t


# Atomic, cross-client limiter. Low-priority reads are capped at 1400 weight/min,
# leaving 700 weight/min reserved for strategy decisions and order operations.
# All traffic is still bounded by 2100/min, below Binance's 2400/IP hard limit.
_WEIGHT_GATE_LUA = """
local weight = tonumber(ARGV[1])
local priority = tonumber(ARGV[2])
local total_min_cap = tonumber(ARGV[3])
local low_min_cap = tonumber(ARGV[4])
local total_10s_cap = tonumber(ARGV[5])
local low_10s_cap = tonumber(ARGV[6])

local total_min = tonumber(redis.call('GET', KEYS[1]) or '0')
local low_min = tonumber(redis.call('GET', KEYS[2]) or '0')
local total_10s = tonumber(redis.call('GET', KEYS[3]) or '0')
local low_10s = tonumber(redis.call('GET', KEYS[4]) or '0')
local observed = tonumber(redis.call('GET', KEYS[5]) or '0')
if observed > total_min then
  total_min = observed
  redis.call('SET', KEYS[1], total_min, 'EX', 125)
end

local minute_blocked = (total_min + weight > total_min_cap)
  or (priority == 0 and low_min + weight > low_min_cap)
local short_blocked = (total_10s + weight > total_10s_cap)
  or (priority == 0 and low_10s + weight > low_10s_cap)
if minute_blocked or short_blocked then
  return {0, minute_blocked and 1 or 0, short_blocked and 1 or 0,
          total_min, low_min}
end

redis.call('INCRBY', KEYS[1], weight)
redis.call('EXPIRE', KEYS[1], 125)
redis.call('INCRBY', KEYS[3], weight)
redis.call('EXPIRE', KEYS[3], 25)
if priority == 0 then
  redis.call('INCRBY', KEYS[2], weight)
  redis.call('EXPIRE', KEYS[2], 125)
  redis.call('INCRBY', KEYS[4], weight)
  redis.call('EXPIRE', KEYS[4], 25)
end
return {1, 0, 0, total_min + weight,
        low_min + (priority == 0 and weight or 0)}
"""

_WEIGHT_OBSERVE_LUA = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local observed = tonumber(ARGV[1])
if observed > current then
  redis.call('SET', KEYS[1], observed, 'EX', 125)
end
return math.max(current, observed)
"""


def _request_weight(endpoint: str, method: str, params: dict) -> int:
    ep = endpoint or ""
    method = (method or "GET").upper()
    if "/openOrders" in ep:
        return 1 if params.get("symbol") else 40
    if "/allOrders" in ep:
        return 20
    if "/income" in ep:
        return 30
    if "/commissionRate" in ep:
        return 20
    if any(part in ep for part in ("/account", "/balance", "/positionRisk", "/userTrades")):
        return 5
    if "batchOrders" in ep:
        return 5
    if ep.endswith("/order") or "allOpenOrders" in ep or "listenKey" in ep:
        return 1
    if any(part in ep for part in (
        "/premiumIndex", "/ticker", "/klines", "/fundingRate",
        "/exchangeInfo", "/time", "/price", "/bookTicker",
    )):
        return 2
    return 1


def _is_trade_priority(endpoint: str, method: str, critical: bool) -> bool:
    if critical:
        return True
    ep = endpoint or ""
    method = (method or "GET").upper()
    if ep.endswith("/order") or "batchOrders" in ep or "allOpenOrders" in ep:
        return True
    return "listenKey" in ep and method in ("POST", "PUT", "DELETE")


def _weight_keys(ban_key: str, now_ms: int):
    minute = now_ms // 60000
    slot_10s = now_ms // 10000
    prefix = f"binance:ip_weight:{ban_key}"
    return (
        f"{prefix}:m:{minute}:total",
        f"{prefix}:m:{minute}:low",
        f"{prefix}:s10:{slot_10s}:total",
        f"{prefix}:s10:{slot_10s}:low",
        f"{prefix}:m:{minute}:observed",
    )


def _background_weight_gate_timeout_s() -> float:
    """Return the bounded wait for non-priority REST reads.

    Keep this configurable for operations, but clamp it so a malformed
    environment value cannot reintroduce an effectively infinite wait.
    """
    import os

    try:
        value = float(os.getenv("BINANCE_BACKGROUND_GATE_TIMEOUT_S", "8"))
    except (TypeError, ValueError):
        value = 8.0
    return max(0.5, min(30.0, value))


async def _acquire_ip_weight(ban_key: str, weight: int, priority: bool, strict_gate: bool = False) -> None:
    weight = max(1, int(weight))
    # Only background reads get a deadline.  The priority lane remains
    # available to order/position operations and keeps its existing semantics.
    timeout_s = None if priority else _background_weight_gate_timeout_s()
    deadline = None if timeout_s is None else _time_thr.monotonic() + timeout_s
    try:
        from app.core.redis_client import redis_client
        rc = redis_client.client
    except Exception:
        rc = None

    if rc is None:
        if strict_gate:
            raise RuntimeError("strict Binance gate unavailable: Redis client is not connected")
        try:
            if not priority:
                await _get_rest_throttle(ban_key).acquire(weight, deadline=deadline)
            await _get_total_throttle(ban_key).acquire(weight, deadline=deadline)
        except TimeoutError as exc:
            if timeout_s is not None:
                raise BinanceWeightGateTimeout(ban_key, weight, timeout_s) from exc
            raise
        return

    while True:
        now_ms = int(time.time() * 1000)
        if deadline is not None and _time_thr.monotonic() >= deadline:
            raise BinanceWeightGateTimeout(ban_key, weight, timeout_s)
        keys = _weight_keys(ban_key, now_ms)
        try:
            result = await rc.eval(
                _WEIGHT_GATE_LUA,
                len(keys),
                *keys,
                weight,
                1 if priority else 0,
                2100,
                1400,
                420,
                260,
            )
        except Exception as exc:
            if strict_gate:
                raise RuntimeError("strict Binance gate unavailable: Redis evaluation failed") from exc
            logger.warning("Binance Redis weight gate unavailable, using local fallback: %s", exc)
            try:
                if not priority:
                    await _get_rest_throttle(ban_key).acquire(weight, deadline=deadline)
                await _get_total_throttle(ban_key).acquire(weight, deadline=deadline)
            except TimeoutError as gate_exc:
                if timeout_s is not None:
                    raise BinanceWeightGateTimeout(ban_key, weight, timeout_s) from gate_exc
                raise
            return

        if result and int(result[0]) == 1:
            return

        minute_blocked = bool(result and int(result[1]))
        last_log = _weight_gate_log_at.get((ban_key, priority), 0.0)
        now_mono = _time_thr.monotonic()
        if now_mono - last_log >= 5.0:
            _weight_gate_log_at[(ban_key, priority)] = now_mono
            logger.warning(
                "[BinanceWeightGate] queued ip=%s lane=%s weight=%s minute_total=%s minute_low=%s",
                ban_key,
                "priority" if priority else "background",
                weight,
                result[3] if result and len(result) > 3 else "?",
                result[4] if result and len(result) > 4 else "?",
            )
        if minute_blocked:
            wait_s = ((now_ms // 60000 + 1) * 60000 - now_ms) / 1000.0
        else:
            wait_s = ((now_ms // 10000 + 1) * 10000 - now_ms) / 1000.0
        if deadline is not None:
            remaining = deadline - _time_thr.monotonic()
            if remaining <= 0:
                raise BinanceWeightGateTimeout(ban_key, weight, timeout_s)
            await _aio_thr.sleep(min(max(0.02, wait_s + 0.02), remaining))
        else:
            await _aio_thr.sleep(max(0.02, wait_s + 0.02))


async def _observe_ip_weight(ban_key: str, headers) -> None:
    try:
        used = int(headers.get("X-MBX-USED-WEIGHT-1M", "0") or 0)
    except (TypeError, ValueError):
        return
    if used <= 0:
        return
    try:
        from app.core.redis_client import redis_client
        rc = redis_client.client
        if rc is None:
            return
        now_ms = int(time.time() * 1000)
        observed_key = _weight_keys(ban_key, now_ms)[4]
        await rc.eval(_WEIGHT_OBSERVE_LUA, 1, observed_key, used)
    except Exception:
        return


class BinanceFuturesClient:
    """Async client for Binance Futures API"""

    def __init__(self, api_key: str = "", api_secret: str = "", proxy_url: Optional[str] = None):
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = settings.BINANCE_API_BASE
        self.spot_base_url = "https://api.binance.com"  # Spot API base URL
        self.session: Optional[aiohttp.ClientSession] = None
        self.proxy_url = proxy_url  # 代理URL，格式: http://user:pass@host:port

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session"""
        # 防挂死(20260616): aiohttp 默认无总超时, 代理 socket 卡住会让
        # 撤单/下单/查仓等任一请求永久阻塞, 进而僵死整个策略循环(14:55 平仓挂死根因)。
        # 统一注入硬超时: 总 12s / 连接 5s / 单次读 10s。交易关键请求耗时正常 <5s, 余量充足。
        _to = aiohttp.ClientTimeout(total=12.0, connect=5.0, sock_read=10.0)
        if self.session is None or self.session.closed:
            if self.proxy_url and self.proxy_url != 'direct' and \
                    self.proxy_url.startswith(('socks5://', 'socks4://', 'socks://')):
                try:
                    from aiohttp_socks import ProxyConnector
                    connector = ProxyConnector.from_url(self.proxy_url)
                    self.session = aiohttp.ClientSession(connector=connector, timeout=_to)
                    self._proxy_via_connector = True
                except ImportError:
                    import logging as _log
                    _log.getLogger(__name__).warning(
                        "aiohttp-socks not installed; SOCKS5 proxy disabled. "
                        "Run: pip install aiohttp-socks"
                    )
                    self.session = aiohttp.ClientSession(timeout=_to)
                    self._proxy_via_connector = False
            else:
                self.session = aiohttp.ClientSession(timeout=_to)
                self._proxy_via_connector = False
        return self.session

    async def close(self):
        """Close the session"""
        if self.session and not self.session.closed:
            await self.session.close()

    def _split_proxy(self, raw_proxy: Optional[str]):
        """拆分代理 URL 为 (proxy_url, proxy_auth)

        aiohttp 不支持在 proxy URL 中内嵌认证（user:pass@host:port），
        需要将认证信息拆分为 proxy_auth=aiohttp.BasicAuth(...) 单独传入。
        """
        if not raw_proxy or raw_proxy == 'direct':
            return None, None
        if raw_proxy.startswith(('socks5://', 'socks4://', 'socks://')):
            return raw_proxy, None  # SOCKS 代理由 connector 处理
        from urllib.parse import urlparse
        parsed = urlparse(raw_proxy)
        if parsed.username and parsed.password:
            proxy_url = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
            return proxy_url, aiohttp.BasicAuth(parsed.username, parsed.password)
        return raw_proxy, None

    def _raise_typed_error(self, data: Dict[str, Any]) -> None:
        """Parse Binance error response and raise the appropriate typed exception."""
        code = data.get('code', 0) if isinstance(data, dict) else 0
        msg = data.get('msg', '') if isinstance(data, dict) else str(data)

        # IP封禁 — 最优先处理，触发告警流程
        if code == -1003 and 'banned until' in str(msg):
            ip_match = re.search(r'IP\(([^)]+)\)', msg)
            timestamp_match = re.search(r'banned until (\d+)', msg)
            if ip_match and timestamp_match:
                ip = ip_match.group(1)
                ban_until_ms = int(timestamp_match.group(1))
                friendly = format_binance_error(data)
                # 20260723 登记本客户端代理IP的封禁窗口 → 熔断同IP后续后台读
                try:
                    _register_ip_ban(_proxy_ban_key(self.proxy_url), ban_until_ms)
                except Exception:
                    pass
                raise BinanceIPBanError(ip=ip, ban_until_ms=ban_until_ms, message=friendly)

        # IP白名单错误 — API Key绑定了IP白名单但当前IP不在列表中
        if code == -2015:
            import logging as _log
            _logger = _log.getLogger(__name__)
            friendly = format_binance_error(data)
            # 尝试获取当前服务器IP
            server_ip = self._detect_server_ip()
            ip_hint = f" (当前服务器IP: {server_ip})" if server_ip else ""
            # 20260716 溯源: 带key前缀+调用栈帧, 定位是哪个账户/哪条链路在直连撞白名单
            import traceback as _tb
            _frames = [f for f in _tb.extract_stack() if '/app/' in (f.filename or '')]
            _src = ' <- '.join(f"{f.filename.split('/app/')[-1]}:{f.lineno}" for f in _frames[-5:-1])
            _kp = (self.api_key[:8] + '…') if self.api_key else '<empty-key>'
            error_msg = (
                f"Binance API 错误: {friendly}{ip_hint} [key={_kp}] [src={_src}]\n"
                f"请检查: 1) API Key是否有效 2) 当前服务器IP是否已添加到Binance API Key的IP白名单中"
            )
            _logger.error(error_msg)
            raise BinanceIPWhitelistError(code=code, message=error_msg, server_ip=server_ip)

        # 终止性错误码 — 不可重试
        if code in TERMINAL_ERROR_CODES:
            friendly = format_binance_error(data)
            raise BinanceTerminalError(code=code, message=f"Binance API 错误: {friendly}")

        # 普通错误
        raise Exception(f"Binance API 错误: {format_binance_error(data)}")

    @staticmethod
    def _detect_server_ip() -> str:
        """Detect current server's public IP for diagnostic purposes."""
        import urllib.request
        for url in ("https://checkip.amazonaws.com", "https://ifconfig.me"):
            try:
                with urllib.request.urlopen(url, timeout=3) as resp:
                    return resp.read().decode().strip()
            except Exception:
                continue
        return ""

    def _sign(self, query_string: str) -> str:
        """Generate HMAC SHA256 signature for a query string"""
        return hmac.new(
            self.api_secret.encode("utf-8"),
            query_string.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    async def _request(
        self,
        method: str,
        endpoint: str,
        signed: bool = False,
        use_spot_api: bool = False,
        critical: bool = False,
        strict_gate: bool = False,
        **kwargs,
    ) -> Dict[str, Any]:
        """Make HTTP request to Binance API"""
        # Every Futures REST request enters the shared egress-IP weight gate.
        # Trade-critical calls use the reserved priority lane; background reads
        # cannot consume that reserve.
        _ep = endpoint or ""
        _params = kwargs.get("params") or {}
        _priority = _is_trade_priority(_ep, method, critical)
        _weight = _request_weight(_ep, method, _params)
        _bk = _proxy_ban_key(self.proxy_url)
        if not _priority:
            _cooldown_left = _api_terminal_cooldown_left(self.api_key, self.proxy_url)
            if _cooldown_left > 0:
                raise BinanceTerminalError(
                    -2015,
                    f"后台读请求本地冷却中，账户代理/API认证失败，剩{int(_cooldown_left)}s",
                )
        # ── 20260723 IP封禁熔断: 该代理IP在封禁期内, 非交易关键的后台读直接短路 ──
        #    交易关键(_high: 下单/撤单/查单) 与 策略决策必需(critical=True: 持仓/账户查询)
        #    永不短路 → 交易过程完全不受降频影响; 仅面板/后台刷新类后台读被熔断.
        if not _priority:
            _left = _ip_ban_ms_left(_bk)
            if _left > 0:
                raise BinanceIPBanError(
                    ip=_bk,
                    ban_until_ms=_IP_BAN_UNTIL.get(_bk, 0),
                    message=f"IP({_bk}) 封禁熔断中, 剩{_left // 1000}s (本地短路, 未发请求)",
                )
        await _acquire_ip_weight(_bk, _weight, _priority, strict_gate=strict_gate)
        base_url = self.spot_base_url if use_spot_api else self.base_url
        url = f"{base_url}{endpoint}"
        headers = {}

        if signed:
            headers["X-MBX-APIKEY"] = self.api_key
            params = kwargs.pop("params", {})
            params["timestamp"] = int(time.time() * 1000)
            # Build query string preserving insertion order, timestamp last
            query_string = "&".join([f"{k}={v}" for k, v in params.items()])
            signature = self._sign(query_string)
            full_url = f"{url}?{query_string}&signature={signature}"
            session = await self._get_session()
            try:
                # SOCKS5 代理由 ProxyConnector 处理；HTTP 代理用 proxy+proxy_auth 参数
                if getattr(self, '_proxy_via_connector', False):
                    proxy, proxy_auth = None, None
                else:
                    proxy, proxy_auth = self._split_proxy(self.proxy_url)
                async with session.request(method, full_url, headers=headers, proxy=proxy, proxy_auth=proxy_auth, **kwargs) as resp:
                    data = await resp.json()
                    await _observe_ip_weight(_bk, resp.headers)
                    if resp.status != 200:
                        self._raise_typed_error(data)
                    return data
            except BinanceTerminalError as e:
                if getattr(e, "code", None) == -2015:
                    _mark_api_terminal_cooldown(self.api_key, self.proxy_url)
                raise
            except aiohttp.ClientError as e:
                if _is_proxy_auth_failure(e):
                    _mark_api_terminal_cooldown(self.api_key, self.proxy_url)
                    raise BinanceTerminalError(-2015, "代理认证失败，后台读请求进入本地冷却") from e
                raise Exception(f"网络错误: {str(e)}")
            except Exception as e:
                if _is_proxy_auth_failure(e):
                    _mark_api_terminal_cooldown(self.api_key, self.proxy_url)
                    raise BinanceTerminalError(-2015, "代理认证失败，后台读请求进入本地冷却") from e
                raise

        session = await self._get_session()

        try:
            # SOCKS5 代理由 ProxyConnector 处理；HTTP 代理用 proxy+proxy_auth 参数
            if getattr(self, '_proxy_via_connector', False):
                proxy, proxy_auth = None, None
            else:
                proxy, proxy_auth = self._split_proxy(self.proxy_url)
            async with session.request(method, url, headers=headers, proxy=proxy, proxy_auth=proxy_auth, **kwargs) as resp:
                data = await resp.json()
                await _observe_ip_weight(_bk, resp.headers)

                if resp.status != 200:
                    self._raise_typed_error(data)

                return data
        except BinanceTerminalError as e:
            if getattr(e, "code", None) == -2015:
                _mark_api_terminal_cooldown(self.api_key, self.proxy_url)
            raise
        except aiohttp.ClientError as e:
            if _is_proxy_auth_failure(e):
                _mark_api_terminal_cooldown(self.api_key, self.proxy_url)
                raise BinanceTerminalError(-2015, "代理认证失败，后台读请求进入本地冷却") from e
            raise Exception(f"网络错误: {str(e)}")
        except Exception as e:
            if _is_proxy_auth_failure(e):
                _mark_api_terminal_cooldown(self.api_key, self.proxy_url)
                raise BinanceTerminalError(-2015, "代理认证失败，后台读请求进入本地冷却") from e
            raise

    # Public endpoints (no authentication required)

    async def get_server_time(self) -> Dict[str, Any]:
        """Get server time for synchronization"""
        return await self._request("GET", "/fapi/v1/time")

    async def get_exchange_info(self) -> Dict[str, Any]:
        """Get exchange trading rules and symbol information"""
        return await self._request("GET", "/fapi/v1/exchangeInfo")

    async def get_ticker_price(self, symbol: str) -> Dict[str, Any]:
        """Get latest price for a symbol"""
        return await self._request("GET", "/fapi/v1/ticker/price", params={"symbol": symbol})

    async def get_book_ticker(self, symbol: str) -> Dict[str, Any]:
        """Get best bid/ask price and quantity"""
        return await self._request("GET", "/fapi/v1/ticker/bookTicker", params={"symbol": symbol})

    async def get_klines(
        self,
        symbol: str,
        interval: str,
        limit: int = 500,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
    ) -> list:
        """Get kline/candlestick data"""
        params = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time

        return await self._request("GET", "/fapi/v1/klines", params=params)

    async def get_funding_rate(self, symbol: str, limit: int = 1) -> list:
        """Get funding rate history"""
        return await self._request(
            "GET", "/fapi/v1/fundingRate", params={"symbol": symbol, "limit": limit}
        )

    async def get_premium_index(self, symbol: str) -> dict:
        """Get real-time mark price and funding rate (premiumIndex)"""
        return await self._request(
            "GET", "/fapi/v1/premiumIndex", params={"symbol": symbol}
        )

    # Private endpoints (authentication required)

    async def get_account(self, critical: bool = False) -> Dict[str, Any]:
        """Get account information (critical=True: 策略决策必需, 豁免IP熔断)"""
        return await self._request("GET", "/fapi/v2/account", signed=True, critical=critical)

    async def get_position_mode(self) -> Dict[str, Any]:
        """Return the account-scoped Futures position mode."""
        return await self._request(
            "GET", "/fapi/v1/positionSide/dual", signed=True, critical=True
        )

    async def get_balance(self) -> list:
        """Get account balance"""
        return await self._request("GET", "/fapi/v2/balance", signed=True)

    async def get_position_risk(self, symbol: Optional[str] = None, critical: bool = False) -> list:
        """Get position information (critical=True: 策略决策必需, 豁免IP熔断)"""
        params = {}
        if symbol:
            params["symbol"] = symbol
        return await self._request("GET", "/fapi/v2/positionRisk", signed=True, params=params, critical=critical)

    async def get_income(
        self,
        symbol: Optional[str] = None,
        income_type: Optional[str] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: int = 100,
        strict_gate: bool = False,
    ) -> list:
        """Get income history (P&L, funding fees, etc.)"""
        params = {"limit": limit}
        if symbol:
            params["symbol"] = symbol
        if income_type:
            params["incomeType"] = income_type
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time

        return await self._request("GET", "/fapi/v1/income", signed=True, params=params, strict_gate=strict_gate)

    # Spot API endpoints

    async def get_spot_account(self) -> Dict[str, Any]:
        """Get spot account information"""
        return await self._request("GET", "/api/v3/account", signed=True, use_spot_api=True)

    async def get_margin_account(self) -> Dict[str, Any]:
        """Get cross margin account information - /sapi/v1/margin/account"""
        return await self._request("GET", "/sapi/v1/margin/account", signed=True, use_spot_api=True)

    async def get_funding_asset(self) -> list:
        """Get funding wallet balance - POST /sapi/v1/asset/get-funding-asset"""
        return await self._request("POST", "/sapi/v1/asset/get-funding-asset", signed=True, use_spot_api=True)

    async def get_deposit_history(
        self,
        coin: Optional[str] = None,
        status: Optional[int] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: int = 1000,
    ) -> list:
        """GET /sapi/v1/capital/deposit/hisrec"""
        params = {"limit": limit}
        if coin:
            params["coin"] = coin
        if status is not None:
            params["status"] = status
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time
        return await self._request(
            "GET", "/sapi/v1/capital/deposit/hisrec",
            signed=True, use_spot_api=True, params=params,
        )

    async def get_withdraw_history(
        self,
        coin: Optional[str] = None,
        status: Optional[int] = None,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: int = 1000,
    ) -> list:
        """GET /sapi/v1/capital/withdraw/history"""
        params = {"limit": limit}
        if coin:
            params["coin"] = coin
        if status is not None:
            params["status"] = status
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time
        return await self._request(
            "GET", "/sapi/v1/capital/withdraw/history",
            signed=True, use_spot_api=True, params=params,
        )

    async def get_spot_prices(self) -> list:
        """Get all spot ticker prices"""
        return await self._request("GET", "/api/v3/ticker/price", use_spot_api=True)

    async def get_spot_price(self, symbol: str) -> Dict[str, Any]:
        """Get spot price for a specific symbol"""
        return await self._request("GET", "/api/v3/ticker/price", params={"symbol": symbol}, use_spot_api=True)

    async def get_commission_rate(self, symbol: str = "XAUUSDT") -> Dict[str, Any]:
        """Get user commission rate for a symbol (maker/taker fee tier)"""
        return await self._request("GET", "/fapi/v1/commissionRate", signed=True, params={"symbol": symbol})

    async def create_futures_listen_key(self) -> str:
        """创建 Futures User Data Stream listenKey（有效期60min）。
        Requires X-MBX-APIKEY header but no HMAC signature.
        """
        endpoint = "/fapi/v1/listenKey"
        ban_key = _proxy_ban_key(self.proxy_url)
        await _acquire_ip_weight(
            ban_key,
            _request_weight(endpoint, "POST", {}),
            _is_trade_priority(endpoint, "POST", False),
        )
        session = await self._get_session()
        url = f"{self.base_url}{endpoint}"
        headers = {"X-MBX-APIKEY": self.api_key}
        proxy, proxy_auth = self._split_proxy(self.proxy_url if self.proxy_url and self.proxy_url != 'direct' and not getattr(self, '_proxy_via_connector', False) else None)
        async with session.request("POST", url, headers=headers, proxy=proxy, proxy_auth=proxy_auth) as resp:
            data = await resp.json()
            await _observe_ip_weight(ban_key, resp.headers)
            if resp.status != 200:
                self._raise_typed_error(data)
            return data.get("listenKey", "")

    async def keepalive_futures_listen_key(self, listen_key: str) -> None:
        """续期 listenKey，每25min调用一次防止过期。
        Requires X-MBX-APIKEY header but no HMAC signature.
        """
        endpoint = "/fapi/v1/listenKey"
        params = {"listenKey": listen_key}
        ban_key = _proxy_ban_key(self.proxy_url)
        await _acquire_ip_weight(
            ban_key,
            _request_weight(endpoint, "PUT", params),
            _is_trade_priority(endpoint, "PUT", False),
        )
        session = await self._get_session()
        url = f"{self.base_url}{endpoint}"
        headers = {"X-MBX-APIKEY": self.api_key}
        proxy, proxy_auth = self._split_proxy(self.proxy_url if self.proxy_url and self.proxy_url != 'direct' and not getattr(self, '_proxy_via_connector', False) else None)
        async with session.request("PUT", url, headers=headers, params=params, proxy=proxy, proxy_auth=proxy_auth) as resp:
            await _observe_ip_weight(ban_key, resp.headers)
            if resp.status != 200:
                data = await resp.json()
                self._raise_typed_error(data)

    async def place_maker_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        quantity: float,
        position_side: Optional[str] = None,
        reduce_only: bool = False,
        client_order_id_prefix: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Place a native MAKER order using Binance priceMatch=QUEUE.

        Binance Futures natively supports server-side BBO matching via priceMatch:
          priceMatch=QUEUE  → price is set by Binance to the best bid (BUY) or
                              best ask (SELL) at the moment of matching, atomically.
          timeInForce=GTX   → Post-Only: rejected if the order would be TAKER.

        No client-side price calculation or +/- tick hacks needed.
        No race condition between quote read and order arrival.
        The 'price' parameter MUST NOT be sent when priceMatch is used.

        priceMatch values:
          QUEUE       — own-side BBO (best bid for BUY, best ask for SELL) → MAKER
          QUEUE_5/10  — 5/10 ticks behind own-side BBO (deeper MAKER)
          OPPONENT    — opposing-side BBO → immediate TAKER (not for MAKER use)
        """
        params = {
            "symbol": symbol,
            "side": side.upper(),
            "type": order_type.upper(),
            "quantity": quantity,
            "priceMatch": "QUEUE",    # native MAKER: server-side BBO match
            "timeInForce": "GTX",     # Post-Only enforcement
        }

        if position_side:
            params["positionSide"] = position_side.upper()

        if reduce_only:
            params["reduceOnly"] = "true"

        # Tag order origin via newClientOrderId so cleanup code can distinguish
        # strategy orders ("s-...") from emergency manual orders ("m-...").
        # Without a tag, the strategy cleanup loop would blanket-cancel manual orders.
        if client_order_id_prefix:
            params["newClientOrderId"] = _make_client_order_id(client_order_id_prefix)

        # NOTE: no 'price' param — mutually exclusive with priceMatch
        # NOTE: no 'reduceOnly' — hedge mode accounts use positionSide instead

        return await self._request("POST", "/fapi/v1/order", signed=True, params=params)

    async def place_order(
        self,
        symbol: str,
        side: str,
        order_type: str,
        quantity: float,
        price: Optional[float] = None,
        time_in_force: str = "GTC",
        reduce_only: bool = False,
        position_side: Optional[str] = None,
        post_only: bool = False,
        client_order_id_prefix: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Place a new order"""
        params = {
            "symbol": symbol,
            "side": side.upper(),
            "type": order_type.upper(),
            "quantity": quantity,
        }

        if order_type.upper() == "LIMIT":
            if price is None:
                raise ValueError("Price is required for LIMIT orders")
            params["price"] = price
            # GTX (Good Till Crossing): POST_ONLY mode, reject if order would be TAKER
            params["timeInForce"] = "GTX" if post_only else time_in_force

        if reduce_only:
            params["reduceOnly"] = "true"

        if position_side:
            params["positionSide"] = position_side.upper()

        # Tag with newClientOrderId — see place_maker_order for rationale.
        if client_order_id_prefix:
            params["newClientOrderId"] = _make_client_order_id(client_order_id_prefix)

        return await self._request("POST", "/fapi/v1/order", signed=True, params=params)

    async def cancel_order(self, symbol: str, order_id: int) -> Dict[str, Any]:
        """Cancel an active order"""
        params = {"symbol": symbol, "orderId": order_id}
        return await self._request("DELETE", "/fapi/v1/order", signed=True, params=params)

    async def get_order(self, symbol: str, order_id: int) -> Dict[str, Any]:
        """Query order status"""
        params = {"symbol": symbol, "orderId": order_id}
        return await self._request("GET", "/fapi/v1/order", signed=True, params=params)

    async def get_open_orders(self, symbol: Optional[str] = None, critical: bool = False) -> list:
        """Get all open orders"""
        params = {}
        if symbol:
            params["symbol"] = symbol
        return await self._request(
            "GET", "/fapi/v1/openOrders", signed=True, params=params, critical=critical
        )

    async def cancel_all_orders(self, symbol: str) -> Dict[str, Any]:
        """Cancel all open orders for a symbol"""
        params = {"symbol": symbol}
        return await self._request("DELETE", "/fapi/v1/allOpenOrders", signed=True, params=params)

    async def get_user_trades(
        self,
        symbol: str,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: int = 500,
    ) -> list:
        """Get account trade history"""
        params = {"symbol": symbol, "limit": limit}
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time
        return await self._request("GET", "/fapi/v1/userTrades", signed=True, params=params)

    async def get_all_orders(
        self,
        symbol: str,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: int = 1000,
    ) -> list:
        """Get all orders (including filled, canceled, etc.)"""
        params = {"symbol": symbol, "limit": limit}
        if start_time:
            params["startTime"] = start_time
        if end_time:
            params["endTime"] = end_time
        return await self._request("GET", "/fapi/v1/allOrders", signed=True, params=params)
