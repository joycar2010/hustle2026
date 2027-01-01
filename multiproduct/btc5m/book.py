"""CLOB order-book reader with freshness and depth metadata."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional
import time

import requests


@dataclass(frozen=True)
class TopOfBook:
    # The first four fields preserve the historical positional constructor API.
    best_bid: Optional[float]
    bid_size: float
    best_ask: Optional[float]
    ask_size: float
    timestamp_ms: Optional[int] = None
    fetched_at: float = 0.0
    market: str = ""
    asset_id: str = ""
    tick_size: Optional[float] = None
    min_order_size: Optional[float] = None
    total_bid_depth: float = 0.0
    total_ask_depth: float = 0.0
    bid_levels: int = 0
    ask_levels: int = 0

    @property
    def mid(self) -> Optional[float]:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / 2.0

    @property
    def spread(self) -> Optional[float]:
        if self.best_bid is None or self.best_ask is None:
            return None
        return max(self.best_ask - self.best_bid, 0.0)

    @property
    def age_sec(self) -> float:
        now = time.time()
        if self.timestamp_ms is not None:
            return now - (self.timestamp_ms / 1000.0)
        if self.fetched_at:
            return now - self.fetched_at
        return float("inf")

    @property
    def two_sided(self) -> bool:
        return bool(
            self.best_bid is not None
            and self.best_ask is not None
            and self.bid_size > 0
            and self.ask_size > 0
        )


def _levels(raw: list[dict], *, reverse: bool) -> list[tuple[float, float]]:
    parsed: list[tuple[float, float]] = []
    for row in raw:
        try:
            price = float(row["price"])
            size = float(row["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if price > 0 and size > 0:
            parsed.append((price, size))
    parsed.sort(key=lambda x: x[0], reverse=reverse)
    return parsed


def _best(levels: list[tuple[float, float]]) -> tuple[Optional[float], float]:
    if not levels:
        return None, 0.0
    return levels[0][0], levels[0][1]


def _timestamp_ms(value: object) -> Optional[int]:
    try:
        raw = int(float(value))
    except (TypeError, ValueError):
        return None
    if raw <= 0:
        return None
    # CLOB currently returns milliseconds.  Accept seconds for compatibility.
    return raw * 1000 if raw < 100_000_000_000 else raw


def fetch_book(
    clob_host: str,
    token_id: str,
    *,
    expected_market: Optional[str] = None,
    expected_asset_id: Optional[str] = None,
    depth_levels: int = 10,
) -> TopOfBook:
    """Read a CLOB book and retain enough data for execution admission checks."""
    last_error: Optional[Exception] = None
    data: dict = {}
    fetched_at = time.time()
    for attempt in range(3):
        try:
            response = requests.get(
                f"{clob_host.rstrip('/')}/book",
                params={"token_id": token_id},
                timeout=(2, 5),
            )
            response.raise_for_status()
            data = response.json()
            fetched_at = time.time()
            break
        except (requests.RequestException, ValueError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(0.15 * (attempt + 1))
    else:
        assert last_error is not None
        raise last_error

    bids = _levels(data.get("bids") or [], reverse=True)
    asks = _levels(data.get("asks") or [], reverse=False)
    best_bid, bid_size = _best(bids)
    best_ask, ask_size = _best(asks)
    n = max(int(depth_levels or 10), 1)
    timestamp_ms = _timestamp_ms(data.get("timestamp"))
    return TopOfBook(
        best_bid=best_bid,
        bid_size=bid_size,
        best_ask=best_ask,
        ask_size=ask_size,
        timestamp_ms=timestamp_ms,
        fetched_at=fetched_at,
        market=str(data.get("market") or ""),
        asset_id=str(data.get("asset_id") or ""),
        tick_size=float(data["tick_size"]) if data.get("tick_size") is not None else None,
        min_order_size=float(data["min_order_size"]) if data.get("min_order_size") is not None else None,
        total_bid_depth=sum(size for _, size in bids[:n]),
        total_ask_depth=sum(size for _, size in asks[:n]),
        bid_levels=len(bids),
        ask_levels=len(asks),
    )


def book_rejection_reason(
    book: TopOfBook,
    *,
    expected_market: Optional[str] = None,
    expected_asset_id: Optional[str] = None,
    target_size: float = 5.0,
    max_age_sec: float = 3.0,
    depth_multiple: float = 2.0,
    max_spread_ticks: Optional[float] = None,
    tick_size: Optional[float] = None,
) -> Optional[str]:
    """Return a stable, dashboard-friendly reason when a book is unsafe."""
    if expected_market and book.market and book.market != expected_market:
        return "book_market_mismatch"
    if expected_asset_id and book.asset_id and book.asset_id != expected_asset_id:
        return "book_asset_mismatch"
    if book.age_sec < -2.0:
        return "book_timestamp_in_future"
    if book.age_sec > max_age_sec:
        return f"book_stale age={book.age_sec:.2f}s"
    if not book.two_sided:
        return "book_missing_bid_or_ask"
    target = max(float(target_size), float(book.min_order_size or 0.0), 5.0)
    if book.total_ask_depth + 1e-9 < target * max(float(depth_multiple), 1.0):
        return f"book_ask_depth<{target * max(float(depth_multiple), 1.0):.0f}"
    if book.total_bid_depth + 1e-9 < target * max(float(depth_multiple), 1.0):
        return f"book_bid_depth<{target * max(float(depth_multiple), 1.0):.0f}"
    if max_spread_ticks is not None and book.spread is not None:
        tick = float(tick_size or book.tick_size or 0.01)
        if tick > 0 and book.spread > tick * float(max_spread_ticks) + 1e-9:
            return f"book_spread>{max_spread_ticks:g}ticks"
    return None