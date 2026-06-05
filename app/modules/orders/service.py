import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import redis.asyncio as redis
from fastapi import BackgroundTasks, Depends
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import SessionLocal, get_db
from app.core.geo import haversine_km
from app.core.logging import get_logger
from app.core.redis import get_redis, redis_pool
from app.modules.drones.location_cache import DroneLocationCache
from app.modules.drones.models import Drone, DroneStatus
from app.modules.jobs.models import Job, JobStatus
from app.modules.orders.models import Order, OrderStatus

logger = get_logger(__name__)
settings = get_settings()


class OrderError(Exception):
    """Base class for order domain errors.

    Transport-agnostic, like the centers/drones modules: the router maps each subclass to an HTTP status code.
    """


class OrderNotFoundError(OrderError):
    """No order matches the id (or it isn't visible to the caller)."""


class OrderNotCancellableError(OrderError):
    """The order can no longer be withdrawn (the goods are already in transit)."""


class OrderNotEditableError(OrderError):
    """The requested origin/destination change isn't allowed in the order's state."""


def _log_entry(status: OrderStatus, **extra: str) -> dict[str, str]:
    """Build a status-log entry stamped with the current UTC time.

    ``extra`` carries optional context (e.g. a ``reason``), mirroring the drones module.
    """
    entry: dict[str, str] = {"status": status.value, "timestamp": datetime.now(UTC).isoformat()}
    entry.update(extra)
    return entry


# Order states that are still "open" enough to retarget, and the live jobs that
# back them. Terminal orders (delivered/cancelled/failed) can't be edited at all.
_TERMINAL_ORDER_STATUSES = (
    OrderStatus.DELIVERED,
    OrderStatus.CANCELLED,
    OrderStatus.FAILED,
)
_LIVE_JOB_STATUSES = (JobStatus.PENDING, JobStatus.ASSIGNED, JobStatus.PICKED_UP)


