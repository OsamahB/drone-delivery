import asyncio
import os
import sys

import redis.asyncio as redis
from sqlalchemy import text

from app.core.database import engine
from app.core.redis import redis_pool

RETRIES = int(os.getenv("DEPS_RETRIES", "30"))
INTERVAL = float(os.getenv("DEPS_INTERVAL", "1"))


async def check_database() -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def check_redis() -> None:
    client = redis.Redis(connection_pool=redis_pool)
    try:
        await client.ping()
    finally:
        await client.aclose()


async def wait_for(name: str, check) -> None:  # type: ignore[no-untyped-def]
    for attempt in range(1, RETRIES + 1):
        try:
            await check()
            print(f"  {name} ready")
            return
        except Exception as exc:  # noqa: BLE001
            print(f"  waiting for {name} ({attempt}/{RETRIES}): {exc}")
            await asyncio.sleep(INTERVAL)
    print(f"Timed out waiting for {name}", file=sys.stderr)
    raise SystemExit(1)


async def main() -> None:
    await wait_for("database", check_database)
    await wait_for("redis", check_redis)
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
