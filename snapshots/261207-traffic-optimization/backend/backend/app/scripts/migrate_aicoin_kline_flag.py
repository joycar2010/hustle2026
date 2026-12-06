"""Add the independent AiCoin K-line feature flag.

Run once from the backend directory:
    python -m app.scripts.migrate_aicoin_kline_flag

The migration is additive and idempotent.  Disabling the flag only blocks
K-line history requests; the trading/market WebSocket remains untouched.
"""

import asyncio

from sqlalchemy import text

from app.core.database import AsyncSessionLocal


async def run_migration() -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(text(
            "ALTER TABLE aicoin_config "
            "ADD COLUMN IF NOT EXISTS kline_enabled BOOLEAN NOT NULL DEFAULT TRUE"
        ))
        await db.commit()
    print("aicoin_config.kline_enabled is ready")


if __name__ == "__main__":
    asyncio.run(run_migration())
