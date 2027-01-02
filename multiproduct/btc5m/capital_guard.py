"""Shared live-capital guard for the multi-product workers.

The guard is deliberately fail-closed.  It reads the dashboard wallet snapshot,
reserves a safety buffer, applies global and per-product exposure caps, and
serializes live order admission across workers with a short file lock.  Paper
workers can call ``audit`` without changing their existing sizing behavior.
"""
from __future__ import annotations

import json
import logging
import math
import os
import tempfile
import time
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import fcntl  # type: ignore
except ImportError:  # pragma: no cover
    fcntl = None

log = logging.getLogger("btc5m.capital_guard")


@dataclass(frozen=True)
class CapitalSnapshot:
    balance_usd: float
    position_value_usd: float
    pending_usd: float
    open_orders_usd: float
    equity_usd: float
    reserve_usd: float
    free_usd: float
    global_cap_usd: float
    product_cap_usd: float
    current_exposure_usd: float
    product_exposure_usd: float
    product_exposures: dict[str, float]
    source: str
    stale: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {k: round(float(v), 6) if isinstance(v, (int, float)) else v for k, v in self.__dict__.items()}


@dataclass
class AllocationLease:
    approved: bool
    requested_shares: float
    approved_shares: float
    price: float
    notional_usd: float
    reason: str
    snapshot: CapitalSnapshot | None
    _guard: "CapitalGuard | None" = None
    _reservation_id: str = ""
    _lock_file: Any = None

    @property
    def details(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "requested_shares": self.requested_shares,
            "approved_shares": self.approved_shares,
            "price": self.price,
            "notional_usd": self.notional_usd,
            "reason": self.reason,
            "snapshot": self.snapshot.as_dict() if self.snapshot else None,
        }

    def release(self, *, keep_reservation: bool = False) -> None:
        # reserve() holds the cross-worker file lock. Remove a failed
        # reservation directly while that lock is held to avoid self-deadlock.
        if self._guard is not None and self._reservation_id and not keep_reservation:
            try:
                values = [v for v in self._guard._load_reservations() if v.get("id") != self._reservation_id]
                self._guard._save_reservations(values)
            except Exception:
                pass
        self._reservation_id = ""
        if self._lock_file is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_UN)
                self._lock_file.close()
            except Exception:
                pass
            self._lock_file = None

    def __enter__(self) -> "AllocationLease":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release(keep_reservation=exc_type is None and self.approved)


