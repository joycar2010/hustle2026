"""Shadow-only reconciliation of MT5 deal prices.

This module is deliberately kept outside the order path.  It only reads the
MT5 history/deals endpoint and writes an auditable observation to the
execution ledger.  No Binance client, rate-limit gate, order, or cancellation
method is imported here.

The runtime does not create the table automatically.  ``RECONCILIATION_DDL``
is supplied for the normal migration process so a schema change is explicit
and reviewable instead of running DDL on a trade request.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional, Sequence, Tuple


logger = logging.getLogger(__name__)


# Apply the audit row first, then run the guarded update.  The two statements
# are intentionally separate so an existing authoritative execution_fills
# value is never overwritten by a proxy value.  The audit row is idempotent on
# (execution_id, venue, venue_order_id).
RECONCILIATION_DDL = """
CREATE TABLE IF NOT EXISTS execution_fill_reconciliations (
    id BIGSERIAL PRIMARY KEY,
    execution_id UUID NOT NULL,
    venue VARCHAR(32) NOT NULL,
    venue_order_id VARCHAR(64) NOT NULL,
    original_fill_qty NUMERIC(30, 10),
    original_avg_price NUMERIC(30, 10),
    original_source VARCHAR(64),
    observed_fill_qty NUMERIC(30, 10) NOT NULL,
    observed_avg_price NUMERIC(30, 10) NOT NULL,
    price_delta NUMERIC(30, 10),
    qty_delta NUMERIC(30, 10),
    source VARCHAR(64) NOT NULL,
    evidence JSONB,
    status VARCHAR(32) NOT NULL DEFAULT 'OBSERVED',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (execution_id, venue, venue_order_id)
)
"""


AUDIT_UPSERT_SQL = """
INSERT INTO execution_fill_reconciliations (
    execution_id, venue, venue_order_id,
    original_fill_qty, original_avg_price, original_source,
    observed_fill_qty, observed_avg_price, price_delta, qty_delta,
    source, evidence, status
) VALUES (
    :e, :v, :oid,
    :original_qty, :original_price, :original_source,
    :observed_qty, :observed_price, :price_delta, :qty_delta,
    :source, CAST(:evidence AS jsonb), 'OBSERVED'
)
ON CONFLICT (execution_id, venue, venue_order_id)
DO UPDATE SET
    original_fill_qty = EXCLUDED.original_fill_qty,
    original_avg_price = EXCLUDED.original_avg_price,
    original_source = EXCLUDED.original_source,
    observed_fill_qty = EXCLUDED.observed_fill_qty,
    observed_avg_price = EXCLUDED.observed_avg_price,
    price_delta = EXCLUDED.price_delta,
    qty_delta = EXCLUDED.qty_delta,
    source = EXCLUDED.source,
    evidence = EXCLUDED.evidence,
    status = EXCLUDED.status,
    updated_at = now()
"""


# This condition is the safety boundary for the legacy ledger row.  A row
# written by a trusted venue/monitor source is left untouched; only an empty
# price or an explicitly proxy-like source can be corrected.
GUARDED_FILL_UPDATE_SQL = """
UPDATE execution_fills
SET fill_qty = :observed_qty,
    avg_price = :observed_price,
    source = 'mt5_deal_reconciled_shadow'
WHERE execution_id = :e
  AND venue = 'mt5'
  AND venue_order_id = :oid
  AND (
      avg_price IS NULL OR avg_price <= 0
      OR lower(COALESCE(source, '')) IN ('bridge', 'reference', 'proxy')
      OR lower(COALESCE(source, '')) LIKE '%proxy%'
  )
