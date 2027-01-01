#!/usr/bin/env python3
"""Atomic Paper/Live coordinator for the six-product deployment.

This is the only path used by the dashboard Live switch. It validates the
wallet gates first, stops Paper workers as a group, and starts only products
whose ``live_enabled`` intent is true. Any failure rolls the previous mode back.
"""
from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".env"
CONFIG_PATH = ROOT / "multiproduct" / "config.json"
LOCK_PATH = ROOT / "run" / "multiproduct-mode.lock"
PRODUCT_IDS = ("btc5m_a_v2", "eth5m", "btc15m_le", "sol5m", "xrp5m", "bnb5m")
PAPER_UNITS = (
    # Six primary product workers.
    "polyhustle-product-btc5m-a.service",
    "polyhustle-product-eth5m.service",
    "polyhustle-product-btc15m-le.service",
    "polyhustle-product-sol5m.service",
    "polyhustle-product-xrp5m.service",
    "polyhustle-product-bnb5m.service",
    # Shadow workers must stop during Live so they cannot consume the same
    # market feed or write mixed-mode dashboard state.
    "polyhustle-shadow-btc15m-le.service",
    "polyhustle-shadow-sol5m.service",
    "polyhustle-shadow-xrp5m.service",
    "polyhustle-shadow-bnb5m.service",
)

def truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}

def run(args: list[str], *, check: bool = False, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=ROOT, text=True, capture_output=True, timeout=timeout, check=check)

def active(unit: str) -> bool:
    result = run(["systemctl", "is-active", unit], timeout=5)
    return (result.stdout or "").strip() == "active"

def wait_state(units: Iterable[str], expected: bool, timeout: float = 30.0) -> bool:
    units = tuple(units)
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if all(active(u) == expected for u in units):
            return True
        time.sleep(0.5)
    return all(active(u) == expected for u in units)

def read_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if not ENV_PATH.exists():
        return out
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip('"').strip("'")
    return out

def write_env(values: dict[str, str]) -> None:
    original = ENV_PATH.read_text(encoding="utf-8") if ENV_PATH.exists() else ""
    seen: set[str] = set()
    lines: list[str] = []
    for raw in original.splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in values:
                lines.append(f"{key}={values[key]}")
                seen.add(key)
                continue
        lines.append(raw)
    for key, value in values.items():
        if key not in seen:
            lines.append(f"{key}={value}")
    tmp = ENV_PATH.with_suffix(".env.tmp")
    tmp.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    os.replace(tmp, ENV_PATH)
    try:
        os.chmod(ENV_PATH, 0o600)
    except OSError:
        pass

def config_targets() -> list[str]:
    raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    products = raw.get("products", raw) if isinstance(raw, dict) else {}
    return [p for p in PRODUCT_IDS if isinstance(products.get(p), dict) and products[p].get("live_enabled") is True]

def unit_for(product: str) -> str:
    return f"polyhustle-live@{product}.service"

def emit(ok: bool, **extra: object) -> int:
    print(json.dumps({"ok": ok, **extra}, ensure_ascii=False, sort_keys=True))
    return 0 if ok else 1

