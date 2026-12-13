"""One-shot Binance income backfill, executed inside the main backend process.

This is deliberately opt-in (PNL_BINANCE_BACKFILL_ONCE=1), serialized by a
Redis lease, and uses BinanceFuturesClient's strict shared weight gate. It
never uses the trade-priority lane and never advances a watermark before the
whole fetched segment is committed.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text

log = logging.getLogger("binance-backfill")
DAY_MS = 86_400_000
SEGMENT_MS = 7 * DAY_MS
MAX_CALLS = 12
LOCK_KEY = "pnl:binance:backfill:once:20261212"
# Versioned completion marker: a later controlled restart may run a new
# incremental window without deleting the previous audit marker.
DONE_KEY = "pnl:binance:backfill:done:20261213-v3"
LOCK_TTL = 1800
TARGET_USERS = {"cq002", "fan888", "hcz987", "wade7887"}


class BackfillUnverified(RuntimeError):
    pass


def trusted_horizon(covered_to_ms, last_sync_at):
    """Return the last timestamp that is actually attestable.

    A legacy watermark may have a future ``covered_to_ms`` written before a
    failed/partial run.  The synchronization timestamp is the upper bound;
    never use the optimistic watermark tail as verified history.
    """
    horizons = []
    if covered_to_ms is not None:
        horizons.append(int(covered_to_ms))
    if last_sync_at is not None:
        if last_sync_at.tzinfo is None:
            last_sync_at = last_sync_at.replace(tzinfo=timezone.utc)
        horizons.append(int(last_sync_at.timestamp() * 1000))
    return min(horizons) if horizons else None


def plan_window(now_ms, created_at, covered_to_ms=None, last_sync_at=None):
    """Build a conservative [start,end] window without touching the DB."""
    floor = now_ms - 89 * DAY_MS
    if trusted_horizon(covered_to_ms, last_sync_at) is not None:
        start = max(floor, trusted_horizon(covered_to_ms, last_sync_at) - 7 * DAY_MS)
    else:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        start = max(floor, int(created_at.timestamp() * 1000))
    return start, now_ms


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise BackfillUnverified("invalid income value")
    if x != x or x in (float("inf"), float("-inf")):
        raise BackfillUnverified("non-finite income value")
    return x


async def _pull(client, start_ms: int, end_ms: int):
    pending = [(start_ms, end_ms)]
    rows, calls = [], 0
    while pending:
        start, end = pending.pop()
        if calls >= MAX_CALLS:
            raise BackfillUnverified("income page cap")
        calls += 1
        page = await client.get_income(
            start_time=start, end_time=end, limit=1000, strict_gate=True
        )
        if not isinstance(page, list) or len(page) > 1000:
            raise BackfillUnverified("invalid income response")
        for row in page:
            if not isinstance(row, dict) or not row.get("incomeType"):
                raise BackfillUnverified("invalid income row")
            _num(row.get("income"))
            ts = int(row.get("time", 0))
            if not start <= ts <= end:
                raise BackfillUnverified("income timestamp outside window")
        if len(page) == 1000:
            if start >= end:
                raise BackfillUnverified("income saturated at one millisecond")
            mid = (start + end) // 2
            pending.extend([(mid + 1, end), (start, mid)])
        else:
            rows.extend(page)
        if pending:
            await asyncio.sleep(0.8)
    # Preserve all rows but remove exact duplicate transaction IDs inside a
    # response; DB uniqueness remains the final idempotency barrier.
    seen, out = set(), []
    for row in sorted(rows, key=lambda r: (int(r.get("time", 0)), str(r.get("tranId", "")))):
        key = row.get("tranId") or (row.get("time"), row.get("incomeType"), row.get("income"), row.get("symbol"), row.get("tradeId"))
        if key not in seen:
            seen.add(key)
            out.append(row)
    return out


async def _advance(db, account_id, start_ms, end_ms):
    # This task is only called with a contiguous overlap from the old trusted
    # sync point, or a newly registered account. Do not inherit old future
    # watermarks blindly; the successful segment establishes the real horizon.
    await db.execute(text("""
      INSERT INTO pnl_sync_watermark(account_id,source,covered_from_ms,covered_to_ms,last_sync_at,last_error,updated_at)
      VALUES(CAST(:a AS UUID),'binance_income',:s,:e,now(),NULL,now())
      ON CONFLICT(account_id,source) DO UPDATE SET
        covered_from_ms=LEAST(COALESCE(pnl_sync_watermark.covered_from_ms,EXCLUDED.covered_from_ms),EXCLUDED.covered_from_ms),
        -- This task walks contiguous segments from the trusted horizon to
        -- `end`; never preserve a stale/future covered_to_ms from the old
        -- row.  The segment is advanced only after its rows are committed.
        covered_to_ms=EXCLUDED.covered_to_ms,
        last_sync_at=now(),last_error=NULL,updated_at=now()
    """), {"a": str(account_id), "s": int(start_ms), "e": int(end_ms)})


async def _account_window(db, account):
    """Return a safe contiguous start and end for one account."""
    now = int(time.time() * 1000)
    wm = (await db.execute(text("""
      SELECT covered_to_ms,last_sync_at FROM pnl_sync_watermark
       WHERE account_id=CAST(:a AS UUID) AND source='binance_income'
    """), {"a": str(account["account_id"])})).first()
    if wm:
        # A watermark is trusted only through the earlier of its covered
        # horizon and the last successful sync timestamp.  This prevents an
        # old/future tail from being treated as verified history.
        return plan_window(now, account["create_time"], wm[0], wm[1])
    return plan_window(now, account["create_time"])


async def _dry_run_plan():
    """Read-only target/window plan; never connects to Binance or writes DB."""
    from app.core.database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(text("""
          SELECT a.account_id, a.create_time, u.username,
                 w.covered_to_ms, w.last_sync_at
            FROM accounts a JOIN users u ON u.user_id=a.user_id
            LEFT JOIN pnl_sync_watermark w ON w.account_id=a.account_id
             AND w.source='binance_income'
           WHERE u.username = ANY(:names) AND a.account_role='primary'
             AND a.platform_id=1 AND a.is_active=true
           ORDER BY u.username,a.account_id
        """), {"names": list(TARGET_USERS)})).mappings().all()
        out = []
        now = int(time.time() * 1000)
        for row in rows:
            start, end = plan_window(now, row["create_time"], row["covered_to_ms"], row["last_sync_at"])
            out.append({"username": row["username"], "account_id": str(row["account_id"]),
                        "start_ms": start, "end_ms": end,
                        "trusted_horizon_ms": trusted_horizon(row["covered_to_ms"], row["last_sync_at"])})
        return {"status": "dry_run", "accounts": out,
                "missing": sorted(TARGET_USERS - {x["username"] for x in out})}


async def run_once():
    from app.core.database import AsyncSessionLocal
    from app.core.redis_client import redis_client
    from app.services.binance_client import BinanceFuturesClient
    from app.core.proxy_utils import build_proxy_url
    from app.services import pnl_persistence

    # Reuse the backend's already-managed Redis connection.  If startup
    # ordering has not connected it yet, connect once; never disconnect the
    # global client from this background task because trading/WS workers share
    # it.
    if os.getenv("PNL_BINANCE_BACKFILL_DRY_RUN", "0").lower() in ("1", "true", "yes", "on"):
        return await _dry_run_plan()
    if redis_client.client is None:
        await redis_client.connect()
    rc = redis_client.client
    if rc is None:
        raise BackfillUnverified("Redis unavailable; refusing backfill")
    if await rc.get(DONE_KEY):
        return {"status": "already_completed"}
    token = f"backfill-{int(time.time())}"
    if not await rc.set(LOCK_KEY, token, ex=LOCK_TTL, nx=True):
        log.info("another backfill already owns the lease")
        return {"status": "already_running"}
    result = {"status": "completed", "accounts": []}
    try:
        # Resolve exact target IDs with one bounded SQL query.  Do not use an
        # ORM relationship filter here: the historical implementation briefly
        # contained ``username__in=None``, which is invalid and can fail before
        # the safety lease is released.
        async with AsyncSessionLocal() as db:
            accounts = (await db.execute(text("""
              SELECT a.account_id, a.api_key, a.api_secret, a.proxy_config,
                     a.create_time, u.username
                FROM accounts a
                JOIN users u ON u.user_id = a.user_id
               WHERE u.username = ANY(:names)
                 AND a.account_role = 'primary'
                 AND a.platform_id = 1
                 AND a.is_active = true
               ORDER BY u.username, a.account_id
            """), {"names": list(TARGET_USERS)})).mappings().all()
        found = {row["username"] for row in accounts}
        missing = TARGET_USERS - found
        if missing:
            raise BackfillUnverified(f"target primary account missing: {sorted(missing)}")
        for account in accounts:
            async with AsyncSessionLocal() as db:
                start, end = await _account_window(db, account)
            cursor = start
            account_rows = 0
            while cursor <= end:
                segment_end = min(cursor + SEGMENT_MS - 1, end)
                client = BinanceFuturesClient(
                    account["api_key"], account["api_secret"],
                    proxy_url=build_proxy_url(account["proxy_config"]),
                )
                try:
                    rows = await _pull(client, cursor, segment_end)
                finally:
                    await client.close()
                async with AsyncSessionLocal() as db2:
                    inserted = await pnl_persistence.upsert_binance_income(db2, account["account_id"], rows)
                    if inserted != len(rows):
                        raise BackfillUnverified("partial persistence")
                    await _advance(db2, account["account_id"], cursor, segment_end)
                    await db2.commit()
                account_rows += len(rows)
                cursor = segment_end + 1
                await asyncio.sleep(2)
            result["accounts"].append({"account_id": str(account["account_id"]), "rows": account_rows})
        await rc.set(DONE_KEY, str(int(time.time())), ex=None)
        return result
    finally:
        try:
            await rc.eval("if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('del',KEYS[1]) else return 0 end", 1, LOCK_KEY, token)
        finally:
            # Keep the shared Redis connection alive for the backend.
            pass
