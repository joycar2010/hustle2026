"""Production Cell Pool API router template.

This module is copied into ``app/api/v1/cell_pool.py`` during the controlled
release.  It deliberately only accepts an already registered ``slot_id``;
port, paths and template hashes are never supplied by the client.  Database
state changes are audited and all mutating operations are admin-only.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import ntpath
import os
import asyncio
import hashlib
import hmac
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db, AsyncSessionLocal
from app.core.security import get_current_user

try:
    # Production placement: app/services/cell_pool_health_contract.py.
    from app.services.cell_pool_health_contract import HealthContract, evaluate_health, watchdog_result
except ImportError:  # direct staging/test execution
    from cell_pool_health_contract import HealthContract, evaluate_health, watchdog_result

try:
    import httpx
except Exception:  # pragma: no cover - import failure is reported by probe
    httpx = None


class _NullAsyncClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, *args, **kwargs):
        raise RuntimeError("httpx unavailable")

router = APIRouter()
ADMIN_ROLES = {"super_admin", "admin", "\u8d85\u7ea7\u7ba1\u7406\u5458", "\u7cfb\u7edf\u7ba1\u7406\u5458", "\u5b89\u5168\u7ba1\u7406\u5458", "\u7ba1\u7406\u5458"}


class LeaseRequest(BaseModel):
    request_id: UUID
    # The browser may state the expected broker, but cannot override the slot
    # registry.  The API compares it with the registered value.
    broker: str = Field(pattern=r"^(IC|Bybit)$")


class QuarantineRequest(BaseModel):
    request_id: UUID
    reason: str = Field(min_length=3, max_length=500)
    evidence: dict[str, Any] = Field(default_factory=dict)


class VerifyRequest(BaseModel):
    """A verify request carries correlation only; no path/port is client-settable."""
    request_id: UUID
    # Used by the watchdog caller to record that a restart preceded this probe.
    restarted: bool = False


class ProvisionRequest(BaseModel):
    request_id: UUID
    generation: int = Field(ge=1)
    lease_token: str = Field(min_length=20, max_length=256)
    mt5_login: str = Field(pattern=r"^[0-9]{4,32}$")
    mt5_server: str = Field(min_length=1, max_length=128)
    symbols: list[str] = Field(default_factory=list, max_length=64)


def _admin_or_403(user: Any) -> UUID:
    if getattr(user, "role", None) not in ADMIN_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要管理员权限")
    try:
        return UUID(str(user.user_id))
    except Exception as exc:
        raise HTTPException(status_code=401, detail="无效用户身份") from exc


def _slot_public(row: Any) -> dict[str, Any]:
    return {
        "slot_id": row["slot_id"],
        "broker": row["broker"],
        "server_ip": row["server_ip"],
        "service_port": row["service_port"],
        "mt5_path": row["mt5_path"],
        "deploy_path": row["deploy_path"],
        "template_sha256": row["template_sha256"],
        "terminal_sha256": row["terminal_sha256"],
        "state": row["state"],
        "generation": row["generation"],
        "lease_expires_at": row["lease_expires_at"].isoformat() if row["lease_expires_at"] else None,
        "last_health": row.get("last_health", {}),
        "restart_count": int(row.get("restart_count") or 0),
        "last_error": row.get("last_error"),
        "last_ok_at": row.get("last_ok_at").isoformat() if row.get("last_ok_at") else None,
    }


async def _config(db: AsyncSession, key: str, env_key: str = "") -> str:
    """Read control-plane config without exposing secrets in the response."""
    try:
        result = await db.execute(text("SELECT value FROM mt5_config WHERE key=:key"), {"key": key})
        row = result.first()
        if row and row[0]:
            return str(row[0])
    except Exception:
        pass
    return os.getenv(env_key, "") if env_key else ""


def _service_name(row: Any) -> str:
    """Derive the registered service identity; clients never submit it."""
    raw = str(row.get("deploy_path") or row.get("mt5_path") or "").rstrip("\\/")
    name = ntpath.basename(raw)
    # Pool registry names are ic-reserve-01/bybit-reserve-01.  Existing rows
    # may contain the canonical hustle service name already.
    if name.lower().startswith("hustle-mt5-"):
        return name
    return f"hustle-mt5-mt5-{name}"


def _mapping(payload: Any) -> dict[str, Any]:
    if isinstance(payload, dict):
        nested = payload.get("data")
        if isinstance(nested, dict):
            merged = dict(payload)
            merged.update(nested)
            return merged
        return dict(payload)
    return {}


def _normalise_bridge_status(payload: Any, row: Any) -> dict[str, Any]:
    out = _mapping(payload)
    # The Agent status endpoint uses is_running/state, while the health
    # contract intentionally consumes a single fail-closed vocabulary.
    running = out.get("is_running") is True or str(out.get("state", "")).lower() in {"running", "active"}
    if out.get("status") not in {"ok", "healthy"} and running:
        out["status"] = "ok"
    return out


async def _get_json(client: Any, url: str, headers: dict[str, str]) -> dict[str, Any]:
    if httpx is None:
        return {"status": "error", "error": "httpx unavailable", "url": url}
    try:
        response = await client.get(url, headers=headers)
        payload: Any
        try:
            payload = response.json()
        except Exception:
            payload = {"status": "error", "error": "non-json response"}
        result = _mapping(payload)
        if response.status_code >= 400:
            result.setdefault("error", f"HTTP {response.status_code}")
            result.setdefault("status", "error")
        return result
    except Exception as exc:
        return {"status": "error", "error": type(exc).__name__ + ": " + str(exc)[:240], "url": url}


@router.get("", summary="列出可用 Cell Pool 槽位")
async def list_cell_pool(
    state: str = Query("READY", pattern=r"^(READY|LEASED|PROVISIONING|READONLY_VERIFIED|ACTIVE|QUARANTINED)$"),
    broker: Optional[str] = Query(None, pattern=r"^(IC|Bybit)$"),
    current_user: Any = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _admin_or_403(current_user)
    where = ["state = :state"]
    params: dict[str, Any] = {"state": state}
    if broker:
        where.append("broker = :broker")
        params["broker"] = broker
    result = await db.execute(text(f"""
        SELECT slot_id, broker, server_ip, service_port, mt5_path, deploy_path,
               template_sha256, terminal_sha256, state, generation,
               lease_expires_at, last_health
          FROM mt5_cell_pool_slots
         WHERE {' AND '.join(where)}
         ORDER BY broker, slot_id
    """), params)
    items = [_slot_public(row) for row in result.mappings().all()]
    return {"items": items, "count": len(items)}


@router.post("/{slot_id}/lease")
async def lease_cell_pool_slot(
    slot_id: str,
    payload: LeaseRequest,
    current_user: Any = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    actor = _admin_or_403(current_user)
    # SKIP LOCKED prevents two admin requests from claiming the same slot.
    result = await db.execute(text("""
        SELECT * FROM mt5_cell_pool_slots
         WHERE slot_id = :slot_id AND broker = :broker AND state = 'READY'
           AND (lease_expires_at IS NULL OR lease_expires_at < now())
         FOR UPDATE SKIP LOCKED
    """), {"slot_id": slot_id, "broker": payload.broker})
    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=409, detail="槽位不可用或正在被其他请求租用")

    generation = int(row["generation"]) + 1
    # Token is returned only once; database stores its digest.
    import hashlib, secrets
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    await db.execute(text("""
        UPDATE mt5_cell_pool_slots
           SET state='LEASED', lease_owner=:owner, lease_token_hash=:token_hash,
               lease_expires_at=now() + interval '5 minutes', generation=:generation,
               updated_at=now()
         WHERE slot_id=:slot_id AND generation=:old_generation AND state='READY'
    """), {"owner": actor, "token_hash": token_hash, "generation": generation,
           "slot_id": slot_id, "old_generation": row["generation"]})
    await db.execute(text("""
        INSERT INTO mt5_cell_pool_audit(slot_id, generation, old_state, new_state,
                                        actor, request_id, evidence)
        VALUES (:slot_id, :generation, 'READY', 'LEASED', :actor, :request_id,
                jsonb_build_object('broker', :broker))
    """), {"slot_id": slot_id, "generation": generation, "actor": actor,
           "request_id": payload.request_id, "broker": payload.broker})
    leased = dict(row)
    leased.update({"state": "LEASED", "generation": generation})
    return {"slot": _slot_public(leased), "lease_token": token,
            "generation": generation, "state": "LEASED"}


@router.post("/{slot_id}/provision", summary="使用租约调用 Agent 精确 provision 并执行验收")
async def provision_cell_pool_slot(
    slot_id: str,
    payload: ProvisionRequest,
    current_user: Any = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    actor = _admin_or_403(current_user)
    row = (await db.execute(text("SELECT * FROM mt5_cell_pool_slots WHERE slot_id=:slot_id FOR UPDATE"),
                            {"slot_id": slot_id})).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="槽位不存在")
    if row["state"] != "LEASED" or int(row["generation"]) != payload.generation:
        raise HTTPException(status_code=409, detail="租约状态或 generation 不匹配")
    digest = hashlib.sha256(payload.lease_token.encode()).hexdigest()
    if not row.get("lease_token_hash") or not hmac.compare_digest(digest, str(row["lease_token_hash"])):
        raise HTTPException(status_code=409, detail="租约令牌无效")
    await db.execute(text("UPDATE mt5_cell_pool_slots SET state='PROVISIONING', updated_at=now() WHERE slot_id=:slot_id"),
                     {"slot_id": slot_id})
    await db.commit()

    agent_url = await _config(db, "agent_url", "MT5_AGENT_URL") or f"http://{row['server_ip']}:8765"
    agent_key = await _config(db, "agent_api_key", "MT5_AGENT_API_KEY")
    service = str(row.get("service_name") or _service_name(row))
    request = {"slot_id": slot_id, "broker": row["broker"], "generation": payload.generation,
               "lease_token": payload.lease_token, "request_id": str(payload.request_id),
               "mt5_login": payload.mt5_login, "mt5_server": payload.mt5_server,
               "symbols": payload.symbols}
    try:
        if httpx is None:
            raise RuntimeError("httpx unavailable")
        async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=5.0)) as client:
            response = await client.post(f"{agent_url.rstrip('/')}/bridge/provision",
                                         headers={"X-API-Key": agent_key} if agent_key else {}, json=request)
            try:
                provision_result = response.json()
            except Exception:
                provision_result = {"status": "error", "detail": response.text[:500]}
            if response.status_code >= 400 or not isinstance(provision_result, dict) or provision_result.get("success") is False:
                raise RuntimeError(f"Agent provision failed HTTP {response.status_code}")
    except Exception as exc:
        evidence = {"request_id": str(payload.request_id), "service": service, "error": str(exc)}
        async with AsyncSessionLocal() as db2:
            await db2.execute(text("""
                UPDATE mt5_cell_pool_slots SET state='QUARANTINED', lease_owner=NULL,
                       lease_token_hash=NULL, lease_expires_at=NULL, last_error=:error,
                       last_health=CAST(:health AS jsonb), updated_at=now()
                 WHERE slot_id=:slot_id AND generation=:generation
            """), {"slot_id": slot_id, "generation": payload.generation,
                   "error": str(exc)[:500], "health": json.dumps(evidence, ensure_ascii=False)})
            await db2.execute(text("""
                INSERT INTO mt5_cell_pool_audit(slot_id,generation,old_state,new_state,actor,request_id,evidence)
                VALUES(:slot_id,:generation,'PROVISIONING','QUARANTINED',:actor,:request_id,CAST(:evidence AS jsonb))
            """), {"slot_id": slot_id, "generation": payload.generation, "actor": actor,
                   "request_id": payload.request_id, "evidence": json.dumps(evidence, ensure_ascii=False)})
            await db2.commit()
        raise HTTPException(status_code=502, detail="Agent provision failed; slot quarantined") from exc

    service_name = str(provision_result.get("service_name") or provision_result.get("service") or service)
    await db.execute(text("""
        UPDATE mt5_cell_pool_slots
           SET service_name=:service, expected_login=:login, expected_server=:server,
               last_health=CAST(:health AS jsonb), updated_at=now()
         WHERE slot_id=:slot_id AND generation=:generation
    """), {"service": service_name, "login": payload.mt5_login, "server": payload.mt5_server,
           "health": json.dumps({"provision": provision_result, "expected": {"login": payload.mt5_login,
           "server": payload.mt5_server, "service": service_name}}, ensure_ascii=False),
           "slot_id": slot_id, "generation": payload.generation})
    await db.commit()
    # The operation is not successful until the full read-only identity probe
    # passes.  Any failure is persisted as QUARANTINED by this route.
    return await verify_cell_pool_slot(slot_id,
                                       VerifyRequest(request_id=payload.request_id),
                                       current_user, db)


@router.post("/{slot_id}/verify", summary="四层健康/身份验收并持久化状态")
async def verify_cell_pool_slot(
    slot_id: str,
    payload: VerifyRequest,
    current_user: Any = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Probe one leased/provisioned slot from the backend control plane.

    Browser input is limited to a correlation id and an audit hint.  All
    endpoint URLs, service names, ports, credentials and paths come from the
    locked slot row.  No trading endpoint is called.  Any timeout, identity
    mismatch or missing evidence is persisted as QUARANTINED in the same
    transaction and cannot be automatically recycled by this route.
    """
    actor = _admin_or_403(current_user)
    result = await db.execute(text("""
        SELECT * FROM mt5_cell_pool_slots
         WHERE slot_id=:slot_id
         FOR UPDATE
    """), {"slot_id": slot_id})
    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="槽位不存在")
    if row["state"] == "QUARANTINED" and not payload.restarted:
        raise HTTPException(status_code=409, detail="隔离槽位禁止自动复验/回收，需人工复核")

    agent_url = await _config(db, "agent_url", "MT5_AGENT_URL") or f"http://{row['server_ip']}:8765"
    agent_key = await _config(db, "agent_api_key", "MT5_AGENT_API_KEY")
    bridge_key = await _config(db, "bridge_api_key", "MT5_BRIDGE_API_KEY")
    service = str(row.get("service_name") or _service_name(row))
    bridge_url = f"http://{row['server_ip']}:{int(row['service_port'])}"
    agent_headers = {"X-API-Key": agent_key} if agent_key else {}
    bridge_headers = {"X-API-Key": bridge_key} if bridge_key else {}

    async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0)) if httpx else _NullAsyncClient() as client:
        if payload.restarted:
            try:
                restart_response = await client.post(
                    f"{agent_url.rstrip('/')}/bridge/{service}/restart", headers=agent_headers,
                )
                if restart_response.status_code >= 400:
                    raise RuntimeError(f"Agent restart HTTP {restart_response.status_code}")
                await asyncio.sleep(1.0)
            except Exception as exc:
                # Continue into the normal probes so the failure evidence is
                # persisted as QUARANTINED in the same audited transaction.
                restart_error = str(exc)
            else:
                restart_error = None
        else:
            restart_error = None
        agent = await _get_json(client, f"{agent_url.rstrip('/')}/health", agent_headers)
        agent_status = await _get_json(client, f"{agent_url.rstrip('/')}/bridge/{service}/status", agent_headers)
        # The agent instance record is the authoritative deployment-path
        # evidence; bridge APIs do not normally expose their filesystem path.
        instances = await _get_json(client, f"{agent_url.rstrip('/')}/instances", agent_headers)
        bridge = await _get_json(client, f"{bridge_url}/health", bridge_headers)
        account = await _get_json(client, f"{bridge_url}/mt5/account/info", bridge_headers)
        positions = await _get_json(client, f"{bridge_url}/mt5/positions", bridge_headers)

    # Fold the target service status and instance path into the contract
    # evidence without trusting any browser-supplied values.
    bridge = _normalise_bridge_status({**bridge, **agent_status}, row)
    instance_items = instances.get("instances") if isinstance(instances, dict) else None
    if not isinstance(instance_items, list):
        instance_items = instances.get("items", []) if isinstance(instances, dict) else []
    for item in instance_items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("service_name") or item.get("name") or item.get("service") or "")
        if name == service:
            for key in ("deploy_path", "deploy_dir", "path", "terminal_path", "mt5_path"):
                if item.get(key):
                    bridge["deploy_path"] = item[key]
                    break
            break
    # The health endpoint uses `trade_allowed`; map it to the contract's
    # explicit read-only flag so an enabled terminal cannot be admitted.
    if bridge.get("trade_allowed") is True:
        bridge["trade_enabled"] = True

    contract = HealthContract(
        login=str(row.get("expected_login") or row.get("mt5_login") or row.get("login") or ""),
        server=str(row.get("expected_server") or row.get("mt5_server") or row.get("server") or ""),
        service_port=int(row["service_port"]),
        deploy_path=str(row["deploy_path"]),
        trade_enabled=False,
    )
    decision = evaluate_health(contract, agent, bridge, account, positions)
    previous = dict(row.get("last_health") or {})
    watchdog = watchdog_result(previous, decision, restarted=payload.restarted)
    evidence = {
        "request_id": str(payload.request_id),
        "service": service,
        "agent_url": agent_url,
        "bridge_url": bridge_url,
        "decision": decision.reason,
        **watchdog,
    }
    if restart_error:
        evidence["restart_error"] = restart_error
    new_state = "READONLY_VERIFIED" if decision.ok else "QUARANTINED"
    # Failed probes clear the lease so a stale owner cannot keep a bad slot
    # alive, but QUARANTINED is deliberately not eligible for auto-release.
    if new_state == "QUARANTINED":
        await db.execute(text("""
            UPDATE mt5_cell_pool_slots
               SET state='QUARANTINED', lease_owner=NULL,
                   lease_token_hash=NULL, lease_expires_at=NULL,
                   last_health=CAST(:health AS jsonb), updated_at=now(),
                   restart_count=COALESCE(restart_count,0)+:restart_inc,
                   last_error=:last_error
             WHERE slot_id=:slot_id AND generation=:generation
        """), {"slot_id": slot_id, "generation": row["generation"],
               "health": json.dumps(evidence, ensure_ascii=False),
               "restart_inc": 1 if payload.restarted else 0,
               "last_error": decision.reason})
    else:
        await db.execute(text("""
            UPDATE mt5_cell_pool_slots
               SET state='READONLY_VERIFIED', last_health=CAST(:health AS jsonb),
                   last_error=NULL, last_ok_at=now(), updated_at=now(),
                   restart_count=COALESCE(restart_count,0)+:restart_inc
             WHERE slot_id=:slot_id AND generation=:generation
        """), {"slot_id": slot_id, "generation": row["generation"],
               "health": json.dumps(evidence, ensure_ascii=False),
               "restart_inc": 1 if payload.restarted else 0})
    await db.execute(text("""
        INSERT INTO mt5_cell_pool_audit(slot_id,generation,old_state,new_state,
                                        actor,request_id,evidence)
        VALUES(:slot_id,:generation,:old_state,:new_state,:actor,:request_id,
               CAST(:evidence AS jsonb))
    """), {"slot_id": slot_id, "generation": row["generation"],
           "old_state": row["state"], "new_state": new_state, "actor": actor,
           "request_id": payload.request_id,
           "evidence": json.dumps(evidence, ensure_ascii=False)})
    return {"slot_id": slot_id, "state": new_state,
            "generation": row["generation"], "ok": decision.ok,
            "reason": decision.reason, "evidence": evidence}


