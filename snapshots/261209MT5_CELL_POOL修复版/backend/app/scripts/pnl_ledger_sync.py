"""Bounded incremental reconciliation of the verified PnL ledger.

Standalone invocation is MT5-only. Binance's ban/cooldown registry is
process-local in the existing production client. Never use a fresh process
to circumvent that registry. Its collector is exposed separately for use
inside the existing owner process after strict shared-gate integration.
"""
import asyncio
import logging
import math
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

log = logging.getLogger("pnl-ledger-sync")
DAY = 86400000
FLOOR = int(datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=8))).timestamp() * 1000)
LOCK = "pnl:incremental:sync:lock:v1"
LOCK_SECONDS = 540
MAX_SEGMENTS = 1
MAX_CALLS_PER_SEGMENT = 12


class Unverified(RuntimeError):
    """Source did not provide enough evidence to advance a watermark."""


def number(value):
    if value is None or isinstance(value, bool):
        raise Unverified("missing number")
    d = Decimal(str(value))
    if not d.is_finite():
        raise Unverified("nonfinite number")
    return d


def millis(value):
    if isinstance(value, bool):
        raise Unverified("invalid timestamp")
    return int(value)


def registration_floor(created):
    bj = timezone(timedelta(hours=8))
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    d = created.astimezone(bj).date()
    return max(FLOOR, int(datetime.combine(d, datetime.min.time(), bj).timestamp() * 1000))


def plan(wm, present, required_start, now_ms, overlap_ms=DAY):
    """Reconcile only connected coverage, never fill skipped ranges.

    If the old interval failed, its historical end is still meaningful only
    when authoritative rows exist. A new source starts at registration, with
    history availability checked separately by its puller.
    """
    if wm and present and wm["covered_from_ms"] is not None and wm["covered_to_ms"] is not None:
        old_start = int(wm["covered_from_ms"])
        old_end = int(wm["covered_to_ms"])
        last_sync = wm.get("last_sync_at")
        if last_sync is None:
            raise Unverified("watermark has no synchronization time")
        verified_end = min(old_end, int(last_sync.timestamp() * 1000))
        if old_start <= required_start <= verified_end + 1 and verified_end >= old_start:
            if not wm.get("last_error") and now_ms - verified_end < 600000 and old_end <= verified_end:
                return None
            return max(old_start, verified_end - overlap_ms + 1), now_ms
        raise Unverified("non-contiguous historical coverage")
    return required_start, now_ms


async def pull_binance_window(client, start_ms, end_ms, limit=1000, max_calls=MAX_CALLS_PER_SEGMENT):
    """Income-only API. Subdivide a saturated window; never skip equal-ms rows."""
    pending = [(start_ms, end_ms)]
    out = []
    calls = 0
    while pending:
        s, e = pending.pop()
        if calls >= max_calls:
            raise Unverified("income page cap")
        calls += 1
        rows = await client.get_income(start_time=s, end_time=e, limit=limit)
        if not isinstance(rows, list) or len(rows) > limit:
            raise Unverified("invalid income response")
        for row in rows:
            if not isinstance(row, dict) or not row.get("incomeType") or "income" not in row:
                raise Unverified("invalid income row")
            number(row["income"])
            t = millis(row.get("time"))
            if not s <= t <= e:
                raise Unverified("income outside target interval")
        if len(rows) == limit:
            if s >= e:
                raise Unverified("income saturated at one millisecond")
            mid = (s + e) // 2
            pending.extend([(mid + 1, e), (s, mid)])
        else:
            out.extend(rows)
        if pending:
            await asyncio.sleep(0.8)
    return out


def validate_mt5_deals(payload, convert, start_ms, end_ms, port):
    """Require complete numeric deal shape, reject silent-empty legacy errors."""
    if not isinstance(payload, dict) or payload.get("success") is False:
        raise Unverified("bridge history failed")
    rows = payload.get("deals")
    if not isinstance(rows, list) or not rows:
        raise Unverified("unverified empty bridge history")
    if len(rows) > 100000:
        raise Unverified("bridge history row cap")
    out = {}
    for row in rows:
        if not isinstance(row, dict) or not row.get("ticket") or not row.get("time"):
            raise Unverified("incomplete bridge identity")
        for key in ("profit", "swap", "commission", "volume", "price"):
            number(row.get(key))
        if not isinstance(row.get("symbol"), str) or row.get("entry") is None or row.get("type") is None:
            raise Unverified("incomplete deal classification")
        utc = int(convert(int(row["time"])))
        if not start_ms <= utc * 1000 <= end_ms:
            continue
        raw = dict(row, _bridge_port=port)
        item = dict(ticket=int(row["ticket"]), order_id=row.get("order"), symbol=row["symbol"],
                    deal_type=int(row["type"]), entry=int(row["entry"]), volume=row["volume"],
                    price=row["price"], profit=row["profit"], swap=row["swap"], commission=row["commission"],
                    comment=row.get("comment"), deal_time_raw=int(row["time"]),
                    deal_time_utc=datetime.fromtimestamp(utc, timezone.utc).isoformat(), bridge_port=port, raw=raw)
        prior = out.get(item["ticket"])
        if prior is not None and prior != item:
            raise Unverified("conflicting duplicate deal")
        out[item["ticket"]] = item
    return list(out.values())


