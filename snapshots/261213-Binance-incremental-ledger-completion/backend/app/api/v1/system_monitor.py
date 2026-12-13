import os
"""系统监控API路由"""
from fastapi import APIRouter, Depends, HTTPException
from typing import Optional, Dict, Any, List
import logging
from datetime import datetime
import subprocess
import asyncio
import redis as redis_lib
from cryptography import x509
from cryptography.hazmat.backends import default_backend

from app.core.security import get_current_user_id_optional

router = APIRouter()
logger = logging.getLogger(__name__)

# Legacy fallback if DB unavailable
SSL_DOMAINS = [
    "testgo.hustle2026.xyz",
    "testadmin.hustle2026.xyz",
    "test.hustle2026.xyz",
    "testauto.hustle2026.xyz",
]


async def get_ssl_domains_from_db():
    """Return active SSL domain list from ssl_certificates table, falling back to hardcoded list."""
    try:
        from app.core.database import AsyncSessionLocal
        from sqlalchemy import text as _text
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(_text(
                "SELECT DISTINCT domain_name FROM ssl_certificates WHERE status = 'active' ORDER BY domain_name"
            ))).all()
        domains = [r[0] for r in rows]
        return domains if domains else SSL_DOMAINS
    except Exception:
        return SSL_DOMAINS


def check_redis_status() -> Dict[str, Any]:
    try:
        r = redis_lib.Redis(host='localhost', port=6379, db=0, socket_connect_timeout=2)
        r.ping()
        info = r.info()
        return {
            "status": "healthy", "connected": True,
            "version": info.get('redis_version', 'unknown'),
            "uptime_seconds": info.get('uptime_in_seconds', 0),
            "connected_clients": info.get('connected_clients', 0),
            "used_memory_human": info.get('used_memory_human', '0'),
            "error": None
        }
    except redis_lib.ConnectionError as e:
        return {"status": "error", "connected": False, "error": f"无法连接到Redis: {str(e)}"}
    except Exception as e:
        return {"status": "error", "connected": False, "error": str(e)}


def check_feishu_status() -> Dict[str, Any]:
    try:
        import psycopg2
        conn = psycopg2.connect(
            host="127.0.0.1", port=5432, dbname="postgres",
            user="postgres", password=os.getenv("DB_PASSWORD", "")
        )
        cur = conn.cursor()
        cur.execute("SELECT is_enabled, config_data FROM notification_configs WHERE service_type='feishu' LIMIT 1")
        row = cur.fetchone()
        cur.close(); conn.close()
        if not row:
            return {"status": "not_configured", "configured": False, "error": "飞书未配置"}
        is_enabled, config_data = row
        if not is_enabled:
            return {"status": "disabled", "configured": True, "error": None}
        app_id = (config_data or {}).get('app_id', '')
        if not app_id:
            return {"status": "not_configured", "configured": False, "error": "app_id 未设置"}
        return {"status": "healthy", "configured": True, "error": None}
    except Exception as e:
        logger.error(f"检查飞书状态失败: {e}")
        return {"status": "error", "configured": False, "error": str(e)}


_MT5_PROBE_TTL_S = 15.0
_MT5_PROBE_TIMEOUT_S = 0.8
_MT5_PROBE_WORKERS = 6
_mt5_clients_cache = {
    "ts": 0.0,
    "val": [],
    "last_good_ts": 0.0,
    "last_attempt_ts": 0.0,
    "last_error": False,
}
_mt5_last_good_by_key: Dict[str, tuple] = {}
_mt5_sync_probe_lock = __import__("threading").Lock()
_mt5_probe_lock: Optional[asyncio.Lock] = None


def _numeric_bridge_port(value):
    """Return a JSON-safe numeric bridge port without breaking monitoring."""
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _get_mt5_probe_lock() -> asyncio.Lock:
    """Create the asyncio lock lazily on the serving event loop."""
    global _mt5_probe_lock
    if _mt5_probe_lock is None:
        _mt5_probe_lock = asyncio.Lock()
    return _mt5_probe_lock


