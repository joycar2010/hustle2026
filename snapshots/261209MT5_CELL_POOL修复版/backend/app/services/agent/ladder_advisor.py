"""OpenCLAW → testgo 阶梯自动调参层(影子对比 → 分级自动应用)。

定位: 不碰下单热路径(testgo continuous_executor 原样执行), 只做慢变量调参 —
按小时评估各 target(user×strategy_type×pair) 的阶梯参数是否贴合近期点差分布,
LLM 产出 new_ladders 提案, 按 ladder_advisor_config.mode 分级处置:
  shadow     只落 ladder_advisor_log(不动配置不通知) — 观察期默认
  suggest    落库 + 飞书通知人工(不自动改)
  auto_small 幅度≤max_auto_pct 且通过硬校验 → 直接 UPDATE strategy_configs.ladders
             (testgo 运行中策略 3s 热重载生效), 超幅度降级为 suggest
  auto       同上但不设幅度上限(仍受30%硬上限)
硬校验(独立于LLM, 铁律):
  - 阶梯数不变, 每阶只允许改 openPrice/threshold/qtyLimit
  - qtyLimit 总量不得增加(防LLM加仓)
  - openPrice/threshold 单阶变幅硬上限30%
  - openPrice-threshold 利润间距 >= 按对成本线(config/ladder_cost_lines.json;
    =双边滑点+手续费+要求浮盈, 金对实测≈1.0; 未配置的对回退0.3并警示)
  - 冷却: 同 target cooldown_hours 内只动一次
回滚: ladder_advisor_log.old_ladders 存快照。
影子对比: 每条提案记 pnl_before_7d; 24h 后回填 pnl_after_24h。
"""
import asyncio
import json
import logging
import os
from typing import Any, Dict, List, Optional

from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.services.agent.codex_client import call_decider
from app.services.agent.feishu_broadcast import broadcast
from app.services.agent.ladder_shadow_replay import (
    compare_replays,
    proposal_fingerprint,
    replay_ladders,
    validate_ladder_proposal,
)

logger = logging.getLogger(__name__)

WAKE_INTERVAL_S = 3600           # 每小时评估一次
OUTCOME_BACKFILL_S = 1800        # 每30min回填 pnl_after_24h
REPLAY_VERSION = "shadow_replay_v1"
_task: Optional[asyncio.Task] = None
_outcome_task: Optional[asyncio.Task] = None

ADVISOR_SYSTEM_PROMPT = (
    "你是黄金/白银跨所对冲阶梯套利的调参器(不下单, 只调参数)。\n"
    "给定某 target 的当前阶梯配置和近24h点差分布统计, 判断阶梯是否贴合行情:\n"
    "- 若点差分布整体漂移(均值/中位数移动), 各阶 openPrice 可平移贴近可成交区\n"
    "- 若波动收窄, 远端 openPrice 长期够不到 → 可下调贴近 p90\n"
    "- 若波动放大, 可适度外推防止过早满仓\n"
    "- threshold(平仓价)与 openPrice 的间距=单笔毛利, 不得低于输入给定的 cost_line\n"
    "  (cost_line=该品种双边滑点+手续费+最低要求利润的实测合计, 低于它=每笔必亏)\n"
    "- 禁止增加任何 qtyLimit; 禁止增减阶梯数; 禁止翻转 enabled\n"
    "输出严格 JSON(无额外文字):\n"
    '{"action":"propose"|"no_change","rationale":"为什么/预期影响(<150字)",'
    '"new_ladders":[与输入同长度同字段的数组]}\n'
    "no_change 时 new_ladders 可为 null。"
)


def _load_cost_lines() -> dict:
    """按对最小毛利间距(=双边滑点+手续费+要求浮盈), 热读 config/ladder_cost_lines.json。
    20260709: 旧铁律0.3远低于实测成本线(IC双边滑点0.7+费0.07+浮盈0.2≈1.0),
    间距<成本线的提案=高频亏损搬运。未配置的对回退0.3并在提案日志警示。"""
    import os as _os, json as _j
    try:
        _p = _os.path.join(_os.path.dirname(__file__), "..", "..", "..", "config", "ladder_cost_lines.json")  # agent/比services/深一层
        with open(_p, "r", encoding="utf-8") as _f:
            data = _j.load(_f)
        return {k: float(v) for k, v in data.items() if not k.startswith("_") and isinstance(v, (int, float))}
    except Exception:
        return {}


