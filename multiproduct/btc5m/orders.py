"""Live order placement via py-clob-client-v2 (FOK buys)."""
from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Optional

from btc5m.config import Config
from py_clob_client_v2.clob_types import TradeParams


@dataclass(frozen=True)
class OrderResult:
    order_id: Optional[str]
    status: str
    filled_size: float
    avg_price: Optional[float]
    error: Optional[str]
    raw: Optional[dict] = None
    submitted: bool = False
    ambiguous: bool = False


def build_client(cfg: Config):
    from py_clob_client_v2.client import ClobClient
    from py_clob_client_v2.clob_types import ApiCreds

    if not cfg.private_key:
        raise RuntimeError("PRIVATE_KEY required for live trading")
    if not (cfg.api_key and cfg.api_secret and cfg.api_passphrase):
        raise RuntimeError("API_KEY/API_SECRET/API_PASSPHRASE required for live trading")

    creds = ApiCreds(
        api_key=cfg.api_key,
        api_secret=cfg.api_secret,
        api_passphrase=cfg.api_passphrase
    )
    return ClobClient(
        cfg.clob_host,
        chain_id=cfg.chain_id,
        key=cfg.private_key,
        creds=creds,
        signature_type=cfg.signature_type,
        funder=cfg.funder_address or None,
        retry_on_error=True,
    )


def _request_exception(exc: Exception) -> bool:
    text = str(exc).lower()
    return 'timeout' in text or 'timed out' in text or 'request exception' in text


def reconcile_recent_trade(client, *, condition_id: str, token_id: str,
                           submitted_at: float, min_size: float = 0.0,
                           max_age_sec: float = 45.0,
                           order_id: Optional[str] = None) -> Optional[OrderResult]:
    """Recover an accepted BUY after an ambiguous CLOB response."""
    try:
        trades = client.get_trades(
            TradeParams(market=condition_id, asset_id=token_id,
                        after=max(0, int(submitted_at - 3)),
                        before=int(submitted_at + max_age_sec)),
            only_first_page=True,
        )
    except Exception:
        return None
    matched = []
    for trade in trades or []:
        ids = {str(v) for v in (trade.get('taker_order_id'),
                                trade.get('maker_order_id'),
                                trade.get('order_id'), trade.get('id')) if v}
        if order_id and str(order_id) not in ids:
            continue
        if str(trade.get('asset_id') or '') != str(token_id):
            continue
        if str(trade.get('market') or '').lower() != str(condition_id).lower():
            continue
        if str(trade.get('side') or '').upper() != 'BUY':
            continue
        try:
            ts = float(trade.get('match_time') or trade.get('last_update') or 0.0)
            size = float(trade.get('size') or 0.0)
            price = float(trade.get('price') or 0.0)
        except (TypeError, ValueError):
            continue
        if (ts and ts < submitted_at - 3) or size <= 0 or price <= 0:
            continue
        matched.append((ts, size, price, trade))
    if not matched:
        return None
    matched.sort(key=lambda row: row[0], reverse=True)
    total_size = sum(row[1] for row in matched)
    if min_size > 0 and total_size < min_size * 0.50:
        return None
    total_amount = sum(row[1] * row[2] for row in matched)
    avg = total_amount / total_size if total_size else None
    latest = matched[0][3]
    recovered_id = latest.get('taker_order_id') or latest.get('maker_order_id') or latest.get('order_id') or latest.get('id')
    return OrderResult(order_id=str(recovered_id) if recovered_id else None,
                       status='matched', filled_size=total_size,
                       avg_price=avg, error='reconciled after submit timeout',
                       raw={'trades': [row[3] for row in matched]},
                       submitted=True, ambiguous=False)

def _response_filled_size(resp: dict, *, side: str = "BUY") -> float:
    keys = (("takingAmount", "filled", "size", "matchedSize", "filledSize", "makingAmount")
            if str(side).upper() == "BUY" else
            ("makingAmount", "filled", "size", "matchedSize", "filledSize", "takingAmount"))
    for key in keys:
        value = resp.get(key)
        if value in (None, ""):
            continue
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            continue
        if key in {"takingAmount", "makingAmount"} and abs(parsed) >= 1000:
            parsed /= 1_000_000.0
        return max(parsed, 0.0)
    return 0.0


