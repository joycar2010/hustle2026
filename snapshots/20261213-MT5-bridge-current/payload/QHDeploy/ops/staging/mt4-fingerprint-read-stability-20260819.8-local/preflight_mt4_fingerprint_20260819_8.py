#!/usr/bin/env python3
"""Read-only deployment gate for the QH .66 / MT4 .8 snapshot contract."""

import argparse
import json
import math
import subprocess
import urllib.request

import redis


BRIDGES = {
    "no123": {
        "main": {"port": 8041, "account": "31387608", "kind": "mt4"},
        "hedge": {"port": 8042, "account": "95297401", "kind": "mt4"},
    },
    "hedge_pro": {
        "main": {"port": 8061, "account": "52940784", "kind": "mt5"},
        "hedge": {"port": 8063, "account": "277809090", "kind": "mt5"},
    },
    "jj456": {
        "main": {"port": 8065, "account": "31387661", "kind": "mt4"},
        "hedge": {"port": 8066, "account": "95301641", "kind": "mt4"},
    },
    "lei789": {
        "main": {"port": 8067, "account": "31387662", "kind": "mt4"},
        "hedge": {"port": 8068, "account": "95301642", "kind": "mt4"},
    },
}
EXPECTED_BUILD = {
    "mt4": "mt4-fingerprint-read-stability-20260819.8",
    "mt5": "mt5-execution-probe-memory-20260819.6",
}
EXPECTED_POSITION_SOURCE = {"mt4": "ea_file", "mt5": "broker"}
ALLOWED_TICK_SOURCE = {
    "mt4": {"ea_file"},
    "mt5": {"broker", "request_cache", "trade_cache", "upstream_cache",
            "qh_memory", "qh_redis"},
}
ACTIVE_JOB_STATES = {
    "QUEUED", "CLAIMED", "PROCESSING", "EXECUTING", "DISPATCHING",
    "UNKNOWN", "RECEIVED", "PREFLIGHT", "SUBMITTED", "RECONCILING",
    "MANUAL_REVIEW", "SINGLE_LEG_EXPOSED",
}
ACTIVE_COMMAND_STATES = {
    "RECEIVED", "PREFLIGHT", "SUBMITTED", "DISPATCHING", "RECONCILING",
    "UNKNOWN", "MANUAL_REVIEW", "SINGLE_LEG_EXPOSED",
}


def service_environment():
    pid = subprocess.check_output(
        ["systemctl", "show", "quanthedge-api", "-p", "MainPID", "--value"],
        text=True,
    ).strip()
    raw = open("/proc/%s/environ" % pid, "rb").read().split(b"\0")
    return {
        item.split(b"=", 1)[0].decode(): item.split(b"=", 1)[1].decode()
        for item in raw if b"=" in item
    }


def request_json(url, key):
    request = urllib.request.Request(url, headers={"X-API-Key": key})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


def number(value):
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def first_value(payload, *names):
    for name in names:
        value = payload.get(name)
        if value not in (None, ""):
            return value
    return None


def true_value(value):
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return value is True or value == 1


def position_contract(payload, kind):
    if not isinstance(payload, dict) or not isinstance(payload.get("positions"), list):
        return None, "positions_payload_invalid"
    boot = first_value(payload, "snapshot_boot", "boot")
    seq = first_value(payload, "snapshot_seq", "seq")
    ts_ms = first_value(payload, "snapshot_ts_ms", "ts_ms")
    age_ms = number(first_value(payload, "snapshot_age_ms", "age_ms"))
    source = str(first_value(payload, "snapshot_source", "source") or "").lower()
    stale = true_value(first_value(payload, "snapshot_stale", "stale"))
    authoritative = true_value(
        first_value(payload, "authoritative", "snapshot_authoritative"))
    try:
        boot, seq, ts_ms = int(boot), int(seq), int(ts_ms)
    except (TypeError, ValueError):
        return None, "positions_version_invalid"
    if boot <= 0 or seq <= 0 or ts_ms <= 0:
        return None, "positions_version_invalid"
    if age_ms is None or age_ms < 0 or age_ms > 1000:
        return None, "positions_age_invalid"
    if stale or source != EXPECTED_POSITION_SOURCE[kind]:
        return None, "positions_source_invalid"
    if kind == "mt5" and not authoritative:
        return None, "positions_not_authoritative"
    return {
        "boot": boot, "seq": seq, "ts_ms": ts_ms, "age_ms": age_ms,
        "source": source, "authoritative": authoritative,
    }, None


