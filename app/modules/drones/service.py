from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import redis.asyncio as redis
from fastapi import BackgroundTasks, Depends
from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from tenacity import AsyncRetrying, RetryCallState, RetryError, retry_if_result, stop_after_delay, wait_fixed

from app.core.config import get_settings
from app.core.database import SessionLocal, get_db
from app.core.geo import EARTH_RADIUS_KM
from app.core.logging import get_logger
from app.core.redis import get_redis
from app.modules.drones.location_cache import DroneLocationCache
from app.modules.drones.models import Drone, DroneStatus
from app.modules.jobs.models import Job, JobStatus
from app.modules.orders.models import Order, OrderStatus

logger = get_logger(__name__)
settings = get_settings()

# How long to keep waiting for a drone to free up before giving up on a job, and
# how often to re-check availability while waiting. Snapshotted from settings at
# import time so they can be referenced (and patched in tests) at module scope.
ASSIGN_WAIT_TIMEOUT_SECONDS = settings.ASSIGN_WAIT_TIMEOUT_SECONDS
ASSIGN_WAIT_POLL_SECONDS = settings.ASSIGN_WAIT_POLL_SECONDS


class DroneError(Exception):
    """Base class for drone-action domain errors.

    Kept transport-agnostic (no HTTP status); the router maps each subclass to a response code, mirroring the centers module's
    error style.
    """


class DroneNotFoundError(DroneError):
    """No :class:`Drone` row is registered for the calling drone-user."""


class NoAssignedOrderError(DroneError):
    """The drone has no in-flight order for the requested action."""


class DroneAlreadyExistsError(DroneError):
    """Renaming a drone to a ``serial_number`` that's already taken."""


class DroneNotFixableError(DroneError):
    """Asked to mark a drone fixed that isn't currently in maintenance."""


def _log_entry(state: str, **extra: str) -> dict[str, str]:
    """Build a status-log entry stamped with the current UTC time."""
    entry: dict[str, str] = {"status": state, "timestamp": datetime.now(UTC).isoformat()}
    entry.update(extra)
    return entry


def _haversine_km(
    lat: float,
    lng: float,
    lat_col: InstrumentedAttribute[float | None],
    lng_col: InstrumentedAttribute[float | None],
) -> ColumnElement[float]:
    """Build a SQL expression for the great-circle distance, in kilometres, between the fixed point ``(lat, lng)`` and a row's
    ``(lat_col, lng_col)`` coordinates."""
    origin_lat = func.radians(lat)
    row_lat = func.radians(lat_col)
    d_lat = func.radians(lat_col - lat)
    d_lng = func.radians(lng_col - lng)
    a = func.power(func.sin(d_lat / 2), 2) + func.cos(origin_lat) * func.cos(row_lat) * func.power(func.sin(d_lng / 2), 2)
    return 2 * EARTH_RADIUS_KM * func.asin(func.sqrt(a))