def verify_identity(info, login, server):
    if not isinstance(info, dict) or str(info.get("login", "")) != str(login):
        raise Unverified("bridge account mismatch")
    if server and info.get("server") and str(info["server"]).casefold() != str(server).casefold():
        raise Unverified("bridge server mismatch")


async def watermark(db, account_id, source):
    from sqlalchemy import text
    row = (await db.execute(text("""
        SELECT covered_from_ms, covered_to_ms, last_sync_at, last_error
        FROM pnl_sync_watermark WHERE account_id=CAST(:a AS uuid) AND source=:s
        """), {"a": str(account_id), "s": source})).mappings().first()
    if source == "mt5_deals":
        present = (await db.execute(text("""
            SELECT EXISTS(SELECT 1 FROM mt5_deals WHERE account_id=CAST(:a AS uuid) AND entry=1 AND symbol<>'')
            """), {"a": str(account_id)})).scalar()
    else:
        present = (await db.execute(text("""
            SELECT EXISTS(SELECT 1 FROM binance_income WHERE account_id=CAST(:a AS uuid))
            """), {"a": str(account_id)})).scalar()
    return dict(row) if row else None, bool(present)


async def sync_mt5(account, routes, start_ms, end_ms, present):
    """One authenticated history read with account identity checks around it."""
    import httpx
    from app.core.database import AsyncSessionLocal
    from sqlalchemy import text
    from app.services import pnl_persistence as pp
    from app.utils.time_utils import mt5_server_ts_to_utc
    if not routes:
        raise Unverified("no account-owned non-system MT5 bridge")
    identities = {(str(r.mt5_login), str(r.mt5_server).casefold()) for r in routes}
    if len(identities) != 1:
        raise Unverified("conflicting account-owned bridge identities")
    r = routes[0]
    if account.mt5_id and str(account.mt5_id) != str(r.mt5_login):
        raise Unverified("account configuration login mismatch")
    if account.mt5_server and str(account.mt5_server).casefold() != str(r.mt5_server).casefold():
        raise Unverified("account configuration server mismatch")
    host = os.environ.get("MT5_BRIDGE_HOST", "http://172.31.5.62").rstrip("/")
    port = int(r.bridge_service_port)
    if not 1 <= port <= 65535:
        raise Unverified("invalid bridge port")
    base = f"{host}:{port}"
    api_key = os.environ.get("MT5_API_KEY") or os.environ.get("MT5_BRIDGE_API_KEY") or ""
    if not api_key:
        raise Unverified("bridge authentication config missing")
    headers = {"X-Api-Key": api_key}
    days = math.ceil((int(time.time()*1000)-start_ms) / DAY)
    if days >= 365:
        raise Unverified("MT5 range outside verified history window")
    days = min(max(1, days*3+7), 365)
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
        before = await client.get(f"{base}/mt5/account/info", headers=headers)
        before.raise_for_status()
        verify_identity(before.json(), r.mt5_login, r.mt5_server)
        response = await client.get(f"{base}/mt5/history/deals", headers=headers, params={"days": days})
        response.raise_for_status()
        payload = response.json()
        after = await client.get(f"{base}/mt5/account/info", headers=headers)
        after.raise_for_status()
        verify_identity(after.json(), r.mt5_login, r.mt5_server)
    rows = validate_mt5_deals(payload, mt5_server_ts_to_utc, start_ms, end_ms, port)
    if not rows or (not present and not any(x["entry"] == 1 and x["symbol"] for x in rows)):
        raise Unverified("no verified realized history")
    async with AsyncSessionLocal() as db:
        # Existing source must overlap the last verified tickets in the
        # requested historical range. No inference from silent truncation.
        known = (await db.execute(text("""
            SELECT ticket FROM mt5_deals WHERE account_id=CAST(:a AS uuid)
              AND deal_time_utc BETWEEN to_timestamp(:s/1000.0) AND to_timestamp(:e/1000.0)
            """), {"a": str(account.account_id), "s": start_ms, "e": end_ms})).scalars().all()
        if not set(known).issubset({x["ticket"] for x in rows}):
            raise Unverified("bridge history omits known overlapping deals")
        written = await pp.upsert_mt5_deals(db, account.account_id, rows)
        if written != len(rows):
            raise Unverified("partial MT5 write")
        if not present:
            # A legacy empty ledger is not evidence for an earlier start.
            # Reset only after a fresh successful nonempty native history
            # response and write, in this transaction, never on a failure.
            await db.execute(text("""UPDATE pnl_sync_watermark
                SET covered_from_ms=NULL, covered_to_ms=NULL
                WHERE account_id=CAST(:a AS uuid) AND source='mt5_deals'"""), {"a": str(account.account_id)})
        await pp.advance_watermark(db, account.account_id, "mt5_deals", cov_from=start_ms, cov_to=end_ms)
        # Do not inherit a legacy future horizon from the greatest() helper.
        await db.execute(text("""UPDATE pnl_sync_watermark SET covered_to_ms = LEAST(covered_to_ms, :e)
            WHERE account_id=CAST(:a AS uuid) AND source='mt5_deals'"""), {"a": str(account.account_id), "e": end_ms})
        await db.commit()
    return len(rows)