"""


@dataclass(frozen=True)
class FillObservation:
    """The validated weighted observation used by both SQL and tests."""

    execution_id: str
    venue: str
    venue_order_id: str
    symbol: str
    observed_qty: float
    observed_price: float
    deal_count: int
    deal_ids: Tuple[str, ...]
    observed_at: float


def _finite_positive(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _as_ticket(value: Any) -> Optional[str]:
    """Normalize integer-like MT5 ticket values without accepting junk."""

    if value is None:
        return None
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        value = int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        # MT5 JSON commonly serializes tickets as either an integer or a
        # numeric string.  Reject decimals and signs that cannot be tickets.
        number = int(text)
    except (TypeError, ValueError):
        return None
    return str(number) if number > 0 else None


def _deal_list(raw: Any) -> Sequence[Mapping[str, Any]]:
    if isinstance(raw, Mapping):
        raw = raw.get("deals") or raw.get("items") or raw.get("data") or []
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(item for item in raw if isinstance(item, Mapping))


# Brokers may expose the same XAU contract as ``XAUUSD`` or ``XAUUSD+``.
# Only this explicit alias pair is accepted, and only after the MT5 ticket /
# order identity has already matched.  This prevents a neighbouring deal from
# being adopted merely because it has a similar symbol name.
_XAU_SYMBOL_ALIASES = frozenset({"XAUUSD", "XAUUSD+"})


def _symbols_match(wanted: str, observed: str) -> bool:
    if not wanted or not observed:
        return True
    if wanted == observed:
        return True
    return wanted in _XAU_SYMBOL_ALIASES and observed in _XAU_SYMBOL_ALIASES


def aggregate_deals(
    deals: Any,
    *,
    ticket: Any,
    symbol: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return a weighted MT5 deal aggregate after strict identity filtering.

    The bridge history endpoint can include neighbouring deals and can expose
    a ticket under either ``order`` or ``ticket``.  Both are checked.  Zero,
    non-finite, mismatched-ticket, and mismatched-symbol records are ignored.
    """

    wanted_ticket = _as_ticket(ticket)
    if wanted_ticket is None:
        return None
    wanted_symbol = str(symbol or "").strip().upper()
    valid = []
    for deal in _deal_list(deals):
        ticket_values = (_as_ticket(deal.get("order")), _as_ticket(deal.get("ticket")))
        if wanted_ticket not in ticket_values:
            continue
        deal_symbol = str(deal.get("symbol") or "").strip().upper()
        if wanted_symbol and deal_symbol and not _symbols_match(wanted_symbol, deal_symbol):
            continue
        volume = _finite_positive(deal.get("volume"))
        price = _finite_positive(deal.get("price"))
        if volume is None or price is None:
            continue
        valid.append((deal, volume, price))
    if not valid:
        return None

    qty = sum(volume for _, volume, _ in valid)
    if qty <= 0 or not math.isfinite(qty):
        return None
    weighted = sum(volume * price for _, volume, price in valid)
    avg = weighted / qty
    if not math.isfinite(avg) or avg <= 0:
        return None
    ids = []
    for deal, _, _ in valid:
        deal_id = _as_ticket(deal.get("ticket")) or _as_ticket(deal.get("deal"))
        if deal_id and deal_id not in ids:
            ids.append(deal_id)
    return {
        "qty": qty,
        "price": avg,
        "count": len(valid),
        "deal_ids": tuple(ids),
    }


def should_update_legacy_fill(original_price: Any, original_source: Any) -> bool:
    """Mirror the SQL guard for callers/tests that need a local decision.

    A non-zero value from a trusted source is authoritative and must remain
    untouched.  ``bridge`` is intentionally treated as a proxy source because
    the legacy MT5 bridge can return a reference quote while the deal history
    is still settling.
    """

    price = _finite_positive(original_price)
    if price is None:
        return True
    source = str(original_source or "").strip().lower()
    return source in {"bridge", "reference", "proxy"} or "proxy" in source


