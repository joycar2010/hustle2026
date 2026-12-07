"""Deterministic, side-effect-free replay helpers for ladder advisor proposals."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple


ALLOWED_LADDER_KEYS = {"enabled", "qtyLimit", "openPrice", "threshold"}
EPSILON = 1e-9


def _number(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non_finite")
    return number


def _enabled_ladders(ladders: Sequence[dict]) -> List[Dict[str, float]]:
    enabled = []
    for original_index, ladder in enumerate(ladders):
        if not bool(ladder.get("enabled", True)):
            continue
        enabled.append({
            "original_index": original_index,
            "qtyLimit": _number(ladder["qtyLimit"]),
            "openPrice": _number(ladder["openPrice"]),
            "threshold": _number(ladder["threshold"]),
        })
    return enabled


def validate_ladder_proposal(
    old: Sequence[dict],
    new: Sequence[dict],
    max_pct: Optional[float],
    min_gap: float,
    hard_cap_pct: float = 30.0,
) -> Optional[str]:
    """Return None for a safe cumulative-capacity proposal, else an error code."""
    if not isinstance(new, list) or len(new) != len(old):
        return "ladder_count_changed"

    cap = min(hard_cap_pct, max_pct) if max_pct is not None else hard_cap_pct
    for index, (old_ladder, new_ladder) in enumerate(zip(old, new)):
        if not isinstance(new_ladder, dict):
            return f"ladder{index}_not_object"
        if set(new_ladder) - ALLOWED_LADDER_KEYS:
            return f"ladder{index}_unknown_keys"
        if not ALLOWED_LADDER_KEYS.issubset(new_ladder):
            return f"ladder{index}_missing_keys"
        if bool(new_ladder.get("enabled", True)) != bool(old_ladder.get("enabled", True)):
            return f"ladder{index}_enabled_flip_forbidden"
        try:
            new_open = _number(new_ladder["openPrice"])
            old_open = _number(old_ladder["openPrice"])
            new_close = _number(new_ladder["threshold"])
            old_close = _number(old_ladder["threshold"])
            new_qty = _number(new_ladder["qtyLimit"])
            old_qty = _number(old_ladder["qtyLimit"])
        except (KeyError, TypeError, ValueError):
            return f"ladder{index}_bad_types"

        if new_qty < 0:
            return f"ladder{index}_negative_qty"
        if new_qty > old_qty + EPSILON:
            return f"ladder{index}_qty_increase"
        for field, new_value, old_value in (
            ("openPrice", new_open, old_open),
            ("threshold", new_close, old_close),
        ):
            base = max(abs(old_value), 0.5)
            pct = abs(new_value - old_value) / base * 100.0
            if pct > cap + EPSILON:
                return f"ladder{index}_{field}_change_{pct:.0f}pct_gt_{cap:.0f}"
        if new_open - new_close < min_gap - EPSILON:
            return f"ladder{index}_profit_gap_lt_costline_{min_gap}"

    try:
        old_enabled = _enabled_ladders(old)
        new_enabled = _enabled_ladders(new)
    except (KeyError, TypeError, ValueError):
        return "ladder_bad_types"
    if not new_enabled:
        return "no_enabled_ladders"

    for previous, current in zip(new_enabled, new_enabled[1:]):
        current_index = int(current["original_index"])
        if current["qtyLimit"] <= previous["qtyLimit"] + EPSILON:
            return f"ladder{current_index}_qty_not_strictly_increasing"
        if current["openPrice"] < previous["openPrice"] - EPSILON:
            return f"ladder{current_index}_openPrice_not_monotonic"
        if current["threshold"] < previous["threshold"] - EPSILON:
            return f"ladder{current_index}_threshold_not_monotonic"

    old_capacity = old_enabled[-1]["qtyLimit"] if old_enabled else 0.0
    new_capacity = new_enabled[-1]["qtyLimit"]
    if new_capacity > old_capacity + EPSILON:
        return "final_capacity_increase"
    return None


def proposal_fingerprint(
    user_id: str,
    pair_code: str,
    strategy_type: str,
    old_ladders: Sequence[dict],
    new_ladders: Sequence[dict],
) -> str:
    payload = {
        "user_id": str(user_id),
        "pair_code": pair_code,
        "strategy_type": strategy_type,
        "old_ladders": old_ladders,
        "new_ladders": new_ladders,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def _timestamp(value: Any) -> float:
    if isinstance(value, datetime):
        return value.timestamp()
    return float(value)


def _percentile(values: Sequence[float], percentile: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, int((len(ordered) - 1) * percentile))
    return ordered[index]


def _round(value: Optional[float], digits: int = 6) -> Optional[float]:
    return None if value is None else round(float(value), digits)


def replay_ladders(
    samples: Iterable[Tuple[Any, Any]],
    ladders: Sequence[dict],
    order_qty: float,
    opening_trigger_count: int,
    closing_trigger_count: int,
    cost_floor_per_unit: float,
) -> Dict[str, Any]:
    """Replay one direction using cumulative qtyLimit and one order batch per trigger."""
    points = sorted(
        [(_timestamp(timestamp), _number(spread)) for timestamp, spread in samples],
        key=lambda item: item[0],
    )
    enabled = _enabled_ladders(ladders)
    if not points or not enabled:
        return {
            "samples": len(points),
            "status": "insufficient_data" if not points else "no_enabled_ladders",
        }

    batch_qty = max(_number(order_qty), EPSILON)
    open_required = max(int(opening_trigger_count or 1), 1)
    close_required = max(int(closing_trigger_count or 1), 1)
    cost_floor = max(_number(cost_floor_per_unit), 0.0)
    capacity = enabled[-1]["qtyLimit"]

    ranges = []
    lower = 0.0
    for ladder in enabled:
        ranges.append((lower, ladder["qtyLimit"], ladder))
        lower = ladder["qtyLimit"]

    inventory: List[Dict[str, float]] = []
    position = 0.0
    peak_position = 0.0
    exposure_seconds = 0.0
    opening_counter = 0
    closing_counter = 0
    opened_qty = 0.0
    closed_qty = 0.0
    open_actions = 0
    close_actions = 0
    close_action_scores: List[float] = []
    holding_seconds: List[float] = []
    equity = 0.0
    equity_peak = 0.0
    max_drawdown = 0.0
    previous_time = points[0][0]

    for current_time, spread in points:
        delta_seconds = max(0.0, current_time - previous_time)
        exposure_seconds += position * delta_seconds
        if delta_seconds > 300:
            opening_counter = 0
            closing_counter = 0
        previous_time = current_time

        closing_range = None
        for lower, upper, ladder in reversed(ranges):
            if position > lower + EPSILON and spread <= ladder["threshold"] + EPSILON:
                closing_range = (lower, upper, ladder)
                break

        if closing_range is not None:
            closing_counter += 1
        else:
            closing_counter = 0

        if closing_range is not None and closing_counter >= close_required:
            lower, _upper, _ladder = closing_range
            quantity_to_close = min(batch_qty, position - lower)
            remaining = quantity_to_close
            action_score = 0.0
            while remaining > EPSILON and inventory:
                segment = inventory[0]
                quantity = min(remaining, segment["qty"])
                gross_edge = (segment["entry_spread"] - spread) * quantity
                score = gross_edge - cost_floor * quantity
                action_score += score
                equity += score
                holding_seconds.append(max(0.0, current_time - segment["opened_at"]))
                segment["qty"] -= quantity
                remaining -= quantity
                if segment["qty"] <= EPSILON:
                    inventory.pop(0)
            actually_closed = quantity_to_close - remaining
            position = max(0.0, position - actually_closed)
            closed_qty += actually_closed
            close_actions += 1
            close_action_scores.append(action_score)
            equity_peak = max(equity_peak, equity)
            max_drawdown = max(max_drawdown, equity_peak - equity)
            closing_counter = 0
            opening_counter = 0
            continue

        opening_range = None
        for lower, upper, ladder in ranges:
            if position < upper - EPSILON:
                opening_range = (lower, upper, ladder)
                break
        if opening_range is not None and spread >= opening_range[2]["openPrice"] - EPSILON:
            opening_counter += 1
        else:
            opening_counter = 0

        if opening_range is not None and opening_counter >= open_required:
            lower, upper, _ladder = opening_range
            quantity = min(batch_qty, upper - max(position, lower))
            if quantity > EPSILON:
                inventory.append({
                    "qty": quantity,
                    "entry_spread": spread,
                    "opened_at": current_time,
                })
                position += quantity
                opened_qty += quantity
                open_actions += 1
                peak_position = max(peak_position, position)
            opening_counter = 0

    start_time = points[0][0]
    end_time = points[-1][0]
    duration_seconds = max(end_time - start_time, 1.0)
    duration_days = duration_seconds / 86400.0
    net_per_day = equity / duration_days
    utilization = exposure_seconds / (capacity * duration_seconds) if capacity > EPSILON else 0.0
    profitable_closes = sum(1 for score in close_action_scores if score > 0)

    return {
        "status": "ok",
        "samples": len(points),
        "duration_hours": _round(duration_seconds / 3600.0, 3),
        "net_edge_after_cost_floor": _round(equity),
        "net_edge_per_day": _round(net_per_day),
        "net_edge_per_peak_inventory_day": _round(
            net_per_day / peak_position if peak_position > EPSILON else 0.0
        ),
        "max_drawdown_edge": _round(max_drawdown),
        "peak_inventory": _round(peak_position),
        "ending_inventory": _round(position),
        "inventory_utilization_pct": _round(utilization * 100.0, 3),
        "opened_qty": _round(opened_qty),
        "closed_qty": _round(closed_qty),
        "open_actions": open_actions,
        "close_actions": close_actions,
        "profitable_close_rate_pct": _round(
            profitable_closes / close_actions * 100.0 if close_actions else 0.0,
            3,
        ),
        "avg_holding_seconds": _round(
            sum(holding_seconds) / len(holding_seconds) if holding_seconds else None,
            3,
        ),
        "p95_holding_seconds": _round(_percentile(holding_seconds, 0.95), 3),
    }


def compare_replays(old_metrics: Dict[str, Any], new_metrics: Dict[str, Any]) -> Dict[str, Any]:
    keys = (
        "net_edge_per_day",
        "net_edge_per_peak_inventory_day",
        "max_drawdown_edge",
        "peak_inventory",
        "ending_inventory",
        "inventory_utilization_pct",
        "profitable_close_rate_pct",
        "avg_holding_seconds",
    )
    delta = {}
    for key in keys:
        old_value = old_metrics.get(key)
        new_value = new_metrics.get(key)
        delta[key] = (
            _round(float(new_value) - float(old_value))
            if old_value is not None and new_value is not None
            else None
        )
    return delta
