from datetime import datetime, timezone
from typing import Annotated
from uuid import UUID

from fastapi import BackgroundTasks, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import SessionLocal, get_db
from app.core.logging import get_logger
from app.modules.jobs.models import Job, JobStatus
from app.modules.orders.models import Order, OrderStatus

logger = get_logger(__name__)


class OrderService:
    """Persistence operations backing the order lifecycle."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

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
                    "timestamp": datetime.now(timezone.utc).isoformat(),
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
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            ],
        )
        self.db.add(job)
        await self.db.commit()
        await self.db.refresh(order)

        background_tasks.add_task(self._post_create, job.id)

        return order


async def get_order_service(db: Annotated[AsyncSession, Depends(get_db)]) -> OrderService:
    """FastAPI dependency providing a request-scoped :class:`OrderService`."""
    return OrderService(db)
