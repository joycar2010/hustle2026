"""Administrator-only, read-only PnL reconciliation WebSocket service.

No trading or exchange clients. Monetary data is aggregated from durable ledgers.
USD/USDT totals are nominal, not FX conversions; other currencies stay separate.
Never infer a zero balance or a covered time interval from an empty ledger.
"""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
import logging
import time as clock
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

LOG = logging.getLogger(__name__)
BJ = timezone(timedelta(hours=8))
ORIGIN = "https://admin.hustle2026.xyz"
ADMIN_ROLES = frozenset({"超级管理员", "系统管理员", "管理员", "admin", "super_admin", "system_admin"})
MAX_CONNECTIONS, MAX_PER_USER = 16, 3
MAX_ACCOUNTS, MAX_USERS = 150, 100
MAX_FRAME_BYTES, MAX_REPLY_BYTES = 8192, 2 * 1024 * 1024
AMOUNT_FIELDS = ("net_pnl", "realized_pnl", "commission", "funding_fee", "swap", "other_income")
NOMINAL = {"USD", "USDT"}
_connections = 0
_by_user = Counter()
_db_slots = asyncio.Semaphore(2)
_engine = _session = None


def _fail(message, status=503):
    raise HTTPException(status_code=status, detail=message)


def _now():
    return datetime.now(timezone.utc)


def _aware(value):
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _ms(day):
    return int(datetime.combine(day, time.min, BJ).timestamp() * 1000)


def _timestamp_ms(value):
    return int(_aware(value).timestamp() * 1000) if value is not None else None


def _iso_ms(value):
    return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat() if value is not None else None


def _day_ms(value):
    return datetime.fromtimestamp(value / 1000, timezone.utc).astimezone(BJ).date()


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Auth(StrictModel):
    type: Literal["auth"]
    token: str = Field(min_length=1, max_length=4096)