def poll_order(client, order_id: str, *, side: str = "BUY") -> Optional[OrderResult]:
    """Read one delayed CLOB order without submitting anything."""
    try:
        raw = client.get_order(str(order_id))
        resp = dict(raw) if not isinstance(raw, dict) else raw
    except Exception:
        return None
    status = str(resp.get("status") or resp.get("state") or "unknown").upper()
    filled = _response_filled_size(resp, side=side)
    terminal_failure = status in {"CANCELED", "CANCELLED", "FAILED", "REJECTED", "EXPIRED"}
    matched = filled > 0 and status not in {"OPEN", "LIVE", "DELAYED", "PENDING", "QUEUED"}
    if not matched and not terminal_failure:
        return OrderResult(str(order_id), "pending", filled, None, None, raw=resp)
    price = None
    for key in ("price", "avgPrice", "average_price", "averagePrice"):
        if resp.get(key) not in (None, ""):
            try:
                price = float(resp[key])
                break
            except (TypeError, ValueError):
                pass
    return OrderResult(
        str(order_id), "matched" if matched else status.lower(), filled, price,
        None if matched else str(resp.get("errorMsg") or status), raw=resp,
    )


def _filled_amount_to_shares(value: object, field: str) -> float:
    """Normalize CLOB response amounts without confusing quote with shares.

    `sizeMatched`/`size_matched` and `size` are already share quantities in the
    SDK response. Raw `takingAmount`/`makingAmount` values are fixed-point
    collateral/outcome amounts, so convert the large integer representation.
    The small-value fallback keeps compatibility with py-clob-client responses
    that already normalized those fields.
    """
    amount = float(value)
    if field in {"takingAmount", "makingAmount"} and abs(amount) >= 1000:
        amount /= 1_000_000.0
    return amount


def place_buy_fok(
    client,
    *,
    token_id: str,
    price: float,
    size: float,
    tick_size: float,
    neg_risk: bool,
    condition_id: str | None = None,
    position_id: str | None = None,
) -> OrderResult:
    from py_clob_client_v2.clob_types import OrderArgsV2, OrderType, PartialCreateOrderOptions
    from py_clob_client_v2.order_builder.constants import BUY
    # Protocol V2 markets require position_id. The SDK then routes the order
    # to Exchange V3 and uses domain version 3. Keep token_id for book lookup.
    # OrderArgsV2 requires exactly one asset selector. For Protocol V2,
    # position_id is the selector and the SDK resolves tokenId + Exchange V3.
    asset_args = (
        {"position_id": str(position_id)}
        if position_id
        else {"token_id": token_id}
    )
    args = OrderArgsV2(
        **asset_args,
        price=price,
        size=size,
        side=BUY,
    )
    opts = PartialCreateOrderOptions(
        tick_size=str(tick_size),
        neg_risk=neg_risk,
        version=3 if position_id else None,
    )
    try:
        signed = client.create_order(args, opts)
    except Exception as exc:
        return OrderResult(None, 'pre_submit_error', 0.0, None, str(exc), submitted=False)
    submitted_at = time.time()
    try:
        resp = dict(client.post_order(signed, order_type=OrderType.FOK))
    except Exception as exc:
        ambiguous = _request_exception(exc)
        return OrderResult(None, 'timeout_pending_reconcile' if ambiguous else 'post_submit_error',
                           0.0, None, str(exc), raw={'submitted_at': submitted_at},
                           submitted=True, ambiguous=ambiguous)
    order_id = resp.get('orderID') or resp.get('orderId') or resp.get('id')
    filled = 0.0
    # BUY takingAmount is shares. Do not treat makingAmount (pUSD) as shares.
    for key in ('sizeMatched', 'size_matched', 'takingAmount', 'filled', 'size'):
        if resp.get(key) not in (None, ''):
            try:
                filled = _filled_amount_to_shares(resp[key], key)
                break
            except (TypeError, ValueError):
                pass
    # A FOK response often echoes the limit price and omits the matched
    # average. Reconcile the public CLOB trade before recording accounting so
    # requested price is never mistaken for the executed price. This is a
    # read-only lookup and has no order side effects.
    fill_price = price if filled > 0 else None
    if filled > 0 and condition_id and token_id and order_id:
        try:
            reconciled = reconcile_recent_trade(
                client, condition_id=condition_id, token_id=token_id,
                submitted_at=submitted_at, min_size=0.0, max_age_sec=30.0,
                order_id=str(order_id),
            )
        except Exception:
            reconciled = None
        if reconciled is not None and reconciled.avg_price and reconciled.avg_price > 0:
            filled = float(reconciled.filled_size or filled)
            fill_price = float(reconciled.avg_price)
            resp = {**resp, 'reconciled_trade_price': fill_price,
                    'reconciled_trade_size': filled}
    return OrderResult(str(order_id) if order_id else None,
                       str(resp.get('status') or 'unknown'), filled,
                       fill_price,
                       resp.get('errorMsg') or None, raw=resp,
                       submitted=True, ambiguous=False)
