"""Explicit, isolated Paper A/B profiles.

The profiles are environment overlays rather than a second strategy engine.
That keeps both ledgers on the same market feed, settlement resolver and fee
accounting while making every difference auditable.  They are only applied by
``scripts/run_paper_profile.py``; production/live starts with no
``PAPER_PROFILE`` and therefore receives no overlay.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True)
class PaperProfile:
    name: str
    description: str
    env: Mapping[str, str]


PROFILES: dict[str, PaperProfile] = {
    "A": PaperProfile(
        name="A",
        description="费后净优势 + 动量衰减过滤的 late-edge 基线",
        env={
            "PAPER_PROFILE": "A",
            "PAPER_NET_EDGE_GATE_ALL_ENTRIES": "true",
            "PAPER_QUEUE_FACTOR": "1.0",
            "PAPER_INVENTORY_CAP_SHARES": "0",
            "LATE_EDGE_ENTRY_ENABLED": "true",
            "LATE_EDGE_ENTRY_WINDOW_SEC": "60",
            "LATE_EDGE_ENTRY_MIN_T_REMAINING_SEC": "10",
            "LATE_EDGE_ENTRY_MIN_PRICE": "0.84",
            "LATE_EDGE_ENTRY_MAX_PRICE": "0.90",
            "LATE_EDGE_ENTRY_CONFIRM_CHECKS": "3",
            "MIN_NET_EDGE": "0.04",
            "ENTRY_MOMENTUM_FILTER_ENABLED": "true",
            "ENTRY_MOMENTUM_MIN_PRICE": "0.80",
            "ENTRY_MOMENTUM_MAX_PRICE": "0.93",
            "ENTRY_MOMENTUM_MAX_ASK_MOVE": "0.03",
        },
    ),
    "B": PaperProfile(
        name="B",
        description="费后净优势 + 排队成交折扣 + 单市场库存上限",
        env={
            "PAPER_PROFILE": "B",
            "PAPER_NET_EDGE_GATE_ALL_ENTRIES": "true",
            "PAPER_QUEUE_FACTOR": "0.25",
            "PAPER_INVENTORY_CAP_SHARES": "20",
            "LATE_EDGE_ENTRY_ENABLED": "true",
            "LATE_EDGE_ENTRY_WINDOW_SEC": "60",
            "LATE_EDGE_ENTRY_MIN_T_REMAINING_SEC": "10",
            "LATE_EDGE_ENTRY_MIN_PRICE": "0.84",
            "LATE_EDGE_ENTRY_MAX_PRICE": "0.90",
            "LATE_EDGE_ENTRY_CONFIRM_CHECKS": "3",
            "MIN_NET_EDGE": "0.04",
            "ENTRY_MOMENTUM_FILTER_ENABLED": "true",
            "ENTRY_MOMENTUM_MIN_PRICE": "0.80",
            "ENTRY_MOMENTUM_MAX_PRICE": "0.93",
            "ENTRY_MOMENTUM_MAX_ASK_MOVE": "0.03",
        },
    ),
}


def get_profile(name: str) -> PaperProfile:
    key = str(name or "").strip().upper()
    try:
        return PROFILES[key]
    except KeyError as exc:
        raise ValueError(f"unknown Paper profile {name!r}; choose A or B") from exc


def profile_env(name: str, db_path: Path) -> dict[str, str]:
    """Return a safe subprocess environment overlay for one profile."""
    profile = get_profile(name)
    values = dict(profile.env)
    values.update(
        {
            "TRADES_DB_PATH": str(db_path),
            # A Paper profile must never inherit a live permission from a
            # copied .env file.  The live launcher has its own explicit gate.
            "BTC_LIVE_ENABLED": "false",
            "ETH_TRADING_ENABLED": "false",
            "WEATHER_LIVE_TRADING_ENABLED": "false",
        }
    )
    return values

