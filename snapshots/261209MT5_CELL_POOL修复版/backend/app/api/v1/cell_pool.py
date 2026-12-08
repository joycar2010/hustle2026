"""Production Cell Pool API router template.

This module is copied into ``app/api/v1/cell_pool.py`` during the controlled
release.  It deliberately only accepts an already registered ``slot_id``;
port, paths and template hashes are never supplied by the client.  Database
state changes are audited and all mutating operations are admin-only.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user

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
    }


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
