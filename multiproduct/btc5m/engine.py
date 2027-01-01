"""Main trading loop for Polymarket BTC 5-minute markets."""
from __future__ import annotations

import logging
import os
import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Optional

from btc5m.book import book_rejection_reason, fetch_book
from btc5m.config import Config
from btc5m.capital_guard import CapitalGuard
from btc5m.fees import taker_fee_usd
from btc5m.heartbeat import write_heartbeat
from btc5m.markets import LiveMarket, fetch_live_market, fmt_utc, next_window_eta
from btc5m.resolver import gamma_winner_side, paper_pnl
from btc5m.risk import RiskState, allowed_to_trade, note_fill, note_resolution
from btc5m.signal import fetch_btc_signal
from btc5m.store import Store
from btc5m.strategy import Decision, StrategyState, decide

log = logging.getLogger("btc5m")


class Engine:
    def __init__(self, cfg: Config, *, live: bool = False) -> None:
        self.cfg = cfg
        self.live = bool(live)
        self.state = StrategyState()
        self.risk = RiskState()
        self.capital_guard = CapitalGuard(cfg)
        key = getattr(cfg, "product_key", "") or "btc5m"
        # Every Live product gets an isolated ledger.  Sharing live.db across
        # BTC/ETH/SOL/etc. mixes positions and can make settlement unsafe.
        if live:
            safe_key = "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in key)
            db_name = f"live_{safe_key}.db"
        else:
            db_name = getattr(cfg, "late_edge_db_name", None) or "paper.db"
        self.store = Store(cfg.data_dir / db_name)
        self.client = None
        self._last_market_slug: Optional[str] = None
        self._market_fee_rate: Optional[float] = None
        self._live_order_attempts = 0
        self._live_order_blocked_reason = ""
        product_key_for_marker = str(getattr(cfg, "product_key", "btc5m") or "btc5m")
        self._live_geo_marker = cfg.data_dir / ("live_geo_blocked_" + product_key_for_marker + ".json")
        # A previous CLOB geo rejection must fail closed until the operator
        # validates a new egress and explicitly removes the marker.
        if live and self._live_geo_marker.exists() and str(os.environ.get("LIVE_GEO_BLOCK_RESET", "")).upper() != "YES":
            raise RuntimeError(f"Live disabled after CLOB geographic restriction marker: {self._live_geo_marker}")
        # Keep BTC 5m on legacy heartbeat mode="late_edge"; others get a suffix.
        shadow_suffix = "_shadow" if str(os.getenv("PAPER_SHADOW", "")).strip().lower() in {"1", "true", "yes", "on"} else ""
        self._hb_mode = ("late_edge" if key in {"btc5m", ""} else f"late_edge_{key}") + shadow_suffix
        self._hydrate_risk()

        if self.live:
            if str(os.environ.get("PAPER_ONLY", "true")).strip().lower() in {"1", "true", "yes", "on"}:
                raise RuntimeError("Refusing direct --live while PAPER_ONLY is enabled")
            if not str(os.environ.get("LIVE_EXECUTION_ENABLED", "")).strip().lower() in {"1", "true", "yes", "on"}:
                raise RuntimeError("Refusing live mode: LIVE_EXECUTION_ENABLED=true is required")
            if not cfg.live_trading_enabled:
                raise RuntimeError(
                    "Refusing live mode: set LIVE_TRADING_ENABLED=true in .env"
                )
            product_key = str(getattr(cfg, "product_key", "btc5m") or "btc5m").strip().lower()
            allowed = {x.strip().lower() for x in str(os.environ.get("LIVE_CANARY_PRODUCTS", "")).replace(",", " ").split() if x.strip()}
            if product_key not in allowed:
                raise RuntimeError(f"Refusing live mode: {product_key} is not in LIVE_CANARY_PRODUCTS")
            try:
                canary_shares = float(os.environ.get("LIVE_CANARY_MAX_SHARES", "0"))
                canary_notional = float(os.environ.get("LIVE_CANARY_MAX_NOTIONAL_USD", "0"))
                canary_orders = int(float(os.environ.get("LIVE_CANARY_MAX_ORDERS", "0")))
            except (TypeError, ValueError):
                canary_shares = canary_notional = 0.0
                canary_orders = 0
            if not (0 < canary_shares <= 5) or canary_notional <= 0 or not (0 < canary_orders <= 1):
                raise RuntimeError("Refusing live mode: canary limits must be 1-5 shares, one order, and positive notional")
            from btc5m.orders import build_client

            self.client = build_client(cfg)
            log.warning("LIVE TRADING ENABLED — real orders will be placed")
        else:
            log.info(
                "Paper mode — decisions logged, no real orders | product=%s db=%s asset=%s",
                key,
                db_name,
                getattr(cfg, "crypto_asset", "btc"),
            )

    def _fee_rate(self) -> float:
        rate = self._market_fee_rate
        return float(rate) if rate is not None and rate >= 0 else float(self.cfg.taker_fee_rate)

    def _hydrate_risk(self) -> None:
        day_start = datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()
        self.risk.roll_day()
        self.risk.realized_pnl_usd = self.store.day_realized_pnl(day_start)
        self.risk.open_positions = len(self.store.open_rows())

    def _reconcile_pending_orders(self) -> None:
        """Poll durable delayed CLOB orders and materialize fills once."""
        if not self.live or self.client is None:
            return
        from btc5m.orders import poll_order
        for pending in self.store.pending_orders():
            # The ledger side is UP/DOWN. The original CLOB order was BUY.
            result = poll_order(self.client, str(pending["order_id"]), side="BUY")
            if result is None or result.status == "pending":
                continue
            order_id = str(pending["order_id"])
            if result.status != "matched" or result.filled_size <= 0:
                self.store.remove_pending_order(order_id, status=result.status or "failed")
                self.store.log(
                    "live_order_reconciled",
                    {"order_id": order_id, "status": result.status, "error": result.error},
                    str(pending["market_slug"]),
                )
                continue
            size = float(result.filled_size)
            price = float(result.avg_price or pending["requested_price"])
            fee = taker_fee_usd(price, size, self._fee_rate())
            pos_id = self.store.open_position(
                market_slug=str(pending["market_slug"]),
                condition_id=str(pending["condition_id"]),
                side=str(pending["side"]), token_id=str(pending["token_id"]),
                size=size, entry_price=price, dry_run=False, order_id=order_id,
                fee_usd=fee, liquidity="taker",
                strategy=str(pending["strategy"] or "late_edge"),
            )
            self.store.record_fill(
                market_slug=str(pending["market_slug"]),
                condition_id=str(pending["condition_id"]), side=str(pending["side"]),
                token_id=str(pending["token_id"]), size=size, price=price,
                fee_usd=fee, liquidity="taker",
                strategy=str(pending["strategy"] or "late_edge"), dry_run=False,
                order_id=order_id, note="filled after delayed CLOB response",
            )
            self.store.remove_pending_order(order_id, status="matched")
            self.store.log(
                "live_order_reconciled",
                {"position_id": pos_id, "order_id": order_id, "status": "matched",
                 "filled": size, "price": price},
                str(pending["market_slug"]),
            )
            note_fill(self.risk, size * price)
            self.state.entered_markets.add(str(pending["condition_id"]))

    def _redeem_winning_position(self, row, *, winner: str, market_slug: str) -> str:
        """Submit a guarded Relayer redemption after a confirmed winner.

        The late-edge Live strategy holds positions through market resolution.
        CLOB sell is intentionally not inferred here because there is no exit
        signal or executable quote after resolution. The existing Relayer
        adapter performs the signed Deposit Wallet envelope and is enabled only
        by the explicit environment approvals. Every attempt is journaled so a
        transport timeout is never silently retried as a duplicate transaction.
        """
        if not self.live or str(row["side"] or "").upper() != str(winner or "").upper():
            return "not_applicable"
        position_id = int(row["id"])
        # Do not submit the same position twice if a worker is restarted after
        # the Relayer accepted a request but before the response was persisted.
        try:
            seen = self.store.conn.execute(
                "SELECT 1 FROM events WHERE kind = 'redeem_submitted' "
                "AND json_extract(payload, '$.position_id')=? LIMIT 1",
                (position_id,),
            ).fetchone()
        except Exception:
            seen = None
        if seen:
            return "already_submitted"
        if str(os.environ.get("RELAYER_REDEEM_ENABLED", "")).strip().upper() != "YES":
            self.store.log("redeem_skipped", {"position_id": position_id, "reason": "RELAYER_REDEEM_ENABLED is not YES"}, market_slug)
            return "pending"
        if str(os.environ.get("REDEEM_APPROVED", "")).strip().upper() != "YES":
            self.store.log("redeem_skipped", {"position_id": position_id, "reason": "REDEEM_APPROVED is not YES"}, market_slug)
            return "pending"
        try:
            from bot.live_executor import RedemptionCandidate, RelayerRedeemer
            proxy_wallet = os.environ.get("DEPOSIT_WALLET_ADDRESS") or os.environ.get("FUNDER_ADDRESS") or getattr(self.cfg, "funder_address", "")
            candidate = RedemptionCandidate(
                proxy_wallet=str(proxy_wallet),
                condition_id=str(row["condition_id"]),
                token_id=str(row["token_id"] or ""),
                slug=market_slug,
                size=float(row["size"] or 0.0),
                redeemable=True,
            )
            redeemer = RelayerRedeemer()
            # Build and sign before writing the idempotency marker. A nonce
            # lookup or local signature failure is pre-submit and should be
            # retried on the next resolution poll. Once the marker is written,
            # the POST may be ambiguous and must not be duplicated.
            envelope = redeemer.build_wallet_envelope(candidate)
            self.store.log("redeem_submit_started", {
                "position_id": position_id,
                "condition_id": candidate.condition_id,
                "token_id": candidate.token_id,
                "size": candidate.size,
                "proxy_wallet": candidate.proxy_wallet,
            }, market_slug)
            result = redeemer.submit(candidate, request_body=envelope)
            self.store.log("redeem_submitted", {
                "position_id": position_id,
                "condition_id": candidate.condition_id,
                "transaction_id": result.get("transactionID"),
                "state": result.get("state"),
            }, market_slug)
            log.info("REDEEM SUBMITTED position=%s tx=%s state=%s", position_id, result.get("transactionID"), result.get("state"))
            return "submitted"
        except Exception as exc:
            # The started marker prevents an automatic duplicate after an
            # ambiguous POST. The event contains the operator-visible cause.
            self.store.log("redeem_submit_failed", {
                "position_id": position_id,
                "error": str(exc)[:500],
            }, market_slug)
            log.error("REDEEM FAILED position=%s: %s", position_id, exc)
            return "pending"

    def _resolve_open(self, market: Optional[LiveMarket] = None) -> None:
        for row in self.store.open_rows():
            # Build a minimal market handle from stored fields when needed
            slug = row["market_slug"]
            if market and market.market_slug == slug and market.t_remaining() > 0:
                continue
            # Only resolve after window end
            try:
                from btc5m.markets import fetch_market_by_slug

                closed = fetch_market_by_slug(self.cfg.gamma_host, slug)
            except Exception as exc:  # noqa: BLE001
                log.debug("resolve fetch failed %s: %s", slug, exc)
                continue
            if closed is None:
                continue
            if closed.t_remaining() > 0:
                continue
            winner = gamma_winner_side(self.cfg.gamma_host, closed)
            if winner is None:
                # Soft paper fallback: use BTC delta after close if Gamma lags
                if not self.live and closed.t_remaining() < -30:
                    try:
                        from btc5m.signal import fetch_btc_signal as _sig

                        sig = _sig(self.cfg, closed)
                        winner = "UP" if sig.delta_usd >= 0 else "DOWN"
                        log.info(
                            "paper resolve fallback %s winner=%s via spot Δ=%+.2f",
                            slug,
                            winner,
                            sig.delta_usd,
                        )
                    except Exception as exc:  # noqa: BLE001
                        log.debug("fallback resolve failed: %s", exc)
                        continue
                else:
                    continue

            fee = float(row["fee_usd"] or 0.0)
            pnl = paper_pnl(row["side"], row["size"], row["entry_price"], winner)
            net = pnl - fee
            exit_price = 1.0 if row["side"].upper() == winner else 0.0
            is_live_winner = self.live and str(row["side"] or "").upper() == str(winner or "").upper()
            redeem_status = "not_applicable"
            if is_live_winner:
                # Keep a resolved winner retryable until Relayer accepts the
                # redemption. Closing first used to remove it from open_rows,
                # so nonce/signature/transport failures became permanent.
                redeem_status = self._redeem_winning_position(row, winner=winner, market_slug=slug)
                if redeem_status in {"submitted", "already_submitted"}:
                    if str(row["status"] or "") == "redeem_pending":
                        self.store.finalize_redeem(row["id"])
                    else:
                        self.store.close_position(row["id"], exit_price=exit_price, pnl_usd=pnl, fee_usd=fee, pnl_net_usd=net)
                else:
                    self.store.mark_redeem_pending(row["id"], exit_price=exit_price, pnl_usd=pnl, fee_usd=fee, pnl_net_usd=net)
                    self.store.log("redeem_pending", {"position_id": int(row["id"]), "winner": winner, "pnl_net_usd": net}, slug)
                    continue
            else:
                # Losing Live tokens and all Paper positions settle locally.
                self.store.close_position(row["id"], exit_price=exit_price, pnl_usd=pnl, fee_usd=fee, pnl_net_usd=net)
            note_resolution(self.risk, net)
            self.store.log(
                "resolve",
                {
                    "position_id": row["id"],
                    "winner": winner,
                    "pnl_usd": pnl,
                    "fee_usd": fee,
                    "pnl_net_usd": net,
                    "side": row["side"],
                    "entry": row["entry_price"],
                    "liquidity": row["liquidity"] if "liquidity" in row.keys() else "taker",
                    "strategy": row["strategy"] if "strategy" in row.keys() else "late_edge",
                },
                market_slug=slug,
            )
            log.info(
                "RESOLVED %s side=%s winner=%s gross=%+.2f fee=%.2f net=%+.2f day=%+.2f",
                slug,
                row["side"],
                winner,
                pnl,
                fee,
                net,
                self.risk.realized_pnl_usd,
            )

    def _execute(self, market: LiveMarket, decision: Decision) -> None:
        assert decision.action == "BUY"
        if self.live and self._live_order_blocked_reason:
            self.store.log("live_execution_blocked", {"reason": self._live_order_blocked_reason}, market.market_slug)
            return
        # Use the product's configured minimum remaining time.  The former
        # hard-coded 60s floor blocked every valid 15-60s late-edge signal.
        # Fresh CLOB book and settlement-source guards remain enforced below.
        safe_remaining = max(float(getattr(self.cfg, "min_t_remaining_sec", 15.0) or 15.0), 5.0)
        if market.t_remaining() < safe_remaining:
            self.store.log("decision", {"action": "SKIP", "reason": "active_window_expired_before_execute", "t_left": market.t_remaining()}, market.market_slug)
            log.warning("execution guard skipped expired/near-close market=%s t_left=%.2f", market.market_slug, market.t_remaining())
            return
        if self.live:
            try:
                max_canary_orders = int(float(os.environ.get("LIVE_CANARY_MAX_ORDERS", "0") or 0))
            except (TypeError, ValueError):
                max_canary_orders = 0
            if max_canary_orders > 0:
                placed = self.store.conn.execute(
                    "SELECT COUNT(*) FROM fills WHERE dry_run=0"
                ).fetchone()[0]
                if int(placed or 0) >= max_canary_orders or self._live_order_attempts >= max_canary_orders:
                    log.warning("live canary order cap reached product=%s fills=%s attempts=%s", getattr(self.cfg, "product_key", ""), placed, self._live_order_attempts)
                    return
        assert decision.side and decision.token_id and decision.price and decision.size

        block = allowed_to_trade(
            daily_loss_limit_usd=self.cfg.daily_loss_limit_usd,
            max_open_positions=self.cfg.max_open_positions,
            risk=self.risk,
        )
        if block:
            log.warning("risk block: %s", block)
            self.store.log("risk_block", {"reason": block}, market.market_slug)
            return

        order_id = None
        filled_size = decision.size
        avg_price = decision.price
        status = "paper_fill"
        liquidity = "taker"
        lease = None
        if not self.live:
            try:
                self.store.log(
                    "capital_guard_dry_run",
                    self.capital_guard.audit(
                        getattr(self.cfg, "product_key", "btc5m"),
                        float(decision.size),
                        float(decision.price),
                    ),
                    market.market_slug,
                )
            except Exception as exc:  # audit must never alter Paper execution
                log.debug("capital guard Paper audit failed: %s", exc)

        if self.live:
            # A single cross-worker lease covers balance, reserve, product and
            # global exposure caps during the CLOB admission call.
            lease = self.capital_guard.reserve(
                getattr(self.cfg, "product_key", "btc5m"),
                float(decision.size),
                float(decision.price),
            )
            self.store.log("capital_guard", lease.details, market.market_slug)
            if not lease.approved:
                log.warning("capital guard block: %s", lease.reason)
                lease.release()
                return
            filled_size = lease.approved_shares
            from btc5m.orders import place_buy_fok

            assert self.client is not None
            keep_reservation = False
            self._live_order_attempts += 1
            try:
                result = place_buy_fok(
                    self.client,
                    token_id=decision.token_id,
                    price=float(decision.price),
                    size=float(filled_size),
                    tick_size=market.tick_size,
                    neg_risk=market.neg_risk,
                )
                if result.ambiguous and isinstance(result.raw, dict):
                    from btc5m.orders import reconcile_recent_trade
                    submitted_at = float(result.raw.get('submitted_at') or time.time())
                    recovered = reconcile_recent_trade(
                        self.client,
                        condition_id=market.condition_id,
                        token_id=decision.token_id,
                        submitted_at=submitted_at,
                        min_size=float(filled_size),
                        order_id=result.order_id,
                    )
                    if recovered is not None:
                        result = recovered
                        self.store.log('live_order_reconciled', {
                            'status': result.status,
                            'order_id': result.order_id,
                            'filled': result.filled_size,
                        }, market.market_slug)
                keep_reservation = not bool(result.error) and result.filled_size > 0
            finally:
                lease.release(keep_reservation=keep_reservation)
            self.store.log(
                "live_order",
                {
                    "status": result.status,
                    "order_id": result.order_id,
                    "filled": result.filled_size,
                    "error": result.error,
                    "raw": result.raw,
                },
                market.market_slug,
            )
            error_text = str(result.error or "")
            if "trading restricted in your region" in error_text.lower():
                self._live_order_blocked_reason = "CLOB rejected order: Trading restricted in your region"
                try:
                    self._live_geo_marker.parent.mkdir(parents=True, exist_ok=True)
                    self._live_geo_marker.write_text(
                        __import__("json").dumps({
                            "timestamp": time.time(),
                            "product": getattr(self.cfg, "product_key", ""),
                            "error": error_text[:500],
                        }, ensure_ascii=False),
                        encoding="utf-8",
                    )
                except Exception as marker_exc:
                    log.error("failed to persist live geo restriction marker: %s", marker_exc)
                self.store.log("live_execution_blocked", {
                    "reason": self._live_order_blocked_reason,
                    "error": error_text[:500],
                }, market.market_slug)
                log.critical("LIVE DISABLED: %s", self._live_order_blocked_reason)
            if result.order_id and result.filled_size <= 0 and str(result.status or "").upper() in {
                "DELAYED", "PENDING", "OPEN", "LIVE", "QUEUED",
            }:
                self.store.record_pending_order(
                    order_id=str(result.order_id), market_slug=market.market_slug,
                    condition_id=market.condition_id, side=str(decision.side),
                    token_id=str(decision.token_id), requested_size=float(filled_size),
                    requested_price=float(decision.price),
                    fee_rate=float(self._fee_rate()), strategy="late_edge",
                )
                self.store.log(
                    "live_order_pending",
                    {"order_id": result.order_id, "status": result.status,
                     "requested_size": filled_size}, market.market_slug,
                )
                log.warning(
                    "LIVE ORDER DELAYED order=%s; persisted for reconciliation",
                    result.order_id,
                )
                return
            if result.error or result.filled_size <= 0:
                log.error(
                    "LIVE ORDER FAILED status=%s err=%s",
                    result.status,
                    result.error,
                )
                return
            order_id = result.order_id
            filled_size = result.filled_size
            avg_price = result.avg_price or decision.price
            status = result.status

        fee = taker_fee_usd(float(avg_price), float(filled_size), self._fee_rate())
        pos_id = self.store.open_position(
            market_slug=market.market_slug,
            condition_id=market.condition_id,
            side=decision.side,
            token_id=decision.token_id,
            size=float(filled_size),
            entry_price=float(avg_price),
            dry_run=not self.live,
            order_id=order_id,
            fee_usd=fee,
            liquidity=liquidity,
            strategy="late_edge",
        )
        self.store.record_fill(
            market_slug=market.market_slug,
            condition_id=market.condition_id,
            side=decision.side,
            token_id=decision.token_id,
            size=float(filled_size),
            price=float(avg_price),
            fee_usd=fee,
            liquidity=liquidity,
            strategy="late_edge",
            dry_run=not self.live,
            order_id=order_id,
            note=decision.reason,
        )
        note_fill(self.risk, float(filled_size) * float(avg_price))
        self.state.entered_markets.add(market.condition_id)
        self.store.log(
            "entry",
            {
                "position_id": pos_id,
                "side": decision.side,
                "price": avg_price,
                "size": filled_size,
                "fee_usd": fee,
                "edge": decision.net_edge,
                "status": status,
                "reason": decision.reason,
            },
            market.market_slug,
        )
        log.info(
            "%s ENTRY #%s %s %s@%.2f x%.0f fee=%.4f edge=%.4f",
            "LIVE" if self.live else "PAPER",
            pos_id,
            market.market_slug,
            decision.side,
            avg_price,
            filled_size,
            fee,
            decision.net_edge or 0.0,
        )

    def tick(self) -> None:
        self._reconcile_pending_orders()
        self._resolve_open()
        window_sec = int(getattr(self.cfg, "window_sec", 300) or 300)
        market = fetch_live_market(
            self.cfg.gamma_host,
            self.cfg.series_slug,
            window_sec=window_sec,
            slug_prefix=str(
                getattr(self.cfg, "market_slug_prefix", None) or "btc-updown-5m"
            ),
            clob_host=self.cfg.clob_host,
        )
        if market is None:
            eta = next_window_eta(window_sec=window_sec)
            log.info("no CLOB-tradable market; next window in %.0fs", eta)
            return

        if market.market_slug != self._last_market_slug:
            self._last_market_slug = market.market_slug
            log.info(
                "market %s | %s → %s | t_left=%.1fs",
                market.market_slug,
                fmt_utc(market.start_ts),
                fmt_utc(market.end_ts),
                market.t_remaining(),
            )

        # Verify that the market is configured for the official Chainlink
        # TWAP settlement source before using exchange prices as a signal.
        # The public feed itself is not authenticated here, so a missing or
        # non-60s TWAP declaration is treated as stale/unsafe and skipped.
        source = str(getattr(market, "resolution_source", "") or "").lower()
        if "data.chain.link" not in source or not bool(getattr(market, "twap_enabled", False)) or int(getattr(market, "twap_lookback_sec", 0) or 0) < 60:
            reason = "settlement_source_guard missing_chainlink_twap60"
            self.store.log("decision", {"action": "SKIP", "reason": reason, "resolution_source": market.resolution_source, "twap_lookback_sec": market.twap_lookback_sec}, market.market_slug)
            write_heartbeat(self.cfg.data_dir, mode=self._hb_mode, market_slug=market.market_slug, detail=reason, pnl_usd=self.risk.realized_pnl_usd, open_positions=self.risk.open_positions)
            return

        # Keep the configured minimum remaining time before settlement.  Do
        # not impose a 60s floor on a product whose legal entry window is
        # 15-60s, otherwise all late-edge buys are rejected at execution.
        safe_remaining = max(float(getattr(self.cfg, "min_t_remaining_sec", 15.0) or 15.0), 5.0)
        t_left = market.t_remaining()
        if t_left < safe_remaining:
            reason = f"active_window_guard t_left={t_left:.1f}s < {safe_remaining:.0f}s"
            self.store.log("decision", {"action": "SKIP", "reason": reason, "t_left": t_left, "market_status": market.clob_status_reason}, market.market_slug)
            write_heartbeat(self.cfg.data_dir, mode=self._hb_mode, market_slug=market.market_slug, detail=reason, pnl_usd=self.risk.realized_pnl_usd, open_positions=self.risk.open_positions)
            return

        self._market_fee_rate = market.fee_rate if market.fee_rate is not None else self.cfg.taker_fee_rate
        up = fetch_book(self.cfg.clob_host, market.up_token, expected_market=market.condition_id, expected_asset_id=market.up_token, depth_levels=10)
        down = fetch_book(self.cfg.clob_host, market.down_token, expected_market=market.condition_id, expected_asset_id=market.down_token, depth_levels=10)
        asset = str(getattr(self.cfg, "crypto_asset", "btc") or "btc").lower()
        max_spread_ticks = {"xrp": 4.0, "bnb": 5.0, "sol": 8.0}.get(asset, 10.0)
        target_size = max(float(getattr(self.cfg, "order_shares", 5.0)), float(market.min_size), 5.0)
        guard_reasons = [
            book_rejection_reason(up, expected_market=market.condition_id, expected_asset_id=market.up_token, target_size=target_size, max_age_sec=3.0, depth_multiple=2.0, max_spread_ticks=max_spread_ticks, tick_size=market.tick_size),
            book_rejection_reason(down, expected_market=market.condition_id, expected_asset_id=market.down_token, target_size=target_size, max_age_sec=3.0, depth_multiple=2.0, max_spread_ticks=max_spread_ticks, tick_size=market.tick_size),
        ]
        guard_reasons = [r for r in guard_reasons if r]
        if guard_reasons:
            reason = "book_guard " + ";".join(guard_reasons)
            self.store.log("decision", {"action": "SKIP", "reason": reason, "t_left": t_left, "up_age": up.age_sec, "down_age": down.age_sec, "up_depth": up.total_ask_depth, "down_depth": down.total_ask_depth, "up_spread": up.spread, "down_spread": down.spread, "fee_rate": self._fee_rate()}, market.market_slug)
            write_heartbeat(self.cfg.data_dir, mode=self._hb_mode, market_slug=market.market_slug, detail=reason[:200], pnl_usd=self.risk.realized_pnl_usd, open_positions=self.risk.open_positions)
            return

        signal = None
        try:
            signal = fetch_btc_signal(self.cfg, market)
        except Exception as exc:  # noqa: BLE001
            log.warning("btc signal error: %s", exc)

        already = any(
            r["condition_id"] == market.condition_id for r in self.store.open_rows()
        ) or self.store.has_pending_condition(market.condition_id)
        effective_cfg = replace(self.cfg, taker_fee_rate=self._fee_rate())
        decision = decide(
            effective_cfg,
            market,
            up,
            down,
            signal,
            self.state,
            already_in_market=already,
            db_path=self.store.path,
        )
        self.store.log(
            "decision",
            {
                "action": decision.action,
                "side": decision.side,
                "price": decision.price,
                "size": decision.size,
                "edge": decision.net_edge,
                "reason": decision.reason,
                "up_ask": up.best_ask,
                "down_ask": down.best_ask,
                "signal": signal.describe() if signal else None,
                "t_left": market.t_remaining(),
                "fee_rate": self._fee_rate(),
                "book_age_sec": {"up": up.age_sec, "down": down.age_sec},
                "book_depth": {"up_ask": up.total_ask_depth, "down_ask": down.total_ask_depth},
                "book_spread": {"up": up.spread, "down": down.spread},
            },
            market.market_slug,
        )

        write_heartbeat(
            self.cfg.data_dir,
            mode=self._hb_mode,
            market_slug=market.market_slug,
            detail=decision.reason[:200],
            pnl_usd=self.risk.realized_pnl_usd,
            open_positions=self.risk.open_positions,
        )

        if decision.action == "BUY":
            self._execute(market, decision)
        elif decision.action == "HOLD":
            log.debug("%s", decision.reason)
        else:
            log.info(
                "SKIP %s | up=%s dn=%s | %s",
                market.market_slug,
                up.best_ask,
                down.best_ask,
                decision.reason,
            )

    def run(self, *, once: bool = False) -> None:
        log.info(
            "starting btc5m v%s mode=%s entry_window=%.0f-%.0fs edge>=%.3f",
            __import__("btc5m").__version__,
            "LIVE" if self.live else "PAPER",
            self.cfg.min_t_remaining_sec,
            self.cfg.entry_window_sec,
            self.cfg.min_net_edge,
        )
        while True:
            try:
                self.tick()
            except Exception:  # noqa: BLE001
                log.exception("tick failed")
            if once:
                return
            time.sleep(self.cfg.poll_interval_sec)
