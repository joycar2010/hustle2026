"""Background Cell Pool recovery watchdog (production candidate).

Only already verified/active slots are considered.  A failed probe gets one
controlled Agent service restart and a second full identity probe.  If that
still fails the slot is QUARANTINED; it is never changed to READY by this
worker.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any

import httpx
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.services.cell_pool_health_contract import HealthContract, evaluate_health, watchdog_result


def _headers(env_name: str) -> dict[str, str]:
    value = os.getenv(env_name, "")
    return {"X-API-Key": value} if value else {}


async def _get(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> dict[str, Any]:
    try:
        response = await client.get(url, headers=headers)
        try:
            data = response.json()
        except Exception:
            data = {"status": "error", "error": "non-json response"}
        if not isinstance(data, dict):
            data = {"status": "error", "data": data}
        if response.status_code >= 400:
            data.setdefault("status", "error")
            data.setdefault("error", f"HTTP {response.status_code}")
        return data
    except Exception as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {str(exc)[:200]}"}


def _service(row: dict[str, Any]) -> str:
    if row.get("service_name"):
        return str(row["service_name"])
    raw = str(row.get("deploy_path") or "").rstrip("\\/").replace("/", "\\")
    name = raw.rsplit("\\", 1)[-1]
    return name if name.startswith("hustle-mt5-") else f"hustle-mt5-mt5-{name}"


async def _probe(client: httpx.AsyncClient, row: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    agent_url = os.getenv("MT5_AGENT_URL", f"http://{row['server_ip']}:8765").rstrip("/")
    bridge_url = f"http://{row['server_ip']}:{int(row['service_port'])}"
    ah, bh = _headers("MT5_AGENT_API_KEY"), _headers("MT5_BRIDGE_API_KEY")
    service = _service(row)
    agent = await _get(client, f"{agent_url}/health", ah)
    service_status = await _get(client, f"{agent_url}/bridge/{service}/status", ah)
    bridge = await _get(client, f"{bridge_url}/health", bh)
    account = await _get(client, f"{bridge_url}/mt5/account/info", bh)
    positions = await _get(client, f"{bridge_url}/mt5/positions", bh)
    # Agent status is the bridge's authoritative port evidence.
    bridge = dict(bridge)
    if service_status.get("is_running") and service_status.get("port") is not None:
        bridge["port"] = service_status.get("port")
    if bridge.get("trade_allowed") is True:
        bridge["trade_enabled"] = True
    contract = HealthContract(login=str(row.get("expected_login") or ""),
                              server=str(row.get("expected_server") or ""),
                              service_port=int(row["service_port"]),
                              deploy_path=str(row["deploy_path"]), trade_enabled=False)
    decision = evaluate_health(contract, agent, bridge, account, positions)
    evidence = {"service": service, "agent": agent, "service_status": service_status,
                "bridge": bridge, "account": account, "positions": positions,
                "expected": {"login": contract.login, "server": contract.server,
                             "service": service, "port": contract.service_port,
                             "deploy_path": contract.deploy_path}}
    return decision, evidence


async def _restart(client: httpx.AsyncClient, row: dict[str, Any]) -> bool:
    url = os.getenv("MT5_AGENT_URL", f"http://{row['server_ip']}:8765").rstrip("/")
    response = await client.post(f"{url}/bridge/{_service(row)}/restart",
                                 headers=_headers("MT5_AGENT_API_KEY"))
    return response.status_code < 400


async def run_cell_pool_watchdog(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            async with AsyncSessionLocal() as db:
                rows = (await db.execute(text("""
                    SELECT * FROM mt5_cell_pool_slots
                     WHERE state IN ('READONLY_VERIFIED','ACTIVE')
                       AND expected_login IS NOT NULL AND expected_server IS NOT NULL
                     FOR UPDATE SKIP LOCKED
                """))).mappings().all()
                async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=3.0)) as client:
                    for row_map in rows:
                        row = dict(row_map)
                        decision, evidence = await _probe(client, row)
                        restarted = False
                        if not decision.ok:
                            restarted = await _restart(client, row)
                            if restarted:
                                await asyncio.sleep(1.0)
                                decision, evidence = await _probe(client, row)
                        previous = dict(row.get("last_health") or {})
                        result = watchdog_result(previous, decision, restarted=restarted)
                        result["evidence"] = evidence
                        result["evidence"]["last_error"] = None if decision.ok else decision.reason
                        new_state = row["state"] if decision.ok else "QUARANTINED"
                        await db.execute(text("""
                            UPDATE mt5_cell_pool_slots
                               SET state=:state, last_health=CAST(:health AS jsonb),
                                   restart_count=:restarts, last_error=:last_error,
                                   last_ok_at=CASE WHEN :ok THEN now() ELSE last_ok_at END,
                                   updated_at=now()
                             WHERE slot_id=:slot_id AND state=:old_state
                        """), {"state": new_state, "health": json.dumps(result, ensure_ascii=False),
                               "restarts": int(result["restart_count"]),
                               "last_error": None if decision.ok else decision.reason,
                               "ok": bool(decision.ok), "slot_id": row["slot_id"],
                               "old_state": row["state"]})
                        if new_state != row["state"]:
                            await db.execute(text("""
                                INSERT INTO mt5_cell_pool_audit(slot_id,generation,old_state,new_state,evidence)
                                VALUES(:slot_id,:generation,:old_state,:new_state,CAST(:evidence AS jsonb))
                            """), {"slot_id": row["slot_id"], "generation": row["generation"],
                                   "old_state": row["state"], "new_state": new_state,
                                   "evidence": json.dumps(result, ensure_ascii=False)})
                await db.commit()
        except Exception:
            # A watchdog error is not permission to recycle a slot.
            pass
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=30.0)
        except asyncio.TimeoutError:
            pass