def preflight(overrides: dict[str, str] | None = None) -> tuple[bool, dict]:
    # systemd keeps the dashboard's original EnvironmentFile values in its
    # process environment. The mode switch writes new flags to .env, so pass
    # those values explicitly to the preflight subprocess and avoid stale
    # PAPER_ONLY=true masking the requested Live transition.
    child_env = os.environ.copy()
    if overrides:
        child_env.update({str(k): str(v) for k, v in overrides.items()})
    result = subprocess.run(
        [str(ROOT / ".venv" / "bin" / "python"), "scripts/live_executor_preflight.py"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=90,
        env=child_env,
    )
    try:
        report = json.loads((result.stdout or "").strip().splitlines()[-1])
    except Exception:
        report = {"ok": False, "missing": ["live_executor_preflight"], "diagnostic": (result.stdout + result.stderr)[-1500:]}
    return bool(result.returncode == 0 and report.get("ok")), report

def stop_units(units: Iterable[str]) -> None:
    for unit in units:
        # Stop unconditionally so activating/auto-restart units are also
        # caught by the mode lock.
        run(["sudo", "-n", "systemctl", "stop", unit], timeout=30)

def start_units(units: Iterable[str]) -> None:
    for unit in units:
        run(["sudo", "-n", "systemctl", "start", unit], check=True, timeout=90)


def enable_units(units: Iterable[str], enabled: bool) -> None:
    action = "enable" if enabled else "disable"
    for unit in units:
        run(["sudo", "-n", "systemctl", action, unit], timeout=30)

def start_mode() -> int:
    targets = config_targets()
    if not targets:
        return emit(False, code="NO_LIVE_PRODUCTS", message="没有开启 LIVE 的产品")
    if any(p not in PRODUCT_IDS for p in targets):
        return emit(False, code="UNSUPPORTED_LIVE_PRODUCT", products=targets)
    old_env = read_env()
    old_paper = [u for u in PAPER_UNITS if active(u)]
    live_units = [unit_for(p) for p in targets]
    # The launcher accepts a bounded list, so both target products share the
    # same explicit canary policy while retaining per-product capital guards.
    new_env = {
        "PAPER_ONLY": "false",
        "LIVE_TRADING_ENABLED": "true",
        "LIVE_EXECUTION_ENABLED": "true",
        "MODE": "live",
        "BOT_MODE": "live",
        "BTC_LIVE_ENABLED": "true" if "btc5m_a_v2" in targets else "false",
        "ETH_TRADING_ENABLED": "true" if "eth5m" in targets else "false",
        "LIVE_CANARY_PRODUCTS": ",".join(targets),
        "LIVE_CANARY_MAX_NOTIONAL_USD": "15",
        "LIVE_CANARY_MAX_SHARES": "5",
        "LIVE_CANARY_MAX_ORDERS": "1",
    }
    write_env(new_env)
    ready, report = preflight(new_env)
    if not ready:
        write_env({k: old_env.get(k, "") for k in new_env})
        return emit(False, code="LIVE_PREFLIGHT_FAILED", message="实盘门禁未通过，Paper 保持运行", missing=report.get("missing", []), checks=report.get("checks", {}), warnings=report.get("warnings", []), geoblock=report.get("geoblock"), paper_workers_unchanged=True)
    try:
        stop_units(PAPER_UNITS)
        if not wait_state(PAPER_UNITS, False, 30):
            raise RuntimeError("Paper worker 停止超时")
        enable_units(PAPER_UNITS, False)
        enable_units(live_units, True)
        start_units(live_units)
        if not wait_state(live_units, True, 20):
            raise RuntimeError("Live worker 启动失败")
        (ROOT / "bot.mode").write_text("live\n", encoding="utf-8")
        return emit(True, mode="live", products=targets, paper_units_stopped=True, live_units=live_units, preflight=report)
    except Exception as exc:
        stop_units(live_units)
        wait_state(live_units, False, 20)
        write_env({k: old_env.get(k, "") for k in new_env})
        if old_paper:
            enable_units(old_paper, True)
            start_units(old_paper)
            wait_state(old_paper, True, 30)
        (ROOT / "bot.mode").write_text("paper\n", encoding="utf-8")
        return emit(False, code="LIVE_START_ROLLED_BACK", message=str(exc), paper_workers_restored=bool(old_paper), live_units_stopped=live_units)

def stop_mode() -> int:
    old_live = [f"polyhustle-live@{p}.service" for p in PRODUCT_IDS if active(f"polyhustle-live@{p}.service")]
    stop_units([unit_for(p) for p in PRODUCT_IDS])
    wait_state(old_live, False, 30)
    enable_units([unit_for(p) for p in PRODUCT_IDS], False)
    env = read_env()
    write_env({"PAPER_ONLY": "true", "LIVE_TRADING_ENABLED": "false", "LIVE_EXECUTION_ENABLED": "false", "MODE": "paper", "BOT_MODE": "paper", "BTC_LIVE_ENABLED": "false", "ETH_TRADING_ENABLED": "false"})
    paper_targets = list(PAPER_UNITS)
    enable_units(paper_targets, True)
    start_units(paper_targets)
    wait_state(paper_targets, True, 30)
    (ROOT / "bot.mode").write_text("paper\n", encoding="utf-8")
    return emit(True, mode="paper", live_units_stopped=old_live, paper_workers_started=paper_targets)

def status() -> int:
    return emit(True, mode="live" if any(active(unit_for(p)) for p in PRODUCT_IDS) else "paper", live_products=[p for p in PRODUCT_IDS if active(unit_for(p))], paper_products=[u for u in PAPER_UNITS if active(u)])

def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_PATH.open("w", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        if action == "start": return start_mode()
        if action == "stop": return stop_mode()
        return status()

if __name__ == "__main__":
    raise SystemExit(main())