async def _spread_stats(db, pair_code: str, hours: int = 24) -> Optional[Dict[str, Any]]:
    # 20260706 多对化: 由 symbol 口径改 pair_code(同A腿品种的XAU/ICXAU在symbol口径下无法区分)
    r = (await db.execute(text("""
        SELECT count(*) n,
               round(avg(forward_spread)::numeric,3),
               round((percentile_cont(0.1) WITHIN GROUP (ORDER BY forward_spread))::numeric,3),
               round((percentile_cont(0.5) WITHIN GROUP (ORDER BY forward_spread))::numeric,3),
               round((percentile_cont(0.9) WITHIN GROUP (ORDER BY forward_spread))::numeric,3),
               round(avg(reverse_spread)::numeric,3),
               round((percentile_cont(0.1) WITHIN GROUP (ORDER BY reverse_spread))::numeric,3),
               round((percentile_cont(0.5) WITHIN GROUP (ORDER BY reverse_spread))::numeric,3),
               round((percentile_cont(0.9) WITHIN GROUP (ORDER BY reverse_spread))::numeric,3)
        FROM spread_records
        WHERE timestamp > (now() at time zone 'utc') - make_interval(hours=>:h)
          AND pair_code = :pc
    """), {"h": hours, "pc": pair_code})).first()
    if not r or not r[0]:
        return None
    return {
        "n": int(r[0]),
        "forward": {"avg": float(r[1]), "p10": float(r[2]), "p50": float(r[3]), "p90": float(r[4])},
        "reverse": {"avg": float(r[5]), "p10": float(r[6]), "p50": float(r[7]), "p90": float(r[8])},
    }


async def _spread_series(db, pair_code: str, side: str, hours: int = 24):
    spread_column = "reverse_spread" if side == "reverse" else "forward_spread"
    rows = (await db.execute(text(f"""
        SELECT timestamp, {spread_column}
        FROM spread_records
        WHERE timestamp > (now() at time zone 'utc') - make_interval(hours=>:h)
          AND pair_code=:pc
          AND {spread_column} IS NOT NULL
        ORDER BY timestamp
    """), {"h": hours, "pc": pair_code})).all()
    return [(row[0], float(row[1])) for row in rows]


async def _execution_metrics(db, user_id: str, pair_code: str, side: str, hours: int = 24):
    """Pair/direction-attributed execution quality; this is not proposal PnL."""
    spread_expr = (
        "binance_price-mt5_price" if side == "reverse"
        else "mt5_price-binance_price"
    )
    row = (await db.execute(text(f"""
        WITH priced AS (
            SELECT e.execution_id, e.status, e.created_at, e.finished_at,
                   max(f.avg_price) FILTER (WHERE lower(f.venue)='binance') AS binance_price,
                   max(f.avg_price) FILTER (WHERE lower(f.venue)='mt5') AS mt5_price
            FROM executions e
            LEFT JOIN execution_fills f ON f.execution_id=e.execution_id
            WHERE e.user_id=CAST(:u AS UUID)
              AND e.pair_code=:pc
              AND e.strategy_type LIKE :side_pattern
              AND e.created_at > now() - make_interval(hours=>:h)
            GROUP BY e.execution_id
        )
        SELECT count(*) AS attempts,
               count(*) FILTER (WHERE status='FILLED') AS filled,
               count(*) FILTER (WHERE status='NO_FILL') AS no_fill,
               count(*) FILTER (WHERE status='BUDGET_GATED') AS budget_gated,
               count(*) FILTER (WHERE status='CRASHED') AS crashed,
               avg(extract(epoch from (finished_at-created_at)))
                   FILTER (WHERE finished_at IS NOT NULL) AS avg_duration_seconds,
               avg({spread_expr}) FILTER (
                   WHERE status='FILLED' AND binance_price IS NOT NULL AND mt5_price IS NOT NULL
               ) AS avg_realized_spread
        FROM priced
    """), {
        "u": str(user_id),
        "pc": pair_code,
        "side_pattern": f"{side}_%",
        "h": hours,
    })).first()
    attempts = int(row[0] or 0)
    filled = int(row[1] or 0)
    return {
        "window_hours": hours,
        "attempts": attempts,
        "filled": filled,
        "no_fill": int(row[2] or 0),
        "budget_gated": int(row[3] or 0),
        "crashed": int(row[4] or 0),
        "fill_rate_pct": round(filled / attempts * 100.0, 3) if attempts else 0.0,
        "avg_duration_seconds": round(float(row[5]), 3) if row[5] is not None else None,
        "avg_realized_spread": round(float(row[6]), 6) if row[6] is not None else None,
    }


