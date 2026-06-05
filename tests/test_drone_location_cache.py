import time
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

from app.modules.drones.location_cache import DroneLocationCache, flush_stale_locations

# ---------------------------------------------------------------------------
# A tiny in-memory stand-in for redis.asyncio (decode_responses=True semantics:
# hash fields and zset members come back as strings, scores as floats). It
# implements only the handful of commands the location cache uses.
# ---------------------------------------------------------------------------


class _FakePipeline:
    def __init__(self, redis: "FakeRedis") -> None:
        self._redis = redis
        self._ops: list[Callable[[], Any]] = []

    async def __aenter__(self) -> "_FakePipeline":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def hset(self, key: str, mapping: dict[str, Any]) -> "_FakePipeline":
        self._ops.append(lambda: self._redis._hset(key, mapping))
        return self

    def zadd(self, key: str, mapping: dict[str, Any]) -> "_FakePipeline":
        self._ops.append(lambda: self._redis._zadd(key, mapping))
        return self

    def zrem(self, key: str, member: str) -> "_FakePipeline":
        self._ops.append(lambda: self._redis._zrem(key, member))
        return self

    def hgetall(self, key: str) -> "_FakePipeline":
        self._ops.append(lambda: dict(self._redis.hashes.get(key, {})))
        return self

    def delete(self, key: str) -> "_FakePipeline":
        self._ops.append(lambda: self._redis._delete(key))
        return self

    async def execute(self) -> list[Any]:
        results = [op() for op in self._ops]
        self._ops.clear()
        return results


class FakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}

    def _hset(self, key: str, mapping: dict[str, Any]) -> int:
        h = self.hashes.setdefault(key, {})
        for field, value in mapping.items():
            h[str(field)] = str(value)
        return len(mapping)

    async def hset(self, key: str, mapping: dict[str, Any]) -> int:
        return self._hset(key, mapping)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    def _zadd(self, key: str, mapping: dict[str, Any]) -> int:
        z = self.zsets.setdefault(key, {})
        for member, score in mapping.items():
            z[str(member)] = float(score)
        return len(mapping)

    async def zadd(self, key: str, mapping: dict[str, Any]) -> int:
        return self._zadd(key, mapping)

    async def zrangebyscore(self, key: str, min: float, max: float) -> list[str]:
        items = [(m, s) for m, s in self.zsets.get(key, {}).items() if min <= s <= max]
        items.sort(key=lambda kv: kv[1])
        return [m for m, _ in items]

    async def zscore(self, key: str, member: str) -> float | None:
        return self.zsets.get(key, {}).get(str(member))

    def _zrem(self, key: str, *members: str) -> int:
        z = self.zsets.get(key, {})
        return sum(1 for member in members if z.pop(str(member), None) is not None)

    async def zrem(self, key: str, *members: str) -> int:
        return self._zrem(key, *members)

    def _delete(self, key: str) -> int:
        return 1 if self.hashes.pop(key, None) is not None else 0

    async def delete(self, key: str) -> int:
        return self._delete(key)

    def pipeline(self, transaction: bool = True) -> _FakePipeline:
        return _FakePipeline(self)


# ---------------------------------------------------------------------------
# Cache primitives.
# ---------------------------------------------------------------------------


async def test_record_then_get_roundtrips_the_position() -> None:
    cache = DroneLocationCache(FakeRedis())
    drone_id = uuid4()

    await cache.record(drone_id, lat=24.7, lng=46.6)

    assert await cache.get(drone_id) == (24.7, 46.6)


async def test_get_returns_none_when_nothing_cached() -> None:
    cache = DroneLocationCache(FakeRedis())

    assert await cache.get(uuid4()) is None


async def test_peek_stale_returns_only_entries_older_than_cutoff() -> None:
    cache = DroneLocationCache(FakeRedis())
    now = time.time()
    old, fresh = uuid4(), uuid4()
    await cache.record(old, lat=1.0, lng=2.0, ts=now - 300)
    await cache.record(fresh, lat=3.0, lng=4.0, ts=now)

    stale = await cache.peek_stale(cutoff=now - 120)

    assert stale == [(old, 1.0, 2.0)]


async def test_discard_keeps_an_entry_refreshed_after_the_cutoff() -> None:
    cache = DroneLocationCache(FakeRedis())
    now = time.time()
    drone_id = uuid4()
    await cache.record(drone_id, lat=1.0, lng=2.0, ts=now - 300)
    # A newer heartbeat lands before the flush would drop the entry.
    await cache.record(drone_id, lat=9.0, lng=9.0, ts=now)

    discarded = await cache.discard(drone_id, cutoff=now - 120)

    assert discarded is False
    assert await cache.get(drone_id) == (9.0, 9.0)


# ---------------------------------------------------------------------------
# Write-behind flush.
# ---------------------------------------------------------------------------


async def test_flush_persists_stale_positions_and_drops_them() -> None:
    redis = FakeRedis()
    cache = DroneLocationCache(redis)
    db = AsyncMock()
    now = time.time()
    old, fresh = uuid4(), uuid4()
    await cache.record(old, lat=1.0, lng=2.0, ts=now - 300)
    await cache.record(fresh, lat=3.0, lng=4.0, ts=now)

    flushed = await flush_stale_locations(cache, db, stale_after_seconds=120)

    assert flushed == 1
    # Exactly one row persisted, in a single committed transaction.
    db.execute.assert_awaited_once()
    db.commit.assert_awaited_once()
    # The flushed entry is gone; the still-fresh one is left for a later sweep.
    assert await cache.get(old) is None
    assert await cache.get(fresh) == (3.0, 4.0)


async def test_flush_is_a_noop_when_nothing_is_stale() -> None:
    cache = DroneLocationCache(FakeRedis())
    db = AsyncMock()
    await cache.record(uuid4(), lat=1.0, lng=2.0, ts=time.time())

    flushed = await flush_stale_locations(cache, db, stale_after_seconds=120)

    assert flushed == 0
    db.execute.assert_not_called()
    db.commit.assert_not_called()


async def test_flush_all_with_zero_threshold_drains_the_cache() -> None:
    cache = DroneLocationCache(FakeRedis())
    db = AsyncMock()
    for _ in range(3):
        await cache.record(uuid4(), lat=1.0, lng=2.0)

    flushed = await flush_stale_locations(cache, db, stale_after_seconds=0)

    assert flushed == 3
    assert db.execute.await_count == 3
    db.commit.assert_awaited_once()
