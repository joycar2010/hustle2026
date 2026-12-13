"""Read-only MT4 execution fingerprint audit.

Runs on the MT4 bridge host. It deliberately only reads HTTP/state/SQLite/log
data and never writes command files or calls a trade endpoint.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import statistics
import time
import urllib.error
import urllib.request
from pathlib import Path


PORTS = {
    8041: ("no123", "main", r"D:\MT4LAB\terminals\ic\MQL4\Files\qhbridge"),
    8042: ("no123", "hedge", r"D:\MT4LAB\terminals\exness\MQL4\Files\qhbridge"),
    8065: ("jj456", "main", r"D:\QHCELL\pool\m1\terminal\MQL4\Files\qhbridge"),
    8066: ("jj456", "hedge", r"D:\QHCELL\pool\m2\terminal\MQL4\Files\qhbridge"),
    8067: ("lei789", "main", r"D:\QHCELL\pool\m3\terminal\MQL4\Files\qhbridge"),
    8068: ("lei789", "hedge", r"D:\QHCELL\pool\m4\terminal\MQL4\Files\qhbridge"),
}
LEDGERS = {
    "qhcell-m1": r"D:\MT4LAB\agent\ledger_qhcell-m1.db",
    "qhcell-m2": r"D:\MT4LAB\agent\ledger_qhcell-m2.db",
    "qhcell-m3": r"D:\MT4LAB\agent\ledger_qhcell-m3.db",
    "qhcell-m4": r"D:\MT4LAB\agent\ledger_qhcell-m4.db",
    "qhmt4-ic": r"D:\MT4LAB\agent\ledger_qhmt4-ic.db",
    "qhmt4-exness": r"D:\MT4LAB\agent\ledger_qhmt4-exness.db",
}


def get_json(url: str, key: str, timeout: float = 3.0):
    req = urllib.request.Request(url, headers={"X-API-Key": key})
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
        return json.loads(raw), (time.perf_counter() - started) * 1000.0, None
    except urllib.error.HTTPError as exc:  # retain the bridge's exact fail-closed reason
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        return None, (time.perf_counter() - started) * 1000.0, (
            f"HTTP {exc.code}: {body[:500]}"
        )
    except Exception as exc:  # intentionally retain status/error evidence
        return None, (time.perf_counter() - started) * 1000.0, f"{type(exc).__name__}: {exc}"


def position_fingerprint(rows):
    normalized = []
    for row in rows or []:
        normalized.append(
            {
                "ticket": int(row.get("ticket") or row.get("order") or 0),
                "symbol": str(row.get("symbol") or ""),
                "type": int(row.get("type") or 0),
                "volume": float(row.get("volume") or 0),
                "slot": int(row.get("slot") or 0),
                "magic": int(row.get("magic") or 0),
            }
        )
    normalized.sort(key=lambda item: (item["ticket"], item["symbol"], item["type"]))
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode()).hexdigest(), normalized


def read_state(path: Path):
    try:
        stat_before = path.stat()
        raw = path.read_text(encoding="utf-8")
        stat_after = path.stat()
        data = json.loads(raw)
        stable = stat_before.st_mtime_ns == stat_after.st_mtime_ns and stat_before.st_size == stat_after.st_size
        return data, stat_after, stable, None
    except Exception as exc:
        return None, None, False, f"{type(exc).__name__}: {exc}"


def audit_port(port: int, key: str, samples: int | None = None, interval: float = 0.05):
    samples = int(os.getenv("MT4_AUDIT_SAMPLES", "80")) if samples is None else samples
    username, role, root = PORTS[port]
    root_path = Path(root)
    state_path = root_path / "state" / "positions.json"
    records = []
    errors = []
    for index in range(samples):
        data, stat, stable, file_error = read_state(state_path)
        if file_error:
            errors.append({"sample": index, "kind": "state_read", "error": file_error})
        api, elapsed, api_error = get_json(f"http://127.0.0.1:{port}/mt5/positions", key)
        if api_error:
            errors.append({"sample": index, "kind": "positions_api", "error": api_error, "elapsed_ms": round(elapsed, 3)})
        if isinstance(api, dict):
            fp, normalized = position_fingerprint(api.get("positions"))
            records.append(
                {
                    "sample": index,
                    "seq": api.get("snapshot_seq"),
                    "boot": api.get("snapshot_boot"),
                    "source_ts_ms": api.get("snapshot_ts_ms"),
                    "api_age_ms": api.get("snapshot_age_ms"),
                    "fp": fp,
                    "positions": normalized,
                    "file_mtime_ns": stat.st_mtime_ns if stat else None,
                    "file_stable": stable,
                    "api_elapsed_ms": round(elapsed, 3),
                }
            )
        time.sleep(interval)

    seq_regressions = []
    same_seq_different_fp = []
    boot_changes = []
    future_sources = []
    stale_api = []
    mtime_gaps = []
    seq_deltas = []
    for previous, current in zip(records, records[1:]):
        try:
            if int(current["seq"]) < int(previous["seq"]):
                seq_regressions.append((previous["seq"], current["seq"]))
            if int(current["seq"]) == int(previous["seq"]) and current["fp"] != previous["fp"]:
                same_seq_different_fp.append((current["seq"], previous["fp"], current["fp"]))
        except (TypeError, ValueError):
            pass
        if current.get("boot") != previous.get("boot"):
            boot_changes.append((previous.get("boot"), current.get("boot")))
        try:
            if previous.get("file_mtime_ns") and current.get("file_mtime_ns"):
                mtime_gaps.append((current["file_mtime_ns"] - previous["file_mtime_ns"]) / 1_000_000.0)
            seq_deltas.append(int(current["seq"]) - int(previous["seq"]))
        except (TypeError, ValueError):
            pass
    now_ms = time.time() * 1000.0
    for row in records:
        try:
            if float(row["source_ts_ms"]) > now_ms + 1000.0:
                future_sources.append(row["source_ts_ms"] - now_ms)
        except (TypeError, ValueError):
            pass
        try:
            if float(row["api_age_ms"]) > 1000.0:
                stale_api.append(row["api_age_ms"])
        except (TypeError, ValueError):
            stale_api.append(row["api_age_ms"])

    latencies = [row["api_elapsed_ms"] for row in records if row.get("api_elapsed_ms") is not None]
    return {
        "port": port,
        "username": username,
        "role": role,
        "state_path": str(state_path),
        "samples_requested": samples,
        "samples_ok": len(records),
        "api_errors": len([e for e in errors if e["kind"] == "positions_api"]),
        "state_errors": len([e for e in errors if e["kind"] == "state_read"]),
        "seq_regressions": seq_regressions,
        "same_seq_different_fingerprint": same_seq_different_fp,
        "boot_changes": boot_changes,
        "future_source_over_1s_count": len(future_sources),
        "max_future_source_ms": round(max(future_sources), 3) if future_sources else 0.0,
        "stale_positions_over_1000ms_count": len(stale_api),
        "file_mtime_gap_ms": {
            "p50": round(statistics.median(mtime_gaps), 3) if mtime_gaps else None,
            "p95": round(sorted(mtime_gaps)[max(0, int(len(mtime_gaps) * 0.95) - 1)], 3) if mtime_gaps else None,
            "max": round(max(mtime_gaps), 3) if mtime_gaps else None,
        },
        "seq_delta": {
            "min": min(seq_deltas) if seq_deltas else None,
            "max": max(seq_deltas) if seq_deltas else None,
            "zero_count": sum(1 for value in seq_deltas if value == 0),
        },
        "api_latency_ms": {
            "p50": round(statistics.median(latencies), 3) if latencies else None,
            "p95": round(sorted(latencies)[max(0, int(len(latencies) * 0.95) - 1)], 3) if latencies else None,
            "max": round(max(latencies), 3) if latencies else None,
        },
        "last": records[-1] if records else None,
        "errors": errors[-20:],
    }


def ledger_audit(path_text: str):
    path = Path(path_text)
    result = {"path": str(path), "exists": path.exists()}
    if not path.exists():
        return result
    uri = f"file:{path.as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        result["tables"] = tables
        if "order_requests" in tables:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(order_requests)")]
            result["columns"] = columns
            rows = conn.execute(
                "SELECT request_id,state,op,created_at,updated_at,result FROM order_requests "
                "ORDER BY updated_at DESC LIMIT 100"
            ).fetchall()
            result["rows"] = []
            for request_id, state, op, created, updated, raw in rows:
                item = {"request_id": request_id, "state": state, "op": op, "created_at": created, "updated_at": updated}
                if raw:
                    try:
                        decoded = json.loads(raw)
                        item["result_keys"] = sorted(decoded) if isinstance(decoded, dict) else type(decoded).__name__
                        trace = decoded.get("trace") if isinstance(decoded, dict) else None
                        if isinstance(trace, dict):
                            item["trace"] = {k: trace.get(k) for k in ("command_to_dispatch_ms", "broker_call_ms", "position_snapshot_boot", "position_snapshot_seq") if k in trace}
                    except Exception:
                        item["result_parse"] = "invalid"
                result["rows"].append(item)
            result["state_counts"] = {
                state: count for state, count in conn.execute("SELECT state,count(*) FROM order_requests GROUP BY state")
            }
        conn.close()
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    return result


def main():
    key_path = Path(r"D:\QHCELL\cell.env")
    key = ""
    for line in key_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("API_KEY="):
            key = line.split("=", 1)[1].strip()
            break
    if not key:
        raise SystemExit("API_KEY missing")
    output = {
        "audit": "mt4-fingerprint",
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "read_only": True,
        "ports": [audit_port(port, key) for port in PORTS],
        "ledgers": [ledger_audit(path) for path in LEDGERS.values()],
    }
    print(json.dumps(output, ensure_ascii=False, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
