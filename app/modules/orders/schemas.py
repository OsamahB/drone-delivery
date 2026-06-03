from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field

from app.modules.orders.models import Order, OrderStatus


class GeoPoint(BaseModel):
    """A WGS-84 latitude/longitude coordinate."""

    lat: float = Field(ge=-90, le=90, examples=[24.7136], description="Latitude in degrees.")
    lng: float = Field(ge=-180, le=180, examples=[46.6753], description="Longitude in degrees.")


class OrderCreate(BaseModel):
    """Fields an end user supplies to submit a new delivery order."""

    origin: GeoPoint = Field(description="Where the goods are picked up.")
    destination: GeoPoint = Field(description="Where the goods are delivered to.")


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
