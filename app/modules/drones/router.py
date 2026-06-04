from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status

from app.core.logging import get_logger
from app.dependencies import require_admin, require_drone
from app.modules.drones.models import DroneStatus
from app.modules.drones.schemas import (
    AdminDroneStatus,
    AssignedOrderAction,
    AssignedOrderRead,
    AssignedOrderUpdate,
    DroneRead,
    DroneSnapshot,
    DroneUpdate,
    HeartbeatRequest,
)
from app.modules.drones.service import (
    DroneAlreadyExistsError,
    DroneError,
    DroneNotFixableError,
    DroneNotFoundError,
    DroneService,
    NoAssignedOrderError,
    get_drone_service,
)
from app.modules.users.schemas import CurrentUser

router = APIRouter(prefix="/drones", tags=["drones"])

logger = get_logger(__name__)

# All drone actions are scoped to the calling drone, resolved from the JWT.
CurrentDrone = Annotated[CurrentUser, Depends(require_drone)]
# Fleet management routes (list / mark broken-fixed) are admin-only.
CurrentAdmin = Annotated[CurrentUser, Depends(require_admin)]
DroneServiceDep = Annotated[DroneService, Depends(get_drone_service)]

_ADMIN_AUTH_RESPONSES: dict[int | str, dict[str, str]] = {
    status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
    status.HTTP_403_FORBIDDEN: {"description": "Caller is not an admin"},
}

# Drone domain errors → HTTP status. Mapping lives in the transport layer so the
# service stays transport-agnostic (mirrors the centers module).
_STATUS_BY_ERROR: dict[type[DroneError], int] = {
    DroneNotFoundError: status.HTTP_404_NOT_FOUND,
    NoAssignedOrderError: status.HTTP_404_NOT_FOUND,
    DroneAlreadyExistsError: status.HTTP_409_CONFLICT,
    DroneNotFixableError: status.HTTP_409_CONFLICT,
}

_AUTH_RESPONSES: dict[int | str, dict[str, str]] = {
    status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
    status.HTTP_403_FORBIDDEN: {"description": "Caller is not a drone"},
}


def _as_http(exc: DroneError) -> HTTPException:
    """Map a drone domain error to its HTTP response."""
    return HTTPException(
        status_code=_STATUS_BY_ERROR.get(type(exc), status.HTTP_400_BAD_REQUEST),
        detail=str(exc),
    )


@router.get(
    "/me/assigned-order",
    response_model=AssignedOrderRead,
    summary="Get the order this drone is currently assigned",
    responses={**_AUTH_RESPONSES, status.HTTP_404_NOT_FOUND: {"description": "No assigned order"}},
)
async def get_assigned_order(current_user: CurrentDrone, service: DroneServiceDep) -> AssignedOrderRead:
    """Return details of the order/job the calling drone is working."""
    try:
        job, order = await service.get_assigned_order(current_user.id)
    except DroneError as exc:
        raise _as_http(exc) from exc
    return AssignedOrderRead.from_models(job, order)


@router.patch(
    "/me/assigned-order",
    response_model=AssignedOrderRead,
    summary="Advance the assigned order (grab / deliver / fail)",
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_404_NOT_FOUND: {"description": "No assigned order to update"},
    },
)
async def update_assigned_order(
    payload: AssignedOrderUpdate, current_user: CurrentDrone, service: DroneServiceDep
) -> AssignedOrderRead:
    """Advance the assigned order: PICKED_UP grabs the goods, DELIVERED/FAILED complete it."""
    logger.info("Drone-user %r updating its assigned order to %s", str(current_user.id), payload.status)
    try:
        if payload.status is AssignedOrderAction.PICKED_UP:
            job, order = await service.grab_order(current_user.id)
        else:
            job, order = await service.complete_order(
                current_user.id, delivered=payload.status is AssignedOrderAction.DELIVERED
            )
    except DroneError as exc:
        raise _as_http(exc) from exc
    return AssignedOrderRead.from_models(job, order)


@router.post(
    "/me/break",
    response_model=DroneSnapshot,
    summary="Mark this drone broken and hand off its goods",
    responses=_AUTH_RESPONSES,
)
async def mark_broken(
    current_user: CurrentDrone, service: DroneServiceDep, background_tasks: BackgroundTasks
) -> DroneSnapshot:
    """Stop the drone (→ ``MAINTENANCE``) and re-post any carried goods as a handoff job."""
    logger.info("Drone-user %r marking itself broken", str(current_user.id))
    try:
        drone = await service.mark_broken(current_user.id, background_tasks)
    except DroneError as exc:
        raise _as_http(exc) from exc
    return DroneSnapshot.from_models(drone)


@router.post(
    "/me/heartbeat",
    response_model=DroneSnapshot,
    summary="Update location and get a status heartbeat",
    responses=_AUTH_RESPONSES,
)
async def heartbeat(payload: HeartbeatRequest, current_user: CurrentDrone, service: DroneServiceDep) -> DroneSnapshot:
    """Record the drone's latest position and return a status snapshot."""
    try:
        drone, job, order = await service.update_location(current_user.id, lat=payload.lat, lng=payload.lng)
    except DroneError as exc:
        raise _as_http(exc) from exc
    return DroneSnapshot.from_models(drone, job, order)


# ---------------------------------------------------------------------------
# Admin fleet management: list drones and mark them broken / fixed. These are
# admin-only (the routes above are scoped to the calling drone).
# ---------------------------------------------------------------------------


@router.get(
    "",
    response_model=list[DroneRead],
    summary="List drones (admin)",
    responses=_ADMIN_AUTH_RESPONSES,
    dependencies=[Depends(require_admin)],
)
async def list_drones(
    service: DroneServiceDep,
    drone_status: Annotated[DroneStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[DroneRead]:
    """List the drone fleet, newest first, optionally filtered by status."""
    drones = await service.list_drones(status=drone_status, limit=limit, offset=offset)
    return [DroneRead.from_model(drone) for drone in drones]


@router.patch(
    "/{drone_id}",
    response_model=DroneSnapshot,
    summary="Edit a drone: mark broken/fixed or rename (admin)",
    responses={
        **_ADMIN_AUTH_RESPONSES,
        status.HTTP_404_NOT_FOUND: {"description": "No drone with that id"},
        status.HTTP_409_CONFLICT: {"description": "Serial number already in use, or drone isn't in maintenance to be fixed"},
    },
)
async def update_drone(
    drone_id: UUID,
    payload: DroneUpdate,
    current_user: CurrentAdmin,
    service: DroneServiceDep,
    background_tasks: BackgroundTasks,
) -> DroneSnapshot:
    """Edit a drone's ``status`` and/or ``serial_number``.

    Marking broken (``MAINTENANCE``) stops the drone and re-posts any carried goods as a handoff job for another drone (same as
    a drone breaking itself). Marking fixed (``AVAILABLE``) returns the drone to service without reclaiming any goods it
    already handed off. ``serial_number`` renames the drone. A rename and a status change sent together are applied atomically.
    """
    logger.info(
        "Admin %r updating drone %r: status=%s serial_number=%s",
        str(current_user.id),
        str(drone_id),
        payload.status,
        payload.serial_number,
    )
    try:
        drone = await service.admin_update_drone(
            drone_id,
            background_tasks,
            serial_number=payload.serial_number,
            mark_broken=payload.status is AdminDroneStatus.MAINTENANCE,
            mark_fixed=payload.status is AdminDroneStatus.AVAILABLE,
        )
    except DroneError as exc:
        raise _as_http(exc) from exc
    return DroneSnapshot.from_models(drone)
