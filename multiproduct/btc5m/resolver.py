"""Resolve closed BTC 5m markets for PnL booking."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Optional

import requests

try:  # installed worker uses the historical ``btc5m`` package name
    from btc5m.markets import LiveMarket
except ModuleNotFoundError:  # source-tree tests import ``multiproduct.btc5m``
    from .markets import LiveMarket


@dataclass(frozen=True)
class GammaResolution:
    """Authoritative Gamma resolution with an audit timestamp.

    ``resolved_at`` is populated only when Gamma supplies a resolution/close
    timestamp.  A missing timestamp is valid for older Gamma payloads, while
    ``fetched_at`` always records when the response was observed locally.
    The engine can therefore distinguish an official result from a price
    fallback and apply its freshness policy before booking PnL.
    """

    winner: str
    source: str
    fetched_at: float
    resolved_at: Optional[float] = None
    status: str = "resolved"

    @property
    def age_seconds(self) -> Optional[float]:
        if self.resolved_at is None:
            return None
        return max(0.0, self.fetched_at - self.resolved_at)

    def fresh_for_market(self, market: LiveMarket, *, clock_skew_sec: float = 5.0) -> bool:
        """Return whether the result was fetched after the market ended.

        Gamma responses observed before the scheduled end are held in pending
        state even if they already carry a provisional outcome.  The small
        skew allowance handles clock drift between the worker and Gamma.
        """
        return self.fetched_at + max(0.0, float(clock_skew_sec)) >= float(market.end_ts)


def _timestamp(value: Any) -> Optional[float]:
    """Parse common Gamma timestamp representations without raising."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value).strip()
        if text.replace(".", "", 1).isdigit():
            return float(text)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        from datetime import datetime

        return datetime.fromisoformat(text).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def gamma_resolution(
    gamma_host: str,
    market: LiveMarket,
    *,
    timeout: float = 5.0,
    now: Optional[float] = None,
) -> Optional[GammaResolution]:
    """Fetch a final Gamma winner and its freshness metadata.

    The function returns ``None`` while Gamma is still open, unresolved, or
    missing a valid binary winner.  It never infers a winner from spot prices.
    ``now`` is injectable for deterministic tests.
    """
    fetched_at = float(time.time() if now is None else now)
    r = requests.get(f"{gamma_host}/events/slug/{market.market_slug}", timeout=timeout)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    event = r.json()
    markets = event.get("markets") or []
    if not markets:
        return None
    m = next(
        (item for item in markets if str(item.get("conditionId") or "").lower() == market.condition_id.lower()),
        None,
    )
    if m is None or not bool(m.get("closed")):
        return None

    status = str(m.get("umaResolutionStatus") or "").strip().lower()
    if status and status not in {"resolved", "finalized"}:
        return None

    winner: Optional[str] = None
    raw_prices = m.get("outcomePrices")
    outcomes = m.get("outcomes")
    if raw_prices and outcomes:
        try:
            prices = json.loads(raw_prices) if isinstance(raw_prices, str) else raw_prices
            names = json.loads(outcomes) if isinstance(outcomes, str) else outcomes
            if len(prices) == len(names) == 2:
                nums = [float(price) for price in prices]
                if nums and min(nums) <= 1e-6 and max(nums) >= 1.0 - 1e-6:
                    candidate = str(names[nums.index(max(nums))]).strip().upper()
                    if candidate in {"UP", "DOWN"}:
                        winner = candidate
        except (TypeError, ValueError, json.JSONDecodeError):
            winner = None

    if winner is None:
        for key in ("winner", "resolvedOutcome", "resolution"):
            candidate = str(m.get(key) or "").strip().upper()
            if candidate in {"UP", "DOWN"}:
                winner = candidate
                break
    if winner is None:
        return None

    resolved_at = None
    for key in (
        "resolutionTimestamp",
        "resolvedAt",
        "resolutionTime",
        "closedTime",
        "endDate",
    ):
        resolved_at = _timestamp(m.get(key) or event.get(key))
        if resolved_at is not None:
            break
    return GammaResolution(
        winner=winner,
        source="official_gamma",
        fetched_at=fetched_at,
        resolved_at=resolved_at,
        status=status or "resolved",
    )


def gamma_winner_side(gamma_host: str, market: LiveMarket) -> Optional[str]:
    """Return UP/DOWN when Gamma marks the market closed with a winner."""
    result = gamma_resolution(gamma_host, market)
    return result.winner if result else None


def paper_pnl(side: str, size: float, entry_price: float, winner: str) -> float:
    """Binary payout: winner shares redeem at $1, loser at $0."""
    if side.upper() == winner.upper():
        return size * (1.0 - entry_price)
    return -size * entry_price