class CapitalGuard:
    def __init__(self, cfg: Any) -> None:
        self.cfg = cfg
        self.state_url = str(os.getenv("CAPITAL_STATE_URL", "http://127.0.0.1:8897/api/state"))
        self.refresh_sec = max(float(getattr(cfg, "capital_refresh_sec", os.getenv("CAPITAL_REFRESH_SEC", "30")) or 30), 5.0)
        self.reserve_fraction = min(max(float(getattr(cfg, "capital_reserve_fraction", os.getenv("CAPITAL_RESERVE_FRACTION", "0.20")) or .20), .0), .80)
        self.global_fraction = min(max(float(getattr(cfg, "global_exposure_fraction", os.getenv("GLOBAL_EXPOSURE_FRACTION", "0.30")) or .30), .01), .90)
        self.product_fraction = min(max(float(getattr(cfg, "product_exposure_fraction", os.getenv("PRODUCT_EXPOSURE_FRACTION", "0.10")) or .10), .01), .50)
        self.fee_slippage_buffer = max(float(getattr(cfg, "capital_fee_slippage_buffer", os.getenv("CAPITAL_FEE_SLIPPAGE_BUFFER", "0.03")) or .03), .0)
        self.min_shares = max(float(getattr(cfg, "capital_min_shares", os.getenv("CAPITAL_MIN_SHARES", "5")) or 5), 5.0)
        # P3 remains fail-closed until an operator explicitly selects products
        # and a small notional for the live canary. The plural variable is the
        # canonical contract. Keep the singular form as a legacy fallback.
        raw_canary_products = os.getenv("LIVE_CANARY_PRODUCTS", "")
        parsed_canary_products = {
            token.strip().lower()
            for token in raw_canary_products.replace(chr(44), chr(32)).split()
            if token.strip()
        }
        legacy_canary_product = os.getenv("LIVE_CANARY_PRODUCT", "").strip().lower()
        if not parsed_canary_products and legacy_canary_product:
            parsed_canary_products.add(legacy_canary_product)
        self.canary_products = frozenset(parsed_canary_products)
        self.canary_product = legacy_canary_product
        env_paper_only = str(os.getenv("PAPER_ONLY", "true")).strip().lower() in {"1", "true", "yes", "on"}
        live_context = not env_paper_only and str(os.getenv("LIVE_EXECUTION_ENABLED", "false")).strip().lower() in {"1", "true", "yes", "on"}
        configured_notional = self._number(getattr(cfg, "live_max_notional_usd", 0.0))
        configured_shares = self._number(getattr(cfg, "live_max_shares", 0.0))
        self.canary_max_notional = max(configured_notional if live_context and configured_notional > 0 else self._number(os.getenv("LIVE_CANARY_MAX_NOTIONAL_USD", "0")), 0.0)
        self.canary_max_shares = max(configured_shares if live_context and configured_shares > 0 else self._number(os.getenv("LIVE_CANARY_MAX_SHARES", "0")), 0.0)
        self.lock_path = Path(os.getenv("CAPITAL_LOCK_PATH", "/tmp/polyhustle-capital.lock"))
        self.reservation_path = Path(os.getenv("CAPITAL_RESERVATION_PATH", "/tmp/polyhustle-capital-reservations.json"))
        self._cache: tuple[float, CapitalSnapshot] | None = None

    @staticmethod
    def _number(value: Any, default: float = 0.0) -> float:
        try:
            result = float(value)
            return result if math.isfinite(result) else default
        except (TypeError, ValueError):
            return default

    def _wallet_snapshot(self) -> CapitalSnapshot:
        now = time.time()
        if self._cache and now - self._cache[0] < self.refresh_sec:
            return self._cache[1]
        try:
            request = urllib.request.Request(self.state_url, headers={"Accept": "application/json"})
            with urllib.request.urlopen(request, timeout=3) as response:
                payload = json.loads(response.read().decode("utf-8"))
            wallet = payload.get("wallet") if isinstance(payload, dict) else {}
            wallet = wallet if isinstance(wallet, dict) else {}
            balance = self._number(wallet.get("balance_pusd"))
            position_value = self._number(wallet.get("value_usd"))
            positions = wallet.get("positions") or (payload.get("positions") if isinstance(payload, dict) else []) or []
            pending = self._number(wallet.get("pending_usd"))
            open_orders = wallet.get("open_orders") if isinstance(wallet, dict) else []
            position_rows_value = self._sum_notional(positions)
            if position_value <= 0:
                position_value = position_rows_value
            product_exposures = self._product_exposures(positions)
            open_orders_usd = self._sum_notional(open_orders)
            equity = max(balance + position_value, balance, 0.0)
            reserve = equity * self.reserve_fraction
            free = max(balance - reserve - open_orders_usd, 0.0)
            current = max(position_value + open_orders_usd, 0.0)
            snapshot = CapitalSnapshot(balance, position_value, pending, open_orders_usd, equity, reserve, free, equity * self.global_fraction, equity * self.product_fraction, current, 0.0, product_exposures, "dashboard", False)
        except Exception as exc:  # fail closed for live admission
            log.warning("capital snapshot unavailable: %s", exc)
            snapshot = CapitalSnapshot(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, {}, "unavailable", True)
        self._cache = (now, snapshot)
        return snapshot

    def _sum_notional(self, rows: Any) -> float:
        if not isinstance(rows, list):
            return 0.0
        total = 0.0
        for row in rows:
            if not isinstance(row, dict):
                continue
            value = row.get("value_usd", row.get("notional_usd"))
            if value is None:
                size = self._number(row.get("size", row.get("quantity")))
                price = self._number(row.get("curPrice", row.get("price", row.get("entry_price"))))
                value = size * price
            total += max(self._number(value), 0.0)
        return total

    def _product_exposures(self, rows: Any) -> dict[str, float]:
        result: dict[str, float] = {}
        if not isinstance(rows, list):
            return result
        aliases = {"btc": "btc5m_a_v2", "btc5m": "btc5m_a_v2", "eth": "eth5m", "sol": "sol5m", "xrp": "xrp5m", "bnb": "bnb5m"}
        for row in rows:
            if not isinstance(row, dict):
                continue
            text = " ".join(str(row.get(k, "")) for k in ("product_id", "asset", "title", "slug", "market_slug")).lower()
            key = next((v for k, v in aliases.items() if k in text), "unknown")
            value = row.get("value_usd", row.get("notional_usd"))
            if value is None:
                value = self._number(row.get("size", row.get("quantity"))) * self._number(row.get("curPrice", row.get("price", row.get("entry_price"))))
            result[key] = result.get(key, 0.0) + max(self._number(value), 0.0)
        return result

    def _open_lock(self) -> Any:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.lock_path.open("a+")
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return handle

    def _load_reservations(self) -> list[dict[str, Any]]:
        try:
            values = json.loads(self.reservation_path.read_text(encoding="utf-8"))
            if isinstance(values, list):
                now = time.time()
                return [v for v in values if isinstance(v, dict) and self._number(v.get("expires_at")) > now]
        except (FileNotFoundError, OSError, ValueError, TypeError):
            pass
        return []

    def _save_reservations(self, values: list[dict[str, Any]]) -> None:
        self.reservation_path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix="capital-reservations-", dir=str(self.reservation_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(values, handle, separators=(",", ":"))
            os.replace(name, self.reservation_path)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass

    def _release_reservation(self, reservation_id: str, *, keep: bool) -> None:
        if keep:
            return
        try:
            handle = self._open_lock()
            values = [v for v in self._load_reservations() if v.get("id") != reservation_id]
            self._save_reservations(values)
            handle.close()
        except Exception:
            pass

    def audit(self, product_key: str, requested_shares: float, price: float) -> dict[str, Any]:
        snap = self._wallet_snapshot()
        requested = max(self._number(requested_shares), 0.0) * max(self._number(price), 0.0)
        return {"product_key": product_key, "requested_notional_usd": requested, "snapshot": snap.as_dict(), "mode": "dry_run"}

    def reserve(self, product_key: str, requested_shares: float, price: float) -> AllocationLease:
        lock = self._open_lock()
        try:
            snapshot = self._wallet_snapshot()
            requested_shares = max(self._number(requested_shares), 0.0)
            price = max(self._number(price), 0.0)
            normalized_product = str(product_key).strip().lower()
            if not self.canary_products or normalized_product not in self.canary_products:
                return AllocationLease(False, requested_shares, 0.0, price, 0.0, "live canary is not authorized for this product", snapshot, self, "", lock)
            if self.canary_max_notional <= 0:
                return AllocationLease(False, requested_shares, 0.0, price, 0.0, "live canary notional is not configured", snapshot, self, "", lock)
            # A direct worker launch must remain bounded by the approved
            # canary. Missing shares used to mean unlimited shares.
            if self.canary_max_shares <= 0 or self.canary_max_shares > 5:
                return AllocationLease(False, requested_shares, 0.0, price, 0.0, "LIVE_CANARY_MAX_SHARES must be between 1 and 5", snapshot, self, "", lock)
            requested_shares = min(requested_shares, self.canary_max_shares)
            if price <= 0 or requested_shares < self.min_shares:
                return AllocationLease(False, requested_shares, 0.0, price, 0.0, "minimum order is 5 shares", snapshot, self, "", lock)
            reservations = self._load_reservations()
            reserved_global = sum(self._number(v.get("notional_usd")) for v in reservations)
            reserved_product = sum(self._number(v.get("notional_usd")) for v in reservations if v.get("product_key") == product_key)
            global_room = max(snapshot.global_cap_usd - snapshot.current_exposure_usd - reserved_global, 0.0)
            existing_product = snapshot.product_exposures.get(product_key, snapshot.product_exposure_usd)
            product_room = max(snapshot.product_cap_usd - existing_product - reserved_product, 0.0)
            room = min(snapshot.free_usd, global_room, product_room)
            requested_notional = requested_shares * price * (1.0 + self.fee_slippage_buffer)
            if requested_notional > self.canary_max_notional:
                requested_shares = math.floor((self.canary_max_notional / (price * (1.0 + self.fee_slippage_buffer))) * 100) / 100
                requested_notional = requested_shares * price * (1.0 + self.fee_slippage_buffer)
            if snapshot.source == "unavailable" or snapshot.equity_usd <= 0:
                return AllocationLease(False, requested_shares, 0.0, price, 0.0, "balance snapshot unavailable", snapshot, self, "", lock)
            if room < self.min_shares * price * (1.0 + self.fee_slippage_buffer):
                return AllocationLease(False, requested_shares, 0.0, price, 0.0, "capital cap or reserve reached", snapshot, self, "", lock)
            approved_shares = min(requested_shares, math.floor((room / (price * (1.0 + self.fee_slippage_buffer))) * 100) / 100)
            if approved_shares < self.min_shares:
                return AllocationLease(False, requested_shares, 0.0, price, 0.0, "capital room below minimum order", snapshot, self, "", lock)
            notional = approved_shares * price * (1.0 + self.fee_slippage_buffer)
            rid = uuid.uuid4().hex
            reservations.append({"id": rid, "product_key": product_key, "notional_usd": notional, "expires_at": time.time() + 45.0})
            self._save_reservations(reservations)
            return AllocationLease(True, requested_shares, approved_shares, price, notional, "approved", snapshot, self, rid, lock)
        except Exception:
            lock.close()
            raise
