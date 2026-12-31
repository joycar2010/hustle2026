"""Main trading loop for Polymarket BTC 5-minute markets."""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

from btc5m.book import fetch_book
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
        # Keep BTC 5m on legacy heartbeat mode="late_edge"; others get a suffix.
        self._hb_mode = "late_edge" if key in {"btc5m", ""} else f"late_edge_{key}"
        self._hydrate_risk()

        if self.live:
            if not cfg.live_trading_enabled:
                raise RuntimeError(
                    "Refusing live mode: set LIVE_TRADING_ENABLED=true in .env"
                )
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

    def _hydrate_risk(self) -> None:
        day_start = datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()
        self.risk.roll_day()
        self.risk.realized_pnl_usd = self.store.day_realized_pnl(day_start)
        self.risk.open_positions = len(self.store.open_rows())

    def _redeem_winning_position(self, row, *, winner: str, market_slug: str) -> None:
        """Submit a guarded Relayer redemption after a confirmed winner.

        The late-edge Live strategy holds positions through market resolution.
        CLOB sell is intentionally not inferred here because there is no exit
        signal or executable quote after resolution. The existing Relayer
        adapter performs the signed Deposit Wallet envelope and is enabled only
        by the explicit environment approvals. Every attempt is journaled so a
        transport timeout is never silently retried as a duplicate transaction.
        """
        if not self.live or str(row["side"] or "").upper() != str(winner or "").upper():
            return
        position_id = int(row["id"])
        # Do not submit the same position twice if a worker is restarted after
        # the Relayer accepted a request but before the response was persisted.
        try:
            seen = self.store.conn.execute(
                "SELECT 1 FROM events WHERE kind IN ('redeem_submit_started','redeem_submitted') "
                "AND json_extract(payload, '$.position_id')=? LIMIT 1",
                (position_id,),
            ).fetchone()
        except Exception:
            seen = None
        if seen:
            return
        if str(os.environ.get("RELAYER_REDEEM_ENABLED", "")).strip().upper() != "YES":
            self.store.log("redeem_skipped", {"position_id": position_id, "reason": "RELAYER_REDEEM_ENABLED is not YES"}, market_slug)
            return
        if str(os.environ.get("REDEEM_APPROVED", "")).strip().upper() != "YES":
            self.store.log("redeem_skipped", {"position_id": position_id, "reason": "REDEEM_APPROVED is not YES"}, market_slug)
            return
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
            self.store.log("redeem_submit_started", {
                "position_id": position_id,
                "condition_id": candidate.condition_id,
                "token_id": candidate.token_id,
                "size": candidate.size,
                "proxy_wallet": candidate.proxy_wallet,
            }, market_slug)
            envelope = redeemer.build_wallet_envelope(candidate)
            result = redeemer.submit(candidate, request_body=envelope)
            self.store.log("redeem_submitted", {
                "position_id": position_id,
                "condition_id": candidate.condition_id,
                "transaction_id": result.get("transactionID"),
                "state": result.get("state"),
            }, market_slug)
            log.info("REDEEM SUBMITTED position=%s tx=%s state=%s", position_id, result.get("transactionID"), result.get("state"))
        except Exception as exc:
            # The started marker prevents an automatic duplicate after an
            # ambiguous POST. The event contains the operator-visible cause.
            self.store.log("redeem_submit_failed", {
                "position_id": position_id,
                "error": str(exc)[:500],
            }, market_slug)
            log.error("REDEEM FAILED position=%s: %s", position_id, exc)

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
            self.store.close_position(
                row["id"],
                exit_price=exit_price,
                pnl_usd=pnl,
                fee_usd=fee,
                pnl_net_usd=net,
            )
            # A winning Live token is settled through the signed Relayer path.
            # Losing tokens have no redeemable collateral and are only closed
            # in the local ledger.
            self._redeem_winning_position(row, winner=winner, market_slug=slug)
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
            try:
                result = place_buy_fok(
                    self.client,
                    token_id=decision.token_id,
                    price=float(decision.price),
                    size=float(filled_size),
                    tick_size=market.tick_size,
                    neg_risk=market.neg_risk,
                )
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

        fee = taker_fee_usd(float(avg_price), float(filled_size), self.cfg.taker_fee_rate)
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
        self._resolve_open()
        market = fetch_live_market(
            self.cfg.gamma_host,
            self.cfg.series_slug,
            window_sec=int(getattr(self.cfg, "window_sec", 300) or 300),
            slug_prefix=str(
                getattr(self.cfg, "market_slug_prefix", None) or "btc-updown-5m"
            ),
        )
        if market is None:
            eta = next_window_eta()
            log.info("no live market; next window in %.0fs", eta)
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

        up = fetch_book(self.cfg.clob_host, market.up_token)
        down = fetch_book(self.cfg.clob_host, market.down_token)

        signal = None
        try:
            signal = fetch_btc_signal(self.cfg, market)
        except Exception as exc:  # noqa: BLE001
            log.warning("btc signal error: %s", exc)

        already = any(
            r["condition_id"] == market.condition_id for r in self.store.open_rows()
        )
        decision = decide(
            self.cfg,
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