def tick_contract(payload, kind):
    if not isinstance(payload, dict):
        return None, "tick_payload_invalid"
    bid, ask = number(payload.get("bid")), number(payload.get("ask"))
    broker_time = number(payload.get("time"))
    age_ms = number(payload.get("age_ms"))
    source = str(first_value(payload, "snapshot_source", "source") or "").lower()
    symbol = str(payload.get("symbol") or "")
    if symbol.upper() != "XAUUSD" or bid is None or ask is None or bid <= 0 or ask < bid:
        return None, "tick_price_invalid"
    if broker_time is None or broker_time <= 0 or age_ms is None or age_ms < 0 or age_ms > 500:
        return None, "tick_freshness_invalid"
    if source not in ALLOWED_TICK_SOURCE[kind]:
        return None, "tick_source_invalid"
    return {"symbol": symbol, "age_ms": age_ms, "source": source}, None


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--maintenance-token", required=True,
                        help="controller-owned Redis maintenance token")
    return parser.parse_args()


def main():
    args = parse_args()
    if not args.maintenance_token or len(args.maintenance_token) < 16:
        raise SystemExit("a retained maintenance token is required")
    key = service_environment().get("QH_BRIDGE_KEY")
    if not key:
        raise SystemExit("bridge key missing")
    client = redis.Redis(host="127.0.0.1", port=6379, db=3, decode_responses=True)

    jobs = []
    for redis_key in client.scan_iter(match="qh:tradeq:job:*", count=1000):
        row = client.hgetall(redis_key)
        state = str(row.get("state") or "").upper()
        if state in ACTIVE_JOB_STATES:
            jobs.append({
                "job_id": row.get("job_id") or redis_key.rsplit(":", 1)[-1],
                "username": row.get("username"),
                "state": state,
                "slot": row.get("slot"),
            })

    commands = []
    for redis_key in client.scan_iter(match="qh:command:*", count=1000):
        row = client.hgetall(redis_key)
        state = str(row.get("status") or "").upper()
        if state in ACTIVE_COMMAND_STATES:
            commands.append({
                "command_id": redis_key.rsplit(":", 1)[-1],
                "username": row.get("username"),
                "state": state,
                "slot": row.get("slot") or row.get("pair_slot"),
            })

    key_patterns = (
        "qh:slotop:*", "qh:slotbusy:*", "qh:slotreview:*", "qh:accountop:*",
        "qh:entry_capacity:reservations:*", "qh:tradeq:saga-recovery:*",
        "qh:tradeq:close-review-recovery:*", "qh:tradeq:admission:*",
    )
    locks = {
        pattern: sorted(client.scan_iter(match=pattern, count=1000))
        for pattern in key_patterns
    }

    bridge_state = {}
    bridge_failures = []
    position_total = 0
    queue_totals = {
        "pending_executions": 0,
        "admitted_waiting": 0,
        "queued": 0,
        "queued_executions": 0,
        "claimed": 0,
        "running": 0,
    }
    for username, roles in BRIDGES.items():
        bridge_state[username] = {}
        for role, expected in roles.items():
            port = int(expected["port"])
            expected_account = str(expected["account"])
            kind = str(expected["kind"])
            base = "http://172.31.5.62:%d" % port
            status = request_json(base + "/mt5/connection/status", key)
            positions = request_json(base + "/mt5/positions?authoritative=true", key)
            tick = request_json(base + "/mt5/tick/XAUUSD", key)
            health = request_json(base + "/health", key)
            rows = positions.get("positions") if isinstance(positions, dict) else positions
            rows = rows or []
            position_meta, position_error = position_contract(positions, kind)
            tick_meta, tick_error = tick_contract(tick, kind)
            metrics = health.get("execution_queue") or {}
            queue_state = {
                name: int(metrics.get(name) or 0)
                for name in queue_totals
            }
            active_request_id = str(metrics.get("active_request_id") or "")
            publication_frozen_request_id = str(
                metrics.get("publication_frozen_request_id") or "")
            queue_idle = (not any(queue_state.values()) and
                          not active_request_id and
                          not publication_frozen_request_id)
            position_total += len(rows)
            for name, value in queue_state.items():
                queue_totals[name] += value
            connected = bool(status.get("connected"))
            actual_account = str(status.get("account") or "")
            build_ok = (str(health.get("build_id") or "") == EXPECTED_BUILD[kind])
            health_ok = (health.get("status") == "ok" and
                         true_value(health.get("mt5")) and
                         health.get("trade_allowed") is True)
            identity_ok = connected and actual_account == expected_account
            if not (identity_ok and build_ok and health_ok and queue_idle and
                    position_meta is not None and tick_meta is not None):
                bridge_failures.append({
                    "username": username,
                    "role": role,
                    "port": port,
                    "connected": connected,
                    "expected_account": expected_account,
                    "actual_account": actual_account,
                    "expected_build": EXPECTED_BUILD[kind],
                    "actual_build": health.get("build_id"),
                    "active_request_id": active_request_id,
                    "publication_frozen_request_id": publication_frozen_request_id,
                    "position_error": position_error,
                    "tick_error": tick_error,
                })
            bridge_state[username][role] = {
                "port": port,
                "connected": connected,
                "account": actual_account,
                "expected_account": expected_account,
                "identity_ok": identity_ok,
                "kind": kind,
                "build_id": health.get("build_id"),
                "build_ok": build_ok,
                "health_ok": health_ok,
                "queue_idle": queue_idle,
                "active_request_id": active_request_id,
                "publication_frozen_request_id": publication_frozen_request_id,
                "positions": len(rows),
                "position_snapshot": position_meta,
                "tick_snapshot": tick_meta,
                **queue_state,
            }

    raw_maintenance = client.get("qh:maintenance")
    try:
        maintenance = json.loads(raw_maintenance or "null")
    except (TypeError, ValueError):
        maintenance = None
    maintenance_owned = bool(
        args.maintenance_token and isinstance(maintenance, dict) and
        maintenance.get("deployment_token") == args.maintenance_token and
        maintenance.get("on") is True and maintenance.get("block_trading") is True and
        maintenance.get("stop_strategy") is not True
    )
    auto_entry = {
        username: (client.get("qh:auto_entry:" + username) or "off")
        for username in BRIDGES
    }
    auto_entry_off = all(value == "off" for value in auto_entry.values())
    output = {
        "ok": not jobs and not commands and not any(locks.values()) and
              position_total == 0 and not any(queue_totals.values()) and
              not bridge_failures and auto_entry_off and
              (not args.maintenance_token or maintenance_owned),
        "maintenance_present": raw_maintenance is not None,
        "maintenance_owned": maintenance_owned,
        "auto_entry": auto_entry,
        "auto_entry_off": auto_entry_off,
        "jobs": jobs,
        "commands": commands,
        "locks": locks,
        "positions": position_total,
        "bridge_failures": bridge_failures,
        **queue_totals,
        "bridges": bridge_state,
    }
    print(json.dumps(output, ensure_ascii=False, sort_keys=True, indent=2))
    if not output["ok"]:
        raise SystemExit(3)


if __name__ == "__main__":
    main()