class RPC(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    op: Literal["pnl_report"]
    params: dict = Field(default_factory=dict)


class Report(StrictModel):
    start_date: date
    end_date: date
    user_id: UUID | None = None
    platform: Literal["all", "binance", "mt5", "bybit", "icmarkets"] = "all"
    group_by: Literal["day", "week", "month", "year"] = "day"


@asynccontextmanager
async def lifespan(app):
    global _engine, _session
    # Use the application's configured DB and JWT verifier, but separate pool.
    from app.core.config import settings

    _engine = create_async_engine(
        settings.DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://"),
        pool_size=2, max_overflow=0, pool_timeout=2, pool_pre_ping=True,
        connect_args={"server_settings": {
            "application_name": "admin_pnl_ws", "statement_timeout": "5000",
            "default_transaction_read_only": "on", "TimeZone": "UTC",
        }}, echo=False,
    )
    _session = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
    try:
        yield
    finally:
        await _engine.dispose()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@asynccontextmanager
async def db_session():
    async with _db_slots:
        async with _session() as db:
            async with db.begin():
                await db.execute(text("SET TRANSACTION READ ONLY"))
                await db.execute(text("SET LOCAL statement_timeout = '5s'"))
                yield db


async def _rows(db, sql, params=None):
    return [dict(r) for r in (await db.execute(text(sql), params or {})).mappings().all()]


def _token_uid(token):
    from app.core.security import decode_access_token

    try:
        payload = decode_access_token(token)
        return str(UUID(str(payload["sub"])))
    except (HTTPException, ValueError, KeyError, TypeError, AttributeError):
        _fail("认证已失效", 401)


async def _require_admin(db, uid):
    rows = await _rows(db, """SELECT user_id::text, role, is_active, is_subaccount
        FROM users WHERE user_id=CAST(:u AS uuid)""", {"u": uid})
    if not rows or not rows[0]["is_active"] or rows[0]["is_subaccount"] or rows[0]["role"] not in ADMIN_ROLES:
        _fail("仅授权管理员可访问盈亏对账", 403)


def _source(a):
    if a["is_mt5_account"] and a["platform_id"] in (2, 3):
        return "mt5_deals"
    if a["platform_id"] == 1 and not a["is_mt5_account"]:
        return "binance_income"
    return None


def _matches(a, platform):
    if platform == "all":
        return True
    if platform == "binance":
        return _source(a) == "binance_income"
    if platform == "mt5":
        return _source(a) == "mt5_deals"
    return _source(a) == "mt5_deals" and a["platform_id"] == (2 if platform == "bybit" else 3)


def _empty_money():
    return {k: Decimal(0) for k in AMOUNT_FIELDS}


def _money_add(target, row):
    for k in AMOUNT_FIELDS:
        target[k] += Decimal(str(row.get(k) or 0))


def _format_money(money, digits=8):
    return {k: round(float(money[k]), digits) for k in AMOUNT_FIELDS}


def _metric(records, complete, reportable=True):
    """Summary retains source currency detail and distinguishes unknown from zero."""
    totals = defaultdict(_empty_money)
    trades = 0
    for row in records:
        _money_add(totals[row["asset"]], row)
        trades += int(row.get("trade_count") or 0)
    nominal = _empty_money()
    for asset in NOMINAL:
        if asset in totals:
            _money_add(nominal, totals[asset])
    has_nominal = any(asset in totals for asset in NOMINAL)
    synced = _format_money(nominal, 2) if has_nominal else ({k: 0 for k in AMOUNT_FIELDS} if complete else {k: None for k in AMOUNT_FIELDS})
    # Partial records are evidence only: adding one leg while the other leg
    # is missing is not a reportable net PnL. Keep the observed amount under
    # synced_* fields and expose the headline metrics only for complete
    # scopes (or account-detail rows, which are explicitly evidence rows).
    out = synced if (complete or not reportable) else {k: None for k in AMOUNT_FIELDS}
    out.update({"trade_count": trades if (records or complete) and (complete or not reportable) else None,
                "data_complete": bool(complete),
                "data_status": "complete" if complete else ("partial" if records else "unavailable"),
                "synced_net_pnl": synced["net_pnl"],
                "synced_realized_pnl": synced["realized_pnl"],
                "partial_currency_breakdown": [dict(asset=asset, **_format_money(v)) for asset, v in sorted(totals.items())],
                "valuation_complete": bool(complete) and all(r["asset"] in NOMINAL and r.get("currency_source") != "platform_configuration" for r in records),
                "mt5_currency_assumed": any(r.get("currency_source") == "platform_configuration" for r in records),
                "other_currencies": [dict(asset=asset, **_format_money(v)) for asset, v in sorted(totals.items()) if asset not in NOMINAL],
                "currency_breakdown": [dict(asset=asset, **_format_money(v)) for asset, v in sorted(totals.items())]})
    return out


def _coverage(a, wm, first_ms, request_s, request_e):
    """Coverage is a verified intersection, never inferred from event timestamp."""
    # A missing event before the first trusted ledger row is unknown, not zero.
    # Use the first persisted source event as the effective inception; only
    # imported events earlier than registration can move that boundary back.
    created = _timestamp_ms(a.get("create_time"))
    source_start = first_ms if first_ms is not None else created
    relevant = max(request_s, source_start) if source_start is not None else request_s
    # Whole source-inception day is relevant; dates before it are not inferred.
    relevant = _ms(_day_ms(relevant))
    if relevant >= request_e:
        return dict(relevant_from_ms=relevant, covered_from_ms=None, covered_to_ms=None, status="not_applicable")
    if not _source(a):
        return dict(relevant_from_ms=relevant, covered_from_ms=None, covered_to_ms=None, status="unsupported_source")
    if not wm or wm.get("last_error") or first_ms is None:
        status = "sync_error" if wm and wm.get("last_error") else "missing_coverage"
        return dict(relevant_from_ms=relevant, covered_from_ms=None, covered_to_ms=None, status=status)
    cf, ct, at = wm.get("covered_from_ms"), wm.get("covered_to_ms"), _timestamp_ms(wm.get("last_sync_at"))
    if cf is None or ct is None or at is None or cf > min(ct, at):
        return dict(relevant_from_ms=relevant, covered_from_ms=None, covered_to_ms=None, status="missing_coverage")
    # A legacy watermark may run beyond the actual fetch time. Never claim that tail.
    # Convert inclusive covered_to_ms to exclusive bound, with time-of-sync as upper limit.
    end = min(int(ct) + 1, at + 1)
    status = "complete" if cf <= max(relevant, request_s) and end >= request_e else "partial"
    return dict(relevant_from_ms=relevant, covered_from_ms=int(cf), covered_to_ms=end, status=status)


def _complete(cov, start_ms, end_ms):
    start = max(cov["relevant_from_ms"], start_ms)
    if start >= end_ms:
        return True  # Not relevant before registration/known imported history.
    cf, ce = cov["covered_from_ms"], cov["covered_to_ms"]
    return cf is not None and ce is not None and cf <= start and ce >= end_ms


def _group_key(day, group_by):
    if group_by == "week":
        return day - timedelta(days=day.weekday())
    if group_by == "month":
        return day.replace(day=1)
    if group_by == "year":
        return day.replace(month=1, day=1)
    return day


async def get_report(db, p: Report, now=None):
    """Read-only bounded aggregate. Explicit auth is enforced by dispatch."""
    now = _aware(now or _now())
    today = now.astimezone(BJ).date()
    if p.start_date < date(2000,1,1) or p.end_date < p.start_date or p.end_date > today or (p.end_date - p.start_date).days >= 366:
        _fail("日期范围无效（含首尾最多366天，不可查询未来日期）", 400)
    start_ms, end_ms = _ms(p.start_date), min(_ms(p.end_date + timedelta(days=1)), _timestamp_ms(now))
    user_options = await _rows(db, """SELECT user_id::text, username, role, is_subaccount, is_active
        FROM users ORDER BY username LIMIT :lim""", {"lim": MAX_USERS + 1})
    if len(user_options) > MAX_USERS:
        _fail("用户数量超出报表上限，请联系管理员", 413)
    users = [u for u in user_options if p.user_id is None or u["user_id"] == str(p.user_id)]
    if not users:
        _fail("用户不存在", 404)
    # Physical account ledgers only, no linked-user duplicate or sub-account shares.
    # System/quote-only accounts are listed as exclusions; they are not financial reporting subjects.
    aids = [u["user_id"] for u in users if not u["is_subaccount"]]
    accounts_all = await _rows(db, """SELECT a.account_id::text, a.user_id::text, u.username,
        a.account_name, a.platform_id, a.account_role, a.is_active AS active,
        a.is_mt5_account, a.create_time, p.display_name AS platform_label, p.base_currency,
        EXISTS (SELECT 1 FROM mt5_clients c WHERE c.account_id=a.account_id AND (c.is_system_service OR c.role='quote_source')) AS has_system_client,
        EXISTS (SELECT 1 FROM mt5_clients c WHERE c.account_id=a.account_id AND NOT COALESCE(c.is_system_service,false) AND COALESCE(c.role,'')<>'quote_source') AS has_trading_client
        FROM accounts a JOIN users u USING(user_id) LEFT JOIN platforms p USING(platform_id)
        WHERE a.user_id=ANY(CAST(:ids AS uuid[])) ORDER BY u.username,a.account_id LIMIT :lim""",
        {"ids": aids, "lim": MAX_ACCOUNTS+1})
    if len(accounts_all) > MAX_ACCOUNTS:
        _fail("账户数量超出报表上限，请选择指定用户", 413)
    for a in accounts_all:
        a["system_service"] = a["has_system_client"] and not a["has_trading_client"]
        a["mixed_system_trading"] = a["has_system_client"] and a["has_trading_client"]
    excluded = [a for a in accounts_all if a["system_service"] and _matches(a, p.platform)]
    accounts = [a for a in accounts_all if not a["system_service"] and _matches(a, p.platform)]
    by_id = {a["account_id"]: a for a in accounts}
    ids = list(by_id)
    bins = [a["account_id"] for a in accounts if _source(a) == "binance_income"]
    mt5s = [a["account_id"] for a in accounts if _source(a) == "mt5_deals"]
    water = await _rows(db, """SELECT account_id::text,source,covered_from_ms,covered_to_ms,last_sync_at,last_error
        FROM pnl_sync_watermark WHERE account_id=ANY(CAST(:ids AS uuid[]))""", {"ids": ids})
    wm = {(r["account_id"], r["source"]): r for r in water}
    first = {}
    data = []
    if bins:
        b_first = await _rows(db, """SELECT account_id::text,min(income_time_ms) first_ms FROM binance_income
            WHERE account_id=ANY(CAST(:ids AS uuid[])) AND income_type<>'TRANSFER' GROUP BY account_id""", {"ids": bins})
        first.update({r["account_id"]: r["first_ms"] for r in b_first})
        # Exclude transfers; disclose native asset. Keep signed fees and rebates.
        data += await _rows(db, """SELECT account_id::text,
            (to_timestamp(income_time_ms/1000.0) AT TIME ZONE 'Asia/Shanghai')::date AS day,
            COALESCE(NULLIF(upper(asset),''),'UNKNOWN') AS asset,
            'ledger_asset' AS currency_source,
            sum(income) AS net_pnl,
            COALESCE(sum(income) FILTER(WHERE income_type='REALIZED_PNL'),0) AS realized_pnl,
            COALESCE(sum(income) FILTER(WHERE income_type='COMMISSION'),0) AS commission,
            COALESCE(sum(income) FILTER(WHERE income_type='FUNDING_FEE'),0) AS funding_fee,
            0::numeric AS swap,
            COALESCE(sum(income) FILTER(WHERE income_type NOT IN ('REALIZED_PNL','COMMISSION','FUNDING_FEE')),0) AS other_income,
            count(*) FILTER(WHERE income_type='REALIZED_PNL') AS trade_count
            FROM binance_income WHERE account_id=ANY(CAST(:ids AS uuid[]))
            AND income_time_ms>=:s AND income_time_ms<:e AND income_type<>'TRANSFER'
            GROUP BY 1,2,3""", {"ids": bins, "s": start_ms, "e": end_ms})
    if mt5s:
        m_first = await _rows(db, """SELECT account_id::text,
            (extract(epoch from min(deal_time_utc))*1000)::bigint first_ms FROM mt5_deals
            WHERE account_id=ANY(CAST(:ids AS uuid[])) AND deal_type IN (0,1) AND symbol<>'' GROUP BY account_id""", {"ids": mt5s})
        first.update({r["account_id"]: r["first_ms"] for r in m_first})
        # Include all trade deal commissions (open+close), close/by/reversal profit and swap;
        # exclude balance/credit/deposit records, even if their profit field is nonzero.
        data += await _rows(db, """SELECT m.account_id::text,
            (m.deal_time_utc AT TIME ZONE 'Asia/Shanghai')::date AS day,
            COALESCE(NULLIF(upper(p.base_currency),''),'UNKNOWN') AS asset,
            'platform_configuration' AS currency_source,
            sum(CASE WHEN entry IN (1,2,3) THEN COALESCE(profit,0) ELSE 0 END
                +COALESCE(commission,0)+COALESCE(swap,0)) AS net_pnl,
            sum(CASE WHEN entry IN (1,2,3) THEN COALESCE(profit,0) ELSE 0 END) AS realized_pnl,
            sum(COALESCE(commission,0)) AS commission, 0::numeric AS funding_fee,
            sum(COALESCE(swap,0)) AS swap, 0::numeric AS other_income,
            count(*) FILTER(WHERE entry IN (1,2,3)) AS trade_count
            FROM mt5_deals m JOIN accounts a USING(account_id) LEFT JOIN platforms p USING(platform_id)
            WHERE m.account_id=ANY(CAST(:ids AS uuid[])) AND m.deal_type IN (0,1) AND m.symbol<>''
            AND m.deal_time_utc>=to_timestamp(:s/1000.0) AND m.deal_time_utc<to_timestamp(:e/1000.0)
            GROUP BY 1,2,3""", {"ids": mt5s, "s": start_ms, "e": end_ms})
    cov = {aid: _coverage(a, wm.get((aid, _source(a))), first.get(aid), start_ms, end_ms) for aid, a in by_id.items()}
    # All date slices are bounded by [start,end) on Beijing calendar.
    days = [p.start_date + timedelta(days=i) for i in range((p.end_date - p.start_date).days + 1)]
    by_account, by_user, by_day, by_user_day = defaultdict(list), defaultdict(list), defaultdict(list), defaultdict(list)
    for row in data:
        aid = row["account_id"]
        uid = by_id[aid]["user_id"]
        by_account[aid].append(row)
        by_user[uid].append(row)
        by_day[row["day"]].append(row)
        by_user_day[(uid, row["day"])].append(row)
    accounts_by_user = defaultdict(list)
    required_accounts_by_user = defaultdict(list)
    reporting_users = {u["user_id"] for u in users
                       if u["is_active"] and not u["is_subaccount"] and u["role"] not in ADMIN_ROLES}
    for a in accounts:
        accounts_by_user[a["user_id"]].append(a["account_id"])
        # Current trading legs are the completeness contract. Retired account
        # history remains visible in account detail, but must not make a
        # current user's paired report appear complete (or vice versa).
        if a["active"] and _source(a) and a["user_id"] in reporting_users:
            required_accounts_by_user[a["user_id"]].append(a["account_id"])

    def complete(aids, s, e):
        relevant = [aid for aid in aids if cov[aid]["relevant_from_ms"] < e]
        return bool(relevant) and all(_complete(cov[aid], s, e) for aid in relevant)

    account_rows = []
    coverage = []
    for a in accounts:
        aid = a["account_id"]
        c = cov[aid]
        verified = c["status"] == "complete"
        base = {k: a[k] for k in ("account_id", "user_id", "username", "account_name", "platform_id", "active", "account_role", "platform_label")}
        base.update(platform=("binance" if _source(a) == "binance_income" else "mt5" if _source(a) else "other"),
                    source=_source(a), data_complete=verified, status=c["status"],
                    mixed_system_trading=a["mixed_system_trading"],
                    currency_source=("platform_configuration" if _source(a)=="mt5_deals" else "ledger_asset" if _source(a)=="binance_income" else "unknown"),
                    configured_currency=a["base_currency"],
                    covered_from=_iso_ms(c["covered_from_ms"]), covered_to=_iso_ms(c["covered_to_ms"]-1 if c["covered_to_ms"] is not None else None),
                    relevant_from=_iso_ms(c["relevant_from_ms"]))
        coverage.append(base.copy())
        # Account rows are evidence detail: retain the amount already synced
        # for that specific leg, while user/global headline rows remain null
        # until the complete paired coverage gate passes.
        account_rows.append(dict(base, **{k: v for k,v in _metric(by_account[aid], verified, reportable=False).items() if k != "data_complete"}))
    user_rows = []
    user_relevant_from = {}
    for u in users:
        uid = u["user_id"]
        aa = accounts_by_user[uid]
        # Only currently active source legs participate in the headline
        # completeness contract. Retired accounts remain visible as evidence
        # rows but must not block current users or drag the report backward.
        required = required_accounts_by_user[uid]
        relevant_accounts = [aid for aid in required if cov[aid]["relevant_from_ms"] is not None]
        user_relevant_from[uid] = max((cov[aid]["relevant_from_ms"] for aid in relevant_accounts), default=start_ms)
        verified = complete(required, start_ms, end_ms)
        m = _metric(by_user[uid], verified)
        if not aa:
            m["data_status"] = "subaccount_not_included" if u["is_subaccount"] else "no_accounts"
        elif not required:
            m["data_status"] = "no_active_accounts"
        user_rows.append(dict(u, account_count=len(aa), **m))
    periods = []
    verified_period_records = []
    buckets = defaultdict(list)
    for day in days:
        buckets[_group_key(day, p.group_by)].append(day)
    for key, dd in buckets.items():
        s, e = _ms(dd[0]), min(_ms(dd[-1]+timedelta(days=1)), end_ms)
        # Only paired-complete users contribute to global periods. Partial
        # legs are retained in account detail and are never shown as net PnL.
        # Evaluate each period against its own interval. This keeps completed
        # historical days visible when only the current day's tail is still
        # syncing; the headline remains partial until the requested interval
        # is fully covered.
        complete_uids = {u["user_id"] for u in users
                         if required_accounts_by_user[u["user_id"]]
                         and complete(required_accounts_by_user[u["user_id"]], s, e)
                         and _ms(dd[0]) >= user_relevant_from.get(u["user_id"], start_ms)}
        period_records = [r for d in dd for r in by_day[d] if by_id[r["account_id"]]["user_id"] in complete_uids]
        verified_period_records.extend(period_records)
        m = _metric(period_records, bool(complete_uids))
        periods.append(dict(date=key.isoformat(), start_date=dd[0].isoformat(), end_date=dd[-1].isoformat(),
                            provisional=(dd[-1] == today), **m))

    # Manual comparison available only for all-platform, covered dates; exclude baseline.
    manual_comparison = []
    if p.platform == "all":
        entries = await _rows(db, """SELECT user_id::text, entry_date, daily_pnl, is_baseline
            FROM manual_ledger WHERE user_id=ANY(CAST(:ids AS uuid[])) AND entry_date BETWEEN :s AND :e
            ORDER BY entry_date,user_id LIMIT 10001""", {"ids": aids,"s":p.start_date,"e":p.end_date})
        manual_truncated = len(entries) > 10000
        user_map = {u["user_id"]:u for u in users}
        for r in entries[:10000]:
            if r["is_baseline"]:
                continue
            day, uid = r["entry_date"], r["user_id"]
            known = day < today and complete(accounts_by_user[uid], _ms(day), _ms(day+timedelta(days=1)))
            m = _metric(by_user_day[(uid, day)], known)
            # Unknown/non-converted amounts make manual comparison non-comparable.
            comparable = known and not m["other_currencies"]
            manual_pnl = float(r["daily_pnl"])
            system_pnl = m["net_pnl"]
            manual_comparison.append({"date":day.isoformat(), "username":user_map[uid]["username"],"user_id":uid,
                                      "manual_pnl":manual_pnl,"system_pnl":system_pnl,
                                      "diff":round(manual_pnl-system_pnl,2) if comparable and system_pnl is not None else None,
                                      "data_complete":comparable,"valuation_complete":m["valuation_complete"],
                                      "currency_basis":"USD+USDT nominal"})
    else:
        manual_truncated = False
    complete_user_ids = {u["user_id"] for u in users
                         if required_accounts_by_user[u["user_id"]]
                         and complete(required_accounts_by_user[u["user_id"]], start_ms, end_ms)}
    active_reporting_uids = {uid for uid in reporting_users if required_accounts_by_user[uid]}
    all_required_complete = bool(active_reporting_uids) and active_reporting_uids.issubset(complete_user_ids)
    if all_required_complete:
        reportable_data = [r for r in data if by_id[r["account_id"]]["user_id"] in complete_user_ids]
        verified = True
        summary = _metric(reportable_data, True)
    else:
        # Show the verified historical slices even while today's tail or one
        # active leg is still syncing. The response remains explicitly partial;
        # no incomplete pair is promoted to headline PnL.
        verified = False
        summary = _metric(verified_period_records, False, reportable=False)
    diffs = [r["diff"] for r in manual_comparison if r["diff"] is not None]
    manual_diff = round(sum(diffs), 2) if diffs else None
    summary.update(user_count=len(users), account_count=len(accounts), manual_diff=manual_diff)
    # The report may retain inactive/retired accounts as evidence detail, but
    # their old watermarks must not drag the headline `as_of` backwards.  Only
    # active accounts with a supported persisted source define current scope.
    synctimes = [c["covered_to_ms"] for aid, c in cov.items()
                 if c["covered_to_ms"] is not None
                 and by_id[aid]["active"]
                 and _source(by_id[aid])
                 and by_id[aid]["user_id"] in reporting_users]
    return {"summary":summary,"users":user_rows,"periods":periods,"accounts":account_rows,"coverage":coverage,
            "user_options":user_options,"data_complete":verified,"as_of":_iso_ms(min(synctimes+[end_ms])) if synctimes else None,
            "requested_at":now.isoformat(),"timezone":"Asia/Shanghai","currency_basis":"USD+USDT nominal",
            "currency_note":"USD/USDT按原币名义金额合计；其他币种不作未经验证的汇率换算，独立列示。MT5币种取平台配置。",
            "other_currencies":summary["other_currencies"],"manual_diff":manual_diff,
            "manual_comparison":manual_comparison,"manual_comparable_count":len(diffs),"manual_comparison_truncated":manual_truncated,
            "manual_note":"仅完整已结束日期、全平台且没有未折算币种的手工条目参与差值，差值合计仅覆盖这些条目。手工余额变化可能包含划转或浮盈。",
            "partial_note":"部分同步账户仅显示已同步腿明细，不计入净收益总计；缺失账本不按零计算。",
            "excluded_system_accounts":[{"user_id":a["user_id"],"username":a["username"],"account_id":a["account_id"],"account_name":a["account_name"]} for a in excluded],
            "mixed_system_accounts":[{"user_id":a["user_id"],"username":a["username"],"account_id":a["account_id"],"account_name":a["account_name"]} for a in accounts if a["mixed_system_trading"]],
            "attribution":"账本按当前账户绑定归属，尚无完整历史归属变更记录；纯系统行情账户及子账户份额不进入交易账本合计；混合交易/行情账户计入并标记。",
            "start_date":p.start_date.isoformat(),"end_date":p.end_date.isoformat(),"group_by":p.group_by,
            "provisional":p.end_date==today,"data_source":"persisted_ledger"}


async def _dispatch(token, message):
    uid = _token_uid(token)
    try:
        p = Report.model_validate(message.params)
    except ValidationError:
        _fail("请求参数无效", 400)
    async with db_session() as db:
        await _require_admin(db, uid)  # Recheck on every query; roles may change.
        return await get_report(db, p)


async def _read(ws, seconds):
    event = await asyncio.wait_for(ws.receive(), seconds)
    if event["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(event.get("code", 1000))
    raw = event.get("text")
    if raw is None or len(raw.encode("utf-8")) > MAX_FRAME_BYTES:
        _fail("请求消息过大", 413)
    return json.loads(raw)


async def _send(ws, payload):
    raw = json.dumps(jsonable_encoder(payload), ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > MAX_REPLY_BYTES:
        _fail("报表结果过大，请选择指定用户或缩短日期范围", 413)
    await asyncio.wait_for(ws.send_text(raw), 5)


@app.websocket("/ws/admin-pnl")
async def admin_pnl(ws: WebSocket):
    global _connections
    if ws.headers.get("origin") != ORIGIN:
        await ws.close(code=1008)
        return
    if _connections >= MAX_CONNECTIONS:
        await ws.close(code=1013)
        return
    _connections += 1
    uid = None
    admitted = False
    try:
        await ws.accept()
        try:
            auth = Auth.model_validate(await _read(ws, 5))
            token = auth.token
            uid = _token_uid(token)
            async with db_session() as db:
                await asyncio.wait_for(_require_admin(db, uid), 5)
            if _by_user[uid] >= MAX_PER_USER:
                _fail("连接数已达上限", 429)
            _by_user[uid] += 1
            admitted = True
            await _send(ws, {"type":"auth", "ok":True})
        except (HTTPException, ValidationError, TimeoutError, ValueError) as err:
            await _send(ws, {"type":"auth", "ok":False, "status":err.status_code if isinstance(err, HTTPException) else 400,
                             "error":"认证失败或无管理员权限"})
            await ws.close(code=1008)
            return
        # No concurrent query tasks; one query per second with small burst, bounded requests per socket.
        credit = 4.0
        last = clock.monotonic()
        seen = 0
        while seen < 1000:
            data = await _read(ws, 90)
            now = clock.monotonic()
            credit = min(4.0, credit + (now-last))
            last = now
            if credit < 1:
                await ws.close(code=1008)
                return
            credit -= 1
            seen += 1
            if data == {"type":"ping"}:
                _token_uid(token)
                async with db_session() as db:
                    await _require_admin(db, uid)
                await _send(ws, {"type":"pong"})
                continue
            ident = data.get("id") if isinstance(data, dict) else None
            ident = ident if isinstance(ident, str) and len(ident) <= 100 else None
            try:
                req = RPC.model_validate(data)
                result = await asyncio.wait_for(_dispatch(token, req), 8)
                await _send(ws, {"id":req.id,"ok":True,"data":result})
            except ValidationError:
                await _send(ws, {"id":ident,"ok":False,"status":400,"error":"不支持的请求或参数"})
            except HTTPException as err:
                await _send(ws, {"id":ident,"ok":False,"status":err.status_code,"error":err.detail})
                if err.status_code in (401,403):
                    await ws.close(code=1008)
                    return
            except TimeoutError:
                await _send(ws, {"id":ident,"ok":False,"status":503,"error":"报表读取超时，请缩短范围后重试"})
            except (WebSocketDisconnect, asyncio.CancelledError):
                raise
            except Exception as err:
                LOG.warning("admin PnL request failure: %s", type(err).__name__)
                await _send(ws, {"id":ident,"ok":False,"status":503,"error":"报表暂不可用，请稍后重试"})
    except WebSocketDisconnect:
        pass
    except (TimeoutError, ValueError, HTTPException):
        try:
            await ws.close(code=1008)
        except Exception:
            pass
    except Exception as err:
        LOG.warning("admin PnL socket failure: %s", type(err).__name__)
        try:
            await ws.close(code=1011)
        except Exception:
            pass
    finally:
        _connections -= 1
        if admitted:
            _by_user[uid] -= 1
            if not _by_user[uid]:
                del _by_user[uid]


@app.get("/health")
async def health():
    return {"status":"ok", "service":"admin-pnl-ws"}