async def _replay_comparison(
    db,
    user_id: str,
    pair_code: str,
    side: str,
    old_ladders: List[dict],
    new_ladders: List[dict],
    order_qty: float,
    opening_trigger_count: int,
    closing_trigger_count: int,
    cost_line: float,
):
    series = await _spread_series(db, pair_code, side, hours=24)
    old_metrics = replay_ladders(
        series, old_ladders, order_qty, opening_trigger_count,
        closing_trigger_count, cost_line,
    )
    proposal_metrics = replay_ladders(
        series, new_ladders, order_qty, opening_trigger_count,
        closing_trigger_count, cost_line,
    )
    actual_execution = await _execution_metrics(db, user_id, pair_code, side, hours=24)
    return {
        "version": REPLAY_VERSION,
        "status": "ok" if series else "insufficient_data",
        "pair_code": pair_code,
        "direction": side,
        "window_start": series[0][0].isoformat() if series else None,
        "window_end": series[-1][0].isoformat() if series else None,
        "samples": len(series),
        "assumptions": {
            "same_window": True,
            "one_order_batch_per_trigger": True,
            "order_qty": float(order_qty),
            "opening_trigger_count": int(opening_trigger_count or 1),
            "closing_trigger_count": int(closing_trigger_count or 1),
            "cost_floor_per_unit": float(cost_line),
            "cost_treatment": "conservative_cost_and_required_profit_floor",
            "unclosed_inventory_pnl_recognized": False,
        },
        "actual_execution": actual_execution,
        "old": old_metrics,
        "proposal": proposal_metrics,
        "delta": compare_replays(old_metrics, proposal_metrics),
    }


async def backfill_latest_replays(limit: int = 50) -> Dict[str, int]:
    """Evaluate only the latest legacy proposal per target; never changes ladders."""
    completed = 0
    failed = 0
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(text("""
            SELECT * FROM (
                SELECT DISTINCT ON (l.user_id, l.strategy_type, l.pair_code)
                       l.id, l.user_id, l.strategy_type, l.pair_code,
                       l.old_ladders, l.new_ladders,
                       sc.order_qty, sc.opening_sync_count, sc.closing_sync_count
                FROM ladder_advisor_log l
                JOIN strategy_configs sc
                  ON sc.user_id=l.user_id
                 AND sc.strategy_type=l.strategy_type
                 AND sc.pair_code=l.pair_code
                WHERE l.replay_metrics IS NULL
                  AND l.old_ladders IS NOT NULL
                  AND l.new_ladders IS NOT NULL
                ORDER BY l.user_id, l.strategy_type, l.pair_code, l.id DESC
            ) latest
            ORDER BY id DESC
            LIMIT :lim
        """), {"lim": max(1, min(int(limit), 200))})).all()
        cost_lines = _load_cost_lines()
        for row in rows:
            (log_id, user_id, strategy_type, pair_code, old_ladders, new_ladders,
             order_qty, opening_count, closing_count) = row
            side = "reverse" if "reverse" in strategy_type else "forward"
            cost_line = float(cost_lines.get(pair_code, 0.3))
            try:
                validation_error = _validate_diff(
                    old_ladders, new_ladders, None, min_gap=cost_line,
                )
                metrics = await _replay_comparison(
                    db, user_id, pair_code, side, old_ladders, new_ladders,
                    float(order_qty or 0), int(opening_count or 1),
                    int(closing_count or 1), cost_line,
                )
                fingerprint = proposal_fingerprint(
                    user_id, pair_code, strategy_type, old_ladders, new_ladders,
                )
                await db.execute(text("""
                    UPDATE ladder_advisor_log
                    SET replay_metrics=CAST(:metrics AS JSONB),
                        proposal_hash=:proposal_hash,
                        validation_error=:validation_error
                    WHERE id=:log_id
                """), {
                    "metrics": json.dumps(metrics),
                    "proposal_hash": fingerprint,
                    "validation_error": validation_error,
                    "log_id": log_id,
                })
                await db.commit()
                completed += 1
            except Exception as error:
                await db.rollback()
                failed += 1
                logger.warning(f"[ladder_advisor] replay backfill failed log={log_id}: {error}")
    return {"completed": completed, "failed": failed, "selected": len(rows)}


