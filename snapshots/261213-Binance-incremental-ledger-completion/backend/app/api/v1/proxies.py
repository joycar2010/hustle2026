"""
代理管理API路由
"""
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, text
from typing import List, Optional
from datetime import datetime
import ipaddress
import os
import time
from urllib.parse import quote

import httpx

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.schemas.proxy import (
    ProxyPoolCreate,
    ProxyPoolUpdate,
    ProxyPoolResponse,
    AccountProxyBindingResponse,
    ProxyHealthCheckRequest,
    AccountProxyConfigRequest,
    ProxyHealthLogResponse
)
from app.services.proxy_manager import proxy_manager
from app.models.proxy import ProxyPool, ProxyHealthLog

router = APIRouter()
_ADMIN_ROLES = {'超级管理员', '系统管理员', '安全管理员', '管理员', 'admin', 'super_admin'}


async def _is_admin(db: AsyncSession, user_id: str) -> bool:
    row = (await db.execute(
        text("SELECT role FROM users WHERE user_id = CAST(:u AS UUID)"),
        {"u": user_id},
    )).first()
    return bool(row and row[0] in _ADMIN_ROLES)


# These endpoints are deliberately admin-triggered diagnostics.  They are not
# used by the trading workers and never run as part of an order request.
_PROXY_PROBE_URL = os.getenv("CEX_IPIPGO_PROBE_URL", "https://httpbin.org/ip").strip()
_IP_GEO_URL = os.getenv("CEX_IP_GEO_URL", "https://ipwho.is").rstrip("/")


def _proxy_url(proxy: ProxyPool) -> str:
    protocol = (proxy.proxy_type or "http").lower()
    if protocol not in {"http", "https", "socks5", "socks5h"}:
        raise HTTPException(status_code=400, detail="不支持的代理协议")
    host = str(proxy.host).strip()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    auth = ""
    if proxy.username:
        auth = quote(str(proxy.username), safe="")
        if proxy.password:
            auth += f":{quote(str(proxy.password), safe='')}"
        auth += "@"
    return f"{protocol}://{auth}{host}:{int(proxy.port)}"


def _account_proxy_url(config: dict) -> str:
    """Build a probe URL from the account JSONB proxy config without logging it."""
    protocol = str(config.get("proxy_type") or config.get("protocol") or "http").lower()
    if protocol not in {"http", "https", "socks5", "socks5h"}:
        raise HTTPException(status_code=400, detail="不支持的代理协议")
    host = str(config.get("host") or "").strip()
    port = config.get("port")
    if not host or not port:
        raise HTTPException(status_code=400, detail="账户未配置完整代理")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    auth = ""
    username = config.get("username")
    password = config.get("password")
    if username:
        auth = quote(str(username), safe="")
        if password:
            auth += f":{quote(str(password), safe='')}"
        auth += "@"
    return f"{protocol}://{auth}{host}:{int(port)}"


def _extract_ip(payload) -> str:
    value = payload.get("origin") if isinstance(payload, dict) else payload
    if isinstance(value, str):
        value = value.split(",", 1)[0].strip()
    try:
        return str(ipaddress.ip_address(str(value)))
    except ValueError as exc:
        raise RuntimeError("代理出口未返回有效IP") from exc


async def _lookup_region(ip: str) -> str | None:
    """Best-effort location fallback; IPIPGO's stored region remains authoritative."""
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(f"{_IP_GEO_URL}/{quote(ip, safe='')}")
        if response.status_code != 200:
            return None
        data = response.json()
        if isinstance(data, dict) and data.get("success") is False:
            return None
        parts = [data.get(k) for k in ("country", "region", "city") if isinstance(data, dict) and data.get(k)]
        return " / ".join(dict.fromkeys(str(p).strip() for p in parts)) or None
    except Exception:
        return None


