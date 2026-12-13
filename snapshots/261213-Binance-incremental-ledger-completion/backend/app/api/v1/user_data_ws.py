"""Standalone read-only user-portal WS. Run only behind the portal vhost.

No trading clients, bridge connections, or lazy NAV writes are imported.
Uses the application's JWT verifier and the same one-hop view authorization.
"""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import json
import logging
import math
import os
import time as clock
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.security import decode_access_token

LOG = logging.getLogger(__name__)
BJ = timezone(timedelta(hours=8))
ORIGIN = "https://user.hustle2026.xyz"
FLOOR = date(2026, 1, 1)
MAX_CONNECTIONS = 64
MAX_PER_USER = 4
MAX_FRAME_BYTES = 8192
MAX_REPLY_BYTES = 2 * 1024 * 1024
ADMIN_FUND = {"超级管理员", "系统管理员", "super_admin", "system_admin", "admin"}
_db_slots = asyncio.Semaphore(3)
_connections = 0
_by_user: Counter = Counter()
_engine = create_async_engine(
    settings.DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://"),
    pool_size=3, max_overflow=0, pool_timeout=1.5, pool_pre_ping=True,
    connect_args={"server_settings": {"application_name": "user_data_ws", "statement_timeout": "3500", "default_transaction_read_only": "on"}},
    echo=False,
)
_session = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)


@asynccontextmanager
async def lifespan(app):
    yield
    await _engine.dispose()


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@asynccontextmanager
async def db_session():
    async with _db_slots:
        async with _session() as db:
            async with db.begin():
                await db.execute(text("SET TRANSACTION READ ONLY"))
                yield db


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Auth(StrictModel):
    type: Literal["auth"]
    token: str | None = Field(default=None, max_length=4096)


