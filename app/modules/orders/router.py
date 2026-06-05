from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from app.core.logging import get_logger
from app.dependencies import require_admin, require_end_user, require_end_user_or_admin
from app.modules.orders.models import OrderStatus
from app.modules.orders.schemas import (
    GeoPoint,
    OrderCreate,
    OrderDetail,
    OrderRead,
    OrderTrackingEvent,
    OrderUpdate,
)
from app.modules.orders.service import (
    OrderError,
    OrderNotCancellableError,
    OrderNotEditableError,
    OrderNotFoundError,
    OrderService,
    get_order_service,
)
from app.modules.users.models import UserType
from app.modules.users.schemas import CurrentUser

router = APIRouter(prefix="/orders", tags=["orders"])

logger = get_logger(__name__)

CurrentEndUser = Annotated[CurrentUser, Depends(require_end_user)]
# Reads are shared between an order's owner and admins; the service scopes results
# by role. Writes that retarget an order are admin-only.
CurrentEndUserOrAdmin = Annotated[CurrentUser, Depends(require_end_user_or_admin)]
CurrentAdmin = Annotated[CurrentUser, Depends(require_admin)]
OrderServiceDep = Annotated[OrderService, Depends(get_order_service)]

# Order domain errors → HTTP status, kept in the transport layer so the service
# stays transport-agnostic (mirrors the centers/drones modules).
_STATUS_BY_ERROR: dict[type[OrderError], int] = {
    OrderNotFoundError: status.HTTP_404_NOT_FOUND,
    OrderNotCancellableError: status.HTTP_409_CONFLICT,
    OrderNotEditableError: status.HTTP_409_CONFLICT,
}

_AUTH_RESPONSES: dict[int | str, dict[str, str]] = {
    status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
    status.HTTP_403_FORBIDDEN: {"description": "Caller is not an end user"},
}

_READER_AUTH_RESPONSES: dict[int | str, dict[str, str]] = {
    status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
    status.HTTP_403_FORBIDDEN: {"description": "Caller is not an end user or admin"},
}


def _as_http(exc: OrderError) -> HTTPException:
    """Map an order domain error to its HTTP response."""
    return HTTPException(
        status_code=_STATUS_BY_ERROR.get(type(exc), status.HTTP_400_BAD_REQUEST),
        detail=str(exc),
    )


@router.post(
    "",
    response_model=OrderRead,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a new delivery order",
    responses=_AUTH_RESPONSES,
)
async def create_order(
    payload: OrderCreate,
    current_user: CurrentEndUserOrAdmin,
    service: OrderServiceDep,
    background_tasks: BackgroundTasks,
) -> OrderRead:
    """Submit an order for delivery between an origin and a destination."""
    logger.info("Creating order for user %r", str(current_user.id))
    order = await service.create_order(
        user_id=current_user.id,
        pickup_lat=payload.origin.lat,
        pickup_lng=payload.origin.lng,
        dropoff_lat=payload.destination.lat,
        dropoff_lng=payload.destination.lng,
        background_tasks=background_tasks,
    )
    logger.info("Created order %r for user %r", str(order.id), str(current_user.id))
    return OrderRead.from_model(order)