class OrderService:
    """Persistence operations backing the order lifecycle."""

    def __init__(self, db: AsyncSession, redis_client: redis.Redis | None = None) -> None:
        self.db = db
        # A drone's position lives in the Redis heartbeat cache between flushes, so reads
        # that report a live location overlay it on the (possibly stale) row. Paths that
        # never report a location can omit the client (the overlay then no-ops).
        self._location_cache = DroneLocationCache(redis_client) if redis_client is not None else None

    async def _overlay_cached_location(self, drone: Drone | None) -> None:
        """Overlay a drone's live cached position onto its row, for the response only.

        The drone row lags reality while the drone is in flight (heartbeats are cached in Redis and only flushed once it falls
        quiet), so any read that reports a live location refreshes it from the cache, falling back to the persisted row when
        nothing is cached. The session is never committed, so the row itself is left untouched; a no-op when no Redis client is
        wired in.
        """
        if drone is None or self._location_cache is None:
            return
        cached = await self._location_cache.get(drone.id)
        if cached is not None:
            drone.lat, drone.lng = cached

    async def _post_create(self, job_id: UUID) -> None:
        """Background task to run after creating a job, which attempts to assign a drone."""
        # Runs after the response is sent. Any exceptions raised here are logged but
        # not propagated to the caller.
        from app.modules.drones.service import DroneService  # avoid circular import

        # Create a new session for this background task, since the request-scoped one is closed.
        async with SessionLocal() as db:
            drone_service = DroneService(db)
            try:
                await drone_service.assign_drone_to_job(job_id)
            except Exception as e:
                logger.error("Failed to assign drone to job %r: %s", str(job_id), str(e), exc_info=True)

    async def create_order(
        self,
        *,
        user_id: UUID,
        pickup_lat: float,
        pickup_lng: float,
        dropoff_lat: float,
        dropoff_lng: float,
        background_tasks: BackgroundTasks,
    ) -> Order:
        """Submit a new order owned by ``user_id``.

        The order starts PENDING (via the model default), waiting for a drone to pick it up.
        """
        order = Order(
            user_id=user_id,
            pickup_lat=pickup_lat,
            pickup_lng=pickup_lng,
            dropoff_lat=dropoff_lat,
            dropoff_lng=dropoff_lng,
            status_logs=[
                {
                    "status": OrderStatus.PENDING.value,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            ],
        )
        self.db.add(order)
        # Flush so the DB-generated order.id is populated before we reference it
        # as the job's foreign key.
        await self.db.flush()
        job = Job(
            order_id=order.id,
            pickup_lat=pickup_lat,
            pickup_lng=pickup_lng,
            dropoff_lat=dropoff_lat,
            dropoff_lng=dropoff_lng,
            status_logs=[
                {
                    "status": JobStatus.PENDING.value,
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            ],
        )
        self.db.add(job)
        await self.db.commit()
        await self.db.refresh(order)

        background_tasks.add_task(self._post_create, job.id)

        return order

    async def _get_visible_order(self, order_id: UUID, *, requester_id: UUID, is_admin: bool, lock: bool = False) -> Order:
        """Load an order the caller is allowed to see.

        End users only ever see their own orders; admins see any. A missing order and one owned by someone else are both
        reported as :class:`OrderNotFoundError`, so the endpoint never reveals whether an id belongs to another user. ``lock``
        selects the row ``FOR UPDATE`` for callers that go on to mutate it (e.g. withdrawal).
        """
        stmt = select(Order).where(Order.id == order_id)
        if lock:
            stmt = stmt.with_for_update()
        order = (await self.db.execute(stmt)).scalar_one_or_none()
        if order is None or (not is_admin and order.user_id != requester_id):
            raise OrderNotFoundError(f"Order {order_id} not found")
        return order

    async def _active_drone_for_order(self, order_id: UUID) -> Drone | None:
        """Return the drone currently working ``order_id`` (assigned or carrying), if any."""
        stmt = (
            select(Drone)
            .join(Job, Job.drone_id == Drone.id)
            .where(
                Job.order_id == order_id,
                Job.status.in_((JobStatus.ASSIGNED, JobStatus.PICKED_UP)),
            )
            .order_by(Job.created_at.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    def _estimate_eta_seconds(self, order: Order, drone: Drone | None) -> float | None:
        """Estimate seconds-to-delivery from the drone's live position.

        Uses the remaining great-circle distance over an assumed cruising speed. While the drone is still en route to pickup
        (order ``PENDING``) the estimate covers the whole pickup→dropoff leg too; once the goods are aboard (``PICKED_UP``)
        only the remaining dropoff leg is counted. Returns ``None`` when nothing is in flight or the drone hasn't reported a
        position.
        """
        speed = settings.DRONE_SPEED_KMPH
        if drone is None or drone.lat is None or drone.lng is None or speed <= 0:
            return None
        if order.status == OrderStatus.PICKED_UP:
            # Goods are aboard: only the remaining dropoff leg is left.
            remaining_km = haversine_km(drone.lat, drone.lng, order.dropoff_lat, order.dropoff_lng)
        elif order.status == OrderStatus.PENDING:
            # Still en route to pickup: fly to the pickup, then on to the dropoff.
            to_pickup = haversine_km(drone.lat, drone.lng, order.pickup_lat, order.pickup_lng)
            pickup_to_dropoff = haversine_km(order.pickup_lat, order.pickup_lng, order.dropoff_lat, order.dropoff_lng)
            remaining_km = to_pickup + pickup_to_dropoff
        else:
            return None
        return remaining_km / speed * 3600

    async def get_order(
        self, order_id: UUID, *, requester_id: UUID, is_admin: bool = False
    ) -> tuple[Order, Drone | None, float | None]:
        """Return an order plus its live location and ETA, enforcing ownership.

        Raises :class:`OrderNotFoundError` if the order doesn't exist or isn't the caller's (for non-admins).

        The drone's live heartbeat position is overlaid on its row so the reported location and ETA reflect where the drone is
        *now*, not what it last flushed to the database.
        """
        order = await self._get_visible_order(order_id, requester_id=requester_id, is_admin=is_admin)
        drone = await self._active_drone_for_order(order.id)
        await self._overlay_cached_location(drone)
        return order, drone, self._estimate_eta_seconds(order, drone)

    async def iter_order_tracking(
        self, order_id: UUID, *, requester_id: UUID, is_admin: bool = False
    ) -> AsyncIterator[tuple[Order, Drone | None, float | None]]:
        """Yield a live ``(order, drone, eta_seconds)`` snapshot on a fixed interval.

        Drives the order-tracking stream until the order reaches a terminal state (or the ``ORDER_TRACK_MAX_SECONDS`` lifetime
        cap), then stops. The drone's position is read live from the Redis heartbeat cache and overlaid on the drone row
        (falling back to its last persisted position), so each snapshot — and the ETA derived from it — reflects where the
        drone is *now* rather than what the database last recorded.

        Unlike the other methods this deliberately does **not** use the request-scoped session (``self.db``): a tracking stream
        outlives the request that started it, so each tick opens its own short-lived session (as the background tasks do)
        instead of pinning a pooled database connection open for the whole stream. It likewise owns the Redis client it reads
        positions through and closes it when the stream ends.
        """
        interval = settings.ORDER_TRACK_INTERVAL_SECONDS
        deadline = time.monotonic() + settings.ORDER_TRACK_MAX_SECONDS
        client = redis.Redis(connection_pool=redis_pool)
        try:
            while True:
                async with SessionLocal() as db:
                    service = OrderService(db, client)
                    try:
                        order = await service._get_visible_order(order_id, requester_id=requester_id, is_admin=is_admin)
                    except OrderNotFoundError:
                        return  # order vanished (or access revoked) — end the stream
                    drone = await service._active_drone_for_order(order.id)
                    await service._overlay_cached_location(drone)
                    eta_seconds = service._estimate_eta_seconds(order, drone)
                    terminal = order.status in _TERMINAL_ORDER_STATUSES
                yield order, drone, eta_seconds
                if terminal:
                    return
                # Bound the stream so an order that never reaches a terminal state can't
                # hold the connection open forever; clients may reconnect to keep following.
                if time.monotonic() >= deadline:
                    return
                await asyncio.sleep(interval)
        finally:
            await client.aclose()

    async def list_orders(
        self,
        *,
        requester_id: UUID,
        is_admin: bool = False,
        status: OrderStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[Order]:
        """List orders newest-first, scoped to the caller unless they're an admin.

        Results are bounded by ``limit``/``offset`` so the endpoint can't be made to materialise an unbounded result set, and
        may be narrowed to a single ``status``.
        """
        query = select(Order).order_by(Order.created_at.desc())
        if not is_admin:
            query = query.where(Order.user_id == requester_id)
        if status is not None:
            query = query.where(Order.status == status)
        query = query.limit(limit).offset(offset)
        return (await self.db.execute(query)).scalars().all()

    async def withdraw_order(self, order_id: UUID, *, requester_id: UUID, is_admin: bool = False) -> Order:
        """Withdraw an order that hasn't been picked up yet.

        Allowed only while the order is ``PENDING`` (a drone may be en route, but the goods haven't been collected); once
        ``PICKED_UP`` it raises :class:`OrderNotCancellableError`. Cancelling also cancels the backing job(s) and frees any
        drone that was dispatched to the pickup back to ``AVAILABLE``.
        """
        order = await self._get_visible_order(order_id, requester_id=requester_id, is_admin=is_admin, lock=True)
        if order.status != OrderStatus.PENDING:
            raise OrderNotCancellableError(f"Order {order_id} is {order.status.value} and can no longer be withdrawn")
        order.status = OrderStatus.CANCELLED
        order.status_logs.append(_log_entry(OrderStatus.CANCELLED))

        jobs = (
            (
                await self.db.execute(
                    select(Job)
                    .where(
                        Job.order_id == order_id,
                        Job.status.in_((JobStatus.PENDING, JobStatus.ASSIGNED)),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for job in jobs:
            if job.drone_id is not None:
                # A drone was already dispatched to collect the goods; recall it.
                await self.db.execute(
                    update(Drone)
                    .where(
                        Drone.id == job.drone_id,
                        Drone.status == DroneStatus.EN_ROUTE_TO_PICKUP,
                    )
                    .values(status=DroneStatus.AVAILABLE, available_at=datetime.now(UTC))
                )
            job.status = JobStatus.CANCELLED
            job.status_logs.append(
                {
                    "status": JobStatus.CANCELLED.value,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "reason": "Order withdrawn by owner",
                }
            )
        await self.db.commit()
        await self.db.refresh(order)
        return order

    async def update_order(
        self,
        order_id: UUID,
        *,
        requester_id: UUID,
        is_admin: bool = False,
        pickup_lat: float | None = None,
        pickup_lng: float | None = None,
        dropoff_lat: float | None = None,
        dropoff_lng: float | None = None,
    ) -> Order:
        """Retarget an order's origin and/or destination, keeping its job(s) in sync.

        Used by admins to correct an order in flight. The order's backing job is the
        single source of truth the assigned drone serves, so the new coordinates are
        written to both the order and its live job(s); a drone already en route simply
        re-reads the job and heads to the updated location.

        State rules:

        * **Terminal** orders (``DELIVERED``/``CANCELLED``/``FAILED``) can't be edited
          (:class:`OrderNotEditableError`).
        * The **origin** can only move while the order is still ``PENDING`` — once the
          goods have been collected (``PICKED_UP``) or handed off (``PAUSED``) the pickup
          coordinate no longer reflects where the goods are, so changing it is rejected.
        * The **destination** can be changed any time the order is non-terminal.

        Each ``lat`` is always supplied together with its ``lng`` (the router unpacks a
        validated ``GeoPoint``), so it's enough to test the latitude for "was supplied".
        """
        order = await self._get_visible_order(order_id, requester_id=requester_id, is_admin=is_admin, lock=True)
        if order.status in _TERMINAL_ORDER_STATUSES:
            raise OrderNotEditableError(f"Order {order_id} is {order.status.value} and can no longer be edited")
        changing_origin = pickup_lat is not None
        changing_destination = dropoff_lat is not None
        if changing_origin and order.status != OrderStatus.PENDING:
            raise OrderNotEditableError("An order's origin can only be changed before the goods are picked up")

        if changing_origin:
            order.pickup_lat, order.pickup_lng = pickup_lat, pickup_lng  # type: ignore[assignment]
        if changing_destination:
            order.dropoff_lat, order.dropoff_lng = dropoff_lat, dropoff_lng  # type: ignore[assignment]
        order.status_logs.append(_log_entry(order.status, reason="Origin/destination updated by admin"))

        # Keep the live backing job(s) aligned with the order so the assigned drone
        # serves the new coordinates. The origin is only ever touched while PENDING.
        jobs = (
            (
                await self.db.execute(
                    select(Job).where(Job.order_id == order_id, Job.status.in_(_LIVE_JOB_STATUSES)).with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for job in jobs:
            if changing_origin:
                job.pickup_lat, job.pickup_lng = pickup_lat, pickup_lng  # type: ignore[assignment]
            if changing_destination:
                job.dropoff_lat, job.dropoff_lng = dropoff_lat, dropoff_lng  # type: ignore[assignment]
            job.status_logs.append(
                {
                    "status": job.status.value,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "reason": "Order origin/destination updated by admin",
                }
            )

        await self.db.commit()
        await self.db.refresh(order)
        return order


async def get_order_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    redis_client: Annotated[redis.Redis, Depends(get_redis)],
) -> OrderService:
    """FastAPI dependency providing a request-scoped :class:`OrderService`."""
    return OrderService(db, redis_client)
