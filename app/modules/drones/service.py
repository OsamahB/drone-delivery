from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import Depends
from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute
from tenacity import AsyncRetrying, RetryCallState, RetryError, retry_if_result, stop_after_delay, wait_fixed

from app.core.config import get_settings
from app.core.database import get_db
from app.core.logging import get_logger
from app.modules.drones.models import Drone, DroneStatus
from app.modules.jobs.models import Job, JobStatus
from app.modules.orders.models import Order, OrderStatus

logger = get_logger(__name__)
settings = get_settings()

# Mean radius of the Earth in kilometres, used for great-circle distances.
EARTH_RADIUS_KM = 6371.0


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

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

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
                settings.ASSIGN_WAIT_POLL_SECONDS,
            )

        retrying = AsyncRetrying(
            retry=retry_if_result(lambda drone: drone is None),
            wait=wait_fixed(settings.ASSIGN_WAIT_POLL_SECONDS),
            stop=stop_after_delay(settings.ASSIGN_WAIT_TIMEOUT_SECONDS),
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
                        "timestamp": datetime.now(timezone.utc).isoformat(),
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
                        "timestamp": datetime.now(timezone.utc).isoformat(),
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
        """Assign a drone to a delivery job, updating its status to EN_ROUTE_TO_PICKUP."""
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
                settings.ASSIGN_WAIT_TIMEOUT_SECONDS,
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
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                ],
            )
        )
        await self.db.execute(
            update(Order)
            .where(Order.id == order_id)
            .values(
                status=OrderStatus.PICKED_UP,
                status_logs=Order.status_logs
                + [
                    {
                        "status": OrderStatus.PICKED_UP.value,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                ],
            )
        )
        await self.db.commit()
        await self._send_drone_command(
            nearest_drone.id,
            origin=origin,
            destination=destination,
        )


async def get_drone_service(db: Annotated[AsyncSession, Depends(get_db)]) -> DroneService:
    """FastAPI dependency providing a request-scoped :class:`DroneService`."""
    return DroneService(db)
