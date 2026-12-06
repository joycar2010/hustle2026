"""共享 httpx.AsyncClient 单例(20260616).

根因: 多个后台任务(PositionStreamer 每秒×9桥、mt5_sync 每10s×9、各 Streamer)用
`async with httpx.AsyncClient()` 模式每次新建客户端, 每次都触发 CPU 密集的
`load_ssl_context_verify`(读CA证书构建SSL上下文)在事件循环线程上同步执行 →
事件循环被反复阻塞 → 全站策略循环间歇停摆数分钟(进度条/触发评估卡顿)。

修法: 全进程复用一个惰性初始化的 AsyncClient — SSL 上下文只构建一次、连接池复用。
单次调用的超时用 `client.get(url, timeout=X)` 覆盖, 不影响复用。
"""
import asyncio
import logging
import os
import time
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

_shared_client: Optional[httpx.AsyncClient] = None
_fresh_mt5_trade_client: Optional[httpx.AsyncClient] = None
_bridge_routes: dict[str, tuple[str, float]] = {}
_bridge_locks: dict[str, asyncio.Lock] = {}
_BRIDGE_ROUTE_TTL_S = 300.0


class MT5AccountBusyError(RuntimeError):
    """Raised when sending would overlap another request for the same MT5 account."""


_FRESH_MT5_TRADE_ACCOUNT_IDS = frozenset(
    {
        # cq002 Bybit 3971962/8003 and cq001 IC 15022679/8023.
        # Their bridge trade lanes are latency-sensitive; avoid reusing an
        # idle TCP connection that can add a stale-keepalive wait.
        "cfc84497-23b1-4686-96e4-09410f599845",
        "42aa7c79-313c-4fb7-b364-eacde648c675",
        "ea0c585f-f278-494a-8f9e-d8a714045a3a",
        "e658c876-b19b-426d-b173-70269a63f711",
    }
)


def get_shared_async_client() -> httpx.AsyncClient:
    """返回全进程共享的 AsyncClient(惰性创建). 默认超时 5s, 单次可覆盖."""
    global _shared_client
    if _shared_client is None or _shared_client.is_closed:
        _shared_client = httpx.AsyncClient(
            timeout=5.0,
            limits=httpx.Limits(max_keepalive_connections=32, max_connections=64),
        )
    return _shared_client


def get_mt5_trade_async_client(account_id: str) -> tuple[httpx.AsyncClient, str]:
    """Select the HTTP transport for an MT5 trade POST.

    Latency-sensitive MT5 hedge accounts use a process-wide client whose pool
    never retains idle TCP connections. Reusing the client still avoids
    rebuilding the SSL/proxy configuration for every request. Every other
    account keeps the existing shared keep-alive pool.
    """
    global _fresh_mt5_trade_client
    if str(account_id) not in _FRESH_MT5_TRADE_ACCOUNT_IDS:
        return get_shared_async_client(), "shared"

    if _fresh_mt5_trade_client is None or _fresh_mt5_trade_client.is_closed:
        _fresh_mt5_trade_client = httpx.AsyncClient(
            timeout=5.0,
            limits=httpx.Limits(max_keepalive_connections=0, max_connections=64),
        )
    return _fresh_mt5_trade_client, "fresh"


def get_mt5_bridge_url(account_id: str, default_url: Optional[str] = None) -> str:
    """Resolve an active trading account to its MT5 bridge URL.

    The route is intentionally cached because this function is on the hedge
    leg's hot path. A five-minute TTL still picks up an operator-side route
    change without adding a database round-trip to every hedge request.
    """
    account_key = str(account_id)
    now = time.monotonic()
    cached = _bridge_routes.get(account_key)
    if cached and now - cached[1] < _BRIDGE_ROUTE_TTL_S:
        return cached[0]

    fallback = default_url or os.getenv(
        "MT5_SERVICE_URL", "http://172.31.5.62:8002"
    )
    resolved = fallback
    try:
        from sqlalchemy import create_engine, text

        db_url = os.getenv("DATABASE_URL", "").replace(
            "postgresql+asyncpg://", "postgresql://"
        )
        if db_url:
            engine = create_engine(
                db_url,
                pool_size=1,
                max_overflow=0,
                connect_args={"connect_timeout": 3},
            )
            try:
                with engine.connect() as conn:
                    row = conn.execute(
                        text(
                            "SELECT bridge_url, bridge_service_port "
                            "FROM mt5_clients "
                            "WHERE account_id = :aid AND is_active = true "
                            "AND is_system_service = false "
                            "ORDER BY priority, client_id LIMIT 1"
                        ),
                        {"aid": account_key},
                    ).fetchone()
                if row:
                    db_url_value, port = row[0], row[1]
                    if db_url_value:
                        resolved = str(db_url_value).rstrip("/")
                    elif port:
                        resolved = f"http://172.31.5.62:{int(port)}"
            finally:
                engine.dispose()
    except Exception as exc:
        logger.debug("[MT5_ROUTE] lookup failed for %s: %s", account_key, exc)

    _bridge_routes[account_key] = (resolved, now)
    return resolved


async def prewarm_mt5_bridge_routes() -> int:
    """Warm all active trading-account routes during application startup."""
    try:
        from sqlalchemy import text
        from app.core.database import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    text(
                        "SELECT DISTINCT ON (account_id) "
                        "account_id::text, bridge_url, bridge_service_port "
                        "FROM mt5_clients "
                        "WHERE is_active = true AND is_system_service = false "
                        "ORDER BY account_id, priority, client_id"
                    )
                )
            ).all()
        now = time.monotonic()
        for account_id, bridge_url, port in rows:
            resolved = (
                str(bridge_url).rstrip("/")
                if bridge_url
                else f"http://172.31.5.62:{int(port)}"
                if port
                else os.getenv("MT5_SERVICE_URL", "http://172.31.5.62:8002")
            )
            _bridge_routes[str(account_id)] = (resolved, now)
        logger.info("[MT5_ROUTE] prewarmed %d trading bridge routes", len(rows))
        return len(rows)
    except Exception as exc:
        logger.warning("[MT5_ROUTE] prewarm skipped: %s", exc)
        return 0


def get_mt5_account_lock(account_id: str) -> asyncio.Lock:
    """Return a best-effort per-account gate for overlapping MT5 requests."""
    key = str(account_id)
    lock = _bridge_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _bridge_locks[key] = lock
    return lock


async def acquire_mt5_account_lock(account_id: str, wait_s: float = 0.45):
    """Acquire the account gate without ever sending overlapping MT5 calls.

    A timed refusal is safer than bypassing the gate: the caller can resolve
    the idempotency key or retry on the next strategy cycle, while a second
    concurrent order could widen slippage or create an unknown single leg.
    """
    lock = get_mt5_account_lock(account_id)
    try:
        await asyncio.wait_for(lock.acquire(), timeout=max(0.0, float(wait_s)))
        return lock
    except asyncio.TimeoutError:
        logger.warning(
            "[MT5_ROUTE] account gate busy, refusing overlapping call account=%s wait_ms=%.1f",
            account_id,
            max(0.0, float(wait_s)) * 1000.0,
        )
        raise MT5AccountBusyError(f"MT5 account gate busy: {account_id}")


async def close_shared_async_client() -> None:
    global _shared_client, _fresh_mt5_trade_client
    clients = (_shared_client, _fresh_mt5_trade_client)
    _shared_client = None
    _fresh_mt5_trade_client = None
    for client in clients:
        if client is None or client.is_closed:
            continue
        try:
            await client.aclose()
        except Exception as exc:
            logger.debug("HTTP client close failed: %s", exc)
