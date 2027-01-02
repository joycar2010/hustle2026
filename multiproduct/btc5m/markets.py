"""Discover and validate currently tradable Polymarket crypto up/down markets.

Gamma is used for event timing, token mapping and fee metadata.  The CLOB
market endpoint is the authoritative source for order-book state, tick size and
minimum order size.  A Gamma event can remain active while its CLOB is already
closed, so callers must pass ``clob_host`` before submitting or simulating an
entry.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Optional

import requests

WINDOW_SEC = 300
log = logging.getLogger("btc5m.markets")


@dataclass(frozen=True)
class LiveMarket:
    condition_id: str
    market_slug: str
    title: str
    up_token: str
    down_token: str
    start_ts: float
    end_ts: float
    tick_size: float
    min_size: float
    neg_risk: bool
    enable_order_book: bool
    # Gamma state is retained for diagnostics and time-window validation.
    active: bool = True
    closed: bool = False
    accepting_orders: bool = True
    trading_eligible: bool = True
    fee_rate: Optional[float] = None
    fee_type: str = ""
    resolution_source: str = ""
    twap_enabled: bool = False
    twap_lookback_sec: int = 0
    # CLOB state and dynamic execution constraints.
    clob_active: Optional[bool] = None
    clob_closed: Optional[bool] = None
    clob_accepting_orders: Optional[bool] = None
    clob_enable_order_book: Optional[bool] = None
    clob_tick_size: Optional[float] = None
    clob_min_size: Optional[float] = None
    clob_checked_at: float = 0.0
    clob_status_reason: str = ""
    # Protocol V2 markets use positionIds and must be signed for Exchange V3.
    # Keep clobTokenIds for order-book and price lookups.
    market_version: str = "v1"
    up_position_id: str = ""
    down_position_id: str = ""

    def t_remaining(self, now: Optional[float] = None) -> float:
        return self.end_ts - (now if now is not None else time.time())

    def t_elapsed(self, now: Optional[float] = None) -> float:
        return (now if now is not None else time.time()) - self.start_ts

    @property
    def clob_ready(self) -> bool:
        return (
            self.clob_active is True
            and self.clob_closed is False
            and self.clob_accepting_orders is True
            and self.clob_enable_order_book is True
        )


def window_start_ts(now: Optional[float] = None, window_sec: int = WINDOW_SEC) -> int:
    ts = int(now if now is not None else time.time())
    w = int(window_sec) if window_sec and window_sec > 0 else WINDOW_SEC
    return ts - (ts % w)


def _iso_to_unix(value: str) -> float:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value).timestamp()


def _as_bool(value: object, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _parse_market(event: dict, market: dict) -> Optional[LiveMarket]:
    raw_tokens = market.get("clobTokenIds")
    if not raw_tokens:
        return None
    try:
        tokens = json.loads(raw_tokens) if isinstance(raw_tokens, str) else raw_tokens
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(tokens, list) or len(tokens) != 2:
        return None
    raw_positions = market.get("positionIds")
    try:
        positions = json.loads(raw_positions) if isinstance(raw_positions, str) else raw_positions
    except (TypeError, ValueError, json.JSONDecodeError):
        positions = []
    if not isinstance(positions, list) or len(positions) != 2:
        positions = []
    market_version = str(market.get("version") or event.get("version") or "v1").strip().lower()
    if market_version not in {"v1", "v2"}:
        market_version = "v1"

    start_iso = market.get("eventStartTime") or event.get("eventStartTime") or event.get("startTime")
    end_iso = market.get("endDate") or market.get("endDateIso") or event.get("endDate")
    if not start_iso or not end_iso:
        return None
    try:
        start_ts = _iso_to_unix(str(start_iso))
        end_ts = _iso_to_unix(str(end_iso))
    except (TypeError, ValueError, OverflowError):
        return None
    if end_ts <= start_ts:
        return None

    fee_schedule = market.get("feeSchedule") or {}
    try:
        fee_rate = float(fee_schedule.get("rate")) if fee_schedule.get("rate") is not None else None
    except (TypeError, ValueError):
        fee_rate = None
    return LiveMarket(
        condition_id=str(market["conditionId"]),
        market_slug=str(market.get("slug") or event.get("slug") or ""),
        title=str(event.get("title") or market.get("question") or ""),
        up_token=str(tokens[0]),
        down_token=str(tokens[1]),
        start_ts=start_ts,
        end_ts=end_ts,
        tick_size=float(market.get("orderPriceMinTickSize") or 0.01),
        min_size=float(market.get("orderMinSize") or 5),
        neg_risk=_as_bool(market.get("negRisk"), False),
        enable_order_book=_as_bool(market.get("enableOrderBook"), True),
        active=_as_bool(market.get("active"), _as_bool(event.get("active"), True)),
        closed=_as_bool(market.get("closed"), _as_bool(event.get("closed"), False)),
        accepting_orders=_as_bool(market.get("acceptingOrders"), True),
        trading_eligible=_as_bool(market.get("tradingEligible"), True),
        fee_rate=fee_rate,
        fee_type=str(market.get("feeType") or ""),
        resolution_source=str(market.get("resolutionSource") or event.get("resolutionSource") or ""),
        twap_enabled=_as_bool((market.get("cryptoMarketConfig") or {}).get("twapEnabled"), False),
        twap_lookback_sec=int((market.get("cryptoMarketConfig") or {}).get("twapLookbackSeconds") or 0),
        market_version=market_version,
        up_position_id=str(positions[0]) if positions else "",
        down_position_id=str(positions[1]) if positions else "",
    )


def _attach_clob_metadata(market: LiveMarket, clob_host: str) -> Optional[LiveMarket]:
    """Overlay dynamic CLOB state without using its unreliable end date."""
    try:
        response = requests.get(
            f"{clob_host.rstrip('/')}/markets/{market.condition_id}",
            timeout=(2, 5),
        )
        response.raise_for_status()
        raw = response.json()
    except (requests.RequestException, ValueError) as exc:
        log.debug("CLOB market lookup failed for %s: %s", market.market_slug, exc)
        return None

    # The endpoint uses snake_case.  Never use its end_date_iso for timing.
    active = _as_bool(raw.get("active"), False)
    closed = _as_bool(raw.get("closed"), True)
    accepting = _as_bool(raw.get("accepting_orders"), False)
    enabled = _as_bool(raw.get("enable_order_book"), False)
    trading_eligible = _as_bool(raw.get("trading_eligible"), True)
    try:
        tick = float(raw.get("minimum_tick_size"))
    except (TypeError, ValueError):
        tick = market.tick_size
    try:
        minimum = float(raw.get("minimum_order_size"))
    except (TypeError, ValueError):
        minimum = market.min_size
    reason = ""
    if not active:
        reason = "clob_inactive"
    elif closed:
        reason = "clob_closed"
    elif not accepting:
        reason = "clob_not_accepting_orders"
    elif not enabled:
        reason = "clob_order_book_disabled"
    elif not trading_eligible:
        reason = "clob_trading_ineligible"
    return replace(
        market,
        tick_size=tick if tick > 0 else market.tick_size,
        min_size=minimum if minimum > 0 else market.min_size,
        clob_active=active,
        clob_closed=closed,
        clob_accepting_orders=accepting,
        clob_enable_order_book=enabled,
        clob_tick_size=tick if tick > 0 else market.tick_size,
        clob_min_size=minimum if minimum > 0 else market.min_size,
        clob_checked_at=time.time(),
        clob_status_reason=reason,
        trading_eligible=market.trading_eligible and trading_eligible,
    )


def _usable(market: Optional[LiveMarket], now: float, *, require_clob: bool) -> bool:
    if market is None:
        return False
    if not (market.start_ts <= now < market.end_ts):
        return False
    if not market.active or market.closed or not market.accepting_orders:
        return False
    if not market.trading_eligible or not market.enable_order_book:
        return False
    if require_clob and not market.clob_ready:
        return False
    return True


def fetch_market_by_slug(
    gamma_host: str,
    slug: str,
    *,
    clob_host: Optional[str] = None,
    require_clob: bool = False,
) -> Optional[LiveMarket]:
    url = f"{gamma_host.rstrip('/')}/events/slug/{slug}"
    try:
        response = requests.get(url, timeout=(2, 5))
        if response.status_code == 404:
            return None
        response.raise_for_status()
        event = response.json()
    except (requests.RequestException, ValueError):
        return None
    markets = event.get("markets") or []
    if not markets:
        return None
    parsed = None
    for raw in markets:
        parsed = _parse_market(event, raw)
        if parsed is not None:
            break
    if parsed is None:
        return None
    if clob_host:
        parsed = _attach_clob_metadata(parsed, clob_host)
        if parsed is None:
            return None
    if require_clob and not _usable(parsed, time.time(), require_clob=True):
        return None
    return parsed


def fetch_live_market(
    gamma_host: str,
    series_slug: str = "btc-up-or-down-5m",
    *,
    window_sec: int = WINDOW_SEC,
    slug_prefix: str = "btc-updown-5m",
    clob_host: Optional[str] = None,
) -> Optional[LiveMarket]:
    """Return the currently open market whose Gamma and CLOB states agree."""
    now = time.time()
    w = int(window_sec) if window_sec and window_sec > 0 else WINDOW_SEC
    prefix = slug_prefix or "btc-updown-5m"
    if prefix:
        for offset in (0, -w, w):
            start = window_start_ts(now + offset, window_sec=w)
            slug = f"{prefix}-{start}"
            market = fetch_market_by_slug(
                gamma_host, slug, clob_host=clob_host, require_clob=bool(clob_host)
            )
            if _usable(market, now, require_clob=bool(clob_host)):
                return market

    # Fallback is useful during a boundary race, but still filters by the
    # nested market's real event window and both Gamma/CLOB statuses.
    try:
        response = requests.get(
            f"{gamma_host.rstrip('/')}/events",
            params={
                "series_slug": series_slug,
                "closed": "false",
                "limit": 100,
                "order": "startTime",
                "ascending": "false",
            },
            timeout=(2, 8),
        )
        response.raise_for_status()
        events = response.json()
    except (requests.RequestException, ValueError):
        return None
    candidates: list[LiveMarket] = []
    for event in events:
        for raw in event.get("markets") or []:
            parsed = _parse_market(event, raw)
            if parsed is None:
                continue
            if clob_host:
                parsed = _attach_clob_metadata(parsed, clob_host)
            if _usable(parsed, now, require_clob=bool(clob_host)):
                candidates.append(parsed)
    if not candidates:
        return None
    candidates.sort(key=lambda m: m.start_ts, reverse=True)
    return candidates[0]


def next_window_eta(now: Optional[float] = None, window_sec: int = WINDOW_SEC) -> float:
    ts = now if now is not None else time.time()
    w = int(window_sec) if window_sec and window_sec > 0 else WINDOW_SEC
    return w - (ts % w)


def fmt_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M:%S")