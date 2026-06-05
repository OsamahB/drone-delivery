from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.geo import haversine_km
from app.modules.centers.models import Center


class CenterCreate(BaseModel):
    """Fields an admin supplies to register a new center."""

    name: str = Field(min_length=1, max_length=128, examples=["Riyadh Hub"])
    lat: float = Field(ge=-90, le=90, examples=[24.7136], description="Latitude in degrees.")
    lng: float = Field(ge=-180, le=180, examples=[46.6753], description="Longitude in degrees.")
    is_active: bool = Field(default=True, description="Whether the center is in service.")


class CenterUpdate(BaseModel):
    """Fields an admin may change on a center. All optional, for partial (PATCH) updates."""

    name: str | None = Field(default=None, min_length=1, max_length=128, examples=["Riyadh Hub"])
    lat: float | None = Field(
        default=None, ge=-90, le=90, examples=[24.7136], description="Latitude in degrees."
    )
    lng: float | None = Field(
        default=None, ge=-180, le=180, examples=[46.6753], description="Longitude in degrees."
    )
    is_active: bool | None = Field(default=None, description="Whether the center is in service.")

    @model_validator(mode="after")
    def _require_at_least_one_field(self) -> "CenterUpdate":
        """Require the body to carry an actual change.

        An empty body, or one that only sets fields to ``null``, expresses nothing to update
        (the router drops explicit nulls so a not-null column is never cleared), so reject it
        as a 422 rather than accept it as a silent no-op.
        """
        if not any(getattr(self, field) is not None for field in self.model_fields_set):
            raise ValueError("at least one field must be provided")
        return self


class CenterRead(BaseModel):
    """A registered center as returned by the API."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    lat: float
    lng: float
    is_active: bool
    created_at: datetime
    updated_at: datetime


class NearestCenterRead(CenterRead):
    """The active center nearest a queried point, plus the great-circle distance to it.

    Returned by the nearest-center lookup a drone uses to decide which center to fly home to.
    """

    distance_km: float = Field(
        ge=0, description="Great-circle distance from the queried point to the center, in kilometres."
    )

    @classmethod
    def from_center(cls, center: Center, *, lat: float, lng: float) -> "NearestCenterRead":
        """Project a center row onto the response, computing its distance from ``(lat, lng)``.

        The reported ``distance_km`` uses the same haversine formula the query ranked by, so it's consistent with the choice.
        """
        return cls(
            id=center.id,
            name=center.name,
            lat=center.lat,
            lng=center.lng,
            is_active=center.is_active,
            created_at=center.created_at,
            updated_at=center.updated_at,
            distance_km=haversine_km(lat, lng, center.lat, center.lng),
        )