def _probe_mt5_clients_sync() -> List[Dict[str, Any]]:
    """Read the client list and probe bridges in a bounded worker batch."""
    import os as _os
    import time as _time
    import httpx
    import psycopg2
    from concurrent.futures import ThreadPoolExecutor

    conn = psycopg2.connect(
        host="127.0.0.1", port=5432, dbname="postgres",
        user="postgres", password=_os.getenv("DB_PASSWORD", ""),
        connect_timeout=1,
    )
    try:
        cur = conn.cursor()
        try:
            cur.execute("""
                SELECT mc.client_name, mc.mt5_login, mc.connection_status, mc.is_active,
                       u.username, mc.bridge_service_port, mc.is_system_service,
                       a.account_name
                FROM mt5_clients mc
                LEFT JOIN accounts a ON mc.account_id = a.account_id
                LEFT JOIN users u ON a.user_id = u.user_id
                ORDER BY mc.client_name
            """)
            rows = cur.fetchall()
        finally:
            cur.close()
    finally:
        conn.close()

    bridge_host = _os.getenv("MT5_BRIDGE_HOST", "http://172.31.5.62").rstrip("/")

    def _probe(row):
        bridge_port = row[5]
        if not bridge_port:
            return None
        try:
            resp = httpx.get(
                f"{bridge_host}:{bridge_port}/health",
                timeout=_MT5_PROBE_TIMEOUT_S,
            )
            if resp.status_code != 200:
                return False
            return bool((resp.json() or {}).get("mt5"))
        except Exception:
            # None means transport uncertainty; False is an explicit unhealthy response.
            return None

    with ThreadPoolExecutor(max_workers=min(_MT5_PROBE_WORKERS, max(1, len(rows)))) as pool:
        probe_states = list(pool.map(_probe, rows))

    now = _time.time()
    results = []
    for row, state in zip(rows, probe_states):
        client_name, mt5_login, db_status, is_active, username, bridge_port, is_system_service, account_name = row
        key = f"{client_name}:{mt5_login}:{bridge_port}"
        if state is None:
            # Preserve only a recent connected result. A timeout is not proof of a disconnect.
            previous = _mt5_last_good_by_key.get(key)
            online = bool(previous and now - previous[0] <= _MT5_PROBE_TTL_S and previous[1])
        else:
            online = state
        item = {
            "client_name": client_name, "mt5_login": mt5_login,
            # The dashboard needs the bridge port and full account label. Keep
            # the login as a stable fallback for older/unnamed MT5 records.
            "bridge_service_port": _numeric_bridge_port(bridge_port),
            "account_name": account_name or None,
            "connection_status": "connected" if online else "disconnected",
            "is_active": is_active,
            "username": username or '--', "online": online,
            "is_system_service": bool(is_system_service),
        }
        if online and state is True:
            _mt5_last_good_by_key[key] = (now, True)
        results.append(item)
    return results


def check_mt5_clients() -> List[Dict[str, Any]]:
    """Synchronous compatibility wrapper with a process-wide single flight."""
    import time as _time
    now = _time.time()
    if now - _mt5_clients_cache["ts"] < _MT5_PROBE_TTL_S:
        return list(_mt5_clients_cache["val"] or [])
    with _mt5_sync_probe_lock:
        now = _time.time()
        if now - _mt5_clients_cache["ts"] < _MT5_PROBE_TTL_S:
            return list(_mt5_clients_cache["val"] or [])
        _mt5_clients_cache["last_attempt_ts"] = now
        try:
            results = _probe_mt5_clients_sync()
            _mt5_clients_cache.update({
                "ts": _time.time(), "val": results,
                "last_good_ts": _time.time(), "last_error": False,
            })
            return list(results)
        except Exception as exc:
            _mt5_clients_cache["last_error"] = True
            logger.error(f"查询MT5客户端失败: {exc}")
            if _mt5_clients_cache["val"] and _time.time() - float(_mt5_clients_cache["last_good_ts"] or 0) <= _MT5_PROBE_TTL_S:
                return list(_mt5_clients_cache["val"])
            return []


