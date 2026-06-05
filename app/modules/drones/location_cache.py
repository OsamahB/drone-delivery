import asyncio
import time
from typing import cast
from uuid import UUID

import redis.asyncio as redis
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import get_logger
from app.core.redis import redis_pool
from app.modules.drones.models import Drone

logger = get_logger(__name__)

# Each drone's latest position lives in a small hash; a sorted set scored by the
# heartbeat time indexes which drones still hold an unpersisted position, so the
# sweeper can pull the stale ones in a single ranged read.
_LOCATION_KEY = "drone:location:{}"
_DIRTY_KEY = "drone:location:dirty"
# Held briefly by whichever worker is running a sweep, so a multi-process deployment
# elects a single sweeper per tick instead of flushing the same rows N times in parallel.
_SWEEP_LOCK_KEY = "drone:location:sweep:lock"


class DroneLocationCache:
    """Redis-backed write-behind cache for drone positions.

    Heartbeats land here instead of the database; a drone's location is persisted to Postgres only after it falls quiet (see
    :func:`flush_stale_locations`). This trades a per-heartbeat row ``UPDATE`` for a single Redis write, sparing the database
    the churn of a high-frequency heartbeat stream.
    """

    def __init__(self, client: redis.Redis) -> None:
        self._redis = client

    @staticmethod
    def _location_key(drone_id: UUID | str) -> str:
        return _LOCATION_KEY.format(drone_id)

    async def record(self, drone_id: UUID, *, lat: float, lng: float, ts: float | None = None) -> None:
        """Cache a drone's latest position and mark it as having unpersisted data.

        The hash write and the dirty-index update share one MULTI/EXEC so a position can never be cached without also being
        indexed for a later flush.
        """
        ts = time.time() if ts is None else ts
        async with self._redis.pipeline() as pipe:
            pipe.hset(self._location_key(drone_id), mapping={"lat": lat, "lng": lng, "ts": ts})
            pipe.zadd(_DIRTY_KEY, {str(drone_id): ts})
            await pipe.execute()

    async def get(self, drone_id: UUID) -> tuple[float, float] | None:
        """Return the cached ``(lat, lng)`` for a drone, or ``None`` if nothing is cached."""
        data = await self._redis.hgetall(self._location_key(drone_id))
        if not data:
            return None
        return float(data["lat"]), float(data["lng"])

    async def peek_stale(self, cutoff: float) -> list[tuple[UUID, float, float]]:
        """Return positions whose last heartbeat is at or before ``cutoff`` (epoch seconds).

        Entries are read but left in place; the caller persists them and then calls :meth:`discard`, so a flush that fails to
        reach the database is simply retried on the next sweep rather than silently dropped.
        """
        raw_members = await self._redis.zrangebyscore(_DIRTY_KEY, min=0, max=cutoff)
        if not raw_members:
            return []
        # decode_responses=True guarantees str members; redis-py types them broadly.
        members = [cast(str, member) for member in raw_members]
        # Read every candidate hash in one round-trip rather than one per drone.
        async with self._redis.pipeline(transaction=False) as pipe:
            for member in members:
                pipe.hgetall(self._location_key(member))
            hashes = await pipe.execute()
        stale: list[tuple[UUID, float, float]] = []
        orphans: list[str] = []
        for member, data in zip(members, hashes):
            if data:
                stale.append((UUID(member), float(data["lat"]), float(data["lng"])))
            else:
                # Dirty index points at a hash that's already gone — drop the orphan.
                orphans.append(member)
        if orphans:
            await self._redis.zrem(_DIRTY_KEY, *orphans)
        return stale

    async def discard(self, drone_id: UUID, cutoff: float) -> bool:
        """Drop a flushed position from the cache, unless a newer heartbeat has arrived.

        The score is re-checked against ``cutoff`` so a drone that beat again between the sweep's read and this call keeps its
        fresh position cached (it will flush on a later sweep). The check-then-remove is not atomic, so a heartbeat landing in
        the sub-millisecond gap could be dropped; the cost is at most one lost beat — the database still holds the prior
        position — which is an acceptable trade for not reaching for a Lua script here.
        """
        member = str(drone_id)
        score = await self._redis.zscore(_DIRTY_KEY, member)
        if score is None or score > cutoff:
            return False
        async with self._redis.pipeline() as pipe:
            pipe.zrem(_DIRTY_KEY, member)
            pipe.delete(self._location_key(drone_id))
            await pipe.execute()
        return True


async def flush_stale_locations(cache: DroneLocationCache, db: AsyncSession, *, stale_after_seconds: float) -> int:
    """Persist every drone position that's gone ``stale_after_seconds`` without a beat.

    The whole batch is written in a single transaction (one row per stale drone) and the flushed entries are then dropped from
    the cache. Returns the number of positions persisted. Passing ``stale_after_seconds=0`` flushes everything currently
    cached, which is used on shutdown so no position is left stranded in Redis.
    """
    cutoff = time.time() - stale_after_seconds
    stale = await cache.peek_stale(cutoff)
    if not stale:
        return 0
    for drone_id, lat, lng in stale:
        await db.execute(update(Drone).where(Drone.id == drone_id).values(lat=lat, lng=lng))
    await db.commit()
    for drone_id, _lat, _lng in stale:
        await cache.discard(drone_id, cutoff)
    return len(stale)


async def flush_all_locations() -> int:
    """Flush every cached position to the database (used on shutdown)."""
    client = redis.Redis(connection_pool=redis_pool)
    try:
        cache = DroneLocationCache(client)
        async with SessionLocal() as db:
            return await flush_stale_locations(cache, db, stale_after_seconds=0)
    finally:
        await client.aclose()


async def run_location_sweeper() -> None:
    """Background loop that flushes stale cached positions to the database.

    Started and stopped by the FastAPI lifespan. Each pass is best-effort: a failed sweep is logged and retried on the next
    tick rather than killing the loop.

    Under a multi-worker deployment every process runs this loop, so each tick first tries to claim a short-lived Redis lock
    and only the claimant sweeps; the lock is left to lapse (never explicitly released) so its TTL paces the global cadence to
    roughly one flush per interval, and a worker dying mid-sweep just frees it for the next tick.
    """
    client = redis.Redis(connection_pool=redis_pool)
    cache = DroneLocationCache(client)
    lock_ttl = max(1, int(settings.DRONE_LOCATION_SWEEP_SECONDS))
    try:
        while True:
            await asyncio.sleep(settings.DRONE_LOCATION_SWEEP_SECONDS)
            try:
                if not await client.set(_SWEEP_LOCK_KEY, "1", nx=True, ex=lock_ttl):
                    continue  # another worker owns this sweep window
                async with SessionLocal() as db:
                    flushed = await flush_stale_locations(cache, db, stale_after_seconds=settings.DRONE_LOCATION_STALE_SECONDS)
                if flushed:
                    logger.info("Flushed %d stale drone location(s) to the database", flushed)
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - best-effort background loop
                logger.exception("Drone location sweep failed; will retry next tick")
    finally:
        await client.aclose()
