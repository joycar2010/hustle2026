"""Fail-closed Cell Pool health and identity contract.

This module contains no network or database side effects.  The production
router supplies evidence from the Agent and the Bridge and persists the
returned decision.  A failed probe is always ``QUARANTINED``; callers must
never recycle that state automatically.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class HealthContract:
    login: str
    server: str
    service_port: int
    deploy_path: str
    trade_enabled: bool = False


@dataclass(frozen=True)
class HealthDecision:
    ok: bool
    state: str
    reason: str
    evidence: dict[str, Any]


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _norm_path(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    return value.strip().replace("/", "\\").rstrip("\\").casefold()


def _path_values(source: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    for key in ("deploy_path", "path", "terminal_path", "mt5_path"):
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            values.append(value)
    return values


def _nested_trade_enabled(source: Mapping[str, Any]) -> bool:
    """Find an explicit true trade flag, including nested capability blocks."""
    for key, value in source.items():
        if str(key).casefold() in {"trade_enabled", "trading_enabled", "algo_trading", "trade_allowed"}:
            if value is True or str(value).casefold() in {"true", "1", "yes", "enabled"}:
                return True
        if isinstance(value, Mapping) and _nested_trade_enabled(value):
            return True
    return False


def _endpoint_ok(payload: Mapping[str, Any]) -> bool:
    # A positions response must explicitly identify itself as successful.  A
    # proxy/error JSON document with HTTP 200 must not pass by accident.
    if payload.get("success") is True:
        return True
    if payload.get("status") in {"ok", "healthy"} and not payload.get("error"):
        return True
    # Current MT5 Bridge returns {"positions": [...]} for a successful empty
    # account.  The explicit list is sufficient; an error field is not.
    return isinstance(payload.get("positions"), list) and not payload.get("error")


def evaluate_health(
    contract: HealthContract,
    agent: Mapping[str, Any] | None,
    bridge: Mapping[str, Any] | None,
    account: Mapping[str, Any] | None,
    positions: Mapping[str, Any] | None,
) -> HealthDecision:
    evidence = {
        "agent": dict(agent or {}),
        "bridge": dict(bridge or {}),
        "account": dict(account or {}),
        "positions": dict(positions or {}),
    }
    if not agent or agent.get("status") not in {"ok", "healthy"}:
        return HealthDecision(False, "QUARANTINED", "agent health unavailable", evidence)
    if not bridge or bridge.get("status") not in {"ok", "healthy"}:
        return HealthDecision(False, "QUARANTINED", "bridge health unavailable", evidence)
    if _as_int(bridge.get("port")) != contract.service_port:
        return HealthDecision(False, "QUARANTINED", "bridge port mismatch", evidence)
    if not account:
        return HealthDecision(False, "QUARANTINED", "account info unavailable", evidence)
    if str(account.get("login")) != str(contract.login):
        return HealthDecision(False, "QUARANTINED", "MT5 login mismatch", evidence)
    if str(account.get("server") or "") != contract.server:
        return HealthDecision(False, "QUARANTINED", "MT5 server mismatch", evidence)

    expected = _norm_path(contract.deploy_path)
    account_paths = [_norm_path(v) for v in _path_values(account)]
    bridge_paths = [_norm_path(v) for v in _path_values(bridge)]
    # Require a path from at least one trusted source.  If both sources return
    # a path, both must agree with the registry; an omitted path is not a pass.
    if not account_paths and not bridge_paths:
        return HealthDecision(False, "QUARANTINED", "MT5 deploy path missing", evidence)
    if account_paths and any(v != expected for v in account_paths):
        return HealthDecision(False, "QUARANTINED", "MT5 account path mismatch", evidence)
    if bridge_paths and any(v != expected for v in bridge_paths):
        return HealthDecision(False, "QUARANTINED", "Bridge deploy path mismatch", evidence)

    if not positions or not _endpoint_ok(positions):
        return HealthDecision(False, "QUARANTINED", "positions endpoint unavailable", evidence)
    if contract.trade_enabled or any(_nested_trade_enabled(item) for item in (agent, bridge, account)):
        return HealthDecision(False, "QUARANTINED", "trade must remain disabled", evidence)
    return HealthDecision(True, "READONLY_VERIFIED", "four-layer health and identity verified", evidence)


def watchdog_result(previous: Mapping[str, Any], decision: HealthDecision, restarted: bool = False) -> dict[str, Any]:
    count = int(previous.get("restart_count") or 0)
    if decision.ok:
        return {
            "state": previous.get("state", "ACTIVE"),
            "restart_count": count + (1 if restarted else 0),
            "last_error": None,
            "last_ok": True,
            "evidence": decision.evidence,
        }
    return {
        "state": "QUARANTINED",
        "restart_count": count + (1 if restarted else 0),
        "last_error": decision.reason,
        "last_ok": False,
        "evidence": decision.evidence,
    }
