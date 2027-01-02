"""Main trading loop for Polymarket BTC 5-minute markets."""
from __future__ import annotations

import logging
import os
import json
import time
import re
import urllib.request
from datetime import datetime, timezone
from typing import Optional

from btc5m.book import fetch_book
from btc5m.config import Config
from btc5m.capital_guard import CapitalGuard
from btc5m.fees import taker_fee_usd
from btc5m.heartbeat import write_heartbeat
from btc5m.markets import LiveMarket, fetch_live_market, fmt_utc, next_window_eta
from btc5m.resolver import gamma_resolution, paper_pnl
from btc5m.risk import RiskState, allowed_to_trade, note_fill, note_resolution
from btc5m.signal import fetch_btc_signal
from btc5m.store import Store
from btc5m.lifecycle import resolution_key
from btc5m.strategy import Decision, StrategyState, decide

log = logging.getLogger("btc5m")


class Engine:
    def __init__(self, cfg: Config, *, live: bool = False) -> None:
        self.cfg = cfg
        self.live = bool(live)

        # The A-late-edge-v2 and ETH5M lanes are expiry-only.  Refuse a
        # misconfigured worker instead of silently mixing early-exit PnL with
        # the expiry-settled ledger and dashboard statistics.
        if str(getattr(cfg, "mode", "late_edge")).strip().lower() == "late_edge":
            settlement_mode = str(
                getattr(cfg, "paper_settlement_mode", "expiry_only")
            ).strip().lower()
            if settlement_mode != "expiry_only":
                raise RuntimeError(
                    "late_edge requires PAPER_SETTLEMENT_MODE=expiry_only"
                )

        # ``--live`` is only an execution request.  Keep the independent
        # process gates here as well so a direct module invocation cannot
        # bypass the dashboard or the systemd launcher policy.  The launcher
        # exports these values explicitly after its read-only preflight.
        if self.live:
            paper_only = os.environ.get("PAPER_ONLY")
            if paper_only is None or str(paper_only).strip().lower() in {
                "1", "true", "yes", "on",
            }:
                raise RuntimeError("Refusing live mode: PAPER_ONLY=false is required")
            if str(os.environ.get("LIVE_EXECUTION_ENABLED", "")).strip().lower() not in {
                "1", "true", "yes", "on",
            }:
                raise RuntimeError(
                    "Refusing live mode: LIVE_EXECUTION_ENABLED=true is required"
                )
            if not bool(getattr(cfg, "live_trading_enabled", False)):
                raise RuntimeError(
                    "Refusing live mode: set LIVE_TRADING_ENABLED=true in .env"
                )
            canary_shares = float(getattr(cfg, "live_canary_max_shares", 5.0) or 0.0)
            if canary_shares <= 0:
                raise RuntimeError(
                    "Refusing live mode: LIVE_CANARY_MAX_SHARES must be positive"
                )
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
        self._live_order_attempts = self.store.live_order_attempt_count(key) if live else 0
        self.client = None
        self._last_market_slug: Optional[str] = None
        # Keep BTC 5m on legacy heartbeat mode="late_edge"; others get a suffix.
        self._hb_mode = "late_edge" if key in {"btc5m", ""} else f"late_edge_{key}"
        self._hydrate_risk()

        if self.live:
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

    def _execution_fee_rate(self) -> float:
        """Return the fee model for the selected execution lane.

        Live 5m markets currently report the 5% taker schedule in the
        official Data API. Paper keeps its configured backtest estimate.
        """
        if self.live:
            try:
                return float(os.environ.get("LIVE_TAKER_FEE_RATE", "0.05"))
            except (TypeError, ValueError):
                return 0.05
        return float(getattr(self.cfg, "taker_fee_rate", 0.05) or 0.05)

    def _hydrate_risk(self) -> None:
        day_start = datetime.now(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        ).timestamp()
        self.risk.roll_day()
        self.risk.realized_pnl_usd = self.store.day_realized_pnl(day_start)
        self.risk.open_positions = len(self.store.open_rows())

    def _reconcile_pending_orders(self) -> None:
        """Poll accepted delayed CLOB orders and materialize fills once.

        The pending ledger is durable, so a worker restart cannot cause the
        strategy to submit a second order for the same market while the first
        order is still being matched.
        """
        if not self.live or self.client is None:
            return
        from btc5m.orders import poll_order

        for pending in self.store.pending_orders():
            # Pending rows store the strategy outcome side (UP/DOWN), while
            # the original CLOB order is always a BUY.
            result = poll_order(self.client, str(pending["order_id"]), side="BUY")
            if result is None or result.status == "pending":
                continue
            # Some CLOB order responses report a fill size but omit the
            # matched average. Reconcile the read-only trade stream before
            # writing the position ledger, otherwise the requested limit can
            # be mistaken for the executed price.
            if result.status == "matched" and not result.avg_price:
                try:
                    from btc5m.orders import reconcile_recent_trade
                    reconciled = reconcile_recent_trade(
                        self.client, condition_id=str(pending["condition_id"]),
                        token_id=str(pending["token_id"]),
                        submitted_at=float(pending["created_ts"] or time.time()),
                        min_size=0.0, max_age_sec=90.0,
                        order_id=str(pending["order_id"]),
                    )
                except Exception:
                    reconciled = None
                if reconciled is not None and reconciled.avg_price:
                    result = reconciled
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
            fee = taker_fee_usd(price, size, self._execution_fee_rate())
            if self.store.has_position_condition(str(pending["condition_id"])):
                self.store.remove_pending_order(order_id, status="duplicate_market")
                self.store.log(
                    "duplicate_market_block",
                    {"condition_id": str(pending["condition_id"]), "order_id": order_id},
                    str(pending["market_slug"]),
                )
                continue
            pos_id = self.store.open_position(
                market_slug=str(pending["market_slug"]),
                condition_id=str(pending["condition_id"]),
                side=str(pending["side"]),
                token_id=str(pending["token_id"]),
                size=size,
                entry_price=price,
                dry_run=False,
                order_id=order_id,
                fee_usd=fee,
                liquidity="taker",
                strategy=str(pending["strategy"] or "late_edge"),
            )
            self.store.record_fill(
                market_slug=str(pending["market_slug"]),
                condition_id=str(pending["condition_id"]),
                side=str(pending["side"]),
                token_id=str(pending["token_id"]),
                size=size,
                price=price,
                fee_usd=fee,
                liquidity="taker",
                strategy=str(pending["strategy"] or "late_edge"),
                dry_run=False,
                order_id=order_id,
                note="filled after delayed CLOB response",
            )
            self.store.remove_pending_order(order_id, status="matched")
            self.store.log(
                "live_order_reconciled",
                {"position_id": pos_id, "order_id": order_id, "status": "matched", "filled": size, "price": price},
                str(pending["market_slug"]),
            )
            note_fill(self.risk, size * price)
            self.state.entered_markets.add(str(pending["condition_id"]))

    def _external_redeem_confirmed(self, row) -> bool:
        """Confirm a manual or external redemption from the Polygon token balance.

        Relayer success events can be missed when the redemption is completed
        outside this worker. A zero ERC-1155 balance for the winning token is
        sufficient to reconcile the local expiry ledger.
        """
        if not self.live:
            return False
        wallet = str(os.environ.get("DEPOSIT_WALLET_ADDRESS") or os.environ.get("FUNDER_ADDRESS") or "").strip()
        token_id = str(row["token_id"] or "").strip()
        rpc = str(os.environ.get("POLYGON_RPC_URL") or os.environ.get("POLYGON_RPC") or "").strip()
        if not wallet or not token_id or not rpc or not wallet.startswith("0x"):
            return False
        last_checked = getattr(self, "_last_chain_reconcile", {})
        now = time.time()
        position_id = int(row["id"])
        if now - float(last_checked.get(position_id, 0.0)) < 30.0:
            return False
        last_checked[position_id] = now
        self._last_chain_reconcile = last_checked
        data = "0x00fdd58e" + wallet[2:].lower().rjust(64, "0") + hex(int(token_id))[2:].rjust(64, "0")
        request = urllib.request.Request(
            rpc,
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": "0x4d97dcd97ec945f40cf65f87097ace5ea0476045", "data": data}, "latest"]}).encode(),
            headers={"content-type": "application/json"},
        )
        try:
            payload = json.load(urllib.request.urlopen(request, timeout=8))
            raw = payload.get("result") if isinstance(payload, dict) else None
            confirmed = isinstance(raw, str) and int(raw, 16) == 0
            if confirmed:
                log.info("EXTERNAL REDEEM CONFIRMED position=%s token_balance=0", position_id)
            return confirmed
        except Exception as exc:
            log.debug("external redeem balance check failed position=%s: %s", position_id, exc)
            return False

    def _redeem_winning_position(self, row, *, winner: str, market_slug: str) -> bool:
        """Submit a guarded Relayer redemption after a confirmed winner.

        The late-edge Live strategy holds positions through market resolution.
        CLOB sell is intentionally not inferred here because there is no exit
        signal or executable quote after resolution. The existing Relayer
        adapter performs the signed Deposit Wallet envelope and is enabled only
        by the explicit environment approvals. Every attempt is journaled so a
        transport timeout is never silently retried as a duplicate transaction.
        """
        if not self.live or str(row["side"] or "").upper() != str(winner or "").upper():
            return True
        position_id = int(row["id"])
        # A successful submit is terminal for this local position.  A failed
        # non-ambiguous build can be retried on the next tick, while an
        # ambiguous transport result remains held for operator reconciliation.
        try:
            submitted = self.store.conn.execute(
                "SELECT 1 FROM events WHERE kind='redeem_submitted' "
                "AND json_extract(payload, '$.position_id')=? LIMIT 1",
                (position_id,),
            ).fetchone()
        except Exception:
            submitted = None
        if submitted:
            return True
        try:
            last = self.store.conn.execute(
                "SELECT kind, payload FROM events "
                "WHERE json_extract(payload, '$.position_id')=? "
                "AND kind IN ('redeem_submit_started','redeem_submit_failed') "
                "ORDER BY id DESC LIMIT 1",
                (position_id,),
            ).fetchone()
        except Exception:
            last = None
        if last and last[0] == "redeem_submit_started":
            self.store.log(
                "redeem_pending",
                {"position_id": position_id, "reason": "previous redemption attempt is unresolved"},
                market_slug,
            )
            return False
        if last and last[0] == "redeem_submit_failed":
            try:
                failure = json.loads(last[1] or "{}")
            except (TypeError, ValueError):
                failure = {}
            if bool(failure.get("ambiguous")):
                self.store.log(
                    "redeem_pending",
                    {"position_id": position_id, "reason": "ambiguous Relayer response requires reconciliation"},
                    market_slug,
                )
                return False
            # Relayer quota/conflict/validation failures are deterministic and
            # must not be retried every five seconds. Keep the position open
            # and retry only after the recorded backoff window.
            try:
                retry_after_ts = float(failure.get("retry_after_ts") or 0.0)
            except (TypeError, ValueError):
                retry_after_ts = 0.0
            if retry_after_ts > time.time():
                return False
        if str(os.environ.get("RELAYER_REDEEM_ENABLED", "")).strip().upper() != "YES":
            self.store.log("redeem_skipped", {"position_id": position_id, "reason": "RELAYER_REDEEM_ENABLED is not YES"}, market_slug)
            return False
        if str(os.environ.get("REDEEM_APPROVED", "")).strip().upper() != "YES":
            self.store.log("redeem_skipped", {"position_id": position_id, "reason": "REDEEM_APPROVED is not YES"}, market_slug)
            return False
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
            return True
        except Exception as exc:
            # An ambiguous POST must never be retried automatically because the
            # Relayer may have accepted it. Deterministic build/config errors
            # remain retryable after the next tick.
            error_text = str(exc)
            lower_error = error_text.lower()
            ambiguous = any(token in lower_error for token in ("timeout", "timed out", "request exception", "connection"))
            retry_after_ts = 0.0
            if "http 429" in lower_error or "quota exceeded" in lower_error:
                match = re.search(r"resets\s+in\s+(\d+)\s*seconds", lower_error)
                delay = int(match.group(1)) if match else 3600
                retry_after_ts = time.time() + max(300, min(delay, 86400))
            elif "http 409" in lower_error or "http 422" in lower_error:
                retry_after_ts = time.time() + 300
            self.store.log("redeem_submit_failed", {
                "position_id": position_id,
                "error": error_text[:500],
                "ambiguous": ambiguous,
                "retry_after_ts": retry_after_ts,
            }, market_slug)
            log.error("REDEEM FAILED position=%s: %s", position_id, exc)
            return False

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
            # Late-edge Paper is expiry-only.  The position remains open until
            # the official Gamma result is closed and fresh after the market
            # end.  Spot-price deltas are deliberately excluded because they
            # can book a different winner than Polymarket's settlement source.
            try:
                resolution = gamma_resolution(self.cfg.gamma_host, closed)
            except Exception as exc:  # noqa: BLE001
                resolution = None
                resolution_error = f"Gamma request failed: {type(exc).__name__}"
            else:
                resolution_error = "official Gamma result unavailable or not fresh"
            if resolution is None or not resolution.fresh_for_market(closed):
                pending_key = f"resolution_pending:{row['id']}:{slug}"
                self.store.log(
                    "resolution_pending",
                    {
                        "position_id": row["id"],
                        "market_slug": slug,
                        "reason": resolution_error,
                        "settlement_type": "expiry",
                    },
                    market_slug=slug,
                    resolution_key=pending_key,
                )
                continue
            winner = resolution.winner
            resolution_source = resolution.source

            # A winning Live position is not economically settled until the
            # Relayer accepts the redemption. Keep it open when the submission
            # is blocked or fails so the worker can retry/reconcile instead of
            # silently losing the payout from the local ledger.
            if self.live and str(row["side"] or "").upper() == str(winner or "").upper():
                externally_redeemed = self._external_redeem_confirmed(row)
                if externally_redeemed:
                    self.store.log(
                        "redeem_reconciled",
                        {"position_id": row["id"], "winner": winner, "source": "polygon_erc1155_balance", "token_balance": 0},
                        market_slug=slug,
                        resolution_key=f"redeem_reconciled:{row['id']}:{winner}",
                    )
                elif not self._redeem_winning_position(row, winner=winner, market_slug=slug):
                    self.store.log(
                        "resolve_pending_redeem",
                        {"position_id": row["id"], "winner": winner},
                        market_slug=slug,
                        resolution_key=f"redeem_pending:{row['id']}:{resolution_source}:{winner}",
                    )
                    continue

            fee = float(row["fee_usd"] or 0.0)
            pnl = paper_pnl(row["side"], row["size"], row["entry_price"], winner)
            net = pnl - fee
            exit_price = 1.0 if row["side"].upper() == winner else 0.0
            rkey = resolution_key(int(row["id"]), resolution_source, str(winner))
            closed_now = self.store.close_position(
                row["id"],
                exit_price=exit_price,
                pnl_usd=pnl,
                fee_usd=fee,
                pnl_net_usd=net,
                settlement_type="expiry",
                resolution_source=resolution_source,
                resolution_key=rkey,
                close_reason="market_expiry",
            )
            if not closed_now:
                # A prior worker/restart already settled this position.
                # Avoid double-counting risk and duplicate resolution audits.
                continue
            # A winning Live token is settled through the signed Relayer path.
            # Losing tokens have no redeemable collateral and are only closed
            # in the local ledger.
            # Redemption was already accepted above for a winning Live token.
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
                    "settlement_type": "expiry",
                    "close_reason": "market_expiry",
                    "resolution_source": resolution_source,
                },
                market_slug=slug,
                resolution_key=rkey,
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
            daily_profit_limit_usd=float(getattr(self.cfg, "daily_profit_limit_usd", 0.0) or 0.0),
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
            canary_max_orders = min(max(int(getattr(self.cfg, "live_canary_max_orders", 1) or 1), 1), 5)
            if self._live_order_attempts >= canary_max_orders:
                reason = f"live canary order limit ({canary_max_orders}) reached"
                self.store.log("risk_block", {"reason": reason, "attempts": self._live_order_attempts}, market.market_slug)
                return
            canary_max_shares = float(getattr(self.cfg, "live_canary_max_shares", 5.0) or 5.0)
            requested_size = min(float(decision.size), canary_max_shares)
            if requested_size < float(getattr(market, "min_size", 5.0) or 5.0):
                self.store.log(
                    "risk_block",
                    {"reason": "LIVE_CANARY_MAX_SHARES below market minimum", "max_shares": canary_max_shares},
                    market.market_slug,
                )
                return
            # A single cross-worker lease covers balance, reserve, product and
            # global exposure caps during the CLOB admission call.
            lease = self.capital_guard.reserve(
                getattr(self.cfg, "product_key", "btc5m"),
                requested_size,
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
            # Persist before submission so a process restart cannot reset the
            # canary allowance and duplicate a product order.
            attempt_id = self.store.record_live_order_attempt(
                product_key=getattr(self.cfg, "product_key", "btc5m"),
                market_slug=market.market_slug,
                status="submitted",
                note="before CLOB place_buy_fok",
            )
            self._live_order_attempts += 1
            try:
                position_id = getattr(decision, "position_id", None) or (
                    market.up_position_id if str(decision.side or "").upper() == "UP"
                    else market.down_position_id
                ) if str(getattr(market, "market_version", "v1")).lower() == "v2" else None
                if str(getattr(market, "market_version", "v1")).lower() == "v2" and not position_id:
                    raise RuntimeError("Protocol V2 market missing position_id")
                result = place_buy_fok(
                    self.client,
                    token_id=decision.token_id,
                    position_id=position_id,
                    price=float(decision.price),
                    size=float(filled_size),
                    tick_size=market.tick_size,
                    neg_risk=market.neg_risk,
                    condition_id=market.condition_id,
                )
                keep_reservation = not bool(result.error) and result.filled_size > 0
                if result.filled_size > 0:
                    attempt_status = "matched"
                elif not bool(result.submitted):
                    attempt_status = "pre_submit_error"
                elif result.order_id:
                    attempt_status = "pending"
                else:
                    attempt_status = "post_submit_error"
                self.store.update_live_order_attempt(
                    attempt_id, status=attempt_status, order_id=result.order_id,
                    note=str(result.error or result.status or ""),
                )
            finally:
                lease.release(keep_reservation=keep_reservation)
            self.store.log(
                "live_order",
                {
                    "status": result.status,
                    "order_id": result.order_id,
                    "filled": result.filled_size,
                    "error": result.error,
                    "position_id": position_id,
                    "order_version": 3 if position_id else 2,
                    "raw": result.raw,
                },
                market.market_slug,
            )
            if result.order_id and result.filled_size <= 0 and str(result.status or "").upper() in {
                "DELAYED", "PENDING", "OPEN", "LIVE", "QUEUED",
            }:
                self.store.record_pending_order(
                    order_id=str(result.order_id), market_slug=market.market_slug,
                    condition_id=market.condition_id, side=str(decision.side),
                    token_id=str(decision.token_id), requested_size=float(filled_size),
                    requested_price=float(decision.price), fee_rate=float(self.cfg.taker_fee_rate),
                    strategy="late_edge",
                )
                self.store.log(
                    "live_order_pending",
                    {"order_id": result.order_id, "status": result.status, "requested_size": filled_size},
                    market.market_slug,
                )
                log.warning("LIVE ORDER DELAYED order=%s; persisted for reconciliation", result.order_id)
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

        fee = taker_fee_usd(float(avg_price), float(filled_size), self._execution_fee_rate())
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
                "order_asset_position_id": getattr(decision, "position_id", None),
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

        already = (
            any(r["condition_id"] == market.condition_id for r in self.store.open_rows())
            or self.store.has_pending_condition(market.condition_id)
            or self.store.has_position_condition(market.condition_id)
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
