"""Explicit position lifecycle for Paper expiry and Live redemption.

The late-edge strategies buy a token late in a market window.  Paper positions
are settled at market expiry and do not create a SELL order.  Live positions
need an additional redemption acknowledgement before the position can be
considered economically closed.  This module keeps those meanings explicit and
provides a small, deterministic state machine that can be used by the worker,
restart recovery and tests.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Optional


class LifecycleError(ValueError):
    """Raised when a position receives an event that is not valid for its state."""


class PositionPhase(str, Enum):
    OPEN = "open"
    RESOLVED = "resolved"
    PAPER_CLOSED = "paper_closed"
    RESOLVED_PENDING_REDEEM = "resolved_pending_redeem"
    REDEEM_SUBMITTED = "redeem_submitted"
    REDEEM_CONFIRMED = "redeem_confirmed"
    CLOSED = "closed"


class SettlementType(str, Enum):
    EXPIRY = "expiry"


@dataclass(frozen=True)
class PositionLifecycle:
    """A serialisable lifecycle snapshot for one position.

    ``mode`` is ``paper`` or ``live``.  A Paper position is complete only at
    ``PAPER_CLOSED``.  A winning Live position is complete at ``CLOSED`` after
    the redemption has been confirmed.  ``settlement_type`` remains explicit
    so historical records cannot be mixed into expiry-only statistics.
    """

    mode: str
    phase: PositionPhase = PositionPhase.OPEN
    settlement_type: SettlementType = SettlementType.EXPIRY
    resolution_source: Optional[str] = None
    winner: Optional[str] = None
    redeem_tx_id: Optional[str] = None

    def __post_init__(self) -> None:
        mode = str(self.mode).strip().lower()
        if mode not in {"paper", "live"}:
            raise LifecycleError(f"unsupported lifecycle mode: {self.mode!r}")
        object.__setattr__(self, "mode", mode)

    @property
    def is_terminal(self) -> bool:
        return self.phase in {PositionPhase.PAPER_CLOSED, PositionPhase.CLOSED}

    @property
    def creates_sell_order(self) -> bool:
        """Paper expiry never creates a SELL order."""
        return False


def resolution_key(position_id: int | str, resolution_source: str, winner: str) -> str:
    """Return a stable key for exactly-once resolution auditing."""
    return f"{position_id}:{str(resolution_source).strip()}:{str(winner).strip().upper()}"


def transition(
    state: PositionLifecycle,
    event: str,
    *,
    resolution_source: Optional[str] = None,
    winner: Optional[str] = None,
    transaction_id: Optional[str] = None,
    held_side: Optional[str] = None,
) -> PositionLifecycle:
    """Apply one lifecycle event and return the next immutable snapshot.

    Resolution and redemption events are idempotent.  Replaying the same
    event after a worker restart returns the current state.  Invalid event
    sequences raise ``LifecycleError`` so a caller can retain the position and
    retry instead of silently marking it closed.
    """
    event = str(event).strip().lower()

    if event in {"market_resolved", "resolve"}:
        if state.phase == PositionPhase.OPEN:
            # A losing Live token has no redeemable collateral.  When the
            # caller supplies the held side, it can move directly to resolved
            # and then close locally.  A winning Live token stays pending until
            # the Relayer redemption is acknowledged.
            live_winner = (
                state.mode == "live"
                and held_side is not None
                and winner is not None
                and str(held_side).upper() == str(winner).upper()
            )
            return replace(
                state,
                phase=(
                    PositionPhase.RESOLVED_PENDING_REDEEM
                    if state.mode == "live" and (held_side is None or live_winner)
                    else PositionPhase.RESOLVED
                ),
                resolution_source=resolution_source or state.resolution_source,
                winner=winner or state.winner,
            )
        if state.phase in {
            PositionPhase.RESOLVED,
            PositionPhase.RESOLVED_PENDING_REDEEM,
            PositionPhase.REDEEM_SUBMITTED,
            PositionPhase.REDEEM_CONFIRMED,
            PositionPhase.PAPER_CLOSED,
            PositionPhase.CLOSED,
        }:
            return state
        raise LifecycleError(f"cannot resolve from {state.phase.value}")

    if event in {"paper_settle", "expiry_settle"}:
        if state.mode != "paper":
            raise LifecycleError("paper settlement is only valid for Paper positions")
        if state.phase == PositionPhase.RESOLVED:
            return replace(state, phase=PositionPhase.PAPER_CLOSED)
        if state.phase == PositionPhase.PAPER_CLOSED:
            return state
        raise LifecycleError(f"cannot Paper-settle from {state.phase.value}")

    if event in {"redeem_submit", "redeem_submitted"}:
        if state.mode != "live":
            raise LifecycleError("redemption is only valid for Live positions")
        if state.phase in {PositionPhase.RESOLVED_PENDING_REDEEM, PositionPhase.REDEEM_SUBMITTED}:
            return replace(
                state,
                phase=PositionPhase.REDEEM_SUBMITTED,
                redeem_tx_id=transaction_id or state.redeem_tx_id,
            )
        if state.phase in {
            PositionPhase.RESOLVED,
            PositionPhase.REDEEM_CONFIRMED,
            PositionPhase.CLOSED,
        }:
            return state
        raise LifecycleError(f"cannot submit redemption from {state.phase.value}")

    if event in {"redeem_confirm", "redeem_confirmed"}:
        if state.mode != "live":
            raise LifecycleError("redemption is only valid for Live positions")
        if state.phase == PositionPhase.REDEEM_SUBMITTED:
            return replace(
                state,
                phase=PositionPhase.REDEEM_CONFIRMED,
                redeem_tx_id=transaction_id or state.redeem_tx_id,
            )
        if state.phase in {PositionPhase.REDEEM_CONFIRMED, PositionPhase.CLOSED}:
            return state
        raise LifecycleError(f"cannot confirm redemption from {state.phase.value}")

    if event in {"close", "closed"}:
        if state.mode == "paper":
            if state.phase == PositionPhase.PAPER_CLOSED:
                return state
            raise LifecycleError("Paper positions close through expiry settlement")
        if state.phase in {
            PositionPhase.RESOLVED,
            PositionPhase.REDEEM_CONFIRMED,
            PositionPhase.CLOSED,
        }:
            return replace(state, phase=PositionPhase.CLOSED)
        raise LifecycleError(f"cannot close Live position from {state.phase.value}")

    if event in {"early_exit", "sell", "stop_loss", "reversal_exit"}:
        raise LifecycleError(
            "early exit is disabled for expiry-only late-edge positions"
        )

    if event in {"redeem_failed", "redeem_retry"}:
        if state.mode != "live":
            raise LifecycleError("redemption retry is only valid for Live positions")
        if state.phase in {PositionPhase.RESOLVED_PENDING_REDEEM, PositionPhase.REDEEM_SUBMITTED}:
            return replace(state, phase=PositionPhase.RESOLVED_PENDING_REDEEM)
        if state.phase in {PositionPhase.REDEEM_CONFIRMED, PositionPhase.CLOSED}:
            return state
        raise LifecycleError(f"cannot retry redemption from {state.phase.value}")

    raise LifecycleError(f"unknown lifecycle event: {event!r}")