async def _default_sql_writer(sql: str, params: Mapping[str, Any]) -> bool:
    """Use a bounded ledger write and report whether it committed.

    The helper is resolved lazily so importing this module in isolated tests or
    a service that has no database does not pull in the application graph.
    Returning ``False`` is important: the guarded legacy update must not run
    when its audit row could not be committed.
    """

    try:
        from app.services import execution_ledger

        enabled = getattr(execution_ledger, "_enabled", None)
        if callable(enabled) and not enabled():
            return False
        # Use the same session factory and timeout contract as execution_ledger
        # but do not use its exception-swallowing helper: audit-before-update
        # requires knowing whether the first statement committed.
        from app.core.database import AsyncSessionLocal
        from sqlalchemy import text

        async with AsyncSessionLocal() as db:
            await asyncio.wait_for(db.execute(text(sql), dict(params)), timeout=3.0)
            await asyncio.wait_for(db.commit(), timeout=3.0)
        return True
    except Exception as exc:  # pragma: no cover - defensive production guard
        logger.debug("[MT5_RECON] ledger writer unavailable: %r", exc)
        return False


class MT5FillReconciler:
    """Bounded, deduplicated, shadow-only MT5 deal reconciler."""

    def __init__(
        self,
        *,
        client_factory: Optional[Callable[[Any], Any]] = None,
        sql_writer: Optional[Callable[[str, Mapping[str, Any]], Awaitable[Any]]] = None,
        max_attempts: int = 3,
        query_timeout_s: float = 1.0,
        retry_delays_s: Sequence[float] = (0.20, 0.50),
    ) -> None:
        self.client_factory = client_factory
        self.sql_writer = sql_writer or _default_sql_writer
        self.max_attempts = max(1, min(int(max_attempts), 3))
        self.query_timeout_s = max(0.05, min(float(query_timeout_s), 3.0))
        self.retry_delays_s = tuple(max(0.0, min(float(x), 1.0)) for x in retry_delays_s)
        self._tasks: Dict[Tuple[str, str, str], asyncio.Task] = {}

    @staticmethod
    def _key(execution_id: Any, ticket: Any) -> Optional[Tuple[str, str, str]]:
        execution = str(execution_id or "").strip()
        order_id = _as_ticket(ticket)
        if not execution or not order_id:
            return None
        return execution, "mt5", order_id

    def schedule(
        self,
        *,
        execution_id: Any,
        ticket: Any,
        account: Any,
        symbol: str,
        original_qty: Any = None,
        original_price: Any = None,
        original_source: Optional[str] = None,
        deals: Any = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        """Schedule one reconciliation and return immediately.

        ``False`` means invalid identity or an already-running task.  A
        running trade loop should treat both cases as a no-op.
        """

        key = self._key(execution_id, ticket)
        if key is None or not str(symbol or "").strip():
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        existing = self._tasks.get(key)
        if existing is not None and not existing.done():
            return False
        task = loop.create_task(self._run(
            key=key,
            account=account,
            symbol=str(symbol).strip(),
            original_qty=original_qty,
            original_price=original_price,
            original_source=original_source,
            deals=deals,
            metadata=dict(metadata or {}),
        ))
        self._tasks[key] = task

        def _finished(done: asyncio.Task, task_key=key) -> None:
            if self._tasks.get(task_key) is done:
                self._tasks.pop(task_key, None)
            try:
                done.exception()  # mark exception retrieved; _run is guarded
            except (asyncio.CancelledError, Exception):
                pass

        task.add_done_callback(_finished)
        return True

    async def _get_client(self, account: Any) -> Any:
        if self.client_factory is not None:
            result = self.client_factory(account)
            if hasattr(result, "__await__"):
                return await result
            return result
        from app.services.order_executor_v2 import _get_mt5_client_for_account
        return _get_mt5_client_for_account(account)

    async def _fetch(self, client: Any, ticket: str) -> Any:
        method = getattr(client, "get_deals_by_ticket_async", None)
        if callable(method):
            return await asyncio.wait_for(method(int(ticket)), timeout=self.query_timeout_s)
        sync_method = getattr(client, "get_deals_by_ticket", None)
        if callable(sync_method):
            return await asyncio.wait_for(
                asyncio.to_thread(sync_method, int(ticket)), timeout=self.query_timeout_s
            )
        return None

    async def _run(
        self,
        *,
        key: Tuple[str, str, str],
        account: Any,
        symbol: str,
        original_qty: Any,
        original_price: Any,
        original_source: Optional[str],
        deals: Any,
        metadata: Mapping[str, Any],
    ) -> None:
        execution_id, venue, ticket = key
        try:
            aggregate = aggregate_deals(deals, ticket=ticket, symbol=symbol) if deals is not None else None
            if aggregate is None:
                client = await self._get_client(account)
                for attempt in range(self.max_attempts):
                    try:
                        raw = await self._fetch(client, ticket)
                        aggregate = aggregate_deals(raw, ticket=ticket, symbol=symbol)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug("[MT5_RECON] read failed ticket=%s attempt=%s: %r", ticket, attempt + 1, exc)
                        aggregate = None
                    if aggregate is not None:
                        break
                    if attempt + 1 < self.max_attempts:
                        delay = self.retry_delays_s[min(attempt, len(self.retry_delays_s) - 1)] if self.retry_delays_s else 0.0
                        if delay:
                            await asyncio.sleep(delay)
            if aggregate is None:
                logger.debug("[MT5_RECON] no valid deal ticket=%s execution=%s", ticket, execution_id)
                return
            params = self._params(
                execution_id=execution_id,
                venue=venue,
                ticket=ticket,
                symbol=symbol,
                aggregate=aggregate,
                original_qty=original_qty,
                original_price=original_price,
                original_source=original_source,
                metadata=metadata,
            )
            # Audit first; only then attempt the strictly guarded legacy-row
            # update.  Each operation uses the ledger's bounded SQL helper and
            # remains outside the trading task.
            audit_ok = await self.sql_writer(AUDIT_UPSERT_SQL, params)
            if audit_ok is False:
                logger.debug("[MT5_RECON] audit write did not commit ticket=%s", ticket)
                return
            await self.sql_writer(GUARDED_FILL_UPDATE_SQL, params)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Reconciliation is observability only.  Never propagate into the
            # order executor or trigger a compensating order.
            logger.debug("[MT5_RECON] shadow task failed ticket=%s: %r", ticket, exc)

    @staticmethod
    def _params(
        *,
        execution_id: str,
        venue: str,
        ticket: str,
        symbol: str,
        aggregate: Mapping[str, Any],
        original_qty: Any,
        original_price: Any,
        original_source: Optional[str],
        metadata: Mapping[str, Any],
    ) -> Dict[str, Any]:
        observed_qty = float(aggregate["qty"])
        observed_price = float(aggregate["price"])
        old_qty = _finite_positive(original_qty)
        old_price = _finite_positive(original_price)
        evidence = {
            "symbol": symbol,
            "deal_count": int(aggregate.get("count") or 0),
            "deal_ids": list(aggregate.get("deal_ids") or ()),
            "observed_at": time.time(),
            "reconciler": "mt5_fill_reconciler_v1",
            **dict(metadata or {}),
        }
        return {
            "e": execution_id,
            "v": venue,
            "oid": ticket,
            "original_qty": old_qty,
            "original_price": old_price,
            "original_source": str(original_source or "")[:64] or None,
            "observed_qty": observed_qty,
            "observed_price": observed_price,
            "price_delta": (observed_price - old_price) if old_price is not None else None,
            "qty_delta": (observed_qty - old_qty) if old_qty is not None else None,
            "source": "mt5_deal_reconciled_shadow",
            "evidence": json.dumps(evidence, ensure_ascii=False, default=str)[:8000],
        }


_DEFAULT_RECONCILER: Optional[MT5FillReconciler] = None


def get_mt5_fill_reconciler() -> MT5FillReconciler:
    global _DEFAULT_RECONCILER
    if _DEFAULT_RECONCILER is None:
        _DEFAULT_RECONCILER = MT5FillReconciler()
    return _DEFAULT_RECONCILER


def schedule_mt5_fill_reconciliation(**kwargs: Any) -> bool:
    """Convenience fire-and-forget API for the executor hot path."""

    try:
        return get_mt5_fill_reconciler().schedule(**kwargs)
    except Exception as exc:  # pragma: no cover - last-resort hot-path guard
        logger.debug("[MT5_RECON] schedule skipped: %r", exc)
        return False