@router.post("/{slot_id}/recover", summary="人工确认后重启并重新验收隔离槽位")
async def recover_cell_pool_slot(
    slot_id: str,
    request_id: UUID,
    current_user: Any = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Explicit operator recovery; it never changes a failed slot to READY."""
    return await verify_cell_pool_slot(
        slot_id,
        VerifyRequest(request_id=request_id, restarted=True),
        current_user,
        db,
    )


@router.post("/{slot_id}/quarantine")
async def quarantine_cell_pool_slot(
    slot_id: str,
    payload: QuarantineRequest,
    current_user: Any = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    actor = _admin_or_403(current_user)
    result = await db.execute(text("""
        SELECT * FROM mt5_cell_pool_slots WHERE slot_id=:slot_id FOR UPDATE
    """), {"slot_id": slot_id})
    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="槽位不存在")
    old = row["state"]
    await db.execute(text("""
        UPDATE mt5_cell_pool_slots
           SET state='QUARANTINED', lease_owner=NULL, lease_token_hash=NULL,
               lease_expires_at=NULL, last_health=:evidence, updated_at=now()
         WHERE slot_id=:slot_id
    """), {"slot_id": slot_id, "evidence": __import__("json").dumps({"reason": payload.reason, **payload.evidence})})
    await db.execute(text("""
        INSERT INTO mt5_cell_pool_audit(slot_id, generation, old_state, new_state,
                                        actor, request_id, evidence)
        VALUES (:slot_id, :generation, :old_state, 'QUARANTINED', :actor,
                :request_id, CAST(:evidence AS jsonb))
    """), {"slot_id": slot_id, "generation": row["generation"], "old_state": old,
           "actor": actor, "request_id": payload.request_id,
           "evidence": __import__("json").dumps({"reason": payload.reason, **payload.evidence})})
    return {"slot_id": slot_id, "state": "QUARANTINED", "generation": row["generation"]}


@router.post("/{slot_id}/release")
async def release_cell_pool_slot(
    slot_id: str,
    request_id: UUID,
    current_user: Any = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    actor = _admin_or_403(current_user)
    result = await db.execute(text("""
        SELECT * FROM mt5_cell_pool_slots WHERE slot_id=:slot_id FOR UPDATE
    """), {"slot_id": slot_id})
    row = result.mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="槽位不存在")
    if row["state"] == "QUARANTINED":
        raise HTTPException(status_code=409, detail="隔离槽位禁止自动释放，需人工复核")
    old = row["state"]
    await db.execute(text("""
        UPDATE mt5_cell_pool_slots
           SET state='READY', lease_owner=NULL, lease_token_hash=NULL,
               lease_expires_at=NULL, updated_at=now()
         WHERE slot_id=:slot_id
    """), {"slot_id": slot_id})
    await db.execute(text("""
        INSERT INTO mt5_cell_pool_audit(slot_id, generation, old_state, new_state,
                                        actor, request_id, evidence)
        VALUES (:slot_id, :generation, :old_state, 'READY', :actor,
                :request_id, '{"manual":true}'::jsonb)
    """), {"slot_id": slot_id, "generation": row["generation"], "old_state": old,
           "actor": actor, "request_id": request_id})
    return {"slot_id": slot_id, "state": "READY", "generation": row["generation"]}