async def sync_binance_in_owner(account, start_ms, end_ms, require_strict_guard):
    """Integration point for the main process, NEVER invoked by this CLI.

    require_strict_guard must enforce same-process ban and cooldown plus
    Redis fail-closed for the entire get_income call (not merely a Redis ping).
    Existing client already applies its low-priority gate exactly once.
    """
    from app.core.database import AsyncSessionLocal
    from app.core.proxy_utils import build_proxy_url
    from app.services.binance_client import BinanceFuturesClient
    from app.services import pnl_persistence as pp
    # Binance income has a limited retention window; cannot certify missing
    # data outside it. Allow safety margin for retention and clock movement.
    if start_ms < int(time.time()*1000) - 89*DAY:
        raise Unverified("income gap exceeds safe retention window")
    rows_total = 0
    async with require_strict_guard(account):
        client = BinanceFuturesClient(account.api_key, account.api_secret, proxy_url=build_proxy_url(account.proxy_config))
        try:
            cursor = start_ms
            for _ in range(MAX_SEGMENTS):
                if cursor > end_ms:
                    break
                segment_end = min(cursor+7*DAY-1, end_ms)
                rows = await pull_binance_window(client, cursor, segment_end)
                async with AsyncSessionLocal() as db:
                    n = await pp.upsert_binance_income(db, account.account_id, rows)
                    if n != len(rows):
                        raise Unverified("partial income persistence")
                    await pp.advance_watermark(db, account.account_id, "binance_income", cov_from=cursor, cov_to=segment_end)
                    await db.commit()
                rows_total += len(rows)
                cursor = segment_end + 1
                await asyncio.sleep(2)
        finally:
            await client.close()
    return rows_total


async def run_once():
    from sqlalchemy import select, text
    from app.core.database import AsyncSessionLocal
    from app.core.redis_client import redis_client
    from app.models.account import Account
    from app.models.mt5_client import MT5Client
    from app.services import pnl_persistence as pp
    await redis_client.connect()
    rc = redis_client.client
    if rc is None:
        raise Unverified("shared Redis unavailable")
    token = uuid.uuid4().hex
    if not await rc.set(LOCK, token, ex=LOCK_SECONDS, nx=True):
        log.info("cycle skipped: previous sync running")
        await redis_client.disconnect()
        return
    try:
        async with AsyncSessionLocal() as db:
            # Include disabled records only with a currently assigned non-system
            # bridge. Ignore disabled Binance credentials and quote-only bridges.
            data = await db.execute(select(Account).where(Account.is_mt5_account == True))
            accounts = data.scalars().all()
            data = await db.execute(select(MT5Client).where(
                MT5Client.is_active == True, MT5Client.is_system_service == False,
                MT5Client.bridge_service_port.isnot(None),
                MT5Client.role.in_(["trading", "user"])
            ).order_by(MT5Client.priority, MT5Client.client_id))
            routes = {}
            for route in data.scalars():
                routes.setdefault(route.account_id, []).append(route)
        # All accounts are processed serially. TimeoutStartSec is shorter than
        # the exclusive lease; no timer overlap.
        for account in accounts:
            assigned = routes.get(account.account_id)
            if not assigned:
                continue
            try:
                if not await rc.ping():
                    raise Unverified("Redis unavailable")
                async with AsyncSessionLocal() as db:
                    wm, present = await watermark(db, account.account_id, "mt5_deals")
                interval = plan(wm, present, registration_floor(account.create_time), int(time.time()*1000), 7*DAY)
                if interval:
                    count = await asyncio.wait_for(sync_mt5(account, assigned, *interval, present), timeout=75)
                    log.info("MT5 synchronized rows=%d", count)
            except Exception as e:
                # Avoid writing new error over a previously verified interval;
                # UI already marks verified historical snapshots as stale.
                log.warning("MT5 reconciliation deferred: %s", type(e).__name__)
            await asyncio.sleep(2)
        log.info("Binance deferred: standalone process cannot attest existing owner ban/cooldown registry")
    finally:
        try:
            await rc.eval("if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end", 1, LOCK, token)
        finally:
            await redis_client.disconnect()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(asyncio.wait_for(run_once(), timeout=480))