class RPC(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    op: Literal["site_status", "me", "subaccount", "link_options", "daily_pnl", "cumulative_pnl", "fund", "fund_flow", "manual_entries"]
    params: dict = Field(default_factory=dict)


class Empty(StrictModel):
    pass


class View(StrictModel):
    view: str = Field(default="merged", max_length=36)

    @field_validator("view")
    @classmethod
    def valid_view(cls, v):
        if v not in ("merged", "self"):
            v = str(UUID(v))
        return v


class Daily(View):
    start_date: date
    end_date: date
    platform: Literal["all", "binance", "mt5"] = "all"
    account_scope: Literal["all", "active"] = "all"


class Cum(View):
    platform: Literal["all", "binance", "mt5"] = "all"


class Flow(View):
    days: int = Field(default=30, ge=1, le=90)


class Manual(StrictModel):
    month: str | None = Field(default=None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$")


MODELS = {"site_status": Empty, "me": Empty, "subaccount": Empty, "link_options": Empty,
          "daily_pnl": Daily, "cumulative_pnl": Cum, "fund": View, "fund_flow": Flow, "manual_entries": Manual}


def _fail(message="数据暂不可用，请稍后重试", status=503):
    raise HTTPException(status, message)


def _token_uid(token):
    if not token:
        return None
    try:
        payload = decode_access_token(token)
        return str(UUID(str(payload["sub"])))
    except (HTTPException, KeyError, ValueError, TypeError, AttributeError):
        _fail("认证已失效", 401)


async def _rows(db, sql, params=None):
    return (await db.execute(text(sql), params or {})).mappings().all()


async def _one(db, sql, params=None):
    return (await db.execute(text(sql), params or {})).mappings().first()


async def _identity(db, uid):
    user = await _one(db, """SELECT user_id::text, username, role, email, is_active, is_subaccount,
        fund_view_enabled, hedge_ratio_enabled, openclaw_enabled, create_time, update_time
        FROM users WHERE user_id=CAST(:u AS UUID)""", {"u": uid})
    if not user or not user["is_active"]:
        _fail("用户不可用", 403)
    return dict(user)


async def _linked(db, uid):
    return await _rows(db, """SELECT u.user_id::text, u.username FROM user_pnl_links l
        JOIN users u ON u.user_id=l.linked_user_id WHERE l.owner_user_id=CAST(:u AS UUID)
        ORDER BY u.username""", {"u": uid})


async def _targets(db, user, view):
    if user["is_subaccount"]:
        _fail("子账号须按份额查询", 403)
    uid = user["user_id"]
    allowed = {uid} | {x["user_id"] for x in await _linked(db, uid)}
    if view == "merged":
        return sorted(allowed)
    target = uid if view == "self" else view
    if target not in allowed:
        _fail("无权查看该用户收益", 403)
    return [target]


async def _accounts(db, targets, active_only=False):
    rows = await _rows(db, """SELECT account_id::text, account_name, platform_id, is_mt5_account,
        is_active, create_time FROM accounts WHERE user_id=ANY(CAST(:uids AS uuid[]))
        AND (NOT :active_only OR is_active) ORDER BY account_id""", {"uids": targets, "active_only": active_only})
    # _coverage annotates each selected account with its trusted inception;
    # materialize RowMapping objects before adding that internal metadata.
    return [dict(row) for row in rows]


def _source(a):
    if a["is_mt5_account"]:
        return "mt5_deals"
    if a["platform_id"] == 1:
        return "binance_income"
    return None


def _aware(v):
    return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v


def _iso(v):
    return _aware(v).isoformat()


def _ms(day):
    return int(datetime.combine(day, time.min, BJ).timestamp() * 1000)


def _now():
    return datetime.now(timezone.utc)


def _date_ms(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(BJ).date()


def _required_start(a, start):
    created = a.get("create_time")
    if created:
        return max(start, _ms(_aware(created).astimezone(BJ).date()))
    return start


async def _coverage(db, accounts, start_ms, end_ms, platform="all"):
    """Only attest the intersection of successful, nonempty source coverage.

    Older empty watermarks were shown to be unreliable. An absent/error leg
    is unavailable, never zero. A stale tail truncates to full covered days.
    """
    selected = []
    for a in accounts:
        # Retired/disabled accounts remain available in administrative detail,
        # but must not block the current user's paired report with an old
        # watermark. Current user PnL is scoped to active trading legs.
        if not a.get("is_active", True):
            continue
        source = _source(a)
        if platform == "binance" and source != "binance_income":
            continue
        if platform == "mt5" and source != "mt5_deals":
            continue
        if not source:
            _fail("部分账户无可验证本地账本")
        # Account registered after the requested range: require coverage if
        # imported historical records exist; do not assume pre-registration zero.
        selected.append((a, source))
    if not selected:
        _fail("没有可验证的账户账本")
    ids = [a["account_id"] for a, _ in selected]
    rows = await _rows(db, """SELECT account_id::text, source, covered_from_ms, covered_to_ms, last_error, last_sync_at
        FROM pnl_sync_watermark WHERE account_id=ANY(CAST(:ids AS uuid[]))""", {"ids": ids})
    wm = {(r["account_id"], r["source"]): r for r in rows}
    # Query one bounded EXISTS per source/account using the persisted indexes.
    coverage = end_ms
    for a, source in selected:
        item = wm.get((a["account_id"], source))
        if not item or item["last_error"] or item["covered_from_ms"] is None or item["covered_to_ms"] is None or item["last_sync_at"] is None:
            _fail("历史账本来源暂不完整")
        if source == "binance_income":
            first_row = await _one(db, """SELECT min(income_time_ms) AS first_ms
                FROM binance_income WHERE account_id=CAST(:a AS UUID) AND income_type<>'TRANSFER'""", {"a": a["account_id"]})
            first_ms = first_row["first_ms"] if first_row and first_row["first_ms"] is not None else None
        else:
            first_row = await _one(db, """SELECT (extract(epoch FROM min(deal_time_utc))*1000)::bigint AS first_ms
                FROM mt5_deals WHERE account_id=CAST(:a AS UUID) AND entry=1 AND symbol<>''""", {"a": a["account_id"]})
            first_ms = first_row["first_ms"] if first_row and first_row["first_ms"] is not None else None
        # Do not synthesize zero days before the first trusted source event.
        source_start = first_ms if first_ms is not None else _required_start(a, start_ms)
        source_start = max(int(start_ms), _ms(_date_ms(int(source_start))))
        a["_source_start_ms"] = source_start
        if item["covered_from_ms"] > source_start:
            _fail("历史起点覆盖暂不完整")
        # Old ingestion sometimes advanced the range to a future day-end;
        # a source cannot have a verified horizon later than its sync instant.
        coverage = min(coverage, int(item["covered_to_ms"]), int(_aware(item["last_sync_at"]).timestamp()*1000))
        if source == "binance_income":
            present = await _one(db, "SELECT EXISTS(SELECT 1 FROM binance_income WHERE account_id=CAST(:a AS UUID)) AS present", {"a": a["account_id"]})
        else:
            present = await _one(db, "SELECT EXISTS(SELECT 1 FROM mt5_deals WHERE account_id=CAST(:a AS UUID) AND entry=1 AND symbol<>'') AS present", {"a": a["account_id"]})
        if not present or not present["present"]:
            _fail("历史账本来源尚未验证")
    effective_start = max((a.get("_source_start_ms", start_ms) for a, _ in selected), default=start_ms)
    if coverage < effective_start:
        _fail("请求区间尚未同步")
    return selected, coverage


async def _aggregate_daily(db, selected, start_ms, end_ms):
    totals = defaultdict(lambda: [Decimal(0), Decimal(0), Decimal(0), Decimal(0), 0, 0, Decimal(0), Decimal(0), Decimal(0), 0, 0])
    b_ids = [a["account_id"] for a, s in selected if s == "binance_income"]
    m_ids = [a["account_id"] for a, s in selected if s == "mt5_deals"]
    params = {"s": start_ms, "e": end_ms}
    if b_ids:
        rows = await _rows(db, """SELECT (to_timestamp(income_time_ms/1000.0) AT TIME ZONE 'Asia/Shanghai')::date AS day,
            COALESCE(sum(income) FILTER (WHERE income_type<>'TRANSFER'),0) AS net,
            COALESCE(sum(income) FILTER (WHERE income_type='REALIZED_PNL'),0) AS realized,
            COALESCE(sum(income) FILTER (WHERE income_type='FUNDING_FEE'),0) AS funding,
            count(*) FILTER (WHERE income_type='REALIZED_PNL') AS trades,
            count(*) FILTER (WHERE income_type='REALIZED_PNL' AND income>0) AS wins
            FROM binance_income WHERE account_id=ANY(CAST(:ids AS uuid[])) AND income_time_ms BETWEEN :s AND :e GROUP BY 1""", dict(params, ids=b_ids))
        for r in rows:
            v = totals[r["day"]]
            v[0], v[1], v[2], v[4], v[5] = r["net"], r["realized"], r["funding"], r["trades"], r["wins"]
    if m_ids:
        rows = await _rows(db, """SELECT (deal_time_utc AT TIME ZONE 'Asia/Shanghai')::date AS day,
            COALESCE(sum(profit),0) AS profit, COALESCE(sum(swap),0) AS swap,
            COALESCE(sum(commission),0) AS commission, count(*) AS trades, count(*) FILTER(WHERE profit>0) AS wins
            FROM mt5_deals WHERE account_id=ANY(CAST(:ids AS uuid[])) AND entry=1 AND symbol<>''
            AND deal_time_utc BETWEEN to_timestamp(:s/1000.0) AND to_timestamp(:e/1000.0) GROUP BY 1""", dict(params, ids=m_ids))
        for r in rows:
            v = totals[r["day"]]
            v[6], v[7], v[8], v[9], v[10] = r["profit"], r["swap"], r["commission"], r["trades"], r["wins"]
    return totals


def _daily_row(day, v):
    num = lambda x: round(float(x), 2)
    mt5 = v[6] + v[7] + v[8]
    return {"date": day.isoformat(), "realized_pnl": num(v[1]+v[6]), "funding_fee": num(v[2]),
            "net_pnl": num(v[0]+mt5), "mt5_pnl": num(mt5), "binance_pnl": num(v[0]),
            "trade_count": v[4]+v[9], "win_count": v[5]+v[10],
            "platform_breakdown": {"binance": {"realized_pnl":num(v[1]), "funding_fee":num(v[2])},
                "mt5":{"realized_pnl":num(v[6]), "swap":num(v[7]), "commission":num(v[8])}}}


def _summary(rows):
    return {"cumulative_pnl": round(sum(x["net_pnl"] for x in rows), 2),
            "total_trade_count": sum(x["trade_count"] for x in rows),
            "profitable_days": sum(x["net_pnl"] > 0 for x in rows),
            "losing_days": sum(x["net_pnl"] < 0 for x in rows)}


async def _subscriptions(db, uid):
    return await _rows(db, """SELECT id::text, parent_user_id::text, shares, invested_usdt, invested_cny,
        nav_per_share_at_join, COALESCE(invested_at,created_at) AS joined_at
        FROM sub_account_subscriptions WHERE sub_user_id=CAST(:u AS UUID) AND status='active'
        ORDER BY shares DESC""", {"u":uid})


async def _asset_rows(db, accounts):
    ids = [a["account_id"] for a in accounts]
    if not ids:
        _fail("没有可用账户资产快照")
    rows = await _rows(db, """SELECT a.account_id::text, s.timestamp, s.total_assets, s.available_assets,
        s.net_assets, s.unrealized_pnl FROM accounts a LEFT JOIN LATERAL
        (SELECT timestamp,total_assets,available_assets,net_assets,unrealized_pnl FROM account_snapshots
        WHERE account_id=a.account_id ORDER BY timestamp DESC LIMIT 1) s ON true
        WHERE a.account_id=ANY(CAST(:ids AS uuid[]))""", {"ids":ids})
    if len(rows) != len(ids) or any(r["timestamp"] is None or any(r[k] is None for k in ("total_assets","available_assets","net_assets","unrealized_pnl")) for r in rows):
        _fail("资产快照暂不完整")
    return rows


async def _sub_banner(db, user):
    sub = bool(user["is_subaccount"])
    caps = {"fund_flow": not sub and (bool(user["fund_view_enabled"]) or user["role"] in ADMIN_FUND),
            "can_trade":not sub,"can_edit_account":not sub}
    out = {"is_sub":sub,"multiplier":0.0 if sub else 1.0,"invested_cny":0.0,"invested_usdt":0.0,
           "current_value_usdt":0.0,"subscriptions":[],"view_caps":caps}
    if not sub:
        return out
    subs = await _subscriptions(db, user["user_id"])
    for i, s in enumerate(subs):
        parent = s["parent_user_id"]
        assets = await _asset_rows(db, await _accounts(db,[parent]))
        total = Decimal(str(sum(r["total_assets"] for r in assets)))
        row = await _one(db, """SELECT COALESCE((SELECT virtual_shares FROM parent_share_state WHERE parent_user_id=CAST(:u AS UUID)),
            (SELECT NULLIF(MIN(parent_total_assets_at_join),0) FROM sub_account_subscriptions WHERE parent_user_id=CAST(:u AS UUID) AND status='active'),:total)
            + COALESCE((SELECT sum(shares) FROM sub_account_subscriptions WHERE parent_user_id=CAST(:u AS UUID) AND status='active'),0) AS total_shares,
            (SELECT username FROM users WHERE user_id=CAST(:u AS UUID)) AS username""", {"u":parent,"total":total})
        if total <= 0 or not row or row["total_shares"] <= 0:
            _fail("份额净值快照暂不可用")
        nav = (total / row["total_shares"]).quantize(Decimal("0.00000001"))
        value = s["shares"] * nav
        mult = float(value/total)
        item = {"subscription_id":s["id"],"parent_user_id":parent,"parent_username":row["username"],
            "invested_cny":float(s["invested_cny"]),"invested_usdt":float(s["invested_usdt"]),"shares":float(s["shares"]),
            "nav_per_share_at_join":float(s["nav_per_share_at_join"] or 1),"nav_per_share_now":float(nav),
            "current_value_usdt":float(value),"multiplier":mult,"is_primary":i==0}
        out["subscriptions"].append(item)
        if i == 0: out["multiplier"] = mult
        for k in ("invested_cny","invested_usdt","current_value_usdt"): out[k] += item[k]
    return out


async def _sub_daily(db, user, start, end):
    # Per-share daily NAV replay, never approximate it with a trading account's
    # raw PnL multiplied by current shares. Need a fully covered daily series.
    subs = await _subscriptions(db,user["user_id"])
    if not subs: _fail("没有可验证的份额历史")
    amounts = defaultdict(Decimal)
    effective_end = end
    begins = []
    for s in subs:
        join_day = _aware(s["joined_at"]).astimezone(BJ).date()
        sd = max(start,join_day)
        if sd > end: continue
        begins.append(sd)
        rows = await _rows(db,"""SELECT snapshot_date,nav_per_share FROM subscription_daily_nav
            WHERE parent_user_id=CAST(:u AS UUID) AND snapshot_date BETWEEN :s AND :e ORDER BY snapshot_date""",{"u":s["parent_user_id"],"s":max(join_day,sd-timedelta(days=1)),"e":end})
        hist = {r["snapshot_date"]:r["nav_per_share"] for r in rows}
        previous = (s["nav_per_share_at_join"] or Decimal(1)) if sd == join_day else hist.get(sd-timedelta(days=1))
        if previous is None: _fail("份额净值起点暂不完整")
        cursor = sd
        while cursor <= end and cursor in hist:
            amounts[cursor] += (hist[cursor]-previous)*s["shares"]
            previous = hist[cursor]
            cursor += timedelta(days=1)
        effective_end=min(effective_end,cursor-timedelta(days=1))
    if not begins or effective_end < min(begins): _fail("份额历史尚未同步")
    if effective_end == _now().astimezone(BJ).date():
        effective_end -= timedelta(days=1)
    if effective_end < min(begins): _fail("份额日结历史尚未验证")
    rows=[]
    for i in range((effective_end-min(begins)).days+1):
        dk=min(begins)+timedelta(days=i)
        val=round(float(amounts[dk]),2)
        rows.append({"date":dk.isoformat(),"net_pnl":val,"realized_pnl":val,"funding_fee":0,"mt5_pnl":0,"binance_pnl":0,"trade_count":0,"win_count":0})
    return rows, min(_ms(effective_end+timedelta(days=1))-1,int(_now().timestamp()*1000)), effective_end>=end


def _verified_daily_window(start, end, today, requested_end_ms, coverage):
    """Expose complete past days and the verified portion of the current day.

    A lagging watermarked source cannot certify a partial *past* day as a
    complete daily total. Today's total, in contrast, is necessarily partial
    during the trading session. Include it only up to the intersection of
    all required source watermarks, accompanied by the exact cutoff time.
    """
    query_end = min(requested_end_ms, coverage)
    if query_end < _ms(start):
        _fail("查询区间尚未完成日结同步")
    complete = query_end >= requested_end_ms
    final_day = _date_ms(query_end)
    if not complete and final_day < today:
        final_day = _date_ms(query_end + 1) - timedelta(days=1)
        query_end = _ms(final_day + timedelta(days=1)) - 1
    if final_day < start or final_day > end:
        _fail("查询区间尚未完成日结同步")
    return final_day, query_end, complete


async def _pnl(db, user, p, cumulative=False):
    now = _now()
    today = now.astimezone(BJ).date()
    start,end=(FLOOR,today) if cumulative else (p.start_date,p.end_date)
    if end<start or end>today or (end-start).days>366:
        _fail("收益查询日期范围无效",400)
    # Explicit daily alternative only: never alter the all-account historical
    # or cumulative scope, and never bypass subscription-share authorization.
    account_scope="all" if cumulative else p.account_scope
    if account_scope=="active" and (user["is_subaccount"] or end!=today):
        _fail("当前启用账户收益仅支持普通账户截至今日的查询",400)
    s,e=_ms(start),min(_ms(end+timedelta(days=1))-1,int(now.timestamp()*1000))
    if user["is_subaccount"]:
        rows,coverage,complete=await _sub_daily(db,user,start,end)
    else:
        accounts=await _accounts(db,await _targets(db,user,p.view),active_only=(account_scope=="active"))
        selected,coverage=await _coverage(db,accounts,s,e,p.platform)
        # The combined report begins at the latest trusted inception among
        # required legs. Dates before that boundary are unknown, never zero.
        render_start_ms = max(s, max((int(a.get("_source_start_ms", s)) for a, _ in selected), default=s))
        render_day = _date_ms(render_start_ms)
        final_day,query_end,complete=_verified_daily_window(render_day,end,today,e,coverage)
        totals=await _aggregate_daily(db,selected,_ms(render_day),query_end)
        rows=[_daily_row(render_day+timedelta(days=i),totals[render_day+timedelta(days=i)]) for i in range((final_day-render_day).days+1)]
        # as_of describes the actual end of the displayed, verified interval.
        coverage=query_end
        if cumulative:
            # Keep original contract: no synthetic beginning or zero cumulative on empty history.
            known=sorted(totals)
            if not known: _fail("累计收益起算数据尚未验证")
            rows=[x for x in rows if x["date"]>=known[0].isoformat()]
    if not rows: _fail("收益历史尚未同步")
    meta={"data_complete":complete,"stale":not complete,"as_of":datetime.fromtimestamp(coverage/1000,timezone.utc).isoformat(),
          "covered_end_date":rows[-1]["date"],"data_source":"verified_persisted_ledger" if not user["is_subaccount"] else "per_share_replay"}
    if cumulative:
        return {"cumulative_pnl":_summary(rows)["cumulative_pnl"],"inception_date":rows[0]["date"],"end_date":rows[-1]["date"],"days":len(rows),**meta}
    return {"daily_pnl":rows,"summary":_summary(rows),"account_scope":account_scope,**meta}


async def _fund(db,user,p):
    if user["is_subaccount"]:
        sb=await _sub_banner(db,user)
        if not sb["subscriptions"]: _fail("没有有效份额")
        parent=sb["subscriptions"][0]["parent_user_id"]
        accounts=await _accounts(db,[parent],True)
        multiplier=sb["multiplier"]
    else:
        accounts=await _accounts(db,await _targets(db,user,p.view),True)
        multiplier=1.0
    rows=await _asset_rows(db,accounts)
    asof=min(_aware(r["timestamp"]) for r in rows)
    data={k:round(sum(float(r[src]) for r in rows)*multiplier,8) for k,src in
          (("total_assets","total_assets"),("available_balance","available_assets"),("net_assets","net_assets"),("unrealized_pnl","unrealized_pnl"))}
    return {"summary":data,"as_of":asof.isoformat(),"stale":(_now()-asof).total_seconds()>60,"data_complete":True,"data_source":"account_snapshots"}


async def _fund_flow(db,user,p):
    if user["is_subaccount"] or (not user["fund_view_enabled"] and user["role"] not in ADMIN_FUND):
        _fail("未授予查看资金流向权限",403)
    accounts=await _accounts(db,await _targets(db,user,p.view),True)
    now=int(_now().timestamp()*1000)
    start=now-p.days*86400000
    selected,coverage=await _coverage(db,accounts,start,now)
    flows=[]
    for a,source in selected:
        params={"a":a["account_id"],"s":start,"e":coverage}
        if source=="binance_income":
            rows=await _rows(db,"""SELECT income_time_ms AS timestamp, income AS amount,income_type AS kind,
                asset,info FROM binance_income WHERE account_id=CAST(:a AS UUID) AND income_time_ms BETWEEN :s AND :e
                AND income_type IN ('TRANSFER','INTERNAL_TRANSFER','WELCOME_BONUS') ORDER BY income_time_ms DESC LIMIT 2001""",params)
            platform="Binance"
        else:
            rows=await _rows(db,"""SELECT CAST(EXTRACT(EPOCH FROM deal_time_utc)*1000 AS bigint) AS timestamp,
                CASE WHEN profit=0 THEN volume ELSE profit END AS amount, '' AS kind, 'USD' AS asset, comment AS info
                FROM mt5_deals WHERE account_id=CAST(:a AS UUID) AND deal_time_utc BETWEEN to_timestamp(:s/1000.0) AND to_timestamp(:e/1000.0)
                AND deal_type IN (2,4,5,6,7) ORDER BY deal_time_utc DESC LIMIT 2001""",params)
            platform="MT5"
        if len(rows)>2000: _fail("资金记录过多，请缩短查询范围",413)
        for r in rows:
            amount=float(r["amount"] or 0)
            direction="in" if amount>0 else "out"
            kind=(r["kind"] or "").lower()
            if source=="mt5_deals":
                kind=("transfer_"+direction) if ("transfer" in (r["info"] or "").lower() or "划转" in (r["info"] or "")) else ("deposit" if direction=="in" else "withdrawal")
            flows.append({"account_id":a["account_id"],"account_name":a["account_name"],"platform":platform,"type":kind,"asset":r["asset"] or "USDT","amount":amount,"direction":direction,"timestamp":r["timestamp"],"info":r["info"] or ""})
    flows.sort(key=lambda r:r["timestamp"],reverse=True)
    if len(flows)>5000: _fail("资金记录过多，请缩短查询范围",413)
    # If the current tail is missing, expose it as a partial covered interval.
    # Never imply that absent records beyond the verified time are zero.
    return {"ok":True,"days":p.days,"total":len(flows),"flows":flows,"errors":{},"data_complete":coverage>=now,
            "stale":coverage<now,"as_of":datetime.fromtimestamp(coverage/1000,timezone.utc).isoformat()}


async def _manual(db,user,p):
    if user["is_subaccount"]: _fail("子账户无手工记账功能",403)
    uid=user["user_id"]
    rows=await _rows(db,"""SELECT entry_date,total_amount,daily_pnl,is_baseline,note,updated_at FROM manual_ledger
        WHERE user_id=CAST(:u AS UUID) AND (CAST(:m AS text) IS NULL OR to_char(entry_date,'YYYY-MM')=CAST(:m AS text))
        ORDER BY entry_date DESC LIMIT 2001""",{"u":uid,"m":p.month})
    if len(rows)>2000: _fail("账本过长，请按月份查询",413)
    s=await _one(db,"""SELECT (SELECT total_amount FROM manual_ledger WHERE user_id=CAST(:u AS UUID) ORDER BY entry_date LIMIT 1) AS baseline,
        (SELECT total_amount FROM manual_ledger WHERE user_id=CAST(:u AS UUID) ORDER BY entry_date DESC LIMIT 1) AS latest,
        (SELECT entry_date FROM manual_ledger WHERE user_id=CAST(:u AS UUID) ORDER BY entry_date LIMIT 1) AS baseline_date,
        (SELECT count(*) FROM manual_ledger WHERE user_id=CAST(:u AS UUID)) AS entry_count""",{"u":uid})
    computed={}
    # All rows are manual facts and can always be returned. System comparison
    # is nullable; missing or unverified history is not a zero difference.
    if rows:
        begin=min(r["entry_date"] for r in rows)
        end=max(r["entry_date"] for r in rows)
        try:
            selected,coverage=await _coverage(db,await _accounts(db,[uid]),_ms(begin),_ms(end+timedelta(days=1))-1)
            valid_end=min(end,_date_ms(coverage+1)-timedelta(days=1))
            if valid_end>=begin:
                totals=await _aggregate_daily(db,selected,_ms(begin),_ms(valid_end+timedelta(days=1))-1)
                computed={r["entry_date"]:_daily_row(r["entry_date"],totals[r["entry_date"]])["net_pnl"] for r in rows if r["entry_date"]<=valid_end}
        except HTTPException:
            pass
    entries=[]
    for r in rows:
        val=computed.get(r["entry_date"])
        manual=float(r["daily_pnl"])
        entries.append({"entry_date":r["entry_date"].isoformat(),"total_amount":float(r["total_amount"]),"daily_pnl":manual,
            "is_baseline":bool(r["is_baseline"]),"note":r["note"],"sys_pnl":val,"diff":round(manual-val,2) if val is not None and not r["is_baseline"] else None,
            "updated_at":_iso(r["updated_at"]) if r["updated_at"] else None})
    baseline=float(s["baseline"]) if s["baseline"] is not None else None
    latest=float(s["latest"]) if s["latest"] is not None else None
    return {"entries":entries,"summary":{"baseline":baseline,"baseline_date":s["baseline_date"].isoformat() if s["baseline_date"] else None,
        "latest":latest,"cumulative_pnl":round(latest-baseline,2) if latest is not None and baseline is not None else None,"entry_count":s["entry_count"]},
        "system_data_complete":len(computed)==len(rows)}


async def _site_status(db):
    rows=await _rows(db,"""SELECT id::text,title,content,level,start_at,end_at FROM system_announcements WHERE is_active=true
        AND (start_at IS NULL OR start_at<=now()) AND (end_at IS NULL OR end_at>=now()) ORDER BY created_at DESC LIMIT 100""")
    maintenance=await _one(db,"SELECT is_active,reason,started_at,scheduled_resume_at FROM system_maintenance_state WHERE id=1")
    return {"announcements":[dict(r) for r in rows],"maintenance":dict(maintenance) if maintenance else {"is_active":False,"reason":None,"started_at":None,"scheduled_resume_at":None}}


async def _dispatch(token, msg):
    uid=_token_uid(token)
    if uid is None and msg.op!="site_status": _fail("请登录",401)
    try:
        p=MODELS[msg.op].model_validate(msg.params)
    except ValidationError:
        _fail("请求参数无效",400)
    async with db_session() as db:
        user=await _identity(db,uid) if uid is not None else None
        if msg.op=="site_status": return await _site_status(db)
        if msg.op=="me": return user
        if msg.op=="subaccount": return await _sub_banner(db,user)
        if msg.op=="link_options":
            return {"self":{"user_id":uid,"username":user["username"]},"linked":[] if user["is_subaccount"] else [dict(x) for x in await _linked(db,uid)]}
        if msg.op=="daily_pnl": return await _pnl(db,user,p)
        if msg.op=="cumulative_pnl": return await _pnl(db,user,p,True)
        if msg.op=="fund": return await _fund(db,user,p)
        if msg.op=="fund_flow": return await _fund_flow(db,user,p)
        if msg.op=="manual_entries": return await _manual(db,user,p)
        _fail("不支持的操作",400)


async def _read(ws, seconds):
    event=await asyncio.wait_for(ws.receive(),seconds)
    if event["type"]=="websocket.disconnect": raise WebSocketDisconnect(event.get("code",1000))
    raw=event.get("text")
    if raw is None or len(raw.encode("utf-8"))>MAX_FRAME_BYTES: _fail("请求消息过大",413)
    return json.loads(raw)


async def _send(ws,payload):
    raw=json.dumps(jsonable_encoder(payload),ensure_ascii=False,allow_nan=False,separators=(",",":"))
    if len(raw.encode("utf-8"))>MAX_REPLY_BYTES: _fail("查询结果过大，请缩短查询范围",413)
    await asyncio.wait_for(ws.send_text(raw),5)


@app.websocket("/ws/user-data")
async def user_data(ws:WebSocket):
    global _connections
    if ws.headers.get("origin")!=ORIGIN:
        await ws.close(code=1008); return
    if _connections>=MAX_CONNECTIONS:
        await ws.close(code=1013); return
    _connections+=1
    uid=None; admitted=False
    try:
        await ws.accept()
        try:
            auth=Auth.model_validate(await _read(ws,5))
            token=auth.token or None
            uid=_token_uid(token)
            if uid is not None:
                async def check():
                    async with db_session() as db: return await _identity(db,uid)
                await asyncio.wait_for(check(),5)
                if _by_user[uid]>=MAX_PER_USER: _fail("连接数已达上限",429)
                _by_user[uid]+=1; admitted=True
            await _send(ws,{"type":"auth","ok":True})
        except (HTTPException,ValidationError,TimeoutError,ValueError) as err:
            await _send(ws,{"type":"auth","ok":False,"status":err.status_code if isinstance(err,HTTPException) else 400,"error":"认证失败或不可用"})
            await ws.close(code=1008); return
        # Token bucket per socket; deliberately no concurrent request tasks.
        credit=16.0; last=clock.monotonic(); seen=0
        while seen<2000:
            data=await _read(ws,90)
            now=clock.monotonic(); credit=min(16.0,credit+(now-last)*2.0); last=now
            if credit<1:
                await ws.close(code=1008); return
            credit-=1;seen+=1
            if data=={"type":"ping"}:
                if token: _token_uid(token)
                await _send(ws,{"type":"pong"}); continue
            ident=data.get("id") if isinstance(data,dict) else None
            try:
                request=RPC.model_validate(data)
                result=await asyncio.wait_for(_dispatch(token,request),5)
                await _send(ws,{"id":request.id,"ok":True,"data":result})
            except ValidationError:
                await _send(ws,{"id":ident if isinstance(ident,str) and len(ident)<=100 else None,"ok":False,"status":400,"error":"不支持的请求或参数"})
            except HTTPException as err:
                await _send(ws,{"id":ident if isinstance(ident,str) and len(ident)<=100 else None,"ok":False,"status":err.status_code,"error":err.detail})
                if err.status_code==401 and token:
                    await ws.close(code=1008);return
            except TimeoutError:
                await _send(ws,{"id":ident,"ok":False,"status":503,"error":"数据读取超时，请稍后重试"})
            except (WebSocketDisconnect,asyncio.CancelledError):
                raise
            except Exception as err:
                LOG.warning("user-data request failure: %s",type(err).__name__)
                await _send(ws,{"id":ident,"ok":False,"status":503,"error":"数据暂不可用，请稍后重试"})
    except WebSocketDisconnect:
        pass
    except (TimeoutError,ValueError,HTTPException):
        try: await ws.close(code=1008)
        except Exception: pass
    except Exception as err:
        LOG.warning("user-data socket failure: %s",type(err).__name__)
        try: await ws.close(code=1011)
        except Exception: pass
    finally:
        _connections-=1
        if admitted:
            _by_user[uid]-=1
            if not _by_user[uid]: del _by_user[uid]


@app.get("/health")
async def health():
    return {"status":"ok","service":"user-data-ws"}
