from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from app.modules.drones.models import Drone, DroneStatus
from app.modules.jobs.models import Job, JobStatus
from app.modules.orders.models import Order, OrderStatus
from app.modules.orders.schemas import GeoPoint


class AssignedOrderAction(StrEnum):
    """A state a drone can move its assigned order to.

    ``PICKED_UP`` grabs the goods from the pickup location; ``DELIVERED`` and ``FAILED`` are the terminal outcomes that
    complete the order.
    """

    PICKED_UP = "PICKED_UP"
    DELIVERED = "DELIVERED"
    FAILED = "FAILED"


class AdminDroneStatus(StrEnum):
    """The states an admin may move a drone to: broken or back in service."""

    MAINTENANCE = "MAINTENANCE"  # broken — triggers the goods handoff
    AVAILABLE = "AVAILABLE"  # fixed — returned to service


class DroneUpdate(BaseModel):
    """Body for an admin editing a drone.

    Either field may be sent on its own or together: ``status`` marks the drone broken
    (``MAINTENANCE``) or fixed (``AVAILABLE``), and ``serial_number`` renames it. At
    least one must be provided.
    """

    status: AdminDroneStatus | None = Field(default=None, description="The state to move the drone to.")
    serial_number: str | None = Field(default=None, min_length=1, max_length=128, description="A new serial number.")

    @model_validator(mode="after")
    def _require_at_least_one(self) -> "DroneUpdate":
        if self.status is None and self.serial_number is None:
            raise ValueError("at least one of status or serial_number must be provided")
        return self


class HeartbeatRequest(GeoPoint):
    """A drone's location update sent as a heartbeat (a WGS-84 lat/lng)."""


class AssignedOrderUpdate(BaseModel):
    """Body for advancing the drone's assigned order to a new state."""

    status: AssignedOrderAction = Field(description="The state to move the assigned order to.")


class AssignedOrderRead(BaseModel):
    """The order/job a drone is currently working, as returned by the API."""

    order_id: UUID
    job_id: UUID
    order_status: OrderStatus
    job_status: JobStatus
    origin: GeoPoint = Field(description="Current pickup location (origin, or a handoff location).")
    destination: GeoPoint
    created_at: datetime = Field(description="When the order was submitted.")

    @classmethod
    def from_models(cls, job: Job, order: Order) -> "AssignedOrderRead":
        """Project the job + order rows onto the nested response shape."""
        return cls(
            order_id=order.id,
            job_id=job.id,
            order_status=order.status,
            job_status=job.status,
            origin=GeoPoint(lat=job.pickup_lat, lng=job.pickup_lng),
            destination=GeoPoint(lat=job.dropoff_lat, lng=job.dropoff_lng),
            created_at=order.created_at,
        )


class DroneSnapshot(BaseModel):
    """A drone's status heartbeat: where it is, what it's doing, and its current order."""

    id: UUID
    serial_number: str
    status: DroneStatus
    location: GeoPoint | None = Field(description="Last reported position, if any.")
    available_at: datetime
    assigned_order: AssignedOrderRead | None = Field(
        default=None, description="The order in flight, if the drone is working one."
    )

    @classmethod
    def from_models(cls, drone: Drone, job: Job | None = None, order: Order | None = None) -> "DroneSnapshot":
        """Build a snapshot, attaching the assigned order only when both rows are present."""
        location = None
        if drone.lat is not None and drone.lng is not None:
            location = GeoPoint(lat=drone.lat, lng=drone.lng)
        assigned = AssignedOrderRead.from_models(job, order) if job is not None and order is not None else None
        return cls(
            id=drone.id,
            serial_number=drone.serial_number,
            status=drone.status,
            location=location,
            available_at=drone.available_at,
            assigned_order=assigned,
        )


class DroneRead(BaseModel):
    """A drone as returned in the admin fleet listing."""

    id: UUID
    serial_number: str
    status: DroneStatus
    location: GeoPoint | None = Field(description="Last reported position, if any.")
    available_at: datetime
    created_at: datetime

    @classmethod
    def from_model(cls, drone: Drone) -> "DroneRead":
        """Project a drone row onto the admin listing shape."""
        location = None
        if drone.lat is not None and drone.lng is not None:
            location = GeoPoint(lat=drone.lat, lng=drone.lng)
        return cls(
            id=drone.id,
            serial_number=drone.serial_number,
            status=drone.status,
            location=location,
            available_at=drone.available_at,
            created_at=drone.created_at,
        )
