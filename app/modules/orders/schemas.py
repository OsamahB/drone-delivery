from datetime import UTC, datetime
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from app.modules.orders.models import Order, OrderStatus


class GeoPoint(BaseModel):
    """A WGS-84 latitude/longitude coordinate."""

    lat: float = Field(ge=-90, le=90, examples=[24.7136], description="Latitude in degrees.")
    lng: float = Field(ge=-180, le=180, examples=[46.6753], description="Longitude in degrees.")


class OrderCreate(BaseModel):
    """Fields an end user supplies to submit a new delivery order."""

    origin: GeoPoint = Field(description="Where the goods are picked up.")
    destination: GeoPoint = Field(description="Where the goods are delivered to.")


class OrderUpdate(BaseModel):
    """Fields an admin may change on an order: its origin and/or destination.

    Both are optional for a partial (PATCH) update, but at least one must be given.
    """

    origin: GeoPoint | None = Field(default=None, description="New pickup location.")
    destination: GeoPoint | None = Field(default=None, description="New delivery location.")

    @model_validator(mode="after")
    def _require_at_least_one(self) -> "OrderUpdate":
        """Reject an empty body — a PATCH must carry an actual change."""
        if self.origin is None and self.destination is None:
            raise ValueError("at least one of origin or destination must be provided")
        return self


class OrderRead(BaseModel):
    """A submitted order as returned by the API."""

    id: UUID
    origin: GeoPoint
    destination: GeoPoint
    status: OrderStatus
    created_at: datetime

    @classmethod
    def from_model(cls, order: Order) -> "OrderRead":
        """Project the flat ORM row onto the nested origin/destination shape."""
        return cls(
            id=order.id,
            origin=GeoPoint(lat=order.pickup_lat, lng=order.pickup_lng),
            destination=GeoPoint(lat=order.dropoff_lat, lng=order.dropoff_lng),
            status=order.status,
            created_at=order.created_at,
        )


class OrderTrackingEvent(BaseModel):
    """One tick of an order-tracking stream: where the assigned drone is right now.

    Emitted repeatedly over a Server-Sent Events stream while the order is in flight, so a client can follow the drone live
    without re-requesting the order.
    """

    order_id: UUID
    order_status: OrderStatus
    current_location: GeoPoint | None = Field(
        default=None,
        description="Live position of the drone working this order, if one is assigned.",
    )
    eta_seconds: float | None = Field(
        default=None,
        description="Estimated seconds until delivery, or null if not in flight.",
    )
    timestamp: datetime = Field(description="When this snapshot was produced (UTC).")

    @classmethod
    def from_models(
        cls,
        order: Order,
        *,
        current_location: GeoPoint | None = None,
        eta_seconds: float | None = None,
    ) -> "OrderTrackingEvent":
        """Build a tracking event from an order plus its freshly-resolved location/ETA."""
        return cls(
            order_id=order.id,
            order_status=order.status,
            current_location=current_location,
            eta_seconds=eta_seconds,
            timestamp=datetime.now(UTC),
        )


class OrderDetail(OrderRead):
    """A single order with live progress, location and ETA for its owner."""

    status_logs: list[dict[str, str]] = Field(description="Ordered history of status transitions (progress trail).")
    current_location: GeoPoint | None = Field(
        default=None,
        description="Live position of the drone working this order, if one is assigned.",
    )
    eta_seconds: float | None = Field(
        default=None,
        description="Estimated seconds until delivery, or null if not in flight.",
    )

    @classmethod
    def from_model(
        cls,
        order: Order,
        *,
        current_location: GeoPoint | None = None,
        eta_seconds: float | None = None,
    ) -> "OrderDetail":
        """Build the detailed view, layering progress/location/ETA onto the base order."""
        return cls(
            id=order.id,
            origin=GeoPoint(lat=order.pickup_lat, lng=order.pickup_lng),
            destination=GeoPoint(lat=order.dropoff_lat, lng=order.dropoff_lng),
            status=order.status,
            created_at=order.created_at,
            status_logs=order.status_logs,
            current_location=current_location,
            eta_seconds=eta_seconds,
        )
