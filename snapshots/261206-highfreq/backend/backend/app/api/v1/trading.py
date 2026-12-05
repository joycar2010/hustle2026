"""Trading history API endpoints"""
from fastapi import APIRouter, HTTPException, Query, Depends, Response, status
from typing import Optional, List
from datetime import datetime, date, timezone, timedelta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from pydantic import BaseModel
from app.core.security import get_current_user, get_current_user_id
from app.core.database import get_db, AsyncSessionLocal
from app.core.platform import PlatformId
from app.models.user import User
from app.models.order import OrderRecord
from app.models.account import Account
# Order executor service removed - manual trading disabled
# from app.services.order_executor import order_executor
from app.services.market_service import market_data_service
from app.services.strategy_status_pusher import status_pusher
from app.core.proxy_utils import build_proxy_url
import asyncio
import json
import time as _time_sf
try:
    import MetaTrader5 as mt5
    MT5_AVAILABLE = True
except ImportError:
    mt5 = None  # type: ignore
    MT5_AVAILABLE = False
import logging
import uuid

router = APIRouter()
logger = logging.getLogger(__name__)


def _get_pair_symbols(pair_code: str = "XAU"):
    """Get symbol names from hedging pair config, with fallback.

    Supports all pair codes (XAU, BXAU, ICXAU, XAG, BZ, CL, NG).
    """
    try:
        from app.services.hedging_pair_service import hedging_pair_service
        pair = hedging_pair_service.get_pair(pair_code)
        if pair:
            return pair.symbol_a.symbol, pair.symbol_b.symbol
    except Exception:
        pass
    return "XAUUSDT", "XAUUSD+"


def _get_hedging_pair_by_code(pair_code: str = "XAU"):
    """Get (symbol_a, symbol_b) tuple for a hedging pair code.

    Used by close_all, cancel_all, and realtime trading history endpoints.
    """
    try:
        from app.services.hedging_pair_service import hedging_pair_service
        pair = hedging_pair_service.get_pair(pair_code)
        if pair:
            return pair.symbol_a.symbol, pair.symbol_b.symbol
    except Exception:
        pass
    _fallbacks = {
        "XAU": ("XAUUSDT", "XAUUSD+"),
        "BXAU": ("XAUUSDT", "XAUUSD+"),
        "ICXAU": ("XAUUSDT", "XAUUSD"),
        "XAG": ("XAGUSDT", "XAGUSD"),
        "BZ": ("BZUSDT", "XBRUSD"),
        "CL": ("CLUSDT", "XTIUSD"),
        "NG": ("NATGASUSDT", "XNGUSD"),
    }
    return _fallbacks.get(pair_code, ("XAUUSDT", "XAUUSD+"))


def _build_stats(orders, accounts_map, enable_logging=True):
    """Build stats dict from a list of OrderRecord

    Args:
        orders: List of OrderRecord objects
        accounts_map: Dict mapping account_id to Account objects
        enable_logging: Whether to log detailed PnL calculation process

    Returns:
        Tuple of (stats_dict, account_trades, mt5_trades)
    """
    # Separate totals for Binance and MT5
    binance_volume = 0
    binance_amount = 0.0
    binance_buy_sell_amount = 0.0  # manual + strategy
    binance_task_amount = 0.0      # sync
    binance_fees = 0.0
    binance_realized_pnl = 0.0     # Realized profit/loss

    mt5_volume = 0
    mt5_amount = 0.0
    mt5_fees = 0.0
    mt5_realized_pnl = 0.0

    account_trades = []
    mt5_trades = []

    # Track positions for PnL calculation (支持做多和做空)
    # position structure: {qty: float, cost: float}
    # qty > 0: long position (做多), qty < 0: short position (做空)
    binance_positions = {}  # symbol -> {qty, cost}
    mt5_positions = {}

    # Valid order types for trading (exclude transfers and other non-trade types)
    valid_order_types = ['limit', 'market', 'stop', 'stop_limit', 'take_profit', 'take_profit_limit']

    # Exclude transfer-related order types and sides
    excluded_types = ['transfer', 'deposit', 'withdrawal', 'internal_transfer', 'funding', 'rebate']
    excluded_sides = ['transfer', 'deposit', 'withdrawal', 'funding']

    if enable_logging:
        logger.info(f"开始计算统计数据，共 {len(orders)} 笔订单")

    for order in orders:
        # Skip non-trade orders (transfers, deposits, withdrawals, etc.)
        if order.order_type and order.order_type.lower() not in valid_order_types:
            continue

        # Skip if order_type is explicitly a transfer type
        if order.order_type and order.order_type.lower() in excluded_types:
            continue

        # Skip if order_side indicates a transfer
        if order.order_side and order.order_side.lower() in excluded_sides:
            continue

        # Skip orders with zero quantity (likely system records)
        qty = order.filled_qty if order.filled_qty else order.qty
        if not qty or qty <= 0:
            continue

        acc = accounts_map.get(order.account_id)
        if not acc:
            continue

        # Explicitly check platform: 1=Binance, 2=Bybit
        is_binance = (acc.platform_id == 1)
        is_mt5 = (acc.platform_id == 2 and acc.is_mt5_account)

        # Skip if not Binance or MT5 (safety check)
        if not is_binance and not is_mt5:
            continue

        # Platform-specific symbol filtering
        _sym_a, _sym_b = _get_pair_symbols()
        if is_binance:
            if not order.symbol or order.symbol.upper() != _sym_a:
                continue
        elif is_mt5:
            if not order.symbol or order.symbol != _sym_b:
                continue

        amount = qty * (order.price or 0)

        # Skip orders with zero price (likely transfers or invalid records)
        if not order.price or order.price <= 0:
            continue

        # P0-0716 §3.3: 只用真实fee, 缺失=0且不再猜0.0002/0.0004。
        # 旧估算把免费maker(priceMatch=QUEUE+GTX, 显性佣金=0)按VIP0静态
        # 费率虚扣, 直接扭曲PnL; fee=0与fee缺失原本就该是两个状态 —
        # 本接口层面统一按0计入并靠账单对账兜真值, 不再制造假成本。
        fee = float(order.fee) if (order.fee is not None and order.fee > 0) else 0.0

        # Determine if this is a buy or sell order
        is_buy = order.order_side.lower() == 'buy'
        is_sell = order.order_side.lower() == 'sell'

        # Accumulate separately for each platform
        if is_mt5:
            mt5_volume += qty
            mt5_amount += amount
            mt5_fees += fee

            # Calculate MT5 realized PnL using FIFO method (支持做多和做空)
            symbol_key = order.symbol
            if symbol_key not in mt5_positions:
                mt5_positions[symbol_key] = {'qty': 0, 'cost': 0}

            position = mt5_positions[symbol_key]
            old_qty = position['qty']
            old_cost = position['cost']

            if is_buy:
                if position['qty'] >= 0:
                    # 做多：买入增加仓位
                    position['cost'] += amount
                    position['qty'] += qty
                    if enable_logging:
                        logger.info(f"[MT5] 做多买入 {order.symbol}: qty={qty}, price={order.price}, "
                                  f"仓位 {old_qty:.4f} -> {position['qty']:.4f}")
                else:
                    # 做空平仓：买入平掉空头仓位
                    close_qty = min(qty, abs(position['qty']))
                    avg_cost_price = abs(position['cost'] / position['qty']) if position['qty'] != 0 else 0
                    # 做空盈亏 = (开仓价 - 平仓价) × 数量 - 手续费
                    realized_pnl = (avg_cost_price - order.price) * close_qty - fee
                    mt5_realized_pnl += realized_pnl

                    if enable_logging:
                        logger.info(f"[MT5] 做空平仓 {order.symbol}: 平仓qty={close_qty}, 开仓均价={avg_cost_price:.2f}, "
                                  f"平仓价={order.price}, 盈亏={realized_pnl:.2f} USDT, "
                                  f"仓位 {old_qty:.4f} -> {position['qty'] + close_qty:.4f}")

                    # Update position
                    position['cost'] += avg_cost_price * close_qty
                    position['qty'] += close_qty

                    # 如果买入数量大于空头仓位，剩余部分转为做多
                    if qty > close_qty:
                        remaining_qty = qty - close_qty
                        position['cost'] += remaining_qty * order.price
                        position['qty'] += remaining_qty
                        if enable_logging:
                            logger.info(f"[MT5] 空头平仓后转做多 {order.symbol}: 剩余qty={remaining_qty}, "
                                      f"仓位 -> {position['qty']:.4f}")

            else:  # sell
                if position['qty'] <= 0:
                    # 做空：卖出增加空头仓位
                    position['cost'] -= amount
                    position['qty'] -= qty
                    if enable_logging:
                        logger.info(f"[MT5] 做空卖出 {order.symbol}: qty={qty}, price={order.price}, "
                                  f"仓位 {old_qty:.4f} -> {position['qty']:.4f}")
                else:
                    # 做多平仓：卖出平掉多头仓位
                    close_qty = min(qty, position['qty'])
                    avg_cost_price = position['cost'] / position['qty'] if position['qty'] > 0 else 0
                    # 做多盈亏 = (平仓价 - 开仓价) × 数量 - 手续费
                    realized_pnl = (order.price - avg_cost_price) * close_qty - fee
                    mt5_realized_pnl += realized_pnl

                    if enable_logging:
                        logger.info(f"[MT5] 做多平仓 {order.symbol}: 平仓qty={close_qty}, 开仓均价={avg_cost_price:.2f}, "
                                  f"平仓价={order.price}, 盈亏={realized_pnl:.2f} USDT, "
                                  f"仓位 {old_qty:.4f} -> {position['qty'] - close_qty:.4f}")

                    # Update position
                    position['cost'] -= avg_cost_price * close_qty
                    position['qty'] -= close_qty

                    # 如果卖出数量大于多头仓位，剩余部分转为做空
                    if qty > close_qty:
                        remaining_qty = qty - close_qty
                        position['cost'] -= remaining_qty * order.price
                        position['qty'] -= remaining_qty
                        if enable_logging:
                            logger.info(f"[MT5] 多头平仓后转做空 {order.symbol}: 剩余qty={remaining_qty}, "
                                      f"仓位 -> {position['qty']:.4f}")

        elif is_binance:
            binance_volume += qty
            binance_amount += amount
            binance_fees += fee

            # Separate buy/sell from task amounts based on source
            if order.source in ['manual', 'strategy']:
                binance_buy_sell_amount += amount
            elif order.source == 'sync':
                binance_task_amount += amount

            # Calculate Binance realized PnL using FIFO method (支持做多和做空)
            symbol_key = order.symbol
            if symbol_key not in binance_positions:
                binance_positions[symbol_key] = {'qty': 0, 'cost': 0}

            position = binance_positions[symbol_key]
            old_qty = position['qty']
            old_cost = position['cost']

            if is_buy:
                if position['qty'] >= 0:
                    # 做多：买入增加仓位
                    position['cost'] += amount
                    position['qty'] += qty
                    if enable_logging:
                        logger.info(f"[Binance] 做多买入 {order.symbol}: qty={qty}, price={order.price}, "
                                  f"仓位 {old_qty:.4f} -> {position['qty']:.4f}")
                else:
                    # 做空平仓：买入平掉空头仓位
                    close_qty = min(qty, abs(position['qty']))
                    avg_cost_price = abs(position['cost'] / position['qty']) if position['qty'] != 0 else 0
                    # 做空盈亏 = (开仓价 - 平仓价) × 数量 - 手续费
                    realized_pnl = (avg_cost_price - order.price) * close_qty - fee
                    binance_realized_pnl += realized_pnl

                    if enable_logging:
                        logger.info(f"[Binance] 做空平仓 {order.symbol}: 平仓qty={close_qty}, 开仓均价={avg_cost_price:.2f}, "
                                  f"平仓价={order.price}, 盈亏={realized_pnl:.2f} USDT, "
                                  f"仓位 {old_qty:.4f} -> {position['qty'] + close_qty:.4f}")

                    # Update position
                    position['cost'] += avg_cost_price * close_qty
                    position['qty'] += close_qty

                    # 如果买入数量大于空头仓位，剩余部分转为做多
                    if qty > close_qty:
                        remaining_qty = qty - close_qty
                        position['cost'] += remaining_qty * order.price
                        position['qty'] += remaining_qty
                        if enable_logging:
                            logger.info(f"[Binance] 空头平仓后转做多 {order.symbol}: 剩余qty={remaining_qty}, "
                                      f"仓位 -> {position['qty']:.4f}")

            else:  # sell
                if position['qty'] <= 0:
                    # 做空：卖出增加空头仓位
                    position['cost'] -= amount
                    position['qty'] -= qty
                    if enable_logging:
                        logger.info(f"[Binance] 做空卖出 {order.symbol}: qty={qty}, price={order.price}, "
                                  f"仓位 {old_qty:.4f} -> {position['qty']:.4f}")
                else:
                    # 做多平仓：卖出平掉多头仓位
                    close_qty = min(qty, position['qty'])
                    avg_cost_price = position['cost'] / position['qty'] if position['qty'] > 0 else 0
                    # 做多盈亏 = (平仓价 - 开仓价) × 数量 - 手续费
                    realized_pnl = (order.price - avg_cost_price) * close_qty - fee
                    binance_realized_pnl += realized_pnl

                    if enable_logging:
                        logger.info(f"[Binance] 做多平仓 {order.symbol}: 平仓qty={close_qty}, 开仓均价={avg_cost_price:.2f}, "
                                  f"平仓价={order.price}, 盈亏={realized_pnl:.2f} USDT, "
                                  f"仓位 {old_qty:.4f} -> {position['qty'] - close_qty:.4f}")

                    # Update position
                    position['cost'] -= avg_cost_price * close_qty
                    position['qty'] -= close_qty

                    # 如果卖出数量大于多头仓位，剩余部分转为做空
                    if qty > close_qty:
                        remaining_qty = qty - close_qty
                        position['cost'] -= remaining_qty * order.price
                        position['qty'] -= remaining_qty
                        if enable_logging:
                            logger.info(f"[Binance] 多头平仓后转做空 {order.symbol}: 剩余qty={remaining_qty}, "
                                      f"仓位 -> {position['qty']:.4f}")

        trade = {
            "id": str(order.order_id),
            "timestamp": order.create_time.isoformat() if order.create_time else None,
            "symbol": order.symbol,
            "side": order.order_side,
            "quantity": qty,
            "price": order.price or 0,
            "fee": fee,
            "status": order.status,
            "account_name": acc.account_name,
            "platform": "对冲账户" if is_mt5 else "主账号",
        }
        if is_mt5:
            mt5_trades.append(trade)
        elif is_binance:
            account_trades.append(trade)

    binance_return = binance_amount * 0.001  # simplified estimate
    mt5_return = mt5_amount * 0.001

    if enable_logging:
        logger.info(f"统计计算完成:")
        logger.info(f"  [Binance] 总交易量={binance_volume:.4f}, 总金额={binance_amount:.2f} USDT, "
                   f"手续费={binance_fees:.2f} USDT, 已实现盈亏={binance_realized_pnl:.2f} USDT")
        logger.info(f"  [MT5] 总交易量={mt5_volume:.4f}, 总金额={mt5_amount:.2f} USDT, "
                   f"手续费={mt5_fees:.2f} USDT, 已实现盈亏={mt5_realized_pnl:.2f} USDT")

        # Log remaining positions
        for symbol, pos in binance_positions.items():
            if abs(pos['qty']) > 0.0001:
                position_type = "做多" if pos['qty'] > 0 else "做空"
                logger.info(f"  [Binance] {symbol} 剩余{position_type}仓位: {abs(pos['qty']):.4f}, "
                           f"成本: {abs(pos['cost']):.2f} USDT")

        for symbol, pos in mt5_positions.items():
            if abs(pos['qty']) > 0.0001:
                position_type = "做多" if pos['qty'] > 0 else "做空"
                logger.info(f"  [MT5] {symbol} 剩余{position_type}仓位: {abs(pos['qty']):.4f}, "
                           f"成本: {abs(pos['cost']):.2f} USDT")

    stats = {
        # Binance statistics
        "totalVolume": round(binance_volume, 4),
        "totalAmount": round(binance_amount, 2),
        "buySellAmount": round(binance_buy_sell_amount, 2),
        "taskAmount": round(binance_task_amount, 2),
        "totalFees": round(binance_fees, 2),
        "realizedPnL": round(binance_realized_pnl, 2),  # 已实现盈亏
        "overnightFees": 0.0,
        # MT5 statistics
        "marketFundingRate": 0.0,
        "mt5OvernightFee": 0.0,
        "marketFee": round(binance_fees, 2),
        "mt5Fee": round(mt5_fees, 2),
        "mt5RealizedPnL": round(mt5_realized_pnl, 2),  # MT5已实现盈亏
        "peRatio": round((binance_return / binance_amount * 100) if binance_amount else 0, 2),
        "mt5TodayReturn": round(mt5_return, 2),
        "totalReturnProfit": round(binance_return + mt5_return, 2),
    }
    return stats, account_trades, mt5_trades


async def _get_user_accounts(db, user_id):
    result = await db.execute(
        select(Account).filter(Account.user_id == user_id)
    )
    accounts = result.scalars().all()
    return accounts, {acc.account_id: acc for acc in accounts}


@router.get("/history")
async def get_trading_history(
    date: Optional[str] = Query(default=None, description="Query date in YYYY-MM-DD format"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get trading history for a specific date"""
    try:
        accounts, accounts_map = await _get_user_accounts(db, current_user.user_id)
        if not accounts:
            return {"stats": _build_stats([], {}, enable_logging=False)[0], "accountTrades": [], "mt5Trades": []}

        account_ids = [acc.account_id for acc in accounts]
        query = select(OrderRecord).filter(
            OrderRecord.account_id.in_(account_ids),
        )

        if date:
            try:
                # Parse date string as UTC date (naive datetime for DB comparison)
                query_datetime_start = datetime.strptime(date, "%Y-%m-%d")
                query_datetime_end = query_datetime_start + timedelta(days=1)
                # Filter by UTC datetime range to avoid database timezone issues
                query = query.filter(
                    OrderRecord.create_time >= query_datetime_start,
                    OrderRecord.create_time < query_datetime_end
                )
            except ValueError:
                pass

        query = query.order_by(OrderRecord.create_time.asc())  # 升序：FIFO计算需要按时间顺序
        result = await db.execute(query)
        orders = result.scalars().all()

        # Enable logging for single date queries (usually smaller dataset)
        stats, account_trades, mt5_trades = _build_stats(orders, accounts_map, enable_logging=True)
        return {"stats": stats, "accountTrades": account_trades, "mt5Trades": mt5_trades}
    except Exception as e:
        logger.error(f"Error in get_trading_history: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/history/all")
async def get_all_trading_history(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get all trading history with performance optimization for large datasets"""
    try:
        accounts, accounts_map = await _get_user_accounts(db, current_user.user_id)
        if not accounts:
            return {"stats": _build_stats([], {}, enable_logging=False)[0], "accountTrades": [], "mt5Trades": []}

        account_ids = [acc.account_id for acc in accounts]

        # First, count total orders to determine if we need batch processing
        count_query = select(func.count(OrderRecord.order_id)).filter(
            OrderRecord.account_id.in_(account_ids),
        )
        count_result = await db.execute(count_query)
        total_orders = count_result.scalar()

        logger.info(f"查询全部交易历史，共 {total_orders} 笔订单")

        # Performance optimization: Use batch processing for large datasets
        BATCH_SIZE = 5000  # Process 5000 orders at a time

        if total_orders > BATCH_SIZE:
            logger.info(f"数据量较大 ({total_orders} 笔)，启用分批处理模式 (批次大小: {BATCH_SIZE})")

            # Process in batches using offset/limit
            all_orders = []
            for offset in range(0, total_orders, BATCH_SIZE):
                batch_query = select(OrderRecord).filter(
                    OrderRecord.account_id.in_(account_ids),
                ).order_by(OrderRecord.create_time.asc()).offset(offset).limit(BATCH_SIZE)

                batch_result = await db.execute(batch_query)
                batch_orders = batch_result.scalars().all()
                all_orders.extend(batch_orders)

                logger.info(f"已加载 {len(all_orders)}/{total_orders} 笔订单")

            # Disable detailed logging for large datasets to improve performance
            stats, account_trades, mt5_trades = _build_stats(all_orders, accounts_map, enable_logging=False)
            logger.info(f"大数据集处理完成: Binance盈亏={stats['realizedPnL']:.2f} USDT, "
                       f"MT5盈亏={stats['mt5RealizedPnL']:.2f} USDT")
        else:
            # For smaller datasets, load all at once with detailed logging
            result = await db.execute(
                select(OrderRecord)
                .filter(
                    OrderRecord.account_id.in_(account_ids),
                )
                .order_by(OrderRecord.create_time.asc())
            )
            orders = result.scalars().all()

            # Enable detailed logging for smaller datasets
            stats, account_trades, mt5_trades = _build_stats(orders, accounts_map, enable_logging=True)

        return {"stats": stats, "accountTrades": account_trades, "mt5Trades": mt5_trades}
    except Exception as e:
        logger.error(f"Error in get_all_trading_history: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/history/all")
async def delete_all_trading_history(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Delete all trading history"""
    try:
        accounts, _ = await _get_user_accounts(db, current_user.user_id)
        if not accounts:
            return {"message": "No data to delete"}

        account_ids = [acc.account_id for acc in accounts]
        result = await db.execute(
            select(OrderRecord).filter(OrderRecord.account_id.in_(account_ids))
        )
        orders = result.scalars().all()
        for order in orders:
            await db.delete(order)
        await db.commit()
        return {"message": "All trading history deleted successfully"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/orders")
async def get_recent_orders(
    limit: int = Query(default=50, le=200, description="Maximum number of orders to return"),
    source: Optional[str] = Query(default=None, description="Filter by source: manual, strategy, sync"),
    status: Optional[str] = Query(default=None, description="Filter by status: new, pending, filled, canceled (comma-separated)"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get recent orders for the current user"""
    try:
        accounts, accounts_map = await _get_user_accounts(db, current_user.user_id)
        if not accounts:
            return []

        account_ids = list(accounts_map.keys())
        query = select(OrderRecord).filter(OrderRecord.account_id.in_(account_ids))

        # Filter by source if specified
        if source:
            query = query.filter(OrderRecord.source == source)

        # Filter by status if specified
        if status:
            status_list = [s.strip() for s in status.split(',')]
            query = query.filter(OrderRecord.status.in_(status_list))

        query = query.order_by(OrderRecord.create_time.desc()).limit(limit)
        result = await db.execute(query)
        orders = result.scalars().all()

        result_list = []
        for order in orders:
            acc = accounts_map.get(order.account_id)
            platform_name = "Unknown"
            if acc:
                if acc.platform_id == 1:
                    platform_name = "主账号"
                elif acc.platform_id == 2:
                    platform_name = "对冲账户"

            result_list.append({
                "id": str(order.order_id),
                "timestamp": order.create_time.isoformat() if order.create_time else None,
                "exchange": platform_name,
                "side": order.order_side,
                "quantity": order.qty,
                "price": order.price,
                "status": order.status,
                "symbol": order.symbol,
                "source": order.source,
            })

        return result_list
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/orders/realtime")
async def get_realtime_pending_orders(
    status: Optional[str] = Query(default="new,pending", description="订单状态过滤: new,pending | filled | canceled,cancelled | all"),
    source: Optional[str] = Query(default=None, description="来源过滤: strategy | manual"),
    limit: int = Query(default=50, ge=1, le=200, description="返回条数"),
    days: int = Query(default=7, ge=1, le=90, description="历史查询天数（仅状态非挂单中时有效）"),
    pair_code: Optional[str] = Query(default=None, description="可选：按当前产品对过滤对应的平台 symbol"),
    current_user: User = Depends(get_current_user),
):
    """Real-time order list across all user accounts that have a REST
    open-orders endpoint: Binance (1), Bybit (2), Gate.io (4), OKX (5).

    When pair_code is provided, each account is filtered to that platform's
    A-side symbol for the pair (e.g. XAU → Binance XAUUSDT, GBXAU → Gate
    XAU_USDT, OBXAU → OKX XAU-USDT-SWAP). If omitted, we list across all
    symbols for that account (Bybit/Gate/OKX) or default to the pair's
    platform symbol where the exchange requires a symbol filter (Binance).

    status=new,pending  → currently-open orders (fastest path per platform)
    status=filled/canceled/all → Binance-only historical query (existing
        behaviour preserved, other platforms return only their open orders).
    """
    import time as _time
    try:
        from app.utils.time_utils import utc_ms_to_beijing
        from app.services.binance_client import BinanceFuturesClient
        from app.services.bybit_client import BybitV5Client
        from app.services.gateio_client import GateioFuturesClient
        from app.services.okx_client import OKXClient
        from app.services.hedging_pair_service import hedging_pair_service

        # 短会话仅取账户列表后即归还连接；下面的 _collect_*(逐账户交易所 REST 拉单，
        # 高频轮询端点)不再持有 DB 连接，避免 idle-in-transaction 堆积打爆连接池。
        async with AsyncSessionLocal() as _db:
            accounts, accounts_map = await _get_user_accounts(_db, current_user.user_id)
        if not accounts:
            return []

        status_list = [s.strip().upper() for s in (status or "").split(",") if s.strip()]
        want_open = any(s in ("NEW", "PENDING") for s in status_list)

        # Resolve per-platform symbol filter when pair_code is given.
        # Only the A-side counts here (dashboard shows the 主账号 card).
        symbol_a_for_pid: dict = {}
        if pair_code:
            try:
                pair = hedging_pair_service.get_pair(pair_code)
                if pair:
                    symbol_a_for_pid[pair.symbol_a.platform_id] = pair.symbol_a.symbol
            except Exception:
                pass

        result_orders: list = []

        async def _collect_binance(account, sym_filter):
            client = BinanceFuturesClient(
                account.api_key, account.api_secret,
                proxy_url=build_proxy_url(account.proxy_config)
            )
            try:
                target_symbol = sym_filter or "XAUUSDT"
                if want_open:
                    raw_orders = await client.get_open_orders(symbol=target_symbol)
                else:
                    end_ms = int(_time.time() * 1000)
                    start_ms = end_ms - days * 86400 * 1000
                    raw_orders = await client.get_all_orders(
                        symbol=target_symbol, start_time=start_ms, limit=min(limit * 3, 500)
                    )
                    if status_list and "ALL" not in status_list:
                        target = set(status_list)
                        if "CANCELED" in target or "CANCELLED" in target:
                            target.update({"CANCELED", "CANCELLED"})
                        raw_orders = [o for o in raw_orders if o.get("status", "").upper() in target]
                for order in raw_orders:
                    ot = order.get("time", 0) or order.get("updateTime", 0)
                    s_raw = order.get("status", "").lower()
                    ui_status = (
                        "new" if s_raw == "new" else
                        "pending" if s_raw == "partially_filled" else
                        "filled" if s_raw == "filled" else
                        "canceled" if s_raw in ("canceled", "cancelled", "expired", "rejected") else s_raw
                    )
                    result_orders.append({
                        "id":         str(order.get("orderId", "")),
                        "timestamp":  utc_ms_to_beijing(ot),
                        "exchange":   "主账号",
                        "platform":   PlatformId.BINANCE.key,
                        "side":       order.get("side", "").lower(),
                        "quantity":   float(order.get("origQty") or order.get("qty", 0)),
                        "price":      float(order.get("price") or 0),
                        "status":     ui_status,
                        "symbol":     order.get("symbol", target_symbol),
                        "source":     ("manual" if str(order.get("clientOrderId", "") or "").startswith("m-")
                                       else "strategy" if str(order.get("clientOrderId", "") or "").startswith("s-")
                                       else "unknown"),
                        "filled_qty": float(order.get("executedQty") or 0),
                        "order_type": order.get("type", ""),
                    })
            except Exception as e:
                logger.error(f"Binance realtime orders error [{account.account_name}]: {e}")
            finally:
                await client.close()

        async def _collect_bybit(account, sym_filter):
            if not want_open:
                return  # Bybit historical not wired into this endpoint
            client = BybitV5Client(
                account.api_key, account.api_secret,
                proxy_url=build_proxy_url(account.proxy_config)
            )
            try:
                resp = await client.get_open_orders(
                    category="linear", symbol=sym_filter, limit=50
                )
                rows = (resp or {}).get("result", {}).get("list", []) or []
                for order in rows:
                    ms_raw = order.get("createdTime") or order.get("updatedTime") or 0
                    try:
                        ot_ms = int(ms_raw)
                    except (TypeError, ValueError):
                        ot_ms = 0
                    raw_status = str(order.get("orderStatus", "")).lower()
                    ui_status = (
                        "new" if raw_status in ("new", "untriggered") else
                        "pending" if raw_status in ("partiallyfilled", "partially_filled") else
                        "filled" if raw_status == "filled" else
                        "canceled" if raw_status in ("cancelled", "canceled", "rejected") else raw_status
                    )
                    result_orders.append({
                        "id":         str(order.get("orderId", "")),
                        "timestamp":  utc_ms_to_beijing(ot_ms),
                        "exchange":   "主账号",
                        "platform":   PlatformId.BYBIT.key,
                        "side":       str(order.get("side", "")).lower(),
                        "quantity":   float(order.get("qty") or 0),
                        "price":      float(order.get("price") or 0),
                        "status":     ui_status,
                        "symbol":     order.get("symbol", sym_filter or ""),
                        "source":     "strategy",
                        "filled_qty": float(order.get("cumExecQty") or 0),
                        "order_type": order.get("orderType", ""),
                    })
            except Exception as e:
                logger.error(f"Bybit realtime orders error [{account.account_name}]: {e}")
            finally:
                await client.close()

        async def _collect_gateio(account, sym_filter):
            if not want_open:
                return
            client = GateioFuturesClient(
                api_key=account.api_key, api_secret=account.api_secret,
                proxy_url=build_proxy_url(account.proxy_config),
            )
            try:
                rows = await client.list_open_orders(contract=sym_filter, limit=100)
                for order in rows or []:
                    ct = int(order.get("create_time", 0) or 0) * 1000
                    size_raw = order.get("size", 0)
                    try:
                        sz = float(size_raw)
                    except (TypeError, ValueError):
                        sz = 0.0
                    side = "buy" if sz > 0 else "sell" if sz < 0 else ""
                    raw_status = str(order.get("status", "")).lower()
                    ui_status = "new" if raw_status == "open" else raw_status
                    fill_left = float(order.get("left", 0) or 0)
                    filled = abs(sz) - abs(fill_left)
                    result_orders.append({
                        "id":         str(order.get("id", "")),
                        "timestamp":  utc_ms_to_beijing(ct),
                        "exchange":   "主账号",
                        "platform":   "gateio",
                        "side":       side,
                        "quantity":   abs(sz),
                        "price":      float(order.get("price") or 0),
                        "status":     ui_status,
                        "symbol":     order.get("contract", sym_filter or ""),
                        "source":     "strategy",
                        "filled_qty": filled if filled >= 0 else 0,
                        "order_type": order.get("tif", ""),
                    })
            except Exception as e:
                logger.error(f"Gate.io realtime orders error [{account.account_name}]: {e}")
            finally:
                await client.close()

        async def _collect_okx(account, sym_filter):
            if not want_open:
                return
            passphrase = getattr(account, "passphrase", None) or ""
            client = OKXClient(
                account.api_key, account.api_secret, passphrase,
                proxy_url=build_proxy_url(account.proxy_config),
            )
            try:
                # Cover both perpetual (SWAP) and dated futures (FUTURES) —
                # Gate doesn't need the split, OKX does. Two cheap calls.
                rows: list = []
                for inst_type in ("SWAP", "FUTURES"):
                    chunk = await client.get_open_orders(
                        inst_id=sym_filter, inst_type=inst_type, limit=100
                    )
                    rows.extend(chunk)
                for order in rows:
                    try:
                        ct_ms = int(order.get("cTime", 0) or 0)
                    except (TypeError, ValueError):
                        ct_ms = 0
                    side = str(order.get("side", "")).lower()
                    raw_state = str(order.get("state", "")).lower()
                    ui_status = (
                        "new" if raw_state == "live" else
                        "pending" if raw_state == "partially_filled" else
                        "filled" if raw_state == "filled" else
                        "canceled" if raw_state in ("canceled", "cancelled") else raw_state
                    )
                    result_orders.append({
                        "id":         str(order.get("ordId", "")),
                        "timestamp":  utc_ms_to_beijing(ct_ms),
                        "exchange":   "主账号",
                        "platform":   "okx",
                        "side":       side,
                        "quantity":   float(order.get("sz") or 0),
                        "price":      float(order.get("px") or 0),
                        "status":     ui_status,
                        "symbol":     order.get("instId", sym_filter or ""),
                        "source":     "strategy",
                        "filled_qty": float(order.get("accFillSz") or 0),
                        "order_type": order.get("ordType", ""),
                    })
            except Exception as e:
                logger.error(f"OKX realtime orders error [{account.account_name}]: {e}")
            finally:
                await client.close()

        for account in accounts:
            if not getattr(account, "is_active", True):
                continue
            if getattr(account, "is_mt5_account", False):
                # MT5 pending orders flow through mt5 position stream, not
                # through this endpoint.
                continue
            pid = account.platform_id
            sym_filter = symbol_a_for_pid.get(pid)
            if pid == 1:
                await _collect_binance(account, sym_filter)
            elif pid == 2:
                await _collect_bybit(account, sym_filter)
            elif pid == 4:
                await _collect_gateio(account, sym_filter)
            elif pid == 5:
                await _collect_okx(account, sym_filter)
            # pid == 3 (IC Markets / MT5-only): skip — no REST open-orders
            # concept.

        result_orders.sort(key=lambda x: x["timestamp"], reverse=True)
        return result_orders[:limit]

    except Exception as e:
        logger.error(f"Realtime pending orders error: {str(e)}", exc_info=True)
        return []

class PairOnlyRequest(BaseModel):
    pair_code: str = "XAU"  # current trading pair — routes to correct accounts
    request_id: Optional[str] = None  # client-supplied idempotency / WS-correlation id

class ManualOrderRequest(BaseModel):
    exchange: str  # "binance" or "bybit"
    pair_code: str = "XAU"  # current trading pair from frontend
    side: str      # "buy" or "sell"
    quantity: float
    account_id: Optional[str] = None
    price: Optional[float] = None  # custom price; None = auto (bid/ask)
    order_type: Optional[str] = None  # "maker" or "taker"; None = auto
    request_id: Optional[str] = None  # client-supplied idempotency / WS-correlation id
    confirm_duplicate: Optional[bool] = False  # True=用户已对"45s内重复开仓"二次确认, 放行





async def _push_position_after_trade(user_id: str):
    user_id = str(user_id)
    try:
        from app.tasks.broadcast_tasks import position_streamer
        await position_streamer.push_snapshot_for_user(user_id)
        async def _delayed():
            await asyncio.sleep(1.5)
            await position_streamer.push_snapshot_for_user(user_id)
        asyncio.create_task(_delayed())
    except Exception:
        pass

# ── Emergency manual-trading: single-flight + fire-and-forget infra ──
_manual_inflight: dict = {}        # (user_id, action, pair_code) -> expiry_monotonic
_MANUAL_INFLIGHT_TTL = 6.0
_manual_bg_tasks: set = set()

# ── 重复开仓二次确认(2026-06-26): 前端 inflight 防重入是第一道; 此为后端兜底第二道。
# 对【同用户+同交易所+同方向+同量+同对】的【手动开仓】, 在更长窗口内若再次提交且未带
# confirm_duplicate=True, 返回 409 + code=DUPLICATE_CONFIRM, 由前端弹"X秒内已下过相同单,
# 确认要再下一笔吗?"二次确认; 用户确认后带 confirm_duplicate=True 重发即放行。
# 仅作用于开仓(action='order'), 平仓/撤单不拦(平多次安全)。窗口比单飞6s长, 覆盖"相隔较久的
# 误触/重复提交"(实证 cq001 两笔 SELL 相隔101s)。
_MANUAL_DUP_WINDOW = 45.0
_manual_last_open: dict = {}       # fingerprint -> expiry_monotonic

def _manual_open_fingerprint(user_id, exchange, side, pair_code, quantity) -> tuple:
    try:
        _q = round(float(quantity), 4)
    except Exception:
        _q = quantity
    return (str(user_id), str(exchange), str(side), str(pair_code), _q)

def _check_manual_dup_open(fp) -> bool:
    """True=窗口内已有相同开仓指纹(应要求二次确认)。无副作用,不记录。"""
    now = _time_sf.monotonic()
    exp = _manual_last_open.get(fp)
    return bool(exp and exp > now)

def _record_manual_open(fp):
    now = _time_sf.monotonic()
    _manual_last_open[fp] = now + _MANUAL_DUP_WINDOW
    # 顺手清理过期项, 防 dict 无界增长
    if len(_manual_last_open) > 256:
        for _k in [k for k, v in _manual_last_open.items() if v <= now]:
            _manual_last_open.pop(_k, None)

def _claim_manual_inflight(user_id, action, pair_code) -> bool:
    now = _time_sf.monotonic()
    key = (str(user_id), action, str(pair_code))
    cur = _manual_inflight.get(key)
    if cur and cur > now:
        return False
    _manual_inflight[key] = now + _MANUAL_INFLIGHT_TTL
    return True

def _release_manual_inflight(user_id, action, pair_code):
    _manual_inflight.pop((str(user_id), action, str(pair_code)), None)

def _spawn_manual(coro):
    t = asyncio.create_task(coro)
    _manual_bg_tasks.add(t)
    t.add_done_callback(_manual_bg_tasks.discard)
    return t

async def _run_manual_execution(user_id, request_id, action, pair_code, legs_factory):
    user_id = str(user_id)
    success, results, err = False, [], None
    try:
        # 根因修复(2026-06-24): 给后台 _legs 加硬超时, 杜绝"代理/事件循环抖动致后台任务静默挂死、
        # 既不撤单也不回结果"(实测 cancel-all 14:00/14:02 静默未完成→按钮像失效→用户只能进币安App撤)。
        # 超时即按失败回推明确结果, 让前端永远有反馈(成功/失败-请重试), 绝不再静默死按钮。
        success, results = await asyncio.wait_for(legs_factory(), timeout=30.0)
        if not success and not err:
            # Preserve the exchange/bridge rejection in the WS result.  The
            # old code returned success=false with err=None, so the UI showed a
            # generic failure and hid Binance's actionable -4411 response.
            for _result in (results or []):
                if isinstance(_result, dict) and _result.get("error"):
                    err = str(_result["error"])
                    break
    except asyncio.TimeoutError:
        err = '执行超时(网络/代理抖动)，请重试'
        logger.error(f"[manual:{action}] legs timed out (30s) user={user_id} req={request_id}")
    except Exception as e:
        logger.error(f"[manual:{action}] background exec failed: {e}", exc_info=True)
        err = str(e)
    finally:
        _release_manual_inflight(user_id, action, pair_code)
    try:
        await status_pusher.push_manual_trade_result(user_id, request_id, action, bool(success), results, err)
    except Exception:
        pass
    try:
        await _push_position_after_trade(user_id)
    except Exception:
        pass

async def _resolve_manual_target_account(db, user_id, exchange, pair_code="XAU", *, strict_hedge=False):
    """Resolve the correct account for manual/emergency trading using pair-account binding.
    
    For Binance (A-side): use pair binding account_a_id
    For hedge (B-side): use pair binding account_b_id (platform varies by pair)
    pair_code must match current frontend pair selection to get the right account.
    """
    from sqlalchemy import text
    
    # Try pair-account binding first — MUST use the actual pair_code from frontend
    result = await db.execute(text("""
        SELECT account_a_id::text, account_b_id::text
        FROM user_pair_accounts
        WHERE user_id = :uid AND pair_code = :pc
    """), {"uid": str(user_id), "pc": pair_code})
    binding = result.fetchone()
    
    if not binding:
        logger.warning(f"[manual] No pair-account binding for user={user_id}, pair={pair_code}, exchange={exchange}")
        return None

    target_id = binding[0] if exchange == PlatformId.BINANCE.key else binding[1]
    if not target_id:
        logger.warning(f"[manual] Binding exists but account is null for pair={pair_code}")
        return None

    if strict_hedge and exchange != PlatformId.BINANCE.key:
        from app.services.cq002_xau_hedge_guard import applies, require_hedge_route
        if applies(user_id, pair_code):
            from app.core.shared_http import get_mt5_bridge_url
            route = await require_hedge_route(db, user_id, target_id)
            if get_mt5_bridge_url(str(target_id)).rstrip("/") != route.url:
                raise HTTPException(409, "cq002 的 XAU 对冲桥交易路由尚未同步")

    from app.models.account import Account as AccModel
    acc_result = await db.execute(
        select(AccModel).where(AccModel.account_id == target_id)
    )
    acc = acc_result.scalar_one_or_none()
    if not acc:
        logger.warning(f"[manual] Bound account {target_id} not found in accounts table")
    return acc

async def _close_mt5_hedge_by_ticket_aggregation(
    *,
    target_account,
    symbol: str,
    position_type: int,   # 0 = LONG (close with SELL), 1 = SHORT (close with BUY)
    requested_volume: float,
) -> dict:
    """Close MT5 positions on the hedge side by iterating over open tickets
    and calling the bridge's single-ticket close endpoint per ticket.

    Why:
        MT5 Bridge /mt5/position/close picks ONE ticket (closest to the
        requested volume) and then sends volume=req.volume which may exceed
        that ticket's volume → retcode=10014 INVALID_VOLUME. Closing ticket
        by ticket avoids this entirely.

    Returns:
        {
            "success": bool,
            "filled_volume": float,   # lots actually closed
            "remaining":     float,   # lots still open on requested side
            "details":       [{"ticket": 123, "volume": 0.09, "ok": true}, ...],
            "error":         Optional[str],
        }
    """
    import os, httpx, inspect as _inspect
    from app.models.mt5_client import MT5Client as MT5ClientModel
    from app.core.database import AsyncSessionLocal
    from sqlalchemy import select as _sa_select

    api_key = os.getenv("MT5_API_KEY", "")
    bridge_url = os.getenv("MT5_SERVICE_URL", "http://172.31.5.62:8002")

    # Resolve the per-account bridge URL (same logic as place_bybit_order).
    try:
        async with AsyncSessionLocal() as _db:
            _mc = (await _db.execute(
                _sa_select(MT5ClientModel)
                .where(MT5ClientModel.account_id == target_account.account_id)
                .where(MT5ClientModel.is_active == True)
                .where(MT5ClientModel.is_system_service == False)
                .order_by(MT5ClientModel.priority)
                .limit(1)
            )).scalar_one_or_none()
            if _mc and _mc.bridge_url:
                bridge_url = _mc.bridge_url
            elif _mc and _mc.bridge_service_port:
                bridge_url = f"http://172.31.5.62:{_mc.bridge_service_port}"
    except Exception as _e:
        logger.debug(f"[manual/close] bridge resolve error: {_e}")

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-Api-Key"] = api_key

    details = []
    filled = 0.0
    remaining_to_close = round(float(requested_volume), 2)

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            # 1) Snapshot current positions on the requested side.
            resp = await client.get(f"{bridge_url}/mt5/positions",
                                     params={"symbol": symbol}, headers=headers)
            if resp.status_code != 200:
                return {
                    "success": False,
                    "filled_volume": 0.0,
                    "remaining": 0.0,
                    "details": [],
                    "error": f"Bridge positions query {resp.status_code}: {resp.text[:120]}",
                }
            positions = resp.json().get("positions", []) or []
            side_positions = [p for p in positions if int(p.get("type", -1)) == position_type]
            side_positions.sort(key=lambda p: float(p.get("volume", 0)), reverse=True)

            total_side_volume = round(sum(float(p.get("volume", 0)) for p in side_positions), 2)
            if total_side_volume <= 0:
                return {
                    "success": False,
                    "filled_volume": 0.0,
                    "remaining": 0.0,
                    "details": [],
                    "error": f"No matching {('LONG' if position_type == 0 else 'SHORT')} positions for {symbol}",
                }

            # 2) Iterate tickets, close up to requested volume.
            close_side = "sell" if position_type == 0 else "buy"
            for p in side_positions:
                if remaining_to_close <= 0.0001:
                    break
                ticket = int(p.get("ticket") or 0)
                pos_vol = round(float(p.get("volume", 0)), 2)
                if ticket <= 0 or pos_vol <= 0:
                    continue
                close_vol = round(min(pos_vol, remaining_to_close), 2)
                payload = {
                    "symbol": symbol,
                    "side":   close_side,
                    "ticket": ticket,
                    "volume": close_vol,
                }
                logger.info(f"[manual/close] per-ticket close: {bridge_url}/mt5/position/close {payload}")
                r = await client.post(f"{bridge_url}/mt5/position/close", json=payload, headers=headers)
                ok = r.status_code == 200
                if ok:
                    filled = round(filled + close_vol, 4)
                    remaining_to_close = round(max(0.0, remaining_to_close - close_vol), 2)
                    details.append({"ticket": ticket, "volume": close_vol, "ok": True})
                else:
                    try:
                        err_body = r.json()
                        err_msg = err_body.get("detail", r.text)
                    except Exception:
                        err_msg = r.text[:120]
                    logger.warning(f"[manual/close] ticket {ticket} vol={close_vol} failed: {r.status_code} {err_msg}")
                    details.append({"ticket": ticket, "volume": close_vol, "ok": False, "error": str(err_msg)[:120]})

            # 3) Final result.
            post_remaining = round(max(0.0, total_side_volume - filled), 2)
            return {
                "success": filled > 0,
                "filled_volume": filled,
                "remaining": post_remaining,
                "details": details,
                "error": None if filled > 0 else (details[-1].get("error") if details else "unknown close error"),
            }
    except Exception as e:
        logger.error(f"[manual/close] bridge unreachable: {e}", exc_info=True)
        return {
            "success": False,
            "filled_volume": filled,
            "remaining": 0.0,
            "details": details,
            "error": f"Bridge request failed: {e}",
        }


@router.post("/manual/order")
async def place_manual_order(
    req: ManualOrderRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Place a manual order on a single exchange with auto-price logic

    买入开多: 使用bid价
    卖出开空: 使用ask价
    """
    try:
        # Get user accounts
        accounts, accounts_map = await _get_user_accounts(db, current_user.user_id)
        if not accounts:
            raise HTTPException(status_code=404, detail="No trading accounts found")

        # Find the correct account via pair-account binding
        target_account = await _resolve_manual_target_account(
            db, current_user.user_id, req.exchange, req.pair_code, strict_hedge=True
        )
        if not target_account:
            raise HTTPException(
                status_code=404,
                detail=f"交易对 {req.pair_code} 未绑定{'主' if req.exchange == 'binance' else '对冲'}账户，请在设置中配置 pair-account 绑定"
            )

        # Resolve symbols from pair config
        _sym_a, _sym_b = _get_pair_symbols(req.pair_code)

        # Quote/price: only fetch a quote when a CUSTOM price needs the server-side
        # deviation guard. Binance maker uses priceMatch=QUEUE (price ignored) and the
        # hedge auto-price uses Market — neither needs a quote. Skipping it avoids the
        # slow MT5-bridge get_bybit_quote round-trip on the ACK path → instant 202.
        price = req.price if req.price else None
        if req.price:
            spread_data = await market_data_service.get_current_spread(
                binance_symbol=_sym_a, bybit_symbol=_sym_b, use_cache=True)
            if req.exchange == PlatformId.BINANCE.key:
                _ref_mid = (spread_data.binance_quote.bid_price + spread_data.binance_quote.ask_price) / 2
            else:
                _ref_mid = (spread_data.bybit_quote.bid_price + spread_data.bybit_quote.ask_price) / 2
            if _ref_mid > 0:
                _dev = abs(req.price - _ref_mid) / _ref_mid
                if _dev > 0.05:
                    raise HTTPException(
                        status_code=400,
                        detail=f"挂单价 {req.price} 偏离市场中间价 {_ref_mid:.2f} 超过5% ({_dev*100:.1f}%)，拒绝下单"
                    )
                if _dev > 0.02:
                    logger.warning(f"[manual/order] price={req.price} deviates {_dev*100:.1f}% from mid={_ref_mid:.2f}")

        symbol = _sym_a if req.exchange == PlatformId.BINANCE.key else _sym_b

        # ── single-flight claim BEFORE the ACK (validation already passed) ──
        request_id = (getattr(req, 'request_id', None) or uuid.uuid4().hex)
        action = 'order'

        # ── 重复开仓二次确认(后端兜底): 同账户+同方向+同量+同对 在 45s 窗口内重复开仓,
        #    且前端未带 confirm_duplicate=True → 409 DUPLICATE_CONFIRM, 让前端弹二次确认。──
        _dup_fp = _manual_open_fingerprint(
            current_user.user_id, req.exchange, req.side, req.pair_code, req.quantity)
        _confirm_dup = bool(getattr(req, 'confirm_duplicate', False))
        if not _confirm_dup and _check_manual_dup_open(_dup_fp):
            _side_cn = '买入开多' if req.side == 'buy' else '卖出开空'
            raise HTTPException(
                status_code=409,
                detail={
                    'code': 'DUPLICATE_CONFIRM',
                    'message': f'{int(_MANUAL_DUP_WINDOW)}秒内已下过相同的{_side_cn}单'
                               f'（{req.quantity}）。确认要再下一笔吗？',
                },
            )

        if not _claim_manual_inflight(current_user.user_id, action, req.pair_code):
            raise HTTPException(status_code=409, detail='重复指令执行中，请勿重复点击')

        # 通过校验+单飞, 记录本次开仓指纹(供 45s 内的重复提交触发二次确认)
        _record_manual_open(_dup_fp)

        async def _legs():
            # Runs AFTER the 202 ACK. Uses only detached account objects +
            # captured plain values — never the request `db` session.
            from app.services.order_executor import order_executor

            if req.exchange == PlatformId.BINANCE.key:
                # Scenarios 1 & 2: primary account -> maker (PostOnly)
                result = await order_executor.place_binance_order(
                    account=target_account,
                    symbol=symbol,
                    side="BUY" if req.side == "buy" else "SELL",
                    order_type="LIMIT",
                    quantity=req.quantity,
                    price=price,
                    position_side="LONG" if req.side == "buy" else "SHORT",
                    post_only=True,
                    client_order_id_prefix="m-",
                )
            else:
                # Scenarios 3 & 4: hedge account
                bybit_qty = round(float(req.quantity), 2)
                if req.price:
                    # Scenario 4: fixed price -> limit order
                    result = await order_executor.place_bybit_order(
                        account=target_account,
                        symbol=symbol,
                        side="Buy" if req.side == "buy" else "Sell",
                        order_type="Limit",
                        quantity=str(bybit_qty),
                        price=str(req.price),
                        close_position=False,
                    )
                else:
                    # Scenario 3: no price -> taker/market
                    result = await order_executor.place_bybit_order(
                        account=target_account,
                        symbol=symbol,
                        side="Buy" if req.side == "buy" else "Sell",
                        order_type="Market",
                        quantity=str(bybit_qty),
                        price=None,
                        close_position=False,
                    )

            leg_ok = bool(result.get("success"))
            leg = {
                "leg": req.exchange,
                "success": leg_ok,
                "order_id": result.get("order_id"),
                "error": None if leg_ok else result.get("error", "Order failed"),
            }
            if leg_ok:
                # Trigger immediate position snapshot so frontend updates without waiting 30s
                try:
                    from app.websocket.manager import manager as ws_manager
                    from app.tasks.broadcast_tasks import account_balance_streamer
                    account_balance_streamer.trigger_immediate_refresh()
                except Exception:
                    pass
            return leg_ok, [leg]

        _spawn_manual(_run_manual_execution(str(current_user.user_id), request_id, action, req.pair_code, _legs))
        return Response(
            status_code=status.HTTP_202_ACCEPTED,
            media_type='application/json',
            content=json.dumps({'success': True, 'accepted': True, 'request_id': request_id, 'action': action}),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Manual order error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/manual/close-all")
async def close_all_positions(
    req: PairOnlyRequest = PairOnlyRequest(),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Close all open positions at market price on both exchanges

    多单: 使用ask价平仓
    空单: 使用bid价平仓
    """
    try:
        # Get user accounts
        accounts, accounts_map = await _get_user_accounts(db, current_user.user_id)
        if not accounts:
            raise HTTPException(status_code=404, detail="No trading accounts found")

        # Resolve symbols from pair config
        _sym_a, _sym_b = _get_pair_symbols(req.pair_code)

        # Resolve Binance (A-side) via pair binding
        binance_account = await _resolve_manual_target_account(db, current_user.user_id, PlatformId.BINANCE.key, req.pair_code)
        # Resolve hedge (B-side) via pair binding
        bybit_account = await _resolve_manual_target_account(db, current_user.user_id, PlatformId.BYBIT.key, req.pair_code)

        # S4: do NOT ACK-with-empty — if nothing is bound, fail synchronously.
        if not binance_account and not bybit_account:
            raise HTTPException(
                status_code=404,
                detail=f"交易对 {req.pair_code} 未绑定任何账户，无法平仓"
            )

        # Binance close is a maker order (priceMatch=QUEUE) → price ignored; no quote needed.
        _bin_ask = None
        _bin_bid = None
        _hpair = _get_hedging_pair_by_code(req.pair_code)
        _sym_a_pos = _hpair[0] if _hpair else "XAUUSDT"
        _sym_b_hedge = _hpair[1] if _hpair else "XAUUSD+"

        # S1: resolve the MT5 bridge URL/headers on the REQUEST db NOW (pre-ACK),
        # capture as plain strings — _legs must never touch the request `db`.
        hedge_bridge_url = None
        hedge_headers = {}
        if bybit_account:
            import os
            from app.models.mt5_client import MT5Client as MT5ClientModel
            from sqlalchemy import select as _sa_sel
            api_key = os.getenv("MT5_API_KEY", "")
            hedge_bridge_url = os.getenv("MT5_SERVICE_URL", "http://172.31.5.62:8002")
            _mc = (await db.execute(
                _sa_sel(MT5ClientModel)
                .where(MT5ClientModel.account_id == bybit_account.account_id)
                .where(MT5ClientModel.is_active == True)
                .where(MT5ClientModel.is_system_service == False)
                .order_by(MT5ClientModel.priority)
                .limit(1)
            )).scalar_one_or_none()
            if _mc and _mc.bridge_url:
                hedge_bridge_url = _mc.bridge_url
            elif _mc and _mc.bridge_service_port:
                hedge_bridge_url = f"http://172.31.5.62:{_mc.bridge_service_port}"
            hedge_headers = {"X-Api-Key": api_key} if api_key else {}

        # ── single-flight claim BEFORE the ACK (validation already passed) ──
        request_id = (getattr(req, 'request_id', None) or uuid.uuid4().hex)
        action = 'close-all'
        if not _claim_manual_inflight(current_user.user_id, action, req.pair_code):
            raise HTTPException(status_code=409, detail='重复指令执行中，请勿重复点击')

        async def _legs():
            # Runs AFTER the 202 ACK. SEQUENTIAL. Uses only detached account
            # objects + plain captured values — never the request `db`.
            from app.services.order_executor import order_executor
            results = []

            if binance_account:
                try:
                    # Get Binance positions
                    from app.services.binance_client import BinanceFuturesClient
                    client = BinanceFuturesClient(binance_account.api_key, binance_account.api_secret,
                                                   proxy_url=build_proxy_url(binance_account.proxy_config))
                    try:
                        positions = await client.get_position_risk(_sym_a_pos)

                        for pos in positions:
                            position_amt = float(pos.get("positionAmt", 0))
                            if position_amt == 0:
                                continue

                            # 多单用ask价平仓，空单用bid价平仓
                            if position_amt > 0:  # LONG position
                                price = _bin_ask
                                side = "SELL"
                                position_side = "LONG"
                            else:  # SHORT position
                                price = _bin_bid
                                side = "BUY"
                                position_side = "SHORT"
                                position_amt = abs(position_amt)

                            result = await order_executor.place_binance_order(
                                account=binance_account,
                                symbol=_sym_a_pos,
                                side=side,
                                order_type="LIMIT",
                                quantity=position_amt,
                                price=price,
                                position_side=position_side,
                                reduce_only=True,
                                post_only=True,
                                client_order_id_prefix="m-",
                            )

                            results.append({
                                "leg": PlatformId.BINANCE.key,
                                "position_side": position_side,
                                "quantity": position_amt,
                                "price": price,
                                "success": bool(result.get("success")),
                                "order_id": result.get("order_id"),
                                "error": None if result.get("success") else result.get("error"),
                            })
                    finally:
                        await client.close()
                except Exception as e:
                    logger.error(f"Binance close positions error: {str(e)}", exc_info=True)
                    results.append({"leg": PlatformId.BINANCE.key, "success": False, "error": str(e)})

            if bybit_account:
                try:
                    # Use existing per-ticket close via MT5 Bridge HTTP.
                    # 旧代码 import MetaTrader5 → Linux 永远失败 (dead code).
                    # bridge_url/headers were resolved pre-ACK on the request db.
                    import httpx

                    async with httpx.AsyncClient(timeout=10.0) as _http:
                        r = await _http.get(
                            f"{hedge_bridge_url}/mt5/positions",
                            params={"symbol": _sym_b_hedge},
                            headers=hedge_headers,
                        )
                        positions = r.json().get("positions", []) if r.status_code == 200 else []

                    # Aggregate by side: type 0 = LONG, type 1 = SHORT
                    long_vol = round(sum(float(p.get("volume", 0)) for p in positions if int(p.get("type", -1)) == 0), 2)
                    short_vol = round(sum(float(p.get("volume", 0)) for p in positions if int(p.get("type", -1)) == 1), 2)

                    if long_vol > 0:
                        close_long = await _close_mt5_hedge_by_ticket_aggregation(
                            target_account=bybit_account,
                            symbol=_sym_b_hedge,
                            position_type=0,  # LONG
                            requested_volume=long_vol,
                        )
                        results.append({
                            "leg": PlatformId.BYBIT.key,
                            "position_type": "LONG",
                            "quantity": long_vol,
                            "success": bool(close_long.get("success")),
                            "filled_volume": close_long.get("filled_volume"),
                            "error": None if close_long.get("success") else close_long.get("error"),
                        })
                    if short_vol > 0:
                        close_short = await _close_mt5_hedge_by_ticket_aggregation(
                            target_account=bybit_account,
                            symbol=_sym_b_hedge,
                            position_type=1,  # SHORT
                            requested_volume=short_vol,
                        )
                        results.append({
                            "leg": PlatformId.BYBIT.key,
                            "position_type": "SHORT",
                            "quantity": short_vol,
                            "success": bool(close_short.get("success")),
                            "filled_volume": close_short.get("filled_volume"),
                            "error": None if close_short.get("success") else close_short.get("error"),
                        })
                except Exception as e:
                    logger.error(f"MT5 close positions error: {str(e)}", exc_info=True)
                    results.append({"leg": PlatformId.BYBIT.key, "success": False, "error": str(e)})

            all_ok = all(r.get("success") for r in results) if results else True
            return all_ok, results

        _spawn_manual(_run_manual_execution(str(current_user.user_id), request_id, action, req.pair_code, _legs))
        return Response(
            status_code=status.HTTP_202_ACCEPTED,
            media_type='application/json',
            content=json.dumps({'success': True, 'accepted': True, 'request_id': request_id, 'action': action}),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Close all positions error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/sync-trades")
async def sync_trades_from_exchanges(
    days: int = Query(default=7, le=30, description="Number of days to sync"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Sync trade history from exchange APIs to database"""
    try:
        accounts, _ = await _get_user_accounts(db, current_user.user_id)
        synced_count = 0
        errors = []

        # Calculate time range (last N days)
        end_time = int(datetime.utcnow().timestamp() * 1000)
        start_time = int((datetime.utcnow() - timedelta(days=days)).timestamp() * 1000)

        for account in accounts:
            if not account.is_active:
                continue

            try:
                if account.platform_id == 1:
                    # Sync Binance trades
                    from app.services.binance_client import BinanceFuturesClient
                    client = BinanceFuturesClient(account.api_key, account.api_secret,
                                                   proxy_url=build_proxy_url(account.proxy_config))
                    try:
                        _hpair = _get_hedging_pair_by_code(req.pair_code)
                        _sym_a = _hpair[0] if _hpair else "XAUUSDT"
                        trades = await client.get_user_trades(
                            symbol=_sym_a,
                            start_time=start_time,
                            end_time=end_time,
                            limit=500
                        )

                        for trade in trades:
                            symbol = trade.get("symbol", "")
                            if symbol.upper() != _sym_a:
                                continue

                            # Skip if side indicates a transfer
                            side = trade.get("side", "").lower()
                            if side in ["transfer", "deposit", "withdrawal", "funding"]:
                                continue

                            # Skip if type indicates a transfer
                            trade_type = trade.get("type", "").lower()
                            if trade_type in ["transfer", "deposit", "withdrawal", "internal_transfer", "funding", "rebate"]:
                                continue

                            # Check if trade already exists
                            existing = await db.execute(
                                select(OrderRecord).filter(
                                    OrderRecord.account_id == account.account_id,
                                    OrderRecord.platform_order_id == str(trade.get("orderId"))
                                )
                            )
                            if existing.scalar_one_or_none():
                                continue

                            # Get actual commission from trade
                            commission = abs(float(trade.get("commission", 0)))  # Use abs() to handle negative values
                            commission_asset = trade.get("commissionAsset", "USDT")

                            # P0-0716 §3.3: 非USDT佣金不再按0.0002/0.0004猜测换算 —
                            # userTrades的commission已是真实值, 直接保留原币种数值
                            # (maker-only下正常为0; 非0即POLICY_VIOLATION信号, 猜测
                            # 换算会把违规成本洗白成"正常maker费")。
                            # Ensure commission is positive
                            commission = abs(commission)

                            # Create order record
                            order_record = OrderRecord(
                                account_id=account.account_id,
                                symbol=symbol,
                                order_side=side,
                                order_type=trade_type,
                                price=float(trade.get("price", 0)),
                                qty=float(trade.get("qty", 0)),
                                filled_qty=float(trade.get("qty", 0)),
                                fee=commission,
                                status="filled",
                                source="sync",
                                platform_order_id=str(trade.get("orderId")),
                                create_time=datetime.fromtimestamp(trade.get("time", 0) / 1000),
                            )
                            db.add(order_record)
                            synced_count += 1
                    finally:
                        await client.close()

                elif account.platform_id == 2:
                    # Sync Bybit MT5 trades
                    logger.info(f"开始同步MT5账户 {account.account_name} 的交易记录")

                    # Ensure MT5 is connected
                    from app.services.market_service import market_data_service
                    mt5_client = market_data_service.mt5_client

                    if not mt5_client or not mt5_client.connected:
                        logger.warning(f"MT5未连接，尝试连接...")
                        if mt5_client and not mt5_client.connect():
                            logger.error(f"MT5连接失败，跳过账户 {account.account_name}")
                            errors.append({"account": account.account_name, "error": "MT5 connection failed"})
                            continue

                    loop = asyncio.get_event_loop()

                    # Convert timestamps to datetime objects
                    start_datetime = datetime.fromtimestamp(start_time / 1000)
                    end_datetime = datetime.fromtimestamp(end_time / 1000)

                    logger.info(f"MT5同步时间范围: {start_datetime} 到 {end_datetime}")

                    history_deals = await loop.run_in_executor(
                        None,
                        lambda: mt5.history_deals_get(
                            start_datetime,
                            end_datetime
                        )
                    )

                    if history_deals:
                        logger.info(f"MT5返回 {len(history_deals)} 笔交易记录")

                        # Log first and last deal time for debugging
                        if len(history_deals) > 0:
                            first_deal_time = datetime.fromtimestamp(history_deals[0].time)
                            last_deal_time = datetime.fromtimestamp(history_deals[-1].time)
                            logger.info(f"MT5交易时间范围: {first_deal_time} 到 {last_deal_time}")

                        _hpair = _get_hedging_pair_by_code(req.pair_code)
                        _sym_b = _hpair[1] if _hpair else "XAUUSD+"
                        xauusd_count = 0
                        for deal in history_deals:
                            if deal.symbol != _sym_b:
                                continue
                            xauusd_count += 1

                            # Check if deal already exists using deal ticket (unique identifier)
                            existing = await db.execute(
                                select(OrderRecord).filter(
                                    OrderRecord.account_id == account.account_id,
                                    OrderRecord.platform_order_id == str(deal.ticket)
                                )
                            )
                            if existing.scalar_one_or_none():
                                logger.debug(f"MT5交易 {deal.ticket} 已存在，跳过")
                                continue

                            # Create order record
                            # Estimate MT5 fee (Bybit MT5 ~0.01%)
                            mt5_fee = deal.price * deal.volume * 0.0001
                            order_record = OrderRecord(
                                account_id=account.account_id,
                                symbol=deal.symbol,
                                order_side="buy" if deal.type == mt5.DEAL_TYPE_BUY else "sell",
                                order_type="market",
                                price=deal.price,
                                qty=deal.volume,
                                filled_qty=deal.volume,
                                fee=mt5_fee,
                                status="filled",
                                source="sync",
                                platform_order_id=str(deal.ticket),  # Use deal.ticket as unique identifier
                                create_time=datetime.fromtimestamp(deal.time),
                            )
                            db.add(order_record)
                            synced_count += 1
                            logger.info(f"新增MT5交易记录: ticket={deal.ticket}, symbol={deal.symbol}, "
                                      f"side={'buy' if deal.type == mt5.DEAL_TYPE_BUY else 'sell'}, "
                                      f"qty={deal.volume}, price={deal.price}")
                        logger.info(f"MT5账户 {account.account_name}: 共 {len(history_deals)} 笔交易，"
                                  f"其中 {xauusd_count} 笔XAUUSD+交易")
                    else:
                        logger.warning(f"MT5账户 {account.account_name} 未返回交易记录，错误: {mt5.last_error()}")

            except Exception as e:
                errors.append({"account": account.account_name, "error": str(e)})

        await db.commit()
        return {
            "success": True,
            "synced_count": synced_count,
            "errors": errors if errors else None
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


class ClosePositionRequest(BaseModel):
    exchange: str  # "binance" or "bybit"
    pair_code: str = "XAU"  # current trading pair from frontend
    quantity: float = 0  # quantity to close; 0 = close all of that position type
    price: Optional[float] = None  # custom price; None = auto
    order_type: Optional[str] = None  # "maker" or "taker"; None = auto
    request_id: Optional[str] = None  # client-supplied idempotency / WS-correlation id





@router.post("/manual/close-short")
async def close_short_position(
    req: ClosePositionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """空仓平多：平掉空头仓位

    Binance: 持有的空仓以ask价挂单
    Bybit: 持有的空仓以bid价挂单
    """
    try:
        # Get user accounts
        accounts, accounts_map = await _get_user_accounts(db, current_user.user_id)
        if not accounts:
            raise HTTPException(status_code=404, detail="No trading accounts found")

        # Find the correct account via pair-account binding
        target_account = await _resolve_manual_target_account(
            db, current_user.user_id, req.exchange, req.pair_code, strict_hedge=True
        )
        if not target_account:
            raise HTTPException(
                status_code=404,
                detail=f"交易对 {req.pair_code} 未绑定{'主' if req.exchange == 'binance' else '对冲'}账户，请在设置中配置 pair-account 绑定"
            )

        # Quote only needed for the custom-price deviation guard; Binance close is a
        # maker (priceMatch=QUEUE, price ignored). Skip the slow MT5 quote on auto-price → instant 202.
        _sym_a, _sym_b = _get_pair_symbols(req.pair_code)
        price = req.price if req.price else None
        if req.price:
            spread_data = await market_data_service.get_current_spread(
                binance_symbol=_sym_a, bybit_symbol=_sym_b, use_cache=True)
            _ref_mid = ((spread_data.binance_quote.bid_price + spread_data.binance_quote.ask_price) / 2
                        if req.exchange == PlatformId.BINANCE.key else
                        (spread_data.bybit_quote.bid_price + spread_data.bybit_quote.ask_price) / 2)
            if _ref_mid > 0:
                _dev = abs(req.price - _ref_mid) / _ref_mid
                if _dev > 0.05:
                    raise HTTPException(status_code=400, detail=f"挂单价偏离市场价超过5% ({_dev*100:.1f}%)，拒绝下单")
                if _dev > 0.02:
                    logger.warning(f"[manual/close-short] price={req.price} deviates {_dev*100:.1f}% from mid={_ref_mid:.2f}")
        symbol = _sym_a if req.exchange == PlatformId.BINANCE.key else _sym_b

        # ── single-flight claim BEFORE the ACK (validation already passed) ──
        request_id = (getattr(req, 'request_id', None) or uuid.uuid4().hex)
        action = 'close-short'
        if not _claim_manual_inflight(current_user.user_id, action, req.pair_code):
            raise HTTPException(status_code=409, detail='重复指令执行中，请勿重复点击')

        async def _legs():
            # Runs AFTER the 202 ACK. Uses only the detached target_account +
            # plain captured values — never the request `db`.
            from app.services.order_executor import order_executor

            if req.exchange == PlatformId.BINANCE.key:
                result = await order_executor.place_binance_order(
                    account=target_account,
                    symbol=symbol,
                    side="BUY",
                    position_side="SHORT",
                    reduce_only=True,
                    order_type="LIMIT",
                    quantity=float(req.quantity),
                    price=price,
                    post_only=True,
                    client_order_id_prefix="m-",
                )
                leg_ok = bool(result.get("success"))
                return leg_ok, [{
                    "leg": req.exchange,
                    "success": leg_ok,
                    "order_id": result.get("order_id"),
                    "error": None if leg_ok else result.get("error", "Order failed"),
                }]

            if req.price:
                result = await order_executor.place_bybit_order(
                    account=target_account,
                    symbol=symbol,
                    side="Buy",
                    order_type="Limit",
                    quantity=str(round(float(req.quantity), 2)),
                    price=str(req.price),
                    close_position=True,
                )
                leg_ok = bool(result.get("success"))
                return leg_ok, [{
                    "leg": req.exchange,
                    "success": leg_ok,
                    "order_id": result.get("order_id"),
                    "error": None if leg_ok else result.get("error", "Order failed"),
                }]

            close_result = await _close_mt5_hedge_by_ticket_aggregation(
                target_account=target_account,
                symbol=symbol,
                position_type=1,
                requested_volume=float(req.quantity),
            )
            leg_ok = bool(close_result.get("success"))
            return leg_ok, [{
                "leg": req.exchange,
                "success": leg_ok,
                "filled_volume": close_result.get("filled_volume"),
                "remaining_volume": close_result.get("remaining"),
                "details": close_result.get("details"),
                "error": None if leg_ok else (close_result.get("error") or "no position closed"),
            }]

        _spawn_manual(_run_manual_execution(str(current_user.user_id), request_id, action, req.pair_code, _legs))
        return Response(
            status_code=status.HTTP_202_ACCEPTED,
            media_type='application/json',
            content=json.dumps({'success': True, 'accepted': True, 'request_id': request_id, 'action': action}),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Close short position error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/manual/close-long")
async def close_long_position(
    req: ClosePositionRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """多仓平空：平掉多头仓位

    Binance: 持有的多仓以bid价挂单
    Bybit: 持有的多仓以ask价挂单
    """
    try:
        # Get user accounts
        accounts, accounts_map = await _get_user_accounts(db, current_user.user_id)
        if not accounts:
            raise HTTPException(status_code=404, detail="No trading accounts found")

        # Find the correct account via pair-account binding
        target_account = await _resolve_manual_target_account(
            db, current_user.user_id, req.exchange, req.pair_code, strict_hedge=True
        )
        if not target_account:
            raise HTTPException(
                status_code=404,
                detail=f"交易对 {req.pair_code} 未绑定{'主' if req.exchange == 'binance' else '对冲'}账户，请在设置中配置 pair-account 绑定"
            )

        # Quote only needed for the custom-price deviation guard; Binance close is a
        # maker (priceMatch=QUEUE, price ignored). Skip the slow MT5 quote on auto-price → instant 202.
        _sym_a, _sym_b = _get_pair_symbols(req.pair_code)
        price = req.price if req.price else None
        if req.price:
            spread_data = await market_data_service.get_current_spread(
                binance_symbol=_sym_a, bybit_symbol=_sym_b, use_cache=True)
            _ref_mid = ((spread_data.binance_quote.bid_price + spread_data.binance_quote.ask_price) / 2
                        if req.exchange == PlatformId.BINANCE.key else
                        (spread_data.bybit_quote.bid_price + spread_data.bybit_quote.ask_price) / 2)
            if _ref_mid > 0:
                _dev = abs(req.price - _ref_mid) / _ref_mid
                if _dev > 0.05:
                    raise HTTPException(status_code=400, detail=f"挂单价偏离市场价超过5% ({_dev*100:.1f}%)，拒绝下单")
                if _dev > 0.02:
                    logger.warning(f"[manual/close-long] price={req.price} deviates {_dev*100:.1f}% from mid={_ref_mid:.2f}")
        symbol = _sym_a if req.exchange == PlatformId.BINANCE.key else _sym_b

        # ── single-flight claim BEFORE the ACK (validation already passed) ──
        request_id = (getattr(req, 'request_id', None) or uuid.uuid4().hex)
        action = 'close-long'
        if not _claim_manual_inflight(current_user.user_id, action, req.pair_code):
            raise HTTPException(status_code=409, detail='重复指令执行中，请勿重复点击')

        async def _legs():
            # Runs AFTER the 202 ACK. Uses only the detached target_account +
            # plain captured values — never the request `db`.
            from app.services.order_executor import order_executor

            if req.exchange == PlatformId.BINANCE.key:
                result = await order_executor.place_binance_order(
                    account=target_account,
                    symbol=symbol,
                    side="SELL",
                    position_side="LONG",
                    reduce_only=True,
                    order_type="LIMIT",
                    quantity=float(req.quantity),
                    price=price,
                    post_only=True,
                    client_order_id_prefix="m-",
                )
                leg_ok = bool(result.get("success"))
                return leg_ok, [{
                    "leg": req.exchange,
                    "success": leg_ok,
                    "order_id": result.get("order_id"),
                    "error": None if leg_ok else result.get("error", "Order failed"),
                }]

            if req.price:
                result = await order_executor.place_bybit_order(
                    account=target_account,
                    symbol=symbol,
                    side="Sell",
                    order_type="Limit",
                    quantity=str(round(float(req.quantity), 2)),
                    price=str(req.price),
                    close_position=True,
                )
                leg_ok = bool(result.get("success"))
                return leg_ok, [{
                    "leg": req.exchange,
                    "success": leg_ok,
                    "order_id": result.get("order_id"),
                    "error": None if leg_ok else result.get("error", "Order failed"),
                }]

            close_result = await _close_mt5_hedge_by_ticket_aggregation(
                target_account=target_account,
                symbol=symbol,
                position_type=0,
                requested_volume=float(req.quantity),
            )
            leg_ok = bool(close_result.get("success"))
            return leg_ok, [{
                "leg": req.exchange,
                "success": leg_ok,
                "filled_volume": close_result.get("filled_volume"),
                "remaining_volume": close_result.get("remaining"),
                "details": close_result.get("details"),
                "error": None if leg_ok else (close_result.get("error") or "no position closed"),
            }]

        _spawn_manual(_run_manual_execution(str(current_user.user_id), request_id, action, req.pair_code, _legs))
        return Response(
            status_code=status.HTTP_202_ACCEPTED,
            media_type='application/json',
            content=json.dumps({'success': True, 'accepted': True, 'request_id': request_id, 'action': action}),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Close long position error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/manual/cancel-all")
async def cancel_all_orders(
    req: PairOnlyRequest = PairOnlyRequest(),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cancel all pending orders on both exchanges"""
    try:
        # Get user accounts
        accounts, accounts_map = await _get_user_accounts(db, current_user.user_id)
        if not accounts:
            raise HTTPException(status_code=404, detail="No trading accounts found")

        # Resolve Binance (A-side) via pair binding
        binance_account = await _resolve_manual_target_account(db, current_user.user_id, PlatformId.BINANCE.key, req.pair_code)
        # Resolve hedge-side (B-side / MT5) via pair binding
        hedge_account = await _resolve_manual_target_account(
            db, current_user.user_id, PlatformId.BYBIT.key, req.pair_code
        )

        # S4: do NOT ACK-with-empty — if nothing is bound, fail synchronously.
        if not binance_account and not hedge_account:
            raise HTTPException(
                status_code=404,
                detail=f"交易对 {req.pair_code} 未绑定任何账户，无法撤单"
            )

        _hpair = _get_hedging_pair_by_code(req.pair_code)
        _sym_a_open = _hpair[0] if _hpair else "XAUUSDT"
        _sym_b_open = _hpair[1] if _hpair else "XAUUSD+"

        # S1: resolve the MT5 bridge URL/headers on the REQUEST db NOW (pre-ACK),
        # capture as plain strings — _legs must never touch the request `db`.
        hedge_bridge_url = None
        hedge_headers = {}
        if hedge_account:
            import os
            from app.models.mt5_client import MT5Client as MT5ClientModel
            from sqlalchemy import select as _sa_sel
            api_key = os.getenv("MT5_API_KEY", "")
            hedge_bridge_url = os.getenv("MT5_SERVICE_URL", "http://172.31.5.62:8002")
            _mc = (await db.execute(
                _sa_sel(MT5ClientModel)
                .where(MT5ClientModel.account_id == hedge_account.account_id)
                .where(MT5ClientModel.is_active == True)
                .where(MT5ClientModel.is_system_service == False)
                .order_by(MT5ClientModel.priority)
                .limit(1)
            )).scalar_one_or_none()
            if _mc and _mc.bridge_url:
                hedge_bridge_url = _mc.bridge_url
            elif _mc and _mc.bridge_service_port:
                hedge_bridge_url = f"http://172.31.5.62:{_mc.bridge_service_port}"
            hedge_headers = {"X-Api-Key": api_key} if api_key else {}

        # ── single-flight claim BEFORE the ACK (validation already passed) ──
        request_id = (getattr(req, 'request_id', None) or uuid.uuid4().hex)
        action = 'cancel-all'
        if not _claim_manual_inflight(current_user.user_id, action, req.pair_code):
            raise HTTPException(status_code=409, detail='重复指令执行中，请勿重复点击')

        async def _legs():
            # Runs AFTER the 202 ACK. SEQUENTIAL. Uses only detached account
            # objects + plain captured values — never the request `db`.
            from app.services.order_executor import order_executor
            results = []

            if binance_account:
                # 根因修复(2026-06-24): 每个 Binance 查单/撤单调用都套 wait_for 硬超时, 杜绝代理/事件循环
                # 抖动时单个调用挂死拖垮整条 cancel-all(实测主账号币安端静默失效根因)。失败必回明确结果。
                _manual_cancelled = 0
                _skipped_strategy = 0
                try:
                    from app.services.binance_client import BinanceFuturesClient
                    client = BinanceFuturesClient(binance_account.api_key, binance_account.api_secret,
                                                   proxy_url=build_proxy_url(binance_account.proxy_config))
                    try:
                        # 根因3修复(2026-07-04): get_open_orders 单次8s超时即判整单失败(今晚两次
                        # cancel-all 均此因, 用户误以为按钮失效)。查单超时多为瞬态代理抖动, 补一次
                        # 重试(共2次×8s), 明显提高慢网下成功率; 两次都超时才回明确失败文案。
                        open_orders = None
                        _last_q_err = None
                        for _q_try in range(2):
                            try:
                                open_orders = await asyncio.wait_for(client.get_open_orders(_sym_a_open), timeout=8.0)
                                break
                            except asyncio.TimeoutError as _qe:
                                _last_q_err = _qe
                                logger.warning(f"[manual/cancel-all] Binance 查单超时(8s) 第{_q_try+1}/2次 sym={_sym_a_open}")
                        if open_orders is None:
                            raise (_last_q_err or asyncio.TimeoutError())

                        # SAFETY (方案 A): only cancel manual ("m-" prefix) and
                        # legacy/no-prefix orders. Strategy orders ("s-" prefix) are
                        # owned by the running ContinuousStrategyExecutor and MUST
                        # be preserved — user should stop the strategy from the
                        # strategy panel if they want to cancel those.
                        for order in open_orders:
                            coid = str(order.get("clientOrderId", "") or "")
                            if coid.startswith("s-"):
                                _skipped_strategy += 1
                                continue
                            order_id = order.get("orderId")
                            result = await asyncio.wait_for(
                                order_executor.cancel_binance_order(binance_account, _sym_a_open, order_id),
                                timeout=8.0,
                            )

                            _ok = result.get("success") if isinstance(result, dict) else True
                            if _ok:
                                _manual_cancelled += 1
                            results.append({
                                "leg": PlatformId.BINANCE.key,
                                "order_id": order_id,
                                "client_order_id": coid,
                                "success": bool(_ok),
                                "error": None if _ok else (result.get("error") if isinstance(result, dict) else None),
                            })
                        if _skipped_strategy:
                            logger.info(
                                f"[manual/cancel-all] Binance: kept {_skipped_strategy} strategy orders "
                                f"(s- prefix). Stop strategy from panel to cancel those."
                            )
                        logger.info(
                            f"[manual/cancel-all] Binance done: 撤手动单 {_manual_cancelled} 笔, "
                            f"保留策略单 {_skipped_strategy} 笔 (sym={_sym_a_open})"
                        )
                    finally:
                        await client.close()
                except asyncio.TimeoutError:
                    logger.error(f"[manual/cancel-all] Binance 查/撤单超时(重试2次后仍超时) sym={_sym_a_open}")
                    results.append({"leg": PlatformId.BINANCE.key, "success": False,
                                    "error": "币安查单超时(已重试2次)，未撤任何单，请重试或去币安App手动撤单"})
                except Exception as e:
                    logger.error(f"Binance cancel orders error: {str(e)}", exc_info=True)
                    results.append({"leg": PlatformId.BINANCE.key, "success": False, "error": str(e)})
                # 汇总条(供前端明确显示: 撤了几笔手动单 / 保留几笔策略单)
                results.append({
                    "leg": PlatformId.BINANCE.key, "kind": "cancel_summary",
                    "manual_cancelled": _manual_cancelled, "strategy_kept": _skipped_strategy,
                    "success": True,
                })

            # Cancel hedge-side (MT5) 挂单 via Bridge HTTP。
            # 桥【真实】端点 = POST /mt5/cancel-all (按 symbol 撤该 symbol 全部挂单)。
            # 旧代码用的 GET /mt5/orders + POST /mt5/order/cancel 在当前桥上均 404(端点不存在),
            # 404 被静默吞掉 → MT5/对冲侧挂单从不被撤(手动挂单/外部交易软件挂单撤不掉的根因)。
            # 安全性: 策略对冲腿均为【市价单】(立即成交、MT5 侧不留挂单), 故无策略挂单可误伤;
            # 按 symbol 一锅端只会撤到【手动】挂单, 符合"不误伤自动单、手动单必撤"。
            # bridge_url/headers were resolved pre-ACK on the request db.
            if hedge_account:
                try:
                    import httpx
                    async with httpx.AsyncClient(timeout=10.0) as _http:
                        rc = await _http.post(
                            f"{hedge_bridge_url}/mt5/cancel-all",
                            json={"symbol": _sym_b_open},
                            headers=hedge_headers,
                        )
                        _ok = (rc.status_code == 200)
                        _info = None
                        if _ok:
                            try:
                                _info = rc.json()
                            except Exception:
                                _info = None
                        results.append({
                            "leg": PlatformId.BYBIT.key,
                            "action": "mt5_cancel_all",
                            "symbol": _sym_b_open,
                            "success": _ok,
                            "detail": _info,
                            "error": None if _ok else f"HTTP {rc.status_code}",
                        })
                        logger.info(
                            f"[manual/cancel-all] MT5 POST /mt5/cancel-all symbol={_sym_b_open} "
                            f"-> {rc.status_code} {(_info if _ok else '')}"
                        )
                except Exception as e:
                    logger.error(f"MT5 cancel orders error: {str(e)}", exc_info=True)
                    results.append({"leg": PlatformId.BYBIT.key, "success": False, "error": str(e)})

            all_ok = all(r.get("success") for r in results) if results else True
            return all_ok, results

        _spawn_manual(_run_manual_execution(str(current_user.user_id), request_id, action, req.pair_code, _legs))
        return Response(
            status_code=status.HTTP_202_ACCEPTED,
            media_type='application/json',
            content=json.dumps({'success': True, 'accepted': True, 'request_id': request_id, 'action': action}),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Cancel all orders error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/orders/{order_id}/manual-process")
async def manual_process_order(
    order_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Mark a specific order as manually processed"""
    try:
        # Get user accounts to verify ownership
        accounts, accounts_map = await _get_user_accounts(db, current_user.user_id)
        account_ids = list(accounts_map.keys())

        # Find the order
        result = await db.execute(
            select(OrderRecord).filter(
                OrderRecord.order_id == uuid.UUID(order_id),
                OrderRecord.account_id.in_(account_ids)
            )
        )
        order = result.scalar_one_or_none()

        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        # Update status to manually_processed
        order.status = "manually_processed"
        await db.commit()

        return {"success": True, "order_id": order_id, "new_status": "manually_processed"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



# ============================================================================
# 实时交易历史查询（不依赖数据库，直接从平台API获取）
# ============================================================================

async def reconcile_open_ledger_spreads(user_accs, pair_code, db):
    """事后用历史配对(_build_paired_trades)的真实对冲成交价回填 pos_open_ledger.s,
    使 平均点差 与 /trading 价差 同源一致。账本空则廉价早退;LSET 定点改, 不删表。今日范围。"""
    from app.core.redis_client import redis_client as _rc
    import json as _json
    if not user_accs:
        return
    uid = str(user_accs[0].user_id)
    keys = {d: f'pos_open_ledger:{uid}:{pair_code}:{d}' for d in ('reverse', 'forward')}
    ledger = {}
    any_rows = False
    for _d, _k in keys.items():
        try:
            _rows = await _rc.client.lrange(_k, 0, -1)
        except Exception:
            _rows = []
        ledger[_d] = _rows or []
        if _rows:
            any_rows = True
    if not any_rows:
        return
    from app.services.hedging_pair_service import hedging_pair_service
    from app.utils.time_utils import beijing_to_utc_ms
    from datetime import datetime as _dt2, timedelta as _td2, timezone as _tz2
    pair = hedging_pair_service.get_pair(pair_code)
    sym_a = pair.symbol_a.symbol if pair else 'XAUUSDT'
    sym_b = pair.symbol_b.symbol if pair else 'XAUUSD+'
    a_pid = pair.symbol_a.platform_id if pair else 1
    b_pid = pair.symbol_b.platform_id if pair else 2
    conv = float(getattr(pair, 'conversion_factor', 100.0)) if pair else 100.0
    _now = _dt2.now(_tz2.utc); _bj = _now + _td2(hours=8)
    start_ms = beijing_to_utc_ms(_bj.strftime('%Y-%m-%d 00:00:00'))
    end_ms = int(_now.timestamp() * 1000)
    primary = [a for a in user_accs if (not a.is_mt5_account) and a.platform_id == a_pid]
    mt5a = [a for a in user_accs if a.is_mt5_account and a.platform_id == b_pid]
    if not primary:
        return
    btr = []
    for acc in primary:
        try:
            raw = await _get_binance_trades_realtime(acc, start_ms, end_ms, symbol=sym_a)
            btr.extend([(t, acc.account_name) for t in (raw or [])])
        except Exception:
            pass
    mtr = []
    for acc in mt5a:
        try:
            _t = await _get_mt5_trades_realtime(acc, start_ms, end_ms, db, mt5_symbol=sym_b)
            if _t:
                mtr.extend(_t)
        except Exception:
            pass
    fb = _format_binance_trades(btr)
    fm = _format_mt5_trades(mtr)
    paired = _build_paired_trades(fb, fm, conversion_factor=conv)
    oid2pair = {}
    for p in paired:
        ah = p.get('avg_price_hedge'); ap = p.get('avg_price_primary')
        if ah is None or ap is None:
            continue
        oid2pair[str(p.get('id'))] = (float(ap), float(ah))
    if not oid2pair:
        return
    for _d in ('reverse', 'forward'):
        rows = ledger.get(_d) or []
        for idx, raw in enumerate(rows):
            try:
                e = _json.loads(raw)
            except Exception:
                continue
            oid = str(e.get('oid'))
            if oid not in oid2pair:
                continue
            ap, ah = oid2pair[oid]
            real = round((ap - ah) if _d == 'reverse' else (ah - ap), 4)
            if abs(float(e.get('s', 0) or 0) - real) > 1e-4:
                e['s'] = real
                try:
                    await _rc.client.lset(keys[_d], idx, _json.dumps(e))
                except Exception:
                    pass


async def compute_daily_net_profit(user_accs, pair_code, db):
    """当日(北京00:00->now)返佣后净利润, 复用历史口径(_calculate_stats)。供 PnlFastStreamer。
    netProfitAfterRebate 仅依赖 binance已实现/资金费/返佣 + mt5成交, 故 binance_trades 传 []。"""
    from app.utils.time_utils import beijing_to_utc_ms
    from app.services.hedging_pair_service import hedging_pair_service
    from datetime import datetime as _dt2, timedelta as _td2, timezone as _tz2
    pair = hedging_pair_service.get_pair(pair_code)
    sym_a = pair.symbol_a.symbol if pair else 'XAUUSDT'
    sym_b = pair.symbol_b.symbol if pair else 'XAUUSD+'
    a_pid = pair.symbol_a.platform_id if pair else 1
    b_pid = pair.symbol_b.platform_id if pair else 2
    _now_utc = _dt2.now(_tz2.utc)
    _now_bj = _now_utc + _td2(hours=8)
    start_ms = beijing_to_utc_ms(_now_bj.strftime('%Y-%m-%d 00:00:00'))
    end_ms = int(_now_utc.timestamp() * 1000)
    b_realized = 0.0; b_funding = 0.0; b_rebate = 0.0; mt5_raw = []
    for acc in user_accs:
        try:
            if (not acc.is_mt5_account) and acc.platform_id == a_pid:
                b_realized += await _get_binance_realized_pnl(acc, start_ms, end_ms, symbol=sym_a)
                _ft, _ = await _get_binance_funding_fee(acc, start_ms, end_ms, symbol=sym_a)
                b_funding += _ft
                b_rebate += await _get_binance_rebate(acc, start_ms, end_ms, symbol=sym_a)
            elif acc.is_mt5_account and acc.platform_id == b_pid:
                _tr = await _get_mt5_trades_realtime(acc, start_ms, end_ms, db, mt5_symbol=sym_b)
                if _tr:
                    mt5_raw.extend(_tr)
        except Exception as _e:
            logger.debug(f"[daily_net] acct {getattr(acc,'account_name','?')} skip: {_e}")
    formatted_mt5 = _format_mt5_trades(mt5_raw)
    stats = _calculate_stats([], formatted_mt5, b_realized, b_funding, binance_rebate=b_rebate)
    return float(stats.get('netProfitAfterRebate', 0.0))


@router.get("/open-entry-spread")
async def get_open_entry_spread(
    pair_code: str = Query("XAU"),
    strategy_type: str = Query(..., description="reverse | forward"),
    user_id: str = Depends(get_current_user_id),
):
    """当前持仓权威平均入场点差 + 在仓逐笔开仓明细(回灌,免疫刷新);源 Redis pos_open_ledger, 执行器FIFO维护。"""
    _dir = 'reverse' if 'reverse' in (strategy_type or '') else 'forward'
    key = f"pos_open_ledger:{user_id}:{pair_code}:{_dir}"
    avg = None
    total_qty = 0.0
    ladders: dict = {}
    try:
        from app.core.redis_client import redis_client as _rc
        import json as _json
        rows = await _rc.client.lrange(key, 0, -1)
        tot_w = 0.0
        for raw in (rows or []):
            try:
                e = _json.loads(raw)
            except Exception:
                continue
            q = float(e.get('q') or 0)
            s = float(e.get('s') or 0)
            if q <= 0:
                continue
            total_qty += q
            tot_w += q * s
            idx = str(e.get('ladder', 0))
            ladders.setdefault(idx, {"trades": []})
            ladders[idx]["trades"].append({
                "binanceFilled": round(q, 4),
                "mt5Filled": round(float(e.get('m') or 0), 4),
                "spreadAtExecution": round(s, 4),
                "timestamp": e.get('ts'),
            })
        if total_qty > 0:
            avg = round(tot_w / total_qty, 4)
    except Exception as _e:
        logger.warning(f"[open-entry-spread] read failed: {_e}")
    return {
        "avg_entry_spread": avg,
        "total_qty": round(total_qty, 4),
        "strategy_type": _dir,
        "pair_code": pair_code,
        "ladders": ladders,
    }


def _history_timeout_value(name: str, default: float, minimum: float, maximum: float) -> float:
    """Read a bounded history timeout from the environment."""
    import os

    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


async def _bounded_history_call(factory, label: str, warnings: list, deadline: float = None):
    """Run one upstream history operation without allowing an endless wait."""
    loop = asyncio.get_running_loop()
    operation_timeout = _history_timeout_value(
        "HISTORY_OPERATION_TIMEOUT_S", 7.0, 1.0, 30.0
    )
    if deadline is not None:
        operation_timeout = min(operation_timeout, max(0.0, deadline - loop.time()))
    if operation_timeout <= 0:
        warnings.append(f"{label}未在查询时间预算内完成，已返回其余数据")
        return None
    try:
        return await asyncio.wait_for(factory(), timeout=operation_timeout)
    except asyncio.TimeoutError:
        warnings.append(f"{label}超时，已返回其余数据")
        logger.warning("[history] %s timed out after %.1fs", label, operation_timeout)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Do not expose API keys, proxy credentials, or upstream response
        # bodies to the browser; the detailed exception remains in the log
        # type only for operational correlation.
        warnings.append(f"{label}暂不可用，已返回其余数据")
        logger.warning("[history] %s failed (%s)", label, type(exc).__name__)
    return None


@router.get("/history/realtime")
async def get_realtime_trading_history(
    start_time: str = Query(..., description="Start time in Beijing timezone (YYYY-MM-DD HH:MM:SS)"),
    end_time: str = Query(..., description="End time in Beijing timezone (YYYY-MM-DD HH:MM:SS)"),
    pair_code: str = Query("XAU", description="Trading pair code (XAU/XAG/BZ/CL/NG/BXAU/ICXAU)"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    实时从平台获取交易历史（不依赖数据库）

    - 根据 pair_code 动态获取对应的 Binance symbol 和 MT5 symbol
    - 主账号：platform_id=1 Binance（所有主账号成交汇总）
    - 对冲账户：platform_id=2 Bybit MT5 + platform_id=3 IC Markets MT5
    时间参数：北京时间（UTC+8）
    """
    try:
        _history_deadline = asyncio.get_running_loop().time() + _history_timeout_value(
            "HISTORY_TOTAL_TIMEOUT_S", 35.0, 5.0, 120.0
        )
        _warnings: list = []
        from app.utils.time_utils import beijing_to_utc_ms, utc_ms_to_beijing, mt5_time_to_beijing
        from app.services.hedging_pair_service import hedging_pair_service

        # 转换查询时间：北京时间 → UTC毫秒时间戳
        try:
            start_utc_ms = beijing_to_utc_ms(start_time)
            end_utc_ms = beijing_to_utc_ms(end_time)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"Invalid time format: {str(e)}")

        # 根据 pair_code 获取对应 symbol
        pair = hedging_pair_service.get_pair(pair_code)
        if pair:
            binance_symbol = pair.symbol_a.symbol   # e.g. XAUUSDT
            mt5_symbol     = pair.symbol_b.symbol   # e.g. XAUUSD+
        else:
            binance_symbol, mt5_symbol = "XAUUSDT", "XAUUSD+"

        # pair 的 A 侧平台 ID：决定主账号查询方式
        # XAU/XAG/BZ/CL/NG/ICXAU → A 侧 platform_id=1 (Binance)
        # BXAU                    → A 侧 platform_id=2 (Bybit Linear 合约 API)
        a_platform_id = pair.symbol_a.platform_id if pair else 1
        b_platform_id = pair.symbol_b.platform_id if pair else 2
        logger.info(f"[realtime] pair={pair_code} binance_sym={binance_symbol} mt5_sym={mt5_symbol} "                    f"A侧平台={a_platform_id} B侧平台={b_platform_id}")

        # 获取用户账户
        accounts, accounts_map = await _get_user_accounts(db, current_user.user_id)
        if not accounts:
            return {"accountTrades": [], "mt5Trades": [], "stats": {}, "timeZone": "Asia/Shanghai (UTC+8)",
                    "warnings": ["用户未配置任何交易账户"]}

        # 按 pair 的 A 侧平台筛选主账号，B 侧筛选对冲账户
        primary_accs = [a for a in accounts if a.platform_id == a_platform_id and not a.is_mt5_account]
        mt5_accs     = [a for a in accounts if a.is_mt5_account and a.platform_id == b_platform_id]
        _unsupported_a_platform = None  # set when loop hits an unknown platform
        if not primary_accs:
            _warnings.append(f"未找到匹配 {pair_code} 主账号（需 platform_id={a_platform_id}）")
        if not mt5_accs:
            _warnings.append(f"未找到匹配 {pair_code} 对冲账户（需 MT5 + platform_id={b_platform_id}）")
        logger.info(f"[realtime] user={current_user.username}, "                    f"primary={[a.account_name for a in primary_accs]}, "                    f"mt5={[a.account_name for a in mt5_accs]}")

        # 实时获取主账号成交历史（按 A 侧平台类型分发）
        binance_trades = []
        binance_realized_pnl = 0.0
        binance_funding_fee = 0.0
        binance_funding_records = []  # 资金费明细用于 pair_code 拆分
        binance_rebate = 0.0
        for account in primary_accs:
            if a_platform_id == 1:
                # Binance 永续合约：XAU/XAG/BZ/CL/NG/ICXAU
                raw_trades = await _bounded_history_call(
                    lambda: _get_binance_trades_realtime(
                        account, start_utc_ms, end_utc_ms, symbol=binance_symbol
                    ),
                    f"Binance成交[{account.account_name}]",
                    _warnings,
                    _history_deadline,
                )
                if raw_trades is not None:
                    binance_trades.extend([(t, account.account_name) for t in raw_trades])
                pnl = await _bounded_history_call(
                    lambda: _get_binance_realized_pnl(
                        account, start_utc_ms, end_utc_ms, symbol=binance_symbol
                    ),
                    f"Binance已实现盈亏[{account.account_name}]",
                    _warnings,
                    _history_deadline,
                )
                if pnl is not None:
                    binance_realized_pnl += pnl
                funding_result = await _bounded_history_call(
                    lambda: _get_binance_funding_fee(
                        account, start_utc_ms, end_utc_ms, symbol=binance_symbol
                    ),
                    f"Binance资金费[{account.account_name}]",
                    _warnings,
                    _history_deadline,
                )
                if funding_result is not None:
                    funding_total, funding_recs = funding_result
                    binance_funding_fee += funding_total
                    binance_funding_records.extend(funding_recs)
                rebate = await _bounded_history_call(
                    lambda: _get_binance_rebate(
                        account, start_utc_ms, end_utc_ms, symbol=binance_symbol
                    ),
                    f"Binance返佣[{account.account_name}]",
                    _warnings,
                    _history_deadline,
                )
                if rebate is not None:
                    binance_rebate += rebate
            elif a_platform_id == 2:
                # Bybit Linear 合约（PostOnly）：BXAU
                raw_trades = await _bounded_history_call(
                    lambda: _get_bybit_trades_realtime(
                        account, start_utc_ms, end_utc_ms, symbol=binance_symbol
                    ),
                    f"Bybit成交[{account.account_name}]",
                    _warnings,
                    _history_deadline,
                )
                if raw_trades is not None:
                    binance_trades.extend([(t, account.account_name) for t in raw_trades])
                pnl = await _bounded_history_call(
                    lambda: _get_bybit_realized_pnl(
                        account, start_utc_ms, end_utc_ms, symbol=binance_symbol
                    ),
                    f"Bybit已实现盈亏[{account.account_name}]",
                    _warnings,
                    _history_deadline,
                )
                if pnl is not None:
                    binance_realized_pnl += pnl
            else:
                # Unsupported primary platform (Gate.io=4, OKX=5, …).
                # Surface a warning rather than silently returning empty.
                logger.warning(
                    f"[realtime] unsupported A-side platform_id={a_platform_id} "
                    f"for pair={pair_code} (account={account.account_name}); "
                    f"realtime trades not implemented yet"
                )
                _unsupported_a_platform = a_platform_id

        # 实时获取对冲账户成交历史（MT5 Bridge，按 B 侧平台筛选）
        mt5_trades = []
        for account in mt5_accs:
            trades = await _bounded_history_call(
                lambda: _get_mt5_trades_realtime(
                    account, start_utc_ms, end_utc_ms, db, mt5_symbol=mt5_symbol
                ),
                f"MT5成交[{account.account_name}]",
                _warnings,
                _history_deadline,
            )
            if trades is not None:
                mt5_trades.extend(trades)

        # 格式化数据
        formatted_binance = _format_binance_trades(binance_trades)
        formatted_mt5 = _format_mt5_trades(mt5_trades)

        # 标注 source (strategy/manual) + 补全 threshold (从 Redis 元数据)
        # 该函数会调用 Binance get_all_orders 获取 clientOrderId 前缀
        await _bounded_history_call(
            lambda: _enrich_trade_sources(
                formatted_binance,
                primary_accs,
                start_utc_ms,
                end_utc_ms,
                binance_symbol,
                a_platform_id,
            ),
            "订单来源补全",
            _warnings,
            _history_deadline,
        )

        # 保存过滤前完整列表，用于资金费 pair_code 拆分（需所有 pair 的仓位数据）
        _all_binance_pre_filter = list(formatted_binance)

        # ── pair_code 归属过滤 ──
        # 新格式 clientOrderId 含 pair_code: 只显示属于当前 pair 的策略单
        # 旧格式(无 pair_code) 和手动单: 保留（向后兼容）
        _before_filter = len(formatted_binance)
        formatted_binance = [
            t for t in formatted_binance
            if t.get("source") != "strategy"          # 手动单/未知 → 保留
            or t.get("coid_pair_code") is None         # 旧格式策略单 → 保留
            or t.get("coid_pair_code") == pair_code    # 新格式匹配 → 保留
        ]
        _filtered_out = _before_filter - len(formatted_binance)
        if _filtered_out:
            logger.info(f"[realtime] pair_code filter: kept {len(formatted_binance)}, "
                        f"excluded {_filtered_out} trades belonging to other pairs")

        # ── 资金费按 pair_code 拆分 ──
        # 用 enrich 后（过滤前的 formatted_binance 已被过滤）的 all_trades_for_funding
        # 注意：此时 formatted_binance 已经过 pair_code 过滤，
        # 但我们需要 ALL trades (含其他pair) 来建仓位比例。
        # 所以在过滤前保存了完整列表 — 见下方 _all_binance_pre_filter。
        # 如果 binance_funding_records 为空则跳过
        pair_funding_fee = binance_funding_fee  # 默认用总额
        if binance_funding_records and pair_code and _all_binance_pre_filter:
            pair_funding_fee = _split_funding_by_pair_code(
                _all_binance_pre_filter, binance_funding_records, pair_code
            )
            logger.info(f"[realtime] funding split: pair={pair_code} gets {pair_funding_fee:.4f} of total {binance_funding_fee:.4f}")

        # 配对成交 (按 orderId 分组主账号 + 时间窗口匹配 MT5)
        _conv_factor = float(getattr(pair, "conversion_factor", 100.0)) if pair else 100.0
        paired_trades = _build_paired_trades(formatted_binance, formatted_mt5, conversion_factor=_conv_factor)

        # 将资金费明细分配到每笔主账号成交（按时间就近+仓位比例）
        if binance_funding_records and formatted_binance:
            _assign_funding_to_trades(formatted_binance, binance_funding_records,
                                      _all_binance_pre_filter, pair_code)

        # 将资金费明细分配到配对成交行（按时间就近+仓位比例）
        if binance_funding_records and paired_trades:
            _assign_funding_to_paired(paired_trades, binance_funding_records,
                                       _all_binance_pre_filter, pair_code)

        # 计算统计数据
        # 取 BNBUSDT 现价折算币安BNB手续费(仅当确有BNB手续费且有币安账号时才取价, 省调用)
        _bnb_price = 0.0
        try:
            if a_platform_id == 1 and primary_accs and any(
                float(t.get("fee_bnb", 0) or 0) > 0 for t in formatted_binance
            ):
                _bnb_result = await _bounded_history_call(
                    lambda: _get_bnb_usdt_price(primary_accs[0]),
                    "BNB折算价格",
                    _warnings,
                    _history_deadline,
                )
                if _bnb_result is not None:
                    _bnb_price = _bnb_result
        except Exception as _bpe:
            logger.warning(f"[realtime] BNB价格获取跳过: {_bpe}")
        stats = _calculate_stats(
            formatted_binance, formatted_mt5, binance_realized_pnl, pair_funding_fee,
            binance_rebate=binance_rebate, bnb_price=_bnb_price,
        )

        return {
            "accountTrades": formatted_binance,
            "mt5Trades": formatted_mt5,
            "pairedTrades": paired_trades,
            "stats": stats,
            "pair_code": pair_code,
            "warnings": (_warnings + ([f"不支持的主账号平台 id={_unsupported_a_platform}（Gate.io/OKX 实时查询尚未实现，请切换到 Binance/Bybit 系列产品对）"] if _unsupported_a_platform else [])),
            "timeZone": "Asia/Shanghai (UTC+8)"
        }
    except Exception as e:
        logger.error(f"Realtime history error: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


async def _get_bnb_usdt_price(account) -> float:
    """取 BNBUSDT 现价(用于把币安BNB手续费折算成USDT)。失败返回0(调用方安全降级:不折扣)。"""
    from app.services.binance_client import BinanceFuturesClient
    client = BinanceFuturesClient(account.api_key, account.api_secret,
                                   proxy_url=build_proxy_url(account.proxy_config))
    try:
        r = await client.get_ticker_price("BNBUSDT")
        return float(r.get("price", 0) or 0)
    except Exception as e:
        logger.warning(f"[stats] BNBUSDT 取价失败: {e} (BNB手续费本次不折算)")
        return 0.0
    finally:
        await client.close()


async def _get_binance_trades_realtime(account, start_time_ms, end_time_ms, symbol=None):
    """获取Binance交易历史（使用userTrades API获取准确的手续费）。

    Binance /fapi/v1/userTrades 单次最多查 7 天，超出范围静默返回空列表。
    超过 7 天时自动分段查询后合并去重。
    """
    from app.services.binance_client import BinanceFuturesClient
    _SEVEN_DAYS_MS = 7 * 24 * 60 * 60 * 1000  # 7天毫秒数

    client = BinanceFuturesClient(account.api_key, account.api_secret,
                                   proxy_url=build_proxy_url(account.proxy_config))
    try:
        # Use the symbol passed in by the caller (already resolved from pair_code
        # in the endpoint handler). Falls back to XAUUSDT if caller forgot.
        _sym_a = symbol or "XAUUSDT"
        _sym_b = ""  # unused on A-side helpers
        all_trades = []
        seen_ids = set()

        # 分段：每段 ≤ 7 天（6天23小时59分 避免边界问题）
        chunk_ms = 6 * 24 * 60 * 60 * 1000 + 23 * 60 * 60 * 1000 + 59 * 60 * 1000
        chunk_start = start_time_ms
        while chunk_start < end_time_ms:
            chunk_end = min(chunk_start + chunk_ms, end_time_ms)
            trades = await client.get_user_trades(
                symbol=_sym_a,
                start_time=chunk_start,
                end_time=chunk_end,
                limit=1000,
            )
            for t in trades:
                tid = t.get("id")
                if tid and tid not in seen_ids and t.get("symbol", "").upper() == _sym_a:
                    seen_ids.add(tid)
                    all_trades.append(t)
            chunk_start = chunk_end + 1

        logger.info(f"Binance userTrades [{account.account_name}]: {len(all_trades)} trades for {_sym_a}")
        return all_trades
    finally:
        await client.close()


async def _get_binance_realized_pnl(account, start_time_ms, end_time_ms, symbol=None):
    """获取Binance已实现盈亏（income API，自动分7天段查询）"""
    from app.services.binance_client import BinanceFuturesClient
    _CHUNK_MS = 6 * 24 * 60 * 60 * 1000 + 23 * 60 * 60 * 1000 + 59 * 60 * 1000
    client = BinanceFuturesClient(account.api_key, account.api_secret,
                                   proxy_url=build_proxy_url(account.proxy_config))
    try:
        # Use the symbol passed in by the caller (already resolved from pair_code
        # in the endpoint handler). Falls back to XAUUSDT if caller forgot.
        _sym_a = symbol or "XAUUSDT"
        _sym_b = ""  # unused on A-side helpers
        total_pnl = 0.0
        total_count = 0
        chunk_start = start_time_ms
        while chunk_start < end_time_ms:
            chunk_end = min(chunk_start + _CHUNK_MS, end_time_ms)
            income_data = await client.get_income(
                symbol=_sym_a,
                income_type="REALIZED_PNL",
                start_time=chunk_start,
                end_time=chunk_end,
                limit=1000,
            )
            total_pnl += sum(float(item.get("income", 0)) for item in income_data)
            total_count += len(income_data)
            chunk_start = chunk_end + 1
        logger.info(f"Binance realized PnL: {total_pnl:.2f} USDT ({total_count} records)")
        return total_pnl
    except Exception as e:
        logger.error(f"Failed to get Binance realized PnL: {str(e)}")
        return 0.0
    finally:
        await client.close()



async def _get_binance_funding_fee(account, start_time_ms, end_time_ms, symbol=None):
    """获取Binance资金费汇总 + 明细列表（用于 pair_code 拆分）。
    返回 (total_float, records_list)。
    records_list 每条: {"time_ms": int, "income": float}
    """
    from app.services.binance_client import BinanceFuturesClient
    _CHUNK_MS = 6 * 24 * 60 * 60 * 1000 + 23 * 60 * 60 * 1000 + 59 * 60 * 1000
    client = BinanceFuturesClient(account.api_key, account.api_secret,
                                   proxy_url=build_proxy_url(account.proxy_config))
    try:
        _sym_a = symbol or "XAUUSDT"
        total_funding = 0.0
        records = []
        chunk_start = start_time_ms
        while chunk_start < end_time_ms:
            chunk_end = min(chunk_start + _CHUNK_MS, end_time_ms)
            income_data = await client.get_income(
                symbol=_sym_a,
                income_type="FUNDING_FEE",
                start_time=chunk_start,
                end_time=chunk_end,
                limit=1000,
            )
            for item in income_data:
                amt = float(item.get("income", 0))
                total_funding += amt
                records.append({"time_ms": int(item.get("time", 0)), "income": amt})
            chunk_start = chunk_end + 1
        logger.info(f"Binance funding fee: {total_funding:.4f} USDT ({len(records)} records)")
        return total_funding, records
    except Exception as e:
        logger.error(f"Failed to get Binance funding fee: {str(e)}")
        return 0.0, []
    finally:
        await client.close()


_REBATE_CACHE: dict = {}  # (api_key16,start_ms,end_min,sym)->(rebate,monotonic_ts); 防 PnL 轮询反复打币安


async def _get_binance_rebate(account, start_time_ms, end_time_ms, symbol=None):
    """获取 Binance 返佣汇总（COMMISSION_REBATE income type）。带 10min 缓存, 降频防币安限频。"""
    import time as _t_rb
    _rb_key = (str(getattr(account, "api_key", ""))[:16], int(start_time_ms), int(end_time_ms) // 60000, symbol or "XAUUSDT")
    _rb_hit = _REBATE_CACHE.get(_rb_key)
    if _rb_hit and (_t_rb.monotonic() - _rb_hit[1]) < 600:
        return _rb_hit[0]
    from app.services.binance_client import BinanceFuturesClient
    _CHUNK_MS = 6 * 24 * 60 * 60 * 1000 + 23 * 60 * 60 * 1000 + 59 * 60 * 1000
    client = BinanceFuturesClient(account.api_key, account.api_secret,
                                   proxy_url=build_proxy_url(account.proxy_config))
    try:
        _sym_a = symbol or "XAUUSDT"
        total_rebate = 0.0
        chunk_start = start_time_ms
        while chunk_start < end_time_ms:
            chunk_end = min(chunk_start + _CHUNK_MS, end_time_ms)
            income_data = await client.get_income(
                symbol=_sym_a,
                income_type="COMMISSION_REBATE",
                start_time=chunk_start,
                end_time=chunk_end,
                limit=1000,
            )
            total_rebate += sum(float(item.get("income", 0)) for item in income_data)
            chunk_start = chunk_end + 1
        logger.info(f"Binance rebate: {total_rebate:.4f} USDT")
        _REBATE_CACHE[_rb_key] = (total_rebate, _t_rb.monotonic())
        return total_rebate
    except Exception as e:
        logger.error(f"Failed to get Binance rebate: {str(e)}")
        return 0.0
    finally:
        await client.close()


async def _get_mt5_trades_realtime(account, start_time_ms, end_time_ms, db=None, mt5_symbol=None):
    """通过该账户关联的 MT5 Bridge 获取成交历史。

    每个 MT5 账户在 mt5_clients 表中记录了 bridge_service_port，
    不同用户的 Bridge 运行在不同端口，必须按账户动态选择端口，
    否则会查到其他用户的交易数据（数据隔离问题）。
    """
    import os
    import httpx
    from sqlalchemy import select as sa_select
    from app.models.mt5_client import MT5Client

    bridge_host = os.getenv("MT5_BRIDGE_HOST", "http://172.31.5.62")
    api_key     = os.getenv("MT5_API_KEY", "")
    headers     = {"X-Api-Key": api_key} if api_key else {}

    # 查询该账户关联的 MT5 客户端，获取 bridge_service_port
    bridge_port = None
    if db:
        try:
            result = await db.execute(
                sa_select(MT5Client.bridge_service_port).where(
                    MT5Client.account_id == account.account_id,
                    MT5Client.is_active == True,
                    MT5Client.is_system_service == False,   # 排除系统服务账户（无交易）
                    MT5Client.bridge_service_port.isnot(None),
                ).order_by(MT5Client.priority).limit(1)
            )
            bridge_port = result.scalar_one_or_none()
        except Exception as e:
            logger.warning(f"Failed to query mt5_clients for account {account.account_id}: {e}")

    if not bridge_port:
        logger.info(f"No Bridge port found for MT5 account {account.account_name} ({account.account_id}), skipping")
        return []

    bridge_url = f"{bridge_host}:{bridge_port}"

    # 查询天数：从 start_time_ms 到现在
    from datetime import datetime as _dt, timezone as _tz
    start_dt = _dt.fromtimestamp(start_time_ms / 1000, tz=_tz.utc)
    now_dt   = _dt.now(tz=_tz.utc)
    # days = 从 start_time 到当前时间的天数，确保 Bridge 能覆盖查询范围
    # Bridge API 只支持"最近N天"，精确过滤由时间戳在代码中完成
    days = max(1, int((now_dt - start_dt).total_seconds() / 86400) + 2)
    days = min(days, 365)

    logger.info(f"Fetching MT5 deals via Bridge :{bridge_port}, days={days}, account={account.account_name}")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{bridge_url}/mt5/history/deals",
                                    headers=headers, params={"days": days})
            resp.raise_for_status()
            all_deals = resp.json().get("deals", [])
    except Exception as e:
        logger.error(f"MT5 Bridge deals request failed: {e}")
        return []

    # 时间过滤（Bridge 返回 unix timestamp，单位秒）
    start_ts = start_time_ms / 1000
    end_ts   = end_time_ms   / 1000
    # mt5_symbol passed in by the endpoint. Some MT5 brokers append ".s"
    # to symbol names — accept both variants.
    _sym_b = mt5_symbol or "XAUUSD+"
    target_symbols = {_sym_b, _sym_b.replace("+", ".s")}
    # FIX: MT5 deal.time is broker-server-local (EET/EEST = UTC+2/+3), NOT UTC.
    # Comparing raw broker time against UTC start/end bounds filters out the most
    # recent ~3h of deals (their broker timestamp exceeds the UTC end_ts), which is
    # why afternoon hedge records went missing. Convert broker time -> UTC first.
    from app.utils.time_utils import mt5_server_ts_to_utc as _mt5_to_utc
    filtered = [
        d for d in all_deals
        if d.get("symbol") in target_symbols
        and start_ts <= _mt5_to_utc(int(d.get("time", 0))) <= end_ts
    ]
    logger.info(f"MT5 Bridge: {len(filtered)} deals in range out of {len(all_deals)} total")

    # 转换为与 MT5Client 返回格式兼容的对象（dict → namedtuple-like）
    class _Deal:
        __slots__ = ["ticket","symbol","type","volume","price","profit","swap","commission","time","comment","entry"]
        def __init__(self, d):
            self.ticket     = d.get("ticket", 0)
            self.symbol     = d.get("symbol", "")
            self.type       = d.get("type", 2)       # 0=Buy, 1=Sell, 2=Balance
            self.volume     = float(d.get("volume", 0))
            self.price      = float(d.get("price", 0))
            self.profit     = float(d.get("profit", 0))
            self.swap       = float(d.get("swap", 0))
            self.commission = float(d.get("commission", 0))
            self.time       = int(d.get("time", 0))
            self.comment    = d.get("comment", "")
            self.entry      = int(d.get("entry", 0))  # 0=In(开仓), 1=Out(平仓)

    return [(_Deal(d), account.account_name) for d in filtered]



async def _get_bybit_trades_realtime(account, start_time_ms, end_time_ms, symbol=None):
    """获取 Bybit V5 API 主账号成交历史（非MT5账户，Bybit Linear合约）。
    使用 GET /v5/execution/list 获取成交明细。
    """
    from app.services.bybit_client import BybitV5Client
    from app.core.proxy_utils import build_proxy_url
    client = BybitV5Client(account.api_key, account.api_secret,
                           proxy_url=build_proxy_url(account.proxy_config))
    try:
        bybit_symbol = symbol or "XAUUSDT"
        params = {
            "category": "linear",
            "symbol": bybit_symbol,
            "startTime": str(start_time_ms),
            "endTime": str(end_time_ms),
            "limit": 200,
        }
        resp = await client._request("GET", "/v5/execution/list", signed=True, params=params)
        result = resp.get("result", {})
        rows = result.get("list", [])
        trades = []
        for r in rows:
            exec_time = int(r.get("execTime", 0))
            qty = float(r.get("execQty", 0))
            price = float(r.get("execPrice", 0))
            fee = float(r.get("execFee", 0))
            side = r.get("side", "").upper()
            is_maker = r.get("isMaker", False)
            trades.append({
                "time": exec_time,
                "commission": str(abs(fee)),
                "commissionAsset": "USDT",
                "side": side,
                "price": str(price),
                "qty": str(qty),
                "maker": is_maker,
                "symbol": bybit_symbol,
                "id": r.get("execId", ""),
            })
        logger.info(f"Bybit V5 trades: {len(trades)} records for {account.account_name}")
        return trades
    except Exception as e:
        logger.error(f"Bybit V5 trades error [{account.account_name}]: {e}")
        return []
    finally:
        await client.close()


async def _get_bybit_realized_pnl(account, start_time_ms, end_time_ms, symbol=None):
    """获取 Bybit V5 主账号已实现盈亏 — /v5/position/closed-pnl。"""
    from app.services.bybit_client import BybitV5Client
    from app.core.proxy_utils import build_proxy_url
    client = BybitV5Client(account.api_key, account.api_secret,
                           proxy_url=build_proxy_url(account.proxy_config))
    try:
        result = await client.get_profit_loss(
            category="linear",
            symbol=symbol or "",
            start_time=start_time_ms,
            end_time=end_time_ms,
        )
        rows = result.get("result", {}).get("list", [])
        total_pnl = sum(float(r.get("closedPnl", 0)) for r in rows)
        logger.info(f"Bybit V5 realized PnL: {total_pnl:.2f} USDT ({len(rows)} records) for {account.account_name}")
        return total_pnl
    except Exception as e:
        logger.error(f"Bybit V5 realized PnL error [{account.account_name}]: {e}")
        return 0.0
    finally:
        await client.close()


def _format_binance_trades(trades):
    """格式化Binance交易数据，支持 (trade, account_name) 元组或裸 trade dict"""
    from app.utils.time_utils import utc_ms_to_beijing
    formatted = []
    for item in trades:
        if isinstance(item, tuple):
            trade, account_name = item
        else:
            trade, account_name = item, "主账号"

        # 获取交易时间
        trade_time = trade.get("time", 0)
        beijing_time = utc_ms_to_beijing(trade_time)

        # 获取手续费（userTrades API返回准确的commission）
        commission = abs(float(trade.get("commission", 0)))
        commission_asset = trade.get("commissionAsset", "USDT")  # BNB 或 USDT

        # 获取方向（side字段：BUY或SELL）
        side = trade.get("side", "").lower()

        # 获取价格和数量
        price = float(trade.get("price", 0))
        quantity = float(trade.get("qty", 0))
        amount = price * quantity  # 成交额

        # 判断是否为Maker（挂单）还是Taker（吃单）
        is_maker = trade.get("maker", False)

        formatted.append({
            "timestamp": beijing_time,
            "account_name": account_name,
            "symbol": trade.get("symbol", ""),
            "side": side,
            "price": price,
            "quantity": quantity,
            "amount": round(amount, 2),
            "maker": is_maker,
            "fee": round(commission, 2) if commission_asset == "USDT" else 0.0,
            "fee_bnb": round(commission, 6) if commission_asset == "BNB" else 0.0,
            "commission_asset": commission_asset,
            "id": str(trade.get("id")),
            "orderId": str(trade.get("orderId", "")),
            "realizedPnl": round(float(trade.get("realizedPnl", 0)), 4),
            "source": "unknown",  # 后续由 _enrich_trade_sources 标注
            "threshold": None,
            "client_order_id": None,
        })

    # 降序排序（最新的在最上面）
    return sorted(formatted, key=lambda x: x["timestamp"], reverse=True)


def _format_mt5_trades(deals):
    """格式化MT5交易数据，支持 (deal, account_name) 元组或裸deal对象。

    entry 字段：0=In(开仓), 1=Out(平仓)
    只有平仓交易(entry==1)的 profit 才是已实现盈亏。
    """
    from app.utils.time_utils import mt5_time_to_beijing
    formatted = []
    realized_pnl = 0.0  # 仅统计平仓交易的已实现盈亏
    for item in deals:
        if isinstance(item, tuple):
            deal, account_name = item
        else:
            deal, account_name = item, "对冲账户"

        beijing_time = mt5_time_to_beijing(deal.time)

        if deal.type == 0:
            side = "buy"
        elif deal.type == 1:
            side = "sell"
        else:
            side = "unknown"

        price = deal.price
        quantity = deal.volume
        amount = price * quantity

        fee = abs(float(deal.commission)) if hasattr(deal, 'commission') and deal.commission != 0 else 0.00
        profit = float(deal.profit) if hasattr(deal, 'profit') else 0.00
        overnight_fee = float(deal.swap) if hasattr(deal, 'swap') else 0.00
        entry = int(deal.entry) if hasattr(deal, 'entry') else 0

        # 只有平仓交易(entry==1)的profit为已实现盈亏
        if entry == 1:
            realized_pnl += profit

        formatted.append({
            "timestamp": beijing_time,
            "account_name": account_name,
            "symbol": deal.symbol,
            "side": side,
            "price": price,
            "quantity": quantity,
            "amount": round(amount, 2),
            "overnight_fee": round(overnight_fee, 2),
            "fee": round(fee, 2),
            "profit": round(profit, 2),
            "entry": entry,  # 0=开仓, 1=平仓
            "id": str(deal.ticket),
        })

    logger.info(f"Formatted {len(formatted)} MT5 trades, realized PnL (close deals): {realized_pnl:.2f}")
    return sorted(formatted, key=lambda x: x["timestamp"], reverse=True)


async def _enrich_trade_sources(
    formatted_trades,
    primary_accs,
    start_ms,
    end_ms,
    symbol,
    a_platform_id,
):
    """为每条主账号成交标注 source/threshold/client_order_id。

    流程:
    1. 调用 Binance get_all_orders 获取该时段所有订单的 clientOrderId
    2. 根据前缀判断 source: s-=strategy, m-=manual, 无前缀=manual
    3. 对 strategy 订单, 从 Redis 读取 strategy_trade_meta:{order_id} 补 threshold
    """
    if a_platform_id != 1 or not formatted_trades:
        # Bybit/其他平台暂未支持
        for t in formatted_trades:
            t["source"] = "manual"
        return

    # 收集所有 orderId
    order_ids_needed = {t["orderId"] for t in formatted_trades if t.get("orderId")}
    if not order_ids_needed:
        return

    # 1. 调用 get_all_orders 获取 clientOrderId 映射
    order_meta = {}  # orderId -> clientOrderId
    from app.services.binance_client import BinanceFuturesClient
    for account in primary_accs:
        try:
            client = BinanceFuturesClient(
                account.api_key, account.api_secret,
                proxy_url=build_proxy_url(account.proxy_config),
            )
            try:
                _chunk_ms = 6 * 24 * 60 * 60 * 1000 + 23 * 60 * 60 * 1000 + 59 * 60 * 1000
                chunk_start = start_ms
                while chunk_start < end_ms:
                    chunk_end = min(chunk_start + _chunk_ms, end_ms)
                    orders = await client.get_all_orders(
                        symbol=symbol,
                        start_time=chunk_start,
                        end_time=chunk_end,
                        limit=1000,
                    )
                    for o in orders:
                        oid = str(o.get("orderId", ""))
                        coid = o.get("clientOrderId", "") or ""
                        if oid:
                            order_meta[oid] = coid
                    chunk_start = chunk_end + 1
            finally:
                await client.close()
        except Exception as e:
            logger.warning(f"[enrich] get_all_orders failed for {account.account_name}: {e}")

    # 2. 标注 source / client_order_id / coid_pair_code
    #    新格式 clientOrderId: s-{PAIR_CODE}-{base36}{hex}
    #    旧格式: s-{base36}{hex} (pair_code 为空 → 不做过滤)
    import re as _re
    _PAIR_RE = _re.compile(r'^s-([A-Z][A-Z0-9]*)-')
    strategy_order_ids = []
    for t in formatted_trades:
        oid = t.get("orderId", "")
        coid = order_meta.get(oid, "")
        t["client_order_id"] = coid
        if coid.startswith("s-"):
            t["source"] = "strategy"
            strategy_order_ids.append(oid)
            _m = _PAIR_RE.match(coid)
            t["coid_pair_code"] = _m.group(1) if _m else None
        elif coid.startswith("m-"):
            t["source"] = "manual"
            t["coid_pair_code"] = None
        else:
            t["source"] = "manual"
            t["coid_pair_code"] = None

    # 3. 对 strategy 成交，从 Redis 读取 threshold
    if strategy_order_ids:
        try:
            from app.core.redis_client import redis_client as _rc
            import json as _json
            for oid in strategy_order_ids:
                try:
                    raw = await _rc.client.get(f"strategy_trade_meta:{oid}")
                    if raw:
                        meta = _json.loads(raw)
                        for t in formatted_trades:
                            if t.get("orderId") == oid:
                                t["threshold"] = meta.get("threshold")
                                t["strategy_type"] = meta.get("strategy_type")
                                t["trigger_spread"] = meta.get("trigger_spread")
                except Exception as _e:
                    logger.debug(f"[enrich] Redis read failed for {oid}: {_e}")
        except Exception as e:
            logger.warning(f"[enrich] Redis enrich block failed: {e}")


def _build_paired_trades(binance_trades, mt5_trades, conversion_factor: float = 100.0):
    """按 orderId 聚合主账号成交 + 1分钟时间窗口匹配 MT5 成交。

    返回每个配对包含:
    - timestamp_primary, side_primary, avg_price_primary, qty_primary
    - timestamp_hedge, side_hedge, avg_price_hedge, qty_hedge
    - source (strategy/manual)
    - threshold (仅 strategy)
    - spread (avg_price_primary - avg_price_hedge, abs)
    - slippage (spread - threshold, 仅 strategy)
    """
    from datetime import datetime
    import re

    if not binance_trades:
        return []

    # 按 orderId 聚合 (orderId 相同的多条 fill 是同一笔订单)
    groups = {}  # orderId -> {trades: [], total_qty, total_quote, side}
    for t in binance_trades:
        oid = t.get("orderId") or t.get("id")
        if not oid:
            continue
        if oid not in groups:
            groups[oid] = {
                "trades": [],
                "total_qty": 0.0,
                "total_quote": 0.0,
                "side": t.get("side"),
                "source": t.get("source", "manual"),
                "threshold": t.get("threshold"),
                "client_order_id": t.get("client_order_id"),
                "strategy_type": t.get("strategy_type"),
                "trigger_spread": t.get("trigger_spread"),
            }
        groups[oid]["trades"].append(t)
        q = float(t.get("quantity") or 0)
        p = float(t.get("price") or 0)
        groups[oid]["total_qty"] += q
        groups[oid]["total_quote"] += q * p
        # source/threshold 取最新非空值
        if t.get("source") and t.get("source") != "unknown":
            groups[oid]["source"] = t["source"]
        if t.get("threshold") is not None:
            groups[oid]["threshold"] = t["threshold"]

    paired = []
    used_mt5_ids = set()

    # 因果 FIFO: 主腿(maker)按成交时间从早到晚处理, 逐一吃掉其后触发的对冲(taker)成交,
    # 避免"最近时间贪心"把相邻订单的对冲腿错配给本单。
    def _grp_min_ts(gg):
        _ts = [t.get("timestamp") for t in gg["trades"] if t.get("timestamp")]
        return min(_ts) if _ts else ""
    for oid, g in sorted(groups.items(), key=lambda kv: _grp_min_ts(kv[1])):
        if g["total_qty"] <= 0:
            continue
        avg_price_p = g["total_quote"] / g["total_qty"]
        # 时间取最后一条 fill
        ts_p = max((t["timestamp"] for t in g["trades"]), default=None)
        side_p = g["side"]
        symbol_p = g["trades"][0].get("symbol", "")

        # 找匹配的 MT5 成交: 时间窗口 ±60s, 方向相反 (主买↔冲卖, 主卖↔冲买)
        matched_mt5 = []
        if ts_p:
            try:
                t_p_dt = datetime.fromisoformat(ts_p.replace(" ", "T")) if isinstance(ts_p, str) else ts_p
            except Exception:
                t_p_dt = None

            if t_p_dt:
                # 主腿是 maker、对冲腿是 taker, 且方向相反(主买↔冲卖,主卖↔冲买)。
                # 对冲在主腿成交后瞬间触发, 故只取方向相反、时间在主腿成交后(允许 5s 时钟
                # 偏差、窗口 90s)的对冲成交, 并按成交时间升序(FIFO)消费。
                _hedge_side = 'sell' if str(side_p).lower() == 'buy' else 'buy'
                for mt in mt5_trades:
                    if mt["id"] in used_mt5_ids:
                        continue
                    if str(mt.get("side", "")).lower() != _hedge_side:
                        continue
                    try:
                        mt_ts = mt["timestamp"]
                        if isinstance(mt_ts, str):
                            mt_dt = datetime.fromisoformat(mt_ts.replace(" ", "T"))
                        else:
                            mt_dt = mt_ts
                        offset = (mt_dt - t_p_dt).total_seconds()
                        if -5.0 <= offset <= 90.0:
                            matched_mt5.append((mt_dt, mt))
                    except Exception:
                        continue
                matched_mt5.sort(key=lambda x: x[0])  # FIFO: 最早触发的对冲成交先配

        # 汇总匹配的 MT5
        hedge_total_qty = 0.0
        hedge_total_quote = 0.0
        hedge_side = None
        hedge_ts = None
        hedge_symbol = ""
        # FIX: consume nearest MT5 deals only until the hedge quantity covers THIS
        # Binance order, instead of greedily eating every deal within the 60s window.
        # 1 Binance unit (e.g. 1 XAU) = 1/conversion_factor lots (e.g. 0.01 lot).
        # Over-consuming starved adjacent orders -> they showed "未匹配" despite an
        # MT5 deal existing for them.
        expected_lots = (g["total_qty"] / conversion_factor) if conversion_factor else g["total_qty"]
        _this_pair_mt5 = []  # 本配对消耗的 MT5 deals
        for _, mt in matched_mt5:  # FIFO 时间序消费
            if hedge_total_qty >= expected_lots - 1e-9:
                break
            used_mt5_ids.add(mt["id"])
            _this_pair_mt5.append(mt)
            q = float(mt.get("quantity") or 0)
            p = float(mt.get("price") or 0)
            hedge_total_qty += q
            hedge_total_quote += q * p
            hedge_side = mt.get("side")
            hedge_ts = mt.get("timestamp")
            hedge_symbol = mt.get("symbol", "")

        avg_price_h = hedge_total_quote / hedge_total_qty if hedge_total_qty > 0 else None

        # 价差/滑点(方向化、带符号; 更有利为负)
        # 方向约定与触发价差 calculate_spread 一致: reverse=主-对冲, forward=对冲-主
        spread = None
        slippage = None
        slippage_vs_trigger = None
        if avg_price_h is not None:
            _st = (g.get("strategy_type") or "")
            if "forward" in _st:
                realized = avg_price_h - avg_price_p          # 对冲 - 主
            elif "reverse" in _st:
                realized = avg_price_p - avg_price_h          # 主 - 对冲
            else:
                realized = abs(avg_price_p - avg_price_h)     # 手动单无方向, 退绝对值
            spread = round(realized, 4)
            # 滑点 = 实得相对"设定阈值(threshold)"的偏离, 更有利为负(开/平符号化):
            #   开仓(求高价差): threshold - realized; 平仓(求低价差): realized - threshold
            # 与实时滑点护栏(actual_spread - threshold)同口径, 且可与表内"价差/阈值"两列对账。
            _thr = g.get("threshold")
            if g["source"] == "strategy" and _thr is not None and ("forward" in _st or "reverse" in _st):
                if "opening" in _st:
                    slippage = round(float(_thr) - realized, 4)
                else:
                    slippage = round(realized - float(_thr), 4)
            # 审计列: 相对"触发瞬时真实价差(trigger_spread)"的纯执行滑点(独立, 不替代上面的"滑点")
            _trig = g.get("trigger_spread")
            if g["source"] == "strategy" and _trig is not None and ("forward" in _st or "reverse" in _st):
                if "opening" in _st:
                    slippage_vs_trigger = round(float(_trig) - realized, 4)
                else:
                    slippage_vs_trigger = round(realized - float(_trig), 4)

        # 聚合主账号费用
        primary_fee = sum(float(t.get("fee", 0)) for t in g["trades"])
        primary_pnl = sum(float(t.get("realizedPnl", 0)) for t in g["trades"])
        # 聚合对冲账户费用（仅本配对消耗的 MT5 成交）
        hedge_fee = sum(float(mt.get("fee", 0)) for mt in _this_pair_mt5)
        hedge_overnight = sum(float(mt.get("overnight_fee", 0)) for mt in _this_pair_mt5)
        hedge_profit = sum(float(mt.get("profit", 0)) for mt in _this_pair_mt5)

        paired.append({
            "id": oid,
            "timestamp_primary": ts_p,
            "side_primary": side_p,
            "avg_price_primary": round(avg_price_p, 4),
            "qty_primary": round(g["total_qty"], 4),
            "symbol_primary": symbol_p,
            "timestamp_hedge": hedge_ts,
            "side_hedge": hedge_side,
            "avg_price_hedge": round(avg_price_h, 4) if avg_price_h is not None else None,
            "qty_hedge": round(hedge_total_qty, 4) if hedge_total_qty > 0 else None,
            "symbol_hedge": hedge_symbol if hedge_total_qty > 0 else None,
            "source": g["source"],
            "threshold": g["threshold"],
            "spread": spread,
            "slippage": slippage,
            "trigger_spread": g.get("trigger_spread"),
            "slippage_vs_trigger": slippage_vs_trigger,
            "strategy_type": g.get("strategy_type"),
            "client_order_id": g.get("client_order_id"),
            "hedge_matched": hedge_total_qty > 0,
            "primary_fee": round(primary_fee, 4),
            "primary_pnl": round(primary_pnl, 4),
            "hedge_fee": round(hedge_fee, 4),
            "hedge_overnight": round(hedge_overnight, 4),
            "hedge_profit": round(hedge_profit, 4),
            "pair_profit": round(primary_pnl + hedge_profit, 4),
            "pair_total_fee": round(primary_fee + hedge_fee, 4),
            "funding_fee": 0.0,  # 后续由端点按资金费明细回填
        })

    # 按时间降序
    paired.sort(key=lambda x: x.get("timestamp_primary") or "", reverse=True)
    return paired



def _split_funding_by_pair_code(all_binance_trades, funding_records, target_pair_code):
    """根据持仓构成按比例拆分资金费到指定 pair_code。

    原理：资金费按持仓量收取。通过回放所有成交，在每个资金费时间点
    计算各 pair_code 的净仓位占比，按比例分配资金费。
    """
    import re as _re
    from datetime import datetime

    if not funding_records or not all_binance_trades:
        return 0.0

    _PAIR_RE = _re.compile(r'^s-([A-Z][A-Z0-9]*)-')

    # 构建时间排序的成交列表 (time_ms, qty_signed, pair_code)
    events = []
    for t in all_binance_trades:
        try:
            ts_str = t.get("timestamp", "")
            if isinstance(ts_str, str):
                # 北京时间 → UTC ms
                dt = datetime.fromisoformat(ts_str.replace(" ", "T"))
                t_ms = int(dt.timestamp() * 1000) - 8 * 3600 * 1000  # BJ → UTC
            else:
                t_ms = 0
        except Exception:
            t_ms = 0

        qty = float(t.get("quantity", 0))
        side = t.get("side", "")
        signed_qty = qty if side == "buy" else -qty

        coid_pc = t.get("coid_pair_code")
        if not coid_pc:
            # 旧格式或手动单：归入 "UNKNOWN" 桶
            coid_pc = "__UNKNOWN__"
        events.append((t_ms, signed_qty, coid_pc))

    events.sort(key=lambda x: x[0])
    funding_records_sorted = sorted(funding_records, key=lambda x: x["time_ms"])

    # 回放：在每个资金费时间点计算仓位比例
    position_by_pair = {}  # pair_code -> net_qty
    event_idx = 0
    total_for_target = 0.0

    for fr in funding_records_sorted:
        ft = fr["time_ms"]
        # 推进成交到此时间点
        while event_idx < len(events) and events[event_idx][0] <= ft:
            _, sq, pc = events[event_idx]
            position_by_pair[pc] = position_by_pair.get(pc, 0.0) + sq
            event_idx += 1

        # 计算各 pair 持仓占比（用绝对值）
        abs_positions = {pc: abs(q) for pc, q in position_by_pair.items() if abs(q) > 1e-9}
        total_abs = sum(abs_positions.values())
        if total_abs < 1e-9:
            # 无持仓时资金费通常为 0，但如有则不归属任何 pair
            continue

        target_abs = abs_positions.get(target_pair_code, 0.0)
        ratio = target_abs / total_abs
        total_for_target += fr["income"] * ratio

    return round(total_for_target, 4)


def _assign_funding_to_trades(formatted_trades, funding_records, all_binance_trades, target_pair_code):
    """将资金费明细分配到每笔主账号成交（与 _assign_funding_to_paired 同算法）。
    为每笔 trade 添加 funding_fee 字段。
    """
    import re as _re
    from datetime import datetime

    # 初始化所有 trade 的 funding_fee
    for t in formatted_trades:
        t["funding_fee"] = 0.0

    if not funding_records or not formatted_trades:
        return

    _PAIR_RE = _re.compile(r'^s-([A-Z][A-Z0-9]*)-')

    # 构建成交事件列表 (time_ms, qty_signed, pair_code)
    events = []
    for t in all_binance_trades:
        try:
            ts_str = t.get("timestamp", "")
            if isinstance(ts_str, str):
                dt = datetime.fromisoformat(ts_str.replace(" ", "T"))
                t_ms = int(dt.timestamp() * 1000) - 8 * 3600 * 1000
            else:
                t_ms = 0
        except Exception:
            t_ms = 0
        qty = float(t.get("quantity", 0))
        side = t.get("side", "")
        signed_qty = qty if side == "buy" else -qty
        coid_pc = t.get("coid_pair_code") or "__UNKNOWN__"
        events.append((t_ms, signed_qty, coid_pc))
    events.sort(key=lambda x: x[0])

    # 解析 formatted_trades 的时间戳并排序
    trades_with_ms = []
    for t in formatted_trades:
        try:
            ts_str = t.get("timestamp", "")
            if isinstance(ts_str, str):
                dt = datetime.fromisoformat(ts_str.replace(" ", "T"))
                t_ms = int(dt.timestamp() * 1000) - 8 * 3600 * 1000
            else:
                t_ms = 0
        except Exception:
            t_ms = 0
        trades_with_ms.append((t_ms, t))
    trades_with_ms.sort(key=lambda x: x[0])

    funding_sorted = sorted(funding_records, key=lambda x: x["time_ms"])

    position_by_pair = {}
    event_idx = 0

    for fr in funding_sorted:
        ft = fr["time_ms"]
        while event_idx < len(events) and events[event_idx][0] <= ft:
            _, sq, pc = events[event_idx]
            position_by_pair[pc] = position_by_pair.get(pc, 0.0) + sq
            event_idx += 1

        abs_positions = {pc: abs(q) for pc, q in position_by_pair.items() if abs(q) > 1e-9}
        total_abs = sum(abs_positions.values())
        if total_abs < 1e-9:
            continue
        target_abs = abs_positions.get(target_pair_code, 0.0)
        if target_abs < 1e-9:
            continue
        ratio = target_abs / total_abs
        allocated = fr["income"] * ratio

        # 分配到最近的前序 trade
        best_t = None
        for t_ms, t in trades_with_ms:
            if t_ms <= ft:
                best_t = t
            else:
                break
        if best_t is None and trades_with_ms:
            best_t = trades_with_ms[0][1]
        if best_t:
            best_t["funding_fee"] = round(best_t.get("funding_fee", 0.0) + allocated, 4)


def _assign_funding_to_paired(paired_trades, funding_records, all_binance_trades, target_pair_code):
    """将资金费明细事件分配到配对成交行。

    对每条资金费记录，按该时刻的仓位构成计算 target_pair_code 的份额，
    然后分配到时间最近的前序配对成交行。
    """
    import re as _re
    from datetime import datetime

    if not funding_records or not paired_trades:
        return

    _PAIR_RE = _re.compile(r'^s-([A-Z][A-Z0-9]*)-')

    # 构建成交事件列表 (time_ms, qty_signed, pair_code)
    events = []
    for t in all_binance_trades:
        try:
            ts_str = t.get("timestamp", "")
            if isinstance(ts_str, str):
                dt = datetime.fromisoformat(ts_str.replace(" ", "T"))
                t_ms = int(dt.timestamp() * 1000) - 8 * 3600 * 1000
            else:
                t_ms = 0
        except Exception:
            t_ms = 0
        qty = float(t.get("quantity", 0))
        side = t.get("side", "")
        signed_qty = qty if side == "buy" else -qty
        coid_pc = t.get("coid_pair_code") or "__UNKNOWN__"
        events.append((t_ms, signed_qty, coid_pc))
    events.sort(key=lambda x: x[0])

    # 按时间升序排列配对成交 + 解析时间戳
    paired_with_ms = []
    for p in paired_trades:
        try:
            ts_str = p.get("timestamp_primary", "")
            if isinstance(ts_str, str):
                dt = datetime.fromisoformat(ts_str.replace(" ", "T"))
                p_ms = int(dt.timestamp() * 1000) - 8 * 3600 * 1000
            else:
                p_ms = 0
        except Exception:
            p_ms = 0
        paired_with_ms.append((p_ms, p))
    paired_with_ms.sort(key=lambda x: x[0])

    funding_sorted = sorted(funding_records, key=lambda x: x["time_ms"])

    # 回放仓位 + 分配
    position_by_pair = {}
    event_idx = 0

    for fr in funding_sorted:
        ft = fr["time_ms"]
        # 推进成交到此时间点
        while event_idx < len(events) and events[event_idx][0] <= ft:
            _, sq, pc = events[event_idx]
            position_by_pair[pc] = position_by_pair.get(pc, 0.0) + sq
            event_idx += 1

        # 计算 target pair 的资金费份额
        abs_positions = {pc: abs(q) for pc, q in position_by_pair.items() if abs(q) > 1e-9}
        total_abs = sum(abs_positions.values())
        if total_abs < 1e-9:
            continue
        target_abs = abs_positions.get(target_pair_code, 0.0)
        if target_abs < 1e-9:
            continue
        ratio = target_abs / total_abs
        allocated = fr["income"] * ratio

        # 找时间最近的前序配对成交
        best_p = None
        for p_ms, p in paired_with_ms:
            if p_ms <= ft:
                best_p = p
            else:
                break
        if best_p is None and paired_with_ms:
            best_p = paired_with_ms[0][1]  # fallback: 第一条
        if best_p:
            best_p["funding_fee"] = round(best_p.get("funding_fee", 0.0) + allocated, 4)


def _calculate_stats(binance_trades, mt5_trades, binance_realized_pnl=0.0, binance_funding_fee=0.0,
                     binance_rebate=0.0, bnb_price=0.0):
    """计算交易统计数据（含资金费/返佣/返佣前利润/返佣后净利润）

    返佣前利润 = binanceRealizedPnL + mt5RealizedPnL + fundingFee + mt5OvernightFee
                 - binanceFee(USDT) - binanceBnbFee*bnb_price - mt5Fee
    返佣后净利润 = 返佣前利润 + binanceRebate + mt5Rebate

    20260620: 此前返佣前利润漏扣【币安手续费】(只扣了MT5手续费), 导致利润偏高。
    现补扣: 币安USDT手续费直接扣; 币安BNB手续费按传入的 BNBUSDT 现价(bnb_price)折USDT后扣。
    bnb_price=0 时(取价失败)BNB部分不扣, 安全降级(宁可少扣不扣错), 并在日志标注。
    """
    stats = {
        "totalVolume": 0,
        "totalAmount": 0,
        "takerAmount": 0,
        "makerAmount": 0,
        "totalFees": 0,
        "bnbFees": 0,
        "realizedPnL": binance_realized_pnl,
        "fundingFee": binance_funding_fee,
        "binanceRebate": binance_rebate,
        "mt5Volume": 0,
        "mt5Amount": 0,
        "mt5OvernightFee": 0,
        "mt5Fee": 0,
        "mt5RealizedPnL": 0,
        "mt5Rebate": 0.0,  # MT5 返佣暂无数据源
    }

    # 计算Binance统计
    for trade in binance_trades:
        qty = trade.get("quantity", 0)
        amount = trade.get("amount", 0)
        fee_usdt = trade.get("fee", 0)         # USDT手续费
        fee_bnb = trade.get("fee_bnb", 0)      # BNB手续费
        is_maker = trade.get("maker", False)

        stats["totalVolume"] += qty
        stats["totalAmount"] += amount

        # 区分吃单和挂单成交额
        if is_maker:
            stats["makerAmount"] += amount
        else:
            stats["takerAmount"] += amount

        stats["totalFees"] += fee_usdt        # 只累计USDT手续费
        stats["bnbFees"] += fee_bnb           # BNB手续费单独汇总

    # 计算MT5统计
    for trade in mt5_trades:
        qty = trade.get("quantity", 0)
        amount = trade.get("amount", 0)
        fee = trade.get("fee", 0)
        overnight_fee = trade.get("overnight_fee", 0)
        profit = trade.get("profit", 0)
        entry = trade.get("entry", 0)  # 0=开仓, 1=平仓, 2=余额充值

        # 只统计真实交易（开仓/平仓，排除余额充值entry==2）
        if entry not in (0, 1):
            continue

        stats["mt5Volume"] += qty
        stats["mt5Amount"] += amount
        stats["mt5Fee"] += fee

        # MT5过夜费（swap）在每笔deal中都有，需全部汇总
        if overnight_fee != 0:
            stats["mt5OvernightFee"] += overnight_fee

        # 只有平仓交易(entry==1)的profit才是已实现平仓盈亏（MT5平台直接提供）
        if entry == 1:
            stats["mt5RealizedPnL"] += profit

    stats["totalVolume"] = round(stats["totalVolume"], 4)
    stats["totalAmount"] = round(stats["totalAmount"], 2)
    stats["takerAmount"] = round(stats["takerAmount"], 2)
    stats["makerAmount"] = round(stats["makerAmount"], 2)
    stats["totalFees"] = round(stats["totalFees"], 2)
    stats["bnbFees"] = round(stats["bnbFees"], 6)
    stats["mt5Volume"] = round(stats["mt5Volume"], 4)
    stats["mt5Amount"] = round(stats["mt5Amount"], 2)
    stats["mt5Fee"] = round(stats["mt5Fee"], 2)
    stats["mt5OvernightFee"] = round(stats["mt5OvernightFee"], 2)
    stats["mt5RealizedPnL"] = round(stats["mt5RealizedPnL"], 2)

    # 币安手续费折USDT: USDT部分直接用; BNB部分按 BNBUSDT 现价折算(取价失败则不折,安全降级)
    _binance_fee_usdt = round(float(stats["totalFees"]), 4)
    _binance_bnb_fee_usdt = round(float(stats["bnbFees"]) * float(bnb_price or 0.0), 4)
    stats["binanceFeeUsdtTotal"] = round(_binance_fee_usdt + _binance_bnb_fee_usdt, 4)
    stats["bnbPriceUsed"] = round(float(bnb_price or 0.0), 4)

    # 平仓利润(20260620, 前端红框第一个数) = 币安已实现 + MT5已实现(纯两腿平仓盈亏, 不含资金费/手续费/返佣)
    stats["closingProfit"] = round(stats["realizedPnL"] + stats["mt5RealizedPnL"], 2)

    # 返佣前利润 = Binance已实现 + MT5已实现 + 资金费 + MT5过夜费 - 币安手续费(USDT+BNB折算) - MT5手续费
    stats["profitBeforeRebate"] = round(
        stats["realizedPnL"] + stats["mt5RealizedPnL"]
        + stats["fundingFee"] + stats["mt5OvernightFee"]
        - _binance_fee_usdt - _binance_bnb_fee_usdt - stats["mt5Fee"], 2
    )
    # 返佣后净利润 = 返佣前利润 + 各方返佣
    stats["netProfitAfterRebate"] = round(
        stats["profitBeforeRebate"] + stats["binanceRebate"] + stats["mt5Rebate"], 2
    )
    stats["binanceRebate"] = round(stats["binanceRebate"], 4)
    stats["mt5Rebate"] = round(stats["mt5Rebate"], 2)

    if stats["bnbFees"] > 0 and not bnb_price:
        logger.warning(f"[stats] BNB手续费={stats['bnbFees']:.6f} 但 BNBUSDT 取价失败, 本次未折算扣除(利润略偏高)")
    logger.info(f"Stats calculated: Binance trades={len(binance_trades)}, MT5 trades={len(mt5_trades)}, "
                f"Binance realizedPnL={stats['realizedPnL']:.2f}, fundingFee={stats['fundingFee']:.4f}, "
                f"binanceFee(USDT+BNB折算)={stats['binanceFeeUsdtTotal']:.2f}(bnb@{stats['bnbPriceUsed']:.2f}), "
                f"bnbFees={stats['bnbFees']:.6f} BNB, MT5 realizedPnL={stats['mt5RealizedPnL']:.2f}, "
                f"MT5 overnightFee={stats['mt5OvernightFee']:.2f}, MT5Fee={stats['mt5Fee']:.2f}, "
                f"profitBeforeRebate={stats['profitBeforeRebate']:.2f}, "
                f"netProfitAfterRebate={stats['netProfitAfterRebate']:.2f}")
    return stats


"""Profit Chart Summary endpoint — replaces per-day realtime loop."""
from fastapi import Query as FQuery
from datetime import datetime as _dt, timezone as _tz, timedelta as _td
from collections import defaultdict


@router.get("/profit-chart-summary")
async def get_profit_chart_summary(
    start: str = FQuery(..., description="Start date YYYY-MM-DD (Beijing)"),
    end:   str = FQuery(None, description="End date YYYY-MM-DD (Beijing, inclusive)"),
    granularity: str = FQuery("day", description="day | week | month"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    收益图表聚合接口 — 低频高效版本。

    关键优化：
    - 直接调 Binance /fapi/v1/income（全期间分7天段拉取后内存聚合）
    - 直接调 MT5 Bridge /mt5/history/deals（一次拉取后内存过滤）
    - API 调用次数：~39次（Binance） + 1次（MT5）
    - 避免了原 V2 实现的 N天 × 7对 × 3类型 = 数千次调用

    日收益公式：realized_pnl + mt5_realized + funding_fee + mt5_overnight + unrealized_pnl
    """
    from app.services.binance_client import BinanceFuturesClient
    from app.core.proxy_utils import build_proxy_url
    from app.models.mt5_client import MT5Client
    from sqlalchemy import text as sa_text
    import os, httpx

    cst = _tz(offset=_td(hours=8))
    now_cst = _dt.now(tz=cst)

    def parse_date(s, default):
        if not s:
            return default
        for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S"):
            try:
                return _dt.strptime(s, fmt).replace(tzinfo=cst)
            except ValueError:
                continue
        return default

    start_dt = parse_date(start, now_cst - _td(days=7))
    end_dt   = parse_date(end, now_cst)
    end_dt   = end_dt.replace(hour=23, minute=59, second=59)

    start_ms = int(start_dt.timestamp() * 1000)
    end_ms   = int(end_dt.timestamp()   * 1000)
    # Binance income max window = 7 days; use 6d23h59m to be safe
    CHUNK_MS = 6 * 24 * 60 * 60 * 1000 + 23 * 60 * 60 * 1000 + 59 * 60 * 1000

    accounts, _ = await _get_user_accounts(db, current_user.user_id)
    if not accounts:
        return {"data": [], "summary": {}}

    # date_key -> {realized, funding, mt5_pnl, mt5_overnight, unrealized}
    day_data: dict = defaultdict(lambda: {
        "realized": 0.0, "funding": 0.0,
        "mt5_pnl": 0.0, "mt5_overnight": 0.0, "unrealized": 0.0
    })

    # ── 1. Binance income (platform_id=1) ────────────────────────────────────
    binance_accs = [a for a in accounts if a.platform_id == 1]
    for acc in binance_accs:
        client = BinanceFuturesClient(
            acc.api_key, acc.api_secret,
            proxy_url=build_proxy_url(acc.proxy_config)
        )
        try:
            for income_type, field in [("REALIZED_PNL", "realized"), ("FUNDING_FEE", "funding")]:
                cs = start_ms
                while cs < end_ms:
                    ce = min(cs + CHUNK_MS, end_ms)
                    try:
                        items = await client.get_income(
                            symbol=None, income_type=income_type,
                            start_time=cs, end_time=ce, limit=1000,
                        )
                        for item in items:
                            t_cst = _dt.fromtimestamp(int(item.get("time", 0)) / 1000, tz=cst)
                            dk = t_cst.strftime("%Y-%m-%d")
                            day_data[dk][field] += float(item.get("income", 0))
                    except Exception as e:
                        logger.warning(f"[profit-chart] {income_type} chunk error: {e}")
                    cs = ce + 1
        except Exception as e:
            logger.error(f"[profit-chart] Binance {acc.account_name}: {e}")
        finally:
            await client.close()

    # ── 2. MT5 deals (platform_id 2/3, is_mt5_account) ──────────────────────
    bridge_host = os.getenv("MT5_BRIDGE_HOST", "http://172.31.5.62")
    api_key_mt5 = os.getenv("MT5_API_KEY", "")
    mt5_headers = {"X-Api-Key": api_key_mt5} if api_key_mt5 else {}

    mt5_accs = [a for a in accounts if a.is_mt5_account and a.platform_id in (2, 3)]
    for acc in mt5_accs:
        try:
            res = await db.execute(
                __import__("sqlalchemy").select(MT5Client.bridge_service_port).where(
                    MT5Client.account_id == acc.account_id,
                    MT5Client.is_active == True,
                    MT5Client.is_system_service == False,
                    MT5Client.bridge_service_port.isnot(None),
                ).order_by(MT5Client.priority).limit(1)
            )
            port = res.scalar_one_or_none()
            if not port:
                continue

            total_days = max(1, int((end_dt - start_dt).total_seconds() / 86400) + 2)
            total_days = min(total_days, 365)
            start_ts = start_ms / 1000
            end_ts   = end_ms   / 1000

            async with httpx.AsyncClient(timeout=15.0) as hc:
                resp = await hc.get(
                    f"{bridge_host}:{port}/mt5/history/deals",
                    headers=mt5_headers, params={"days": total_days}
                )
                if resp.status_code != 200:
                    continue
                deals = resp.json().get("deals", [])

            for deal in deals:
                t = deal.get("time", 0)
                if not (start_ts <= t <= end_ts):
                    continue
                if not deal.get("symbol"):
                    continue
                entry = int(deal.get("entry", 2))
                if entry not in (0, 1):
                    continue
                dk = _dt.fromtimestamp(t, tz=cst).strftime("%Y-%m-%d")
                swap = float(deal.get("swap", 0))
                if swap != 0:
                    day_data[dk]["mt5_overnight"] += swap
                if entry == 1:
                    day_data[dk]["mt5_pnl"] += float(deal.get("profit", 0))
        except Exception as e:
            logger.error(f"[profit-chart] MT5 {acc.account_name}: {e}")

    # ── 3. Unrealized PnL from account_snapshots (last per day) ─────────────
    try:
        snap_res = await db.execute(sa_text("""
            SELECT
                to_char(
                    date_trunc('day', s.timestamp) AT TIME ZONE 'UTC' AT TIME ZONE 'Asia/Shanghai',
                    'YYYY-MM-DD'
                ) AS dk,
                COALESCE(SUM(last_v), 0) AS unrealized
            FROM (
                SELECT DISTINCT ON (a.account_id, date_trunc('day', s.timestamp))
                    a.account_id,
                    date_trunc('day', s.timestamp) AS day,
                    s.unrealized_pnl AS last_v
                FROM account_snapshots s
                JOIN accounts a ON a.account_id = s.account_id
                WHERE a.user_id = :uid
                  AND s.timestamp >= :st AND s.timestamp <= :en
                ORDER BY a.account_id, date_trunc('day', s.timestamp), s.timestamp DESC
            ) t
            GROUP BY dk ORDER BY dk
        """), {"uid": str(current_user.user_id), "st": start_dt, "en": end_dt})
        for row in snap_res:
            day_data[row.dk]["unrealized"] = float(row.unrealized)
    except Exception as e:
        logger.warning(f"[profit-chart] unrealized snapshot error: {e}")

    # ── 4. Aggregate by granularity ──────────────────────────────────────────
    def period_key(dk: str) -> str:
        d = _dt.strptime(dk, "%Y-%m-%d")
        if granularity == "week":
            return (d - _td(days=d.weekday())).strftime("%Y-%m-%d")
        if granularity == "month":
            return d.strftime("%Y-%m")
        return dk

    period_agg: dict = defaultdict(lambda: {
        "realized": 0.0, "funding": 0.0,
        "mt5_pnl": 0.0, "mt5_overnight": 0.0, "unrealized": 0.0
    })
    start_key = start_dt.strftime("%Y-%m-%d")
    end_key   = end_dt.strftime("%Y-%m-%d")
    for dk in sorted(dk for dk in day_data if start_key <= dk <= end_key):
        pk = period_key(dk)
        for k in ("realized", "funding", "mt5_pnl", "mt5_overnight"):
            period_agg[pk][k] += day_data[dk][k]
        period_agg[pk]["unrealized"] = day_data[dk]["unrealized"]  # last day wins

    # ── 5. Build output ──────────────────────────────────────────────────────
    cum = 0.0
    data_points = []
    for pk in sorted(period_agg):
        ag = period_agg[pk]
        pnl = (ag["realized"] + ag["funding"] +
               ag["mt5_pnl"] + ag["mt5_overnight"] + ag["unrealized"])
        cum += pnl
        data_points.append({
            "Period":        pk + "T00:00:00",
            "PnL":           round(pnl, 4),
            "RealizedPnL":   round(ag["realized"], 4),
            "FundingFee":    round(ag["funding"], 4),
            "Mt5PnL":        round(ag["mt5_pnl"], 4),
            "Mt5Overnight":  round(ag["mt5_overnight"], 4),
            "UnrealizedPnL": round(ag["unrealized"], 4),
            "CumPnL":        round(cum, 4),
        })

    last_unrealized = (
        period_agg[sorted(period_agg)[-1]]["unrealized"] if period_agg else 0.0
    )
    summary_out = {
        "total_pnl":      round(cum, 4),
        "realized_pnl":   round(sum(a["realized"]     for a in period_agg.values()), 4),
        "funding_fee":    round(sum(a["funding"]       for a in period_agg.values()), 4),
        "mt5_pnl":        round(sum(a["mt5_pnl"]       for a in period_agg.values()), 4),
        "mt5_overnight":  round(sum(a["mt5_overnight"]  for a in period_agg.values()), 4),
        "unrealized_pnl": round(last_unrealized, 4),
        "net_profit":     round(cum, 4),
        "total_fee":      0,
        "total_trades":   len(data_points),
    }
    return {"data": data_points, "summary": summary_out}