@router.get("/proxies", response_model=List[ProxyPoolResponse])
async def get_proxies(
    status: Optional[str] = Query(None, description="状态过滤: active, inactive, expired, failed"),
    provider: Optional[str] = Query(None, description="提供商过滤: local, custom, ipipgo"),
    min_health_score: int = Query(0, ge=0, le=100, description="最低健康分数"),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """获取代理列表"""
    proxies = await proxy_manager.get_proxies(
        db,
        status=status,
        provider=provider,
        min_health_score=min_health_score
    )
    return proxies


@router.get("/proxies/{proxy_id}", response_model=ProxyPoolResponse)
async def get_proxy(
    proxy_id: int,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """获取单个代理详情"""
    proxy = await proxy_manager.get_proxy_by_id(db, proxy_id)
    if not proxy:
        raise HTTPException(status_code=404, detail="代理不存在")
    return proxy


@router.post("/proxies", response_model=ProxyPoolResponse)
async def create_proxy(
    proxy_data: ProxyPoolCreate,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """
    创建自定义代理
    支持手动添加代理IP
    """
    proxy = await proxy_manager.create_proxy(
        db,
        proxy_data.dict(),
        created_by=user_id
    )
    return proxy


@router.post("/proxies/local", response_model=ProxyPoolResponse)
async def create_local_proxy(
    name: str = Query(default="本地服务器", description="代理名称"),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """
    创建本地服务器代理
    使用本机IP，不经过代理服务器
    """
    proxy = await proxy_manager.create_local_proxy(
        db,
        name=name,
        created_by=user_id
    )
    return proxy


@router.put("/proxies/{proxy_id}", response_model=ProxyPoolResponse)
async def update_proxy(
    proxy_id: int,
    update_data: ProxyPoolUpdate,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """更新代理"""
    proxy = await proxy_manager.update_proxy(
        db,
        proxy_id,
        update_data.dict(exclude_unset=True)
    )
    if not proxy:
        raise HTTPException(status_code=404, detail="代理不存在")
    return proxy


@router.delete("/proxies/{proxy_id}")
async def delete_proxy(
    proxy_id: int,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """删除代理"""
    success = await proxy_manager.delete_proxy(db, proxy_id)
    if not success:
        raise HTTPException(status_code=404, detail="代理不存在")
    return {"message": "删除成功"}


@router.post("/proxies/health-check")
async def check_proxy_health(
    request: ProxyHealthCheckRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """
    执行代理健康检查
    """
    # 获取要检查的代理列表
    if request.proxy_ids:
        proxies = []
        for proxy_id in request.proxy_ids:
            proxy = await proxy_manager.get_proxy_by_id(db, proxy_id)
            if proxy:
                proxies.append(proxy)
    else:
        # 检查所有活跃代理
        proxies = await proxy_manager.get_proxies(db, status='active')

    # 执行健康检查
    results = []
    for proxy in proxies:
        health_result = await proxy_manager.check_proxy_health(proxy)
        await proxy_manager.update_proxy_health(db, proxy, health_result)
        results.append({
            'proxy_id': proxy.id,
            'host': proxy.host,
            'port': proxy.port,
            **health_result
        })

    return {
        'total': len(results),
        'success': sum(1 for r in results if r['is_success']),
        'failed': sum(1 for r in results if not r['is_success']),
        'results': results
    }


@router.post("/proxies/{proxy_id}/verify-ip")
async def verify_proxy_ip(
    proxy_id: int,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Verify one proxy's egress IP and persist the detected IP/region.

    This is an explicit admin-page diagnostic.  It uses the configured proxy
    only for the probe request; it is never called from trading or polling
    paths.  Existing ``proxy.region`` (normally supplied by IPIPGO order
    metadata) is authoritative; geo lookup is only a fallback when absent.
    """
    proxy = await proxy_manager.get_proxy_by_id(db, proxy_id)
    if not proxy:
        raise HTTPException(status_code=404, detail="代理不存在")

    started = time.monotonic()
    response_code = None
    try:
        async with httpx.AsyncClient(
            proxy=_proxy_url(proxy), timeout=10, follow_redirects=True
        ) as client:
            response = await client.get(_PROXY_PROBE_URL)
        response_code = response.status_code
        if response.status_code != 200:
            raise RuntimeError("代理探测返回非200")
        actual_ip = _extract_ip(response.json())
        region = (proxy.region or "").strip() or await _lookup_region(actual_ip)
        latency_ms = int((time.monotonic() - started) * 1000)

        proxy.ip_address = actual_ip
        if region:
            proxy.region = region
        proxy.status = "active"
        proxy.last_check_time = datetime.utcnow()
        proxy.health_score = min(100, int(proxy.health_score or 0) + 5)
        db.add(ProxyHealthLog(
            proxy_id=proxy.id,
            check_time=datetime.utcnow(),
            is_success=True,
            latency_ms=latency_ms,
            check_type="manual-ip-verify",
            target_url=_PROXY_PROBE_URL,
            response_code=response_code,
        ))
        await db.commit()
        return {
            "is_success": True,
            "proxy_id": proxy.id,
            "ip": actual_ip,
            "region": region,
            "latency_ms": latency_ms,
            "status": proxy.status,
        }
    except HTTPException:
        raise
    except Exception as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        # Do not persist exception text: proxy credentials can be present in
        # library error messages.  The UI gets a stable, non-sensitive reason.
        proxy.status = "failed"
        proxy.last_check_time = datetime.utcnow()
        proxy.health_score = max(0, int(proxy.health_score or 0) - 10)
        db.add(ProxyHealthLog(
            proxy_id=proxy.id,
            check_time=datetime.utcnow(),
            is_success=False,
            latency_ms=latency_ms,
            error_message=type(exc).__name__,
            check_type="manual-ip-verify",
            target_url=_PROXY_PROBE_URL,
            response_code=response_code,
        ))
        await db.commit()
        return {
            "is_success": False,
            "proxy_id": proxy.id,
            "latency_ms": latency_ms,
            "error_message": "代理出口IP验证失败",
            "status": proxy.status,
        }


@router.post("/accounts/{account_id}/proxy/verify")
async def verify_account_proxy_ip(
    account_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Verify the account JSONB proxy used by the current Admin UI.

    Production accounts currently keep IPIPGO credentials in
    ``accounts.proxy_config`` rather than ``proxy_pool``.  This endpoint is
    intentionally separate from the trading path and is called only by the
    explicit Admin "验证IP" action.
    """
    from uuid import UUID
    from app.models.account import Account

    try:
        account_uuid = UUID(account_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="账户ID无效") from exc
    result = await db.execute(select(Account).where(Account.account_id == account_uuid))
    account = result.scalar_one_or_none()
    if account is None:
        raise HTTPException(status_code=404, detail="账户不存在")
    if account.user_id != UUID(user_id) and not await _is_admin(db, user_id):
        raise HTTPException(status_code=403, detail="无权验证该账户代理")

    raw_config = account.proxy_config
    config = dict(raw_config) if isinstance(raw_config, dict) else {}
    if not config.get("host") or not config.get("port"):
        raise HTTPException(status_code=400, detail="账户未配置代理")
    started = time.monotonic()
    response_code = None
    try:
        async with httpx.AsyncClient(
            proxy=_account_proxy_url(config), timeout=10, follow_redirects=True
        ) as client:
            response = await client.get(_PROXY_PROBE_URL)
        response_code = response.status_code
        if response.status_code != 200:
            raise RuntimeError("代理探测返回非200")
        actual_ip = _extract_ip(response.json())
        region = str(config.get("region") or "").strip() or await _lookup_region(actual_ip)
        latency_ms = int((time.monotonic() - started) * 1000)
        config.update({
            "ip_address": actual_ip,
            "health_status": "active",
            "last_verified_at": datetime.utcnow().isoformat() + "Z",
            "latency_ms": latency_ms,
        })
        if region:
            config["region"] = region
        account.proxy_config = config
        await db.commit()
        return {
            "is_success": True,
            "account_id": account_id,
            "ip": actual_ip,
            "region": region,
            "latency_ms": latency_ms,
            "status": "active",
        }
    except HTTPException:
        raise
    except Exception as exc:
        latency_ms = int((time.monotonic() - started) * 1000)
        config.update({
            "health_status": "failed",
            "last_verified_at": datetime.utcnow().isoformat() + "Z",
            "latency_ms": latency_ms,
        })
        account.proxy_config = config
        await db.commit()
        return {
            "is_success": False,
            "account_id": account_id,
            "latency_ms": latency_ms,
            "error_message": "代理出口IP验证失败",
            "status": "failed",
        }


@router.post("/accounts/proxy/config")
async def configure_account_proxy(
    request: AccountProxyConfigRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """
    配置账户代理
    支持绑定、解绑、自动分配代理
    """
    # 验证账户归属当前用户
    from app.models.account import Account
    from uuid import UUID
    acc_result = await db.execute(
        select(Account).where(Account.account_id == UUID(request.account_id), Account.user_id == UUID(user_id))
    )
    if not acc_result.scalar_one_or_none():
        raise HTTPException(status_code=403, detail="账户不存在或无权操作")

    if request.proxy_id is None:
        # 解绑代理
        success = await proxy_manager.unbind_proxy_from_account(
            db,
            request.account_id,
            request.platform_id
        )
        if not success:
            raise HTTPException(status_code=404, detail="没有找到绑定的代理")
        return {"message": "解绑成功", "proxy_id": None}

    else:
        # 绑定指定代理
        proxy = await proxy_manager.get_proxy_by_id(db, request.proxy_id)
        if not proxy:
            raise HTTPException(status_code=404, detail="代理不存在")

        binding = await proxy_manager.bind_proxy_to_account(
            db,
            request.account_id,
            request.proxy_id,
            request.platform_id
        )

        return {
            "message": "绑定成功",
            "proxy_id": proxy.id,
            "proxy": ProxyPoolResponse.from_orm(proxy)
        }


@router.get("/accounts/{account_id}/proxy/{platform_id}")
async def get_account_proxy(
    account_id: str,
    platform_id: int,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """获取账户绑定的代理"""
    try:
        proxy = await proxy_manager.get_account_proxy(db, account_id, platform_id)
        if proxy is None:
            return None
        return proxy
    except Exception as e:
        import logging
        logging.getLogger(__name__).warning(f"Get account proxy failed: {e}")
        return None


@router.get("/proxies/{proxy_id}/health-logs", response_model=List[ProxyHealthLogResponse])
async def get_proxy_health_logs(
    proxy_id: int,
    limit: int = Query(100, ge=1, le=1000, description="返回记录数"),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """
    获取代理健康检查日志
    """
    from sqlalchemy import select
    from app.models.proxy import ProxyHealthLog

    result = await db.execute(
        select(ProxyHealthLog)
        .where(ProxyHealthLog.proxy_id == proxy_id)
        .order_by(ProxyHealthLog.check_time.desc())
        .limit(limit)
    )
    logs = result.scalars().all()
    return logs