def _validate_diff(old: List[dict], new: List[dict], max_pct: Optional[float], min_gap: float = 0.3) -> Optional[str]:
    """硬校验(独立于LLM)。返回 None=通过, 否则违规原因。"""
    return validate_ladder_proposal(old, new, max_pct, min_gap)


async def _pnl_window(db, user_id: str, start_sql: str, end_sql: str, params: dict) -> float:
    """通用: [start,end) 窗口内该用户 binance income(非TRANSFER)+mt5平仓 的合计。"""
    q = f"""
        SELECT COALESCE((SELECT sum(bi.income) FROM binance_income bi
                JOIN accounts a ON bi.account_id=a.account_id
                WHERE a.user_id=CAST(:u AS UUID) AND bi.income_type<>'TRANSFER'
                  AND bi.income_time_ms >= {start_sql} AND bi.income_time_ms < {end_sql}),0)
             + COALESCE((SELECT sum(m.profit+m.swap+m.commission) FROM mt5_deals m
                JOIN accounts a ON m.account_id=a.account_id
                WHERE a.user_id=CAST(:u AS UUID) AND m.entry=1 AND m.symbol<>''
                  AND (extract(epoch from m.deal_time_utc)*1000) >= {start_sql}
                  AND (extract(epoch from m.deal_time_utc)*1000) < {end_sql}),0)
    """
    r = (await db.execute(text(q), {"u": str(user_id), **params})).scalar()
    return float(r or 0)


