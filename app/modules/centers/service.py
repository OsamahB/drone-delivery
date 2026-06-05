from collections.abc import Sequence
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.geo import haversine_km_expr
from app.modules.centers.models import Center


class CenterNotFoundError(Exception):
    """Raised when a center lookup matches no record.

    A domain-level error the router maps to an HTTP 404 response, keeping the
    service transport-agnostic.
    """


class CenterAlreadyExistsError(Exception):
    """Raised when creating or renaming a center to a ``name`` that's already taken.

    Like :class:`CenterNotFoundError`, this is a domain-level error the router maps
    to an HTTP 409 response.
    """


class CenterService:
    """Persistence operations backing the center management endpoints."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def create_center(
        self, *, name: str, lat: float, lng: float, is_active: bool = True
    ) -> Center:
        """Register a new center.

        ``name`` is unique; a clash raises :class:`CenterAlreadyExistsError` rather
        than surfacing a raw DB error.
        """
        center = Center(name=name, lat=lat, lng=lng, is_active=is_active)
        self.db.add(center)
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise CenterAlreadyExistsError(f"A center named {name!r} already exists") from exc
        await self.db.refresh(center)
        return center

    async def list_centers(
        self, *, is_active: bool | None = None, limit: int = 50, offset: int = 0
    ) -> Sequence[Center]:
        """Return centers ordered by name, optionally filtered by active state.

        Results are bounded by ``limit``/``offset`` so the endpoint can never be made to
        materialise an unbounded result set.
        """
        query = select(Center).order_by(Center.name)
        if is_active is not None:
            query = query.where(Center.is_active == is_active)
        query = query.limit(limit).offset(offset)
        result = await self.db.execute(query)
        return result.scalars().all()

    async def get_center(self, center_id: UUID) -> Center:
        """Fetch a center by id, raising :class:`CenterNotFoundError` if it doesn't exist."""
        center = await self.db.get(Center, center_id)
        if center is None:
            raise CenterNotFoundError(f"Center {center_id} not found")
        return center

    async def get_nearest_center(self, *, lat: float, lng: float) -> Center:
        """Return the active center closest to ``(lat, lng)`` by great-circle distance.

        Only in-service (``is_active``) centers are considered: a drone heading home must never be routed to a retired one.
        Ranking is done in the database via :func:`haversine_km_expr`, with ``name`` as a deterministic tie-breaker. Raises
        :class:`CenterNotFoundError` when no active center exists.
        """
        distance = haversine_km_expr(lat, lng, Center.lat, Center.lng)
        result = await self.db.execute(
            select(Center)
            .where(Center.is_active.is_(True))
            .order_by(distance.asc(), Center.name.asc())
            .limit(1)
        )
        center = result.scalar_one_or_none()
        if center is None:
            raise CenterNotFoundError("No active center is available")
        return center

    async def update_center(self, center_id: UUID, *, fields: dict[str, Any]) -> Center:
        """Apply a partial update to a center.

        ``fields`` holds only the attributes the caller supplied. A rename that
        collides with another center's ``name`` raises :class:`CenterAlreadyExistsError`;
        an unknown ``center_id`` raises :class:`CenterNotFoundError`.
        """
        center = await self.get_center(center_id)
        if not fields:
            return center
        for key, value in fields.items():
            setattr(center, key, value)
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise CenterAlreadyExistsError("A center with that name already exists") from exc
        await self.db.refresh(center)
        return center


async def get_center_service(db: Annotated[AsyncSession, Depends(get_db)]) -> CenterService:
    """FastAPI dependency providing a request-scoped :class:`CenterService`."""
    return CenterService(db)