@router.get(
    "",
    response_model=list[OrderRead],
    summary="List orders (own orders, or all for admins)",
    responses=_READER_AUTH_RESPONSES,
)
async def list_orders(
    current_user: CurrentEndUserOrAdmin,
    service: OrderServiceDep,
    order_status: Annotated[OrderStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[OrderRead]:
    """List orders newest first.

    An end user sees only their own orders; an admin gets every order in bulk, regardless of who submitted it. Both support
    status filtering and pagination.
    """
    orders = await service.list_orders(
        requester_id=current_user.id,
        is_admin=current_user.type is UserType.ADMIN,
        status=order_status,
        limit=limit,
        offset=offset,
    )
    return [OrderRead.from_model(order) for order in orders]


@router.get(
    "/{order_id}",
    response_model=OrderDetail,
    summary="Get an order's progress, location and ETA",
    responses={
        **_READER_AUTH_RESPONSES,
        status.HTTP_404_NOT_FOUND: {"description": "No such order"},
    },
)
async def get_order(
    order_id: UUID,
    current_user: CurrentEndUserOrAdmin,
    service: OrderServiceDep,
) -> OrderDetail:
    """Return an order with its progress, live location and ETA.

    Scoped to the caller's own orders for end users; admins may fetch any order.
    """
    try:
        order, drone, eta_seconds = await service.get_order(
            order_id,
            requester_id=current_user.id,
            is_admin=current_user.type is UserType.ADMIN,
        )
    except OrderError as exc:
        raise _as_http(exc) from exc
    location = (
        GeoPoint(lat=drone.lat, lng=drone.lng)
        if drone is not None and drone.lat is not None and drone.lng is not None
        else None
    )
    return OrderDetail.from_model(order, current_location=location, eta_seconds=eta_seconds)


@router.get(
    "/{order_id}/track",
    summary="Stream the assigned drone's live location (SSE)",
    response_class=StreamingResponse,
    responses={
        **_READER_AUTH_RESPONSES,
        status.HTTP_200_OK: {
            "description": "Server-sent events; each event's data is an OrderTrackingEvent JSON payload.",
            "content": {"text/event-stream": {}},
        },
        status.HTTP_404_NOT_FOUND: {"description": "No such order"},
    },
)
async def track_order(
    order_id: UUID,
    current_user: CurrentEndUserOrAdmin,
    service: OrderServiceDep,
) -> StreamingResponse:
    """Stream the live position of the drone assigned to an order as Server-Sent Events."""
    is_admin = current_user.type is UserType.ADMIN
    try:
        await service.get_order(order_id, requester_id=current_user.id, is_admin=is_admin)
    except OrderError as exc:
        raise _as_http(exc) from exc

    async def event_stream() -> AsyncIterator[str]:
        async for order, drone, eta_seconds in service.iter_order_tracking(
            order_id, requester_id=current_user.id, is_admin=is_admin
        ):
            location = (
                GeoPoint(lat=drone.lat, lng=drone.lng)
                if drone is not None and drone.lat is not None and drone.lng is not None
                else None
            )
            event = OrderTrackingEvent.from_models(order, current_location=location, eta_seconds=eta_seconds)
            yield f"data: {event.model_dump_json()}\n\n"

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.delete(
    "/{order_id}",
    response_model=OrderRead,
    summary="Withdraw an order that hasn't been picked up",
    responses={
        **_AUTH_RESPONSES,
        status.HTTP_404_NOT_FOUND: {"description": "No such order"},
        status.HTTP_409_CONFLICT: {"description": "Order already picked up; can't withdraw"},
    },
)
async def withdraw_order(
    order_id: UUID,
    current_user: CurrentEndUser,
    service: OrderServiceDep,
) -> OrderRead:
    """Withdraw (cancel) one of the caller's orders while it's still PENDING."""
    logger.info("User %r withdrawing order %r", str(current_user.id), str(order_id))
    try:
        order = await service.withdraw_order(order_id, requester_id=current_user.id)
    except OrderError as exc:
        raise _as_http(exc) from exc
    return OrderRead.from_model(order)


@router.patch(
    "/{order_id}",
    response_model=OrderRead,
    summary="Change an order's origin or destination (admin)",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
        status.HTTP_403_FORBIDDEN: {"description": "Caller is not an admin"},
        status.HTTP_404_NOT_FOUND: {"description": "No such order"},
        status.HTTP_409_CONFLICT: {"description": "Order can't be edited in its current state"},
    },
)
async def update_order(
    order_id: UUID,
    payload: OrderUpdate,
    current_user: CurrentAdmin,
    service: OrderServiceDep,
) -> OrderRead:
    """Retarget an order's origin and/or destination, keeping its backing job in sync.

    Admin-only. The origin may only change while the order is still ``PENDING``; the destination may change any time the order
    is non-terminal (see the service).
    """
    logger.info("Admin %r updating order %r", str(current_user.id), str(order_id))
    try:
        order = await service.update_order(
            order_id,
            requester_id=current_user.id,
            is_admin=True,
            pickup_lat=payload.origin.lat if payload.origin else None,
            pickup_lng=payload.origin.lng if payload.origin else None,
            dropoff_lat=payload.destination.lat if payload.destination else None,
            dropoff_lng=payload.destination.lng if payload.destination else None,
        )
    except OrderError as exc:
        raise _as_http(exc) from exc
    return OrderRead.from_model(order)
