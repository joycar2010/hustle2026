#!/usr/bin/env python3
"""Read-only live execution preflight.

Prints JSON with booleans and missing settings. It never starts workers,
submits CLOB orders, signs a transaction, or calls Relayer. Secret values are
never printed.
"""
from __future__ import annotations

import json
import requests
import os
import sys
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
# These jurisdictions are close-only on Polymarket's frontend while the
# official documentation states that the CLOB API itself is not restricted.
# Keep the classification explicit so a frontend geoblock is not mistaken for
# an API order ban. Unknown blocked jurisdictions remain fail-closed.
# A live CLOB POST from this deployment returned HTTP 403 for JP. Treat the
# endpoint result as authoritative and keep all `blocked=true` responses
# fail-closed until a separate, verified API capability is available.
API_ALLOWED_FRONTEND_RESTRICTED = set()
sys.path.insert(0, str(ROOT))
from bot.live_executor import RelayerRedeemer, preflight  # noqa: E402
from bot.config import load  # noqa: E402


def official_geoblock() -> dict:
    try:
        response = requests.get("https://polymarket.com/api/geoblock", timeout=8)
        payload = response.json() if response.ok else {}
        return {"reachable": bool(response.ok), "blocked": bool(payload.get("blocked")),
                "country": payload.get("country"), "region": payload.get("region"),
                "ip": payload.get("ip")}
    except Exception as exc:
        return {"reachable": False, "blocked": None, "error": str(exc)[:160]}


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, OSError):
        pass
    env = {str(k): str(v or "") for k, v in dotenv_values(ROOT / ".env").items()}
    env.update({k: v for k, v in os.environ.items()})
    report = preflight(load(), env=env).as_dict()
    report["redeem"] = RelayerRedeemer(env=env).preflight()
    report["geoblock"] = official_geoblock()
    geo = report["geoblock"]
    country = str(geo.get("country") or "").upper()
    frontend_only = bool(geo.get("blocked") is True and country in API_ALLOWED_FRONTEND_RESTRICTED)
    api_restricted = bool(geo.get("blocked") is True and not frontend_only)
    geo["frontend_restricted"] = frontend_only
    geo["api_restricted"] = api_restricted
    if api_restricted:
        report.setdefault("checks", {})["polymarket_geoblock"] = False
        report.setdefault("missing", []).append("Polymarket CLOB API permits this IP")
        report["ok"] = False
    elif geo.get("reachable") is True:
        report.setdefault("checks", {})["polymarket_geoblock"] = True
        if frontend_only:
            report.setdefault("warnings", []).append(
                f"Polymarket frontend is close-only in {country}; official CLOB API is not restricted"
            )
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
