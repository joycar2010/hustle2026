"""Production Cell Pool health/identity verification.

This module is intentionally fail-closed.  It never starts a bridge and never
enables trading; callers must persist QUARANTINED on any failed check.  The
watchdog only restarts a previously provisioned slot and then requires the
same evidence contract again.
"""
from __future__ import annotations

import json
import os
import time
from typing import Any

import httpx


def _headers(name: str) -> dict[str, str]:
    value = os.getenv(name, "")
    return {"X-API-Key": value} if value else {}


async def _get(url: str, headers: dict[str, str], timeout: float = 8.0) -> tuple[int, Any]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(url, headers=headers)
        try:
            body = response.json()
        except Exception:
            body = {"text": response.text[:500]}
        return response.status_code, body


def _service_name(deploy_path: str) -> str:
    # Windows paths are persisted in the slot manifest; ntpath works on Linux.
    return deploy_path.replace("/", "\\").rstrip("\\").split("\\")[-1]


async def verify_slot(slot: dict[str, Any], expected_login: str, expected_server: str,
                      expected_service: str | None = None) -> dict[str, Any]:
    """Run Agent → service → bridge → MT5 identity/positions checks."""
    server_ip = str(slot["server_ip"])
    port = int(slot["service_port"])
    service = expected_service or _service_name(str(slot["deploy_path"]))
    evidence: dict[str, Any] = {"checked_at": int(time.time() * 1000), "slot_id": slot["slot_id"],
                                "generation": int(slot["generation"]), "expected": {
                                    "login": str(expected_login), "server": expected_server,
                                    "service": service, "port": port,
                                    "deploy_path": slot["deploy_path"]}}
    agent_url = os.getenv("MT5_AGENT_URL", "http://172.31.5.62:8765").rstrip("/")
    agent_headers = _headers("MT5_AGENT_API_KEY")
    try:
        status, agent = await _get(f"{agent_url}/health", agent_headers)
        evidence["agent"] = agent
        if status != 200 or not isinstance(agent, dict) or agent.get("status") not in {"ok", "healthy", "degraded"}:
            raise RuntimeError("agent health unavailable")
        status, service_state = await _get(f"{agent_url}/bridge/{service}/status", agent_headers)
        evidence["service"] = service_state
        if status != 200 or not isinstance(service_state, dict) or not service_state.get("is_running"):
            raise RuntimeError("bridge service is not running")
        if str(service_state.get("service_name", service)) != service:
            raise RuntimeError("bridge service identity mismatch")
        if int(service_state.get("port") or 0) != port:
            raise RuntimeError("bridge port mismatch")

        base = f"http://{server_ip}:{port}"
        bridge_headers = _headers("MT5_BRIDGE_API_KEY")
        status, bridge = await _get(f"{base}/health", bridge_headers)
        evidence["bridge"] = bridge
        if status != 200 or not isinstance(bridge, dict) or bridge.get("status") != "ok":
            raise RuntimeError("bridge health unavailable")
        status, account = await _get(f"{base}/mt5/account/info", bridge_headers)
        evidence["account"] = account
        if status != 200 or not isinstance(account, dict):
            raise RuntimeError("MT5 account info unavailable")
        if str(account.get("login")) != str(expected_login) or str(account.get("server") or "") != str(expected_server):
            raise RuntimeError("MT5 login/server identity mismatch")
        status, capability = await _get(f"{base}/mt5/runtime/trade-capability", bridge_headers)
        evidence["trade_capability"] = capability
        if status != 200 or not isinstance(capability, dict):
            raise RuntimeError("trade capability unavailable")
        if any(bool(capability.get(k)) for k in ("bridge_trade_enabled", "terminal_trade_allowed", "account_trade_allowed", "account_trade_expert")):
            raise RuntimeError("trade capability is enabled; provisioning is read-only")
        status, positions = await _get(f"{base}/mt5/positions", bridge_headers)
        evidence["positions"] = positions
        if status != 200 or not isinstance(positions, dict) or positions.get("success", True) is False:
            raise RuntimeError("positions endpoint unavailable")
        return {"ok": True, "state": "READONLY_VERIFIED", "reason": "four-layer health and identity verified", "evidence": evidence}
    except Exception as exc:
        evidence["error"] = str(exc)
        return {"ok": False, "state": "QUARANTINED", "reason": str(exc), "evidence": evidence}


async def restart_and_verify(slot: dict[str, Any], expected_login: str, expected_server: str,
                             expected_service: str | None = None) -> dict[str, Any]:
    """Restart only a registered service, then run the full contract."""
    service = expected_service or _service_name(str(slot["deploy_path"]))
    agent_url = os.getenv("MT5_AGENT_URL", "http://172.31.5.62:8765").rstrip("/")
    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(f"{agent_url}/bridge/{service}/restart", headers=_headers("MT5_AGENT_API_KEY"))
        if response.status_code >= 400:
            return {"ok": False, "state": "QUARANTINED", "reason": "agent restart failed",
                    "evidence": {"restart_status": response.status_code, "service": service}}
    return await verify_slot(slot, expected_login, expected_server, service)
