from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import DateTime
from sqlalchemy import Enum as SqlEnum
from sqlalchemy import ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class DroneStatus(StrEnum):
    AVAILABLE = "AVAILABLE"  # idle at center, ready for any order
    EN_ROUTE_TO_PICKUP = "EN_ROUTE_TO_PICKUP"  # accepted an order, heading to grab it
    DELIVERING = "DELIVERING"  # carrying an order to the customer
    RETURNING = "RETURNING"  # delivered, flying back to center
    MAINTENANCE = "MAINTENANCE"  # broken, needs fixing
    OUT_OF_SERVICE = "OUT_OF_SERVICE"  # decommissioned / unavailable


class Drone(Base):
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    serial_number: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    status: Mapped[DroneStatus] = mapped_column(
        SqlEnum(DroneStatus, name="drone_statuses", create_type=True),
        server_default=DroneStatus.AVAILABLE.value,
        nullable=False,
    )
    lat: Mapped[float | None] = mapped_column(nullable=True)
    lng: Mapped[float | None] = mapped_column(nullable=True)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