class DroneService:
    """Persistence operations backing the drone lifecycle."""

    def __init__(self, db: AsyncSession, redis_client: redis.Redis | None = None) -> None:
        self.db = db
        # Only the heartbeat path needs Redis; background/internal constructions that
        self._location_cache = DroneLocationCache(redis_client) if redis_client is not None else None

    async def _persist_cached_location(self, drone: Drone) -> None:
        """Refresh a drone's row position from the heartbeat cache before it's committed."""
        if self._location_cache is None:
            return
        cached = await self._location_cache.get(drone.id)
        if cached is not None:
            drone.lat, drone.lng = cached

    async def _get_nearest_available_drone(self, lat: float, lng: float) -> Drone | None:
        """Find the nearest available drone to the given location, if any.

        Only idle (``AVAILABLE``) drones that have reported a position are considered. Candidates are ranked by great-circle
        distance to ``(lat, lng)``; ties are broken in favour of the longest-idle drone (the earliest ``available_at``).

        The chosen row is locked ``FOR UPDATE``, and rows already locked by a concurrent assignment are skipped, so two
        simultaneous assignments can't both grab the same drone.
        """
        distance = _haversine_km(lat, lng, Drone.lat, Drone.lng)
        result = await self.db.execute(
            select(Drone)
            .where(
                Drone.status == DroneStatus.AVAILABLE,
                Drone.lat.is_not(None),
                Drone.lng.is_not(None),
            )
            .order_by(distance.asc(), Drone.available_at.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        return result.scalar_one_or_none()

    async def _poll_for_available_drone(self, lat: float, lng: float) -> Drone | None:
        """One availability check, used as the retried unit by tenacity.

        Returns the locked drone if one is available, else rolls back so we don't hold an idle transaction open between retries
        and returns ``None``.
        """
        drone = await self._get_nearest_available_drone(lat, lng)
        if drone is None:
            await self.db.rollback()
        return drone

    async def _wait_for_available_drone(self, lat: float, lng: float) -> Drone | None:
        """Wait for the nearest available drone, retrying up to the assignment timeout.

        Re-checks availability every ``ASSIGN_WAIT_POLL_SECONDS`` for up to ``ASSIGN_WAIT_TIMEOUT_SECONDS``. Returns the chosen
        drone (locked ``FOR UPDATE`` in the current transaction, ready for the caller to assign), or ``None`` if no drone freed
        up in time.
        """

        def _log_before_sleep(retry_state: RetryCallState) -> None:
            logger.info(
                "No drone available at (%s, %s); retry %d in %ss",
                lat,
                lng,
                retry_state.attempt_number,
                ASSIGN_WAIT_POLL_SECONDS,
            )

        retrying = AsyncRetrying(
            retry=retry_if_result(lambda drone: drone is None),
            wait=wait_fixed(ASSIGN_WAIT_POLL_SECONDS),
            stop=stop_after_delay(ASSIGN_WAIT_TIMEOUT_SECONDS),
            before_sleep=_log_before_sleep,
        )
        try:
            return await retrying(self._poll_for_available_drone, lat, lng)
        except RetryError:
            # Timed out: the last attempt still returned no drone.
            return None

    async def _fail_job(self, job_id: UUID, order_id: UUID) -> None:
        """Mark a job and its order FAILED when no drone could be assigned."""
        await self.db.execute(
            update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.PENDING)
            .values(
                status=JobStatus.FAILED,
                status_logs=Job.status_logs
                + [
                    {
                        "status": JobStatus.FAILED.value,
                        "timestamp": datetime.now(UTC).isoformat(),
                        "reason": "No available drone",
                    }
                ],
            )
        )
        await self.db.execute(
            update(Order)
            .where(Order.id == order_id)
            .values(
                status=OrderStatus.FAILED,
                status_logs=Order.status_logs
                + [
                    {
                        "status": OrderStatus.FAILED.value,
                        "timestamp": datetime.now(UTC).isoformat(),
                        "reason": "No available drone",
                    }
                ],
            )
        )
        await self.db.commit()

    async def _send_drone_command(self, drone_id: UUID, origin: tuple[float, float], destination: tuple[float, float]) -> None:
        """Send a command to the drone's control system.

        In a real implementation, this would interface with the drone fleet's control software (e.g. via an API call or message
        queue). Here it's just a placeholder.
        """
        pass

    async def assign_drone_to_job(self, job_id: UUID) -> None:
        """Assign the nearest available drone to a delivery job.

        This is the sole assignment path: on order creation (and on a handoff re-open)
        the job is pushed to the closest available drone. The chosen drone moves to
        ``EN_ROUTE_TO_PICKUP`` and the job to ``ASSIGNED``; the drone then just checks
        its assigned job and serves it (grab → complete). The **order stays ``PENDING``**:
        it only becomes ``PICKED_UP`` once the drone actually grabs the goods (see the
        drone "grab" endpoint), so a not-yet-collected order can still be withdrawn by
        its owner.
        """
        job = await self.db.get(Job, job_id)
        if job is None:
            raise ValueError(f"Job {job_id} not found")
        if job.status != JobStatus.PENDING:
            # Already assigned (e.g. a duplicate background task); nothing to do.
            logger.info("Job %r is %s, skipping assignment", str(job_id), job.status)
            return
        order_id = job.order_id
        origin = (job.pickup_lat, job.pickup_lng)
        destination = (job.dropoff_lat, job.dropoff_lng)

        # TODO: add the waiting jobs to a queue to serve them in order, instead of all polling for available drones.
        nearest_drone = await self._wait_for_available_drone(*origin)
        if nearest_drone is None:
            logger.warning(
                "No drone became available for job %r within %ss; failing job and order",
                str(job_id),
                ASSIGN_WAIT_TIMEOUT_SECONDS,
            )
            await self._fail_job(job_id, order_id)
            return
        await self.db.execute(update(Drone).where(Drone.id == nearest_drone.id).values(status=DroneStatus.EN_ROUTE_TO_PICKUP))
        await self.db.execute(
            update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.PENDING)
            .values(
                drone_id=nearest_drone.id,
                status=JobStatus.ASSIGNED,
                status_logs=Job.status_logs
                + [
                    {
                        "status": JobStatus.ASSIGNED.value,
                        "timestamp": datetime.now(UTC).isoformat(),
                    }
                ],
            )
        )
        # The order is intentionally left PENDING here: it advances to PICKED_UP only
        # when the drone confirms it has grabbed the goods, not at assignment time.
        await self.db.commit()
        await self._send_drone_command(
            nearest_drone.id,
            origin=origin,
            destination=destination,
        )

    async def _get_drone_for_user(self, user_id: UUID, *, lock: bool = False) -> Drone:
        """Return the :class:`Drone` backing the calling drone-user.

        Raises :class:`DroneNotFoundError` if the user has no drone. When ``lock`` is set the row is selected ``FOR UPDATE`` so
        a mutating action serialises against other actions on the same drone.
        """
        stmt = select(Drone).where(Drone.user_id == user_id)
        if lock:
            stmt = stmt.with_for_update()
        drone = (await self.db.execute(stmt)).scalar_one_or_none()
        if drone is None:
            raise DroneNotFoundError(f"No drone is registered for user {user_id}")
        return drone

    async def _get_drone_by_id(self, drone_id: UUID, *, lock: bool = False) -> Drone:
        """Return a :class:`Drone` by its id (used by admin actions).

        Raises :class:`DroneNotFoundError` if no such drone exists. ``lock`` selects the row ``FOR UPDATE`` for callers that go
        on to mutate it.
        """
        stmt = select(Drone).where(Drone.id == drone_id)
        if lock:
            stmt = stmt.with_for_update()
        drone = (await self.db.execute(stmt)).scalar_one_or_none()
        if drone is None:
            raise DroneNotFoundError(f"No drone with id {drone_id}")
        return drone

    async def list_drones(
        self,
        *,
        status: DroneStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Sequence[Drone]:
        """List drones (admin view), newest first, optionally filtered by status.

        Bounded by ``limit``/``offset`` so the endpoint can't materialise an unbounded result set.
        """
        query = select(Drone).order_by(Drone.created_at.desc())
        if status is not None:
            query = query.where(Drone.status == status)
        query = query.limit(limit).offset(offset)
        return (await self.db.execute(query)).scalars().all()

    async def _get_active_job(self, drone_id: UUID, statuses: Sequence[JobStatus], *, lock: bool = False) -> Job | None:
        """Return the drone's single in-flight job in one of ``statuses`` (or ``None``)."""
        stmt = select(Job).where(Job.drone_id == drone_id, Job.status.in_(statuses)).order_by(Job.created_at.desc()).limit(1)
        if lock:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def _lock_order(self, order_id: UUID) -> Order:
        """Load an order ``FOR UPDATE`` so its status can be advanced atomically."""
        stmt = select(Order).where(Order.id == order_id).with_for_update()
        return (await self.db.execute(stmt)).scalar_one()

    async def get_assigned_order(self, user_id: UUID) -> tuple[Job, Order]:
        """Return the order/job the calling drone is currently working.

        Raises :class:`NoAssignedOrderError` if the drone has nothing in flight.
        """
        drone = await self._get_drone_for_user(user_id)
        job = await self._get_active_job(drone.id, (JobStatus.ASSIGNED, JobStatus.PICKED_UP))
        if job is None:
            raise NoAssignedOrderError("This drone has no assigned order")
        order = await self.db.get(Order, job.order_id)
        assert order is not None  # the job's FK guarantees the order exists
        return job, order

    async def grab_order(self, user_id: UUID) -> tuple[Job, Order]:
        """Pick up the goods for the job this drone was assigned.

        Advances the job and order to ``PICKED_UP`` and the drone to ``DELIVERING``. The job already encodes the pickup
        location, so this serves both pickup sources — the original origin and a broken drone's location (handoff) — uniformly.
        Raises :class:`NoAssignedOrderError` if the drone has no assigned job to grab.
        """
        drone = await self._get_drone_for_user(user_id, lock=True)
        job = await self._get_active_job(drone.id, (JobStatus.ASSIGNED,), lock=True)
        if job is None:
            raise NoAssignedOrderError("This drone has no assigned order to grab")
        order = await self._lock_order(job.order_id)
        job.status = JobStatus.PICKED_UP
        job.status_logs.append(_log_entry(JobStatus.PICKED_UP.value))
        order.status = OrderStatus.PICKED_UP
        order.status_logs.append(_log_entry(OrderStatus.PICKED_UP.value))
        drone.status = DroneStatus.DELIVERING
        await self.db.commit()
        return job, order

    async def complete_order(self, user_id: UUID, *, delivered: bool) -> tuple[Job, Order]:
        """Mark the in-flight order ``DELIVERED`` or ``FAILED`` and free the drone.

        On either outcome the drone returns to ``AVAILABLE`` at its current location. Raises :class:`NoAssignedOrderError` if
        the drone isn't carrying an order.
        """
        drone = await self._get_drone_for_user(user_id, lock=True)
        job = await self._get_active_job(drone.id, (JobStatus.PICKED_UP,), lock=True)
        if job is None:
            raise NoAssignedOrderError("This drone is not carrying an order to complete")
        order = await self._lock_order(job.order_id)
        job_status = JobStatus.DELIVERED if delivered else JobStatus.FAILED
        order_status = OrderStatus.DELIVERED if delivered else OrderStatus.FAILED
        job.status = job_status
        job.status_logs.append(_log_entry(job_status.value))
        order.status = order_status
        order.status_logs.append(_log_entry(order_status.value))
        drone.status = DroneStatus.AVAILABLE
        drone.available_at = datetime.now(UTC)
        # Persist the true (cached) position as the drone returns to the pool, so the
        # nearest-drone search ranks it from where it actually finished
        await self._persist_cached_location(drone)
        await self.db.commit()
        return job, order

    async def mark_broken(self, user_id: UUID, background_tasks: BackgroundTasks) -> Drone:
        """Mark the calling drone broken and hand off any goods it was carrying.

        The drone stops and moves to ``MAINTENANCE``. Handling of its in-flight job
        depends on whether the goods had been collected:

        * **Already picked up** — the current job is ``FAILED``. If the drone has a known
          position, a **brand-new** handoff job is created there (so a *different* drone
          collects the goods) and the order is ``PAUSED`` until that handoff completes; a
          fresh job (rather than re-opening the old one) keeps the broken delivery's history
          intact and survives even if this drone is later fixed (see §4). If the drone never
          reported a position, the goods can't be located for a handoff, so the order is
          ``FAILED`` for manual recovery instead of being re-dispatched to the wrong origin.
        * **Not yet picked up** — the goods are still at the origin, so the existing job
          is simply re-opened (``PENDING``, drone cleared) for another drone.

        The job that needs a drone is then re-run through the assignment engine.
        """
        drone = await self._get_drone_for_user(user_id, lock=True)
        reassign_job_id = await self._apply_break(drone)
        await self.db.commit()
        self._schedule_reassign(background_tasks, reassign_job_id)
        return drone

    async def admin_update_drone(
        self,
        drone_id: UUID,
        background_tasks: BackgroundTasks,
        *,
        serial_number: str | None = None,
        mark_broken: bool = False,
        mark_fixed: bool = False,
    ) -> Drone:
        """Admin action: rename and/or change a drone's status in one transaction.

        The optional rename and the optional status change are applied to a single
        locked row and committed together, so a clash on either — a duplicate serial
        number (:class:`DroneAlreadyExistsError`) or fixing a drone that isn't broken
        (:class:`DroneNotFixableError`) — rolls back the *whole* edit instead of
        half-applying it.

        ``mark_broken`` runs the same goods-handoff as a drone breaking itself
        (:meth:`mark_broken`). ``mark_fixed`` returns a drone from ``MAINTENANCE`` to
        service: it becomes idle and eligible for new assignments (``available_at`` is
        bumped so it sorts fairly against other idle drones). Only a drone actually in
        maintenance can be fixed, so a busy drone is never silently freed mid-flight;
        and per the handoff rule any goods it abandoned live on a *separate* job, so
        fixing never reclaims them — it only frees the drone itself.

        Raises :class:`DroneNotFoundError` if no such drone exists.
        """
        drone = await self._get_drone_by_id(drone_id, lock=True)
        # Validate the status transition before touching anything, so an invalid
        # request can't leave an accompanying rename half-applied.
        if mark_fixed and drone.status is not DroneStatus.MAINTENANCE:
            raise DroneNotFixableError(f"Drone {drone_id} is {drone.status.value}, not in maintenance")
        reassign_job_id: UUID | None = None
        try:
            if serial_number is not None:
                drone.serial_number = serial_number
            if mark_broken:
                reassign_job_id = await self._apply_break(drone)
            elif mark_fixed:
                drone.status = DroneStatus.AVAILABLE
                drone.available_at = datetime.now(UTC)
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise DroneAlreadyExistsError(f"A drone with serial number {serial_number!r} already exists") from exc
        await self.db.refresh(drone)
        self._schedule_reassign(background_tasks, reassign_job_id)
        return drone

    def _schedule_reassign(self, background_tasks: BackgroundTasks, reassign_job_id: UUID | None) -> None:
        """Queue reassignment of a re-opened handoff job, if the break produced one.

        Re-runs the assignment engine so a currently-available (and therefore different) drone is proposed for the handed-off
        goods.
        """
        if reassign_job_id is not None:
            background_tasks.add_task(self._reassign_job, reassign_job_id)

    async def _apply_break(self, drone: Drone) -> UUID | None:
        """Stop a (locked) drone and hand off any carried goods, without committing.

        Mutates the locked ``drone`` (and any active job/order) and returns the id of a
        handoff job that needs reassignment, or ``None``. The caller owns the
        transaction: it must commit and then pass the returned id to
        :meth:`_schedule_reassign`. Shared by the drone-self (:meth:`mark_broken`) and
        admin (:meth:`admin_update_drone`) paths; see :meth:`mark_broken` for the full
        behaviour. ``drone`` must already be locked ``FOR UPDATE`` by the caller.
        """
        # A handoff is dispatched to the drone's *current* position, which lives in the
        # heartbeat cache until it's flushed; refresh the row from it so a rescue job is
        # sent to where the goods actually are rather than the stale last-flushed point.
        await self._persist_cached_location(drone)
        job = await self._get_active_job(drone.id, (JobStatus.ASSIGNED, JobStatus.PICKED_UP), lock=True)

        reassign_job_id: UUID | None = None
        if job is not None:
            if job.status == JobStatus.PICKED_UP:
                # Goods are physically with the drone: the in-flight delivery is aborted.
                job.status = JobStatus.FAILED
                job.status_logs.append(
                    _log_entry(
                        JobStatus.FAILED.value,
                        reason=f"Carrier drone {drone.id} broke mid-delivery",
                    )
                )
                order = await self._lock_order(job.order_id)
                if drone.lat is not None and drone.lng is not None:
                    # Known location: put up a fresh handoff job there so a *different*
                    # drone collects the goods; pause the order until that completes.
                    order.status = OrderStatus.PAUSED
                    order.status_logs.append(
                        _log_entry(
                            OrderStatus.PAUSED.value,
                            reason=f"Carrier drone {drone.id} broke; awaiting handoff",
                        )
                    )
                    handoff = Job(
                        order_id=order.id,
                        pickup_lat=drone.lat,
                        pickup_lng=drone.lng,
                        dropoff_lat=job.dropoff_lat,
                        dropoff_lng=job.dropoff_lng,
                        status_logs=[
                            _log_entry(
                                JobStatus.PENDING.value,
                                reason=f"Handoff from broken drone {drone.id}",
                            )
                        ],
                    )
                    self.db.add(handoff)
                    await self.db.flush()  # populate handoff.id for the reassign task
                    reassign_job_id = handoff.id
                else:
                    # The goods are with the drone but it never reported a position, so a
                    # handoff can't be dispatched to collect them. Fail the order for manual
                    # recovery rather than re-dispatching to the (now-wrong) origin.
                    order.status = OrderStatus.FAILED
                    order.status_logs.append(
                        _log_entry(
                            OrderStatus.FAILED.value,
                            reason=(f"Carrier drone {drone.id} broke with no known location; " "manual recovery required"),
                        )
                    )
            else:
                # Goods never collected: re-open the same job (still at the origin).
                job.drone_id = None
                job.status = JobStatus.PENDING
                job.status_logs.append(
                    _log_entry(
                        JobStatus.PENDING.value,
                        reason=f"Re-opened for handoff from broken drone {drone.id}",
                    )
                )
                reassign_job_id = job.id

        drone.status = DroneStatus.MAINTENANCE
        return reassign_job_id

    async def update_location(self, user_id: UUID, *, lat: float, lng: float) -> tuple[Drone, Job | None, Order | None]:
        """Record a drone's position (heartbeat) and return a status snapshot.

        The position is written to the Redis location cache rather than the database: a
        heartbeat would otherwise be a row ``UPDATE`` + commit on every beat, so caching
        it spares Postgres that churn. A background sweeper later persists the last-known
        position once the drone falls quiet (see :mod:`app.modules.drones.location_cache`).
        """
        if self._location_cache is None:  # pragma: no cover - guarded by the DI wiring
            raise RuntimeError("DroneService needs a Redis client to record heartbeats")
        drone = await self._get_drone_for_user(user_id)
        await self._location_cache.record(drone.id, lat=lat, lng=lng)
        job = await self._get_active_job(drone.id, (JobStatus.ASSIGNED, JobStatus.PICKED_UP))
        order = await self.db.get(Order, job.order_id) if job is not None else None
        drone.lat = lat
        drone.lng = lng
        return drone, job, order

    async def _reassign_job(self, job_id: UUID) -> None:
        """Background task: re-run drone assignment for a re-opened handoff job."""

        async with SessionLocal() as db:
            service = DroneService(db)
            try:
                await service.assign_drone_to_job(job_id)
            except Exception as e:  # pragma: no cover - background best-effort
                logger.error("Failed to reassign handoff job %r: %s", str(job_id), str(e), exc_info=True)


async def get_drone_service(
    db: Annotated[AsyncSession, Depends(get_db)],
    redis_client: Annotated[redis.Redis, Depends(get_redis)],
) -> DroneService:
    """FastAPI dependency providing a request-scoped :class:`DroneService`."""
    return DroneService(db, redis_client)