async def _get_mt5_clients_async() -> List[Dict[str, Any]]:
    """Async single-flight wrapper; bridge I/O stays off the event loop."""
    import time as _time
    async with _get_mt5_probe_lock():
        now = _time.time()
        if now - _mt5_clients_cache["ts"] < _MT5_PROBE_TTL_S:
            return list(_mt5_clients_cache["val"] or [])
        return await asyncio.to_thread(check_mt5_clients)


# ── 真实 MT5 健康(供状态页/流): 任一活跃桥 /health=mt5:true。SDK直连版在Linux恒false不可作准 ──
_mt5_online_cache = {"ts": 0.0, "val": False}


async def mt5_overall_online() -> bool:
    """Single-flight health gate with a <=15s stale-success grace period."""
    import time as _time
    now = _time.time()
    if now - _mt5_online_cache["ts"] < 5.0:
        return _mt5_online_cache["val"]
    clients = await _get_mt5_clients_async()
    act = [c for c in clients if c.get("is_active")]
    computed = any(c.get("online") for c in (act or clients))
    if _mt5_clients_cache.get("last_error"):
        last_good = float(_mt5_clients_cache.get("last_good_ts") or 0)
        if _mt5_online_cache["val"] and now - last_good <= _MT5_PROBE_TTL_S:
            computed = True
    _mt5_online_cache.update({"ts": _time.time(), "val": bool(computed)})
    return bool(computed)


def read_cert_bytes(domain: str) -> Optional[bytes]:
    cert_path = f"/etc/letsencrypt/live/{domain}/fullchain.pem"
    try:
        result = subprocess.run(
            ["sudo", "cat", cert_path],
            capture_output=True, timeout=5
        )
        if result.returncode == 0:
            return result.stdout
    except Exception:
        pass
    # fallback: direct read
    try:
        from pathlib import Path
        return Path(cert_path).read_bytes()
    except Exception:
        return None


def check_ssl_cert(domain: str) -> Dict[str, Any]:
    cert_path = f"/etc/letsencrypt/live/{domain}/fullchain.pem"
    cert_bytes = read_cert_bytes(domain)
    if not cert_bytes:
        return {
            "domain": domain, "cert_path": cert_path, "exists": False,
            "status": "error", "days_remaining": None,
            "domain_names": [domain], "error": "未找到证书文件"
        }
    try:
        cert = x509.load_pem_x509_certificate(cert_bytes, default_backend())
        not_after = cert.not_valid_after
        now = datetime.utcnow()
        days_remaining = (not_after - now).days
        if now > not_after:
            status = "expired"
        elif days_remaining <= 7:
            status = "critical"
        elif days_remaining <= 30:
            status = "warning"
        else:
            status = "healthy"
        try:
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            domains = [name.value for name in san.value]
        except Exception:
            domains = [domain]
        return {
            "domain": domain, "cert_path": cert_path, "exists": True,
            "status": status, "days_remaining": days_remaining,
            "domain_names": domains,
            "expires_at": not_after.isoformat(), "error": None
        }
    except Exception as e:
        return {
            "domain": domain, "cert_path": cert_path, "exists": True,
            "status": "error", "days_remaining": None,
            "domain_names": [domain], "error": str(e)
        }


@router.get("/status")
async def get_system_status(
    current_user_id: Optional[str] = Depends(get_current_user_id_optional)
):
    try:
        return {
            "timestamp": datetime.utcnow().isoformat(),
            "redis": check_redis_status(),
            "feishu": check_feishu_status(),
            "ssl_certificate": [check_ssl_cert(d) for d in (await get_ssl_domains_from_db())],
            "mt5_clients": await _get_mt5_clients_async(),
        }
    except Exception as e:
        logger.error(f"获取系统状态失败: {e}")
        raise HTTPException(status_code=500, detail=f"获取系统状态失败: {str(e)}")


@router.get("/ssl/current")
async def get_current_ssl_certificate(
    current_user_id: Optional[str] = Depends(get_current_user_id_optional)
):
    domains = await get_ssl_domains_from_db()
    return [check_ssl_cert(d) for d in domains]