async def _evaluate_target(db, cfg_row, advisor_cfg) -> None:
    (user_id, strategy_type, pair_code, ladders, symbol, order_qty,
     opening_trigger_count, closing_trigger_count) = cfg_row
    old = ladders if isinstance(ladders, list) else json.loads(ladders)
    if not old:
        return
    stats = await _spread_stats(db, pair_code)
    if not stats or stats["n"] < 1000:
        return  # 点差样本不足不提案
    cool = (await db.execute(text("""
        SELECT count(*) FROM ladder_advisor_log
        WHERE user_id=CAST(:u AS UUID) AND strategy_type=:st AND pair_code=:pc
          AND action IN ('shadow','applied','suggested')
          AND old_ladders=CAST(:old AS JSONB)
          AND created_at > now() - make_interval(hours=>:ch)
    """), {"u": str(user_id), "st": strategy_type, "pc": pair_code, "old": json.dumps(old),
           "ch": int(advisor_cfg["cooldown_hours"])})).scalar()
    if cool:
        return
    side = "reverse" if "reverse" in strategy_type else "forward"
    _cost_lines = _load_cost_lines()
    cost_line = _cost_lines.get(pair_code)
    if cost_line is None:
        logger.warning(f"[ladder_advisor] {pair_code} 未配置成本线, 回退旧铁律0.3 — "
                       f"请在 config/ladder_cost_lines.json 补齐(=双边滑点+手续费+要求浮盈)")
        cost_line = 0.3
    user_prompt = json.dumps({
        "strategy_type": strategy_type, "pair_code": pair_code,
        "current_ladders": old, "spread_stats_24h": stats[side],
        "cost_line": cost_line,
        "note": (f"{side}方向; openPrice=开仓触发点差, threshold=平仓点差; "
                 f"cost_line={cost_line}=本品种双边滑点+手续费+最低要求利润, "
                 f"每层 openPrice-threshold 必须 >= cost_line, 否则每笔必亏"),
    }, ensure_ascii=False)
    try:
        # call_decider 返回 (proposal_dict|None, token_usage, latency_ms); 熔断开时返回 noop dict
        prop, _tok, _lat = await call_decider(ADVISOR_SYSTEM_PROMPT, user_prompt, db=db)
        if not isinstance(prop, dict):
            return
        if prop.get("action") == "noop":   # 熔断/降级 → 本轮跳过
            return
    except Exception as e:
        logger.warning(f"[ladder_advisor] LLM decide failed {pair_code}/{strategy_type}: {e}")
        return
    if prop.get("action") != "propose" or not prop.get("new_ladders"):
        return
    new = prop["new_ladders"]
    mode = advisor_cfg["mode"]
    max_pct = float(advisor_cfg["max_auto_pct"]) if mode == "auto_small" else None
    violation = _validate_diff(old, new, max_pct, min_gap=cost_line)
    fingerprint = proposal_fingerprint(user_id, pair_code, strategy_type, old, new)
    try:
        replay_metrics = await _replay_comparison(
            db, user_id, pair_code, side, old, new, float(order_qty or 0),
            int(opening_trigger_count or 1), int(closing_trigger_count or 1), cost_line,
        )
    except Exception as replay_error:
        logger.warning(
            f"[ladder_advisor] replay failed {pair_code}/{strategy_type}: {replay_error}"
        )
        replay_metrics = {
            "version": REPLAY_VERSION,
            "status": "error",
            "pair_code": pair_code,
            "direction": side,
            "error": type(replay_error).__name__,
        }

    action = "shadow"
    if mode in ("auto_small", "auto") and violation is None:
        action = "applied"
    elif mode in ("suggest", "auto_small", "auto"):
        action = "suggested"   # auto但违规→降级为建议

    if action == "applied":
        await db.execute(text("""
            UPDATE strategy_configs
            SET ladders=CAST(:l AS JSONB), update_time=now() at time zone 'utc'
            WHERE user_id=CAST(:u AS UUID) AND strategy_type=:st AND pair_code=:pc
        """), {"l": json.dumps(new), "u": str(user_id), "st": strategy_type, "pc": pair_code})
    await db.execute(text("""
        INSERT INTO ladder_advisor_log(user_id, strategy_type, pair_code, mode, action,
            old_ladders, new_ladders, rationale, spread_stats, replay_metrics,
            proposal_hash, validation_error)
        VALUES (CAST(:u AS UUID), :st, :pc, :mode, :act, CAST(:old AS JSONB), CAST(:new AS JSONB),
                :rat, CAST(:stats AS JSONB), CAST(:replay AS JSONB), :proposal_hash, :validation_error)
    """), {"u": str(user_id), "st": strategy_type, "pc": pair_code, "mode": mode, "act": action,
           "old": json.dumps(old), "new": json.dumps(new),
           "rat": ((prop.get("rationale") or "")[:1000]
                   + (f" [硬校验拦截:{violation}]" if violation else "")),
           "stats": json.dumps(stats), "replay": json.dumps(replay_metrics),
           "proposal_hash": fingerprint, "validation_error": violation})
    await db.commit()
    if action in ("applied", "suggested"):
        try:
            await broadcast(
                db,
                level="warning" if action == "applied" else "info",
                category="ladder_advisor",
                message=(f"[阶梯调参:{action}] {pair_code}/{strategy_type} — "
                         + (prop.get("rationale") or "")[:280]
                         + (f" (违规降级:{violation})" if violation else "")),
                pair_code=pair_code,
                owner_user_id=str(user_id),
            )
        except Exception:
            pass
    logger.info(f"[ladder_advisor] {pair_code}/{strategy_type} action={action} violation={violation}")


