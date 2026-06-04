from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status

from app.core.logging import get_logger
from app.dependencies import require_drone
from app.modules.drones.schemas import (
    AssignedOrderAction,
    AssignedOrderRead,
    AssignedOrderUpdate,
    DroneSnapshot,
    HeartbeatRequest,
)
from app.modules.drones.service import (
    DroneError,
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
DroneServiceDep = Annotated[DroneService, Depends(get_drone_service)]

# Drone domain errors → HTTP status. Mapping lives in the transport layer so the
# service stays transport-agnostic (mirrors the centers module).
_STATUS_BY_ERROR: dict[type[DroneError], int] = {
    DroneNotFoundError: status.HTTP_404_NOT_FOUND,
    NoAssignedOrderError: status.HTTP_404_NOT_FOUND,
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
async def get_assigned_order(
    current_user: CurrentDrone, service: DroneServiceDep
) -> AssignedOrderRead:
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
    logger.info(
        "Drone-user %r updating its assigned order to %s", str(current_user.id), payload.status
    )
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
async def heartbeat(
    payload: HeartbeatRequest, current_user: CurrentDrone, service: DroneServiceDep
) -> DroneSnapshot:
    """Record the drone's latest position and return a status snapshot."""
    try:
        drone, job, order = await service.update_location(
            current_user.id, lat=payload.lat, lng=payload.lng
        )
    except DroneError as exc:
        raise _as_http(exc) from exc
    return DroneSnapshot.from_models(drone, job, order)
