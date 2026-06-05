from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.core.logging import get_logger
from app.dependencies import get_current_user, require_admin
from app.modules.centers.schemas import CenterCreate, CenterRead, CenterUpdate, NearestCenterRead
from app.modules.centers.service import CenterAlreadyExistsError, CenterNotFoundError, CenterService, get_center_service

router = APIRouter(prefix="/centers", tags=["centers"])

logger = get_logger(__name__)


@router.post(
    "",
    response_model=CenterRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
    summary="Register a new center",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
        status.HTTP_403_FORBIDDEN: {"description": "Caller is not an admin"},
        status.HTTP_409_CONFLICT: {"description": "A center with that name already exists"},
    },
)
async def create_center(
    payload: CenterCreate,
    service: Annotated[CenterService, Depends(get_center_service)],
) -> CenterRead:
    """Register a new distribution center."""
    logger.info("Creating center with name %r", payload.name)
    try:
        center = await service.create_center(
            name=payload.name,
            lat=payload.lat,
            lng=payload.lng,
            is_active=payload.is_active,
        )
    except CenterAlreadyExistsError as exc:
        logger.warning("Failed to create center %r: %s", payload.name, str(exc))
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    logger.info("Created center %r (%s)", center.name, str(center.id))
    return CenterRead.model_validate(center)


@router.get(
    "",
    response_model=list[CenterRead],
    dependencies=[Depends(get_current_user)],
    summary="List centers",
    responses={status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"}},
)
async def list_centers(
    service: Annotated[CenterService, Depends(get_center_service)],
    is_active: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[CenterRead]:
    """List centers, optionally filtered by active state.

    Open to any authenticated user.
    """
    centers = await service.list_centers(is_active=is_active, limit=limit, offset=offset)
    return [CenterRead.model_validate(center) for center in centers]


@router.get(
    "/nearest",
    response_model=NearestCenterRead,
    dependencies=[Depends(get_current_user)],
    summary="Find the nearest center to a point",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
        status.HTTP_404_NOT_FOUND: {"description": "No active center is available"},
    },
)
async def get_nearest_center(
    service: Annotated[CenterService, Depends(get_center_service)],
    lat: Annotated[float, Query(ge=-90, le=90, description="Latitude of the point, in degrees.")],
    lng: Annotated[float, Query(ge=-180, le=180, description="Longitude of the point, in degrees.")],
) -> NearestCenterRead:
    """Return the active center closest to ``(lat, lng)``, with the distance to it.

    Used by drones to choose which center to fly back to. Only in-service centers are considered; a 404 is returned when none
    exist. Open to any authenticated caller, like the other center reads.
    """
    try:
        center = await service.get_nearest_center(lat=lat, lng=lng)
    except CenterNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return NearestCenterRead.from_center(center, lat=lat, lng=lng)


@router.get(
    "/{center_id}",
    response_model=CenterRead,
    dependencies=[Depends(get_current_user)],
    summary="Get a center by id",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
        status.HTTP_404_NOT_FOUND: {"description": "No center with that id"},
    },
)
async def get_center(
    center_id: UUID,
    service: Annotated[CenterService, Depends(get_center_service)],
) -> CenterRead:
    """Fetch a single center by its id.

    Open to any authenticated caller.
    """
    try:
        center = await service.get_center(center_id)
    except CenterNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return CenterRead.model_validate(center)


@router.patch(
    "/{center_id}",
    response_model=CenterRead,
    dependencies=[Depends(require_admin)],
    summary="Update a center",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
        status.HTTP_403_FORBIDDEN: {"description": "Caller is not an admin"},
        status.HTTP_404_NOT_FOUND: {"description": "No center with that id"},
        status.HTTP_409_CONFLICT: {"description": "A center with that name already exists"},
    },
)
async def update_center(
    center_id: UUID,
    payload: CenterUpdate,
    service: Annotated[CenterService, Depends(get_center_service)],
) -> CenterRead:
    """Apply a partial update to a center.

    Restricted to admins via ``require_admin``.
    """
    # Only the fields the caller actually supplied are forwarded; explicit nulls are
    # dropped so a not-null column is never cleared by a partial update.
    fields = payload.model_dump(exclude_unset=True, exclude_none=True)
    logger.info("Updating center %s with fields %r", str(center_id), sorted(fields))
    try:
        center = await service.update_center(center_id, fields=fields)
    except CenterNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CenterAlreadyExistsError as exc:
        logger.warning("Failed to update center %s: %s", str(center_id), str(exc))
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return CenterRead.model_validate(center)