async def _loop():
    await asyncio.sleep(120)  # 起服延迟, 避开启动高峰
    while True:
        try:
            async with AsyncSessionLocal() as db:
                adv = (await db.execute(text(
                    "SELECT mode, max_auto_pct, cooldown_hours, enabled "
                    "FROM ladder_advisor_config WHERE id=1"))).first()
                if adv and adv[3]:
                    advisor_cfg = {"mode": adv[0], "max_auto_pct": adv[1], "cooldown_hours": adv[2]}
                    # 联动 /risk(20260704): kill_switch=紧急停机 → 暂停一切提案(含shadow)
                    _ks = (await db.execute(text(
                        "SELECT kill_switch FROM agent_state WHERE id=1"))).scalar()
                    if _ks:
                        logger.info("[ladder_advisor] paused by kill_switch")
                        await asyncio.sleep(WAKE_INTERVAL_S)
                        continue
                    # 联动作用域: agent_scope_targets 有 enabled 行时, 只评估其 (user,pair) 交集
                    _scope = {(str(r[0]), r[1]) for r in (await db.execute(text(
                        "SELECT user_id, pair_code FROM agent_scope_targets WHERE enabled"))).all()}
                    rows = (await db.execute(text("""
                        SELECT sc.user_id, sc.strategy_type, sc.pair_code, sc.ladders,
                               (SELECT ps.symbol FROM hedging_pairs hp
                                JOIN platform_symbols ps ON hp.symbol_a_id=ps.id
                                WHERE hp.pair_code=sc.pair_code LIMIT 1) AS symbol,
                               sc.order_qty, sc.opening_sync_count, sc.closing_sync_count
                        FROM strategy_configs sc
                        WHERE sc.is_enabled IS TRUE AND sc.ladders::text <> '[]'
                    """))).all()
                    for row in rows:
                        if _scope and (str(row[0]), row[2]) not in _scope:
                            continue  # 作用域启用时只评估选中的用户×产品对
                        try:
                            await _evaluate_target(db, row, advisor_cfg)
                        except Exception as e:
                            logger.warning(f"[ladder_advisor] target eval failed: {e}")
        except Exception as e:
            logger.error(f"[ladder_advisor] loop error: {e}")
        await asyncio.sleep(WAKE_INTERVAL_S)


async def _outcome_loop():
    """回填提案 24h 后的实际收益(影子对比核心数据)。"""
    await asyncio.sleep(300)
    while True:
        try:
            async with AsyncSessionLocal() as db:
                rows = (await db.execute(text("""
                    SELECT id, user_id FROM ladder_advisor_log
                    WHERE outcome_at IS NULL AND created_at < now() - interval '24 hours'
                    LIMIT 20
                """))).all()
                for log_id, uid in rows:
                    pnl = await _pnl_window(
                        db, uid,
                        "(SELECT extract(epoch from l.created_at)*1000 FROM ladder_advisor_log l WHERE l.id=:lid)",
                        "(SELECT (extract(epoch from l.created_at)+86400)*1000 FROM ladder_advisor_log l WHERE l.id=:lid)",
                        {"lid": log_id})
                    await db.execute(text(
                        "UPDATE ladder_advisor_log SET pnl_after_24h=:p, outcome_at=now() WHERE id=:lid"),
                        {"p": pnl, "lid": log_id})
                await db.commit()
        except Exception as e:
            logger.error(f"[ladder_advisor] outcome loop error: {e}")
        await asyncio.sleep(OUTCOME_BACKFILL_S)


def start():
    global _task, _outcome_task
    if os.getenv("LADDER_ADVISOR_ENABLED", "0").lower() not in ("1", "true", "on"):
        logger.info("[ladder_advisor] disabled by env")
        return
    loop = asyncio.get_event_loop()
    _task = loop.create_task(_loop())
    # Legacy account-wide outcome backfill is intentionally disabled. Shadow
    # proposals are now evaluated with pair/direction-attributed same-window replay.
    _outcome_task = None
    logger.info("[ladder_advisor] started (same-window shadow replay enabled)")


async def stop():
    for t in (_task, _outcome_task):
        if t:
            t.cancel()
