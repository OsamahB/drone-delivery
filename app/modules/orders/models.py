from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import DateTime
from sqlalchemy import Enum as SqlEnum
from sqlalchemy import ForeignKey, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class OrderStatus(StrEnum):
    PENDING = "PENDING"  # waiting for pickup
    PICKED_UP = "PICKED_UP"  # drone has picked up the order, en route to dropoff
    DELIVERED = "DELIVERED"  # order has been delivered
    CANCELLED = "CANCELLED"  # order was cancelled before pickup
    PAUSED = "PAUSED"  # order is paused (e.g. due to drone malfunction), waiting for resolution
    FAILED = "FAILED"  # something went wrong during delivery (e.g. drone malfunction) and couldn't be resolved


class Order(Base):
    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=func.gen_random_uuid())
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    pickup_lat: Mapped[float] = mapped_column(nullable=False)
    pickup_lng: Mapped[float] = mapped_column(nullable=False)
    dropoff_lat: Mapped[float] = mapped_column(nullable=False)
    dropoff_lng: Mapped[float] = mapped_column(nullable=False)
    status: Mapped[OrderStatus] = mapped_column(
        SqlEnum(OrderStatus, name="order_statuses", create_type=True),
        server_default=OrderStatus.PENDING.value,
        nullable=False,
    )
    status_logs: Mapped[list[dict]] = mapped_column(
        MutableList.as_mutable(JSONB),
        nullable=False,
        server_default="[]",
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )
