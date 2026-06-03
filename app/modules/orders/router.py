from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, status

from app.core.logging import get_logger
from app.dependencies import require_roles
from app.modules.orders.schemas import OrderCreate, OrderRead
from app.modules.orders.service import OrderService, get_order_service
from app.modules.users.schemas import CurrentUser, UserType

router = APIRouter(prefix="/orders", tags=["orders"])

logger = get_logger(__name__)


@router.post(
    "",
    response_model=OrderRead,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a new delivery order",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
        status.HTTP_403_FORBIDDEN: {"description": "Caller is not an end user"},
    },
)
async def create_order(
    payload: OrderCreate,
    current_user: Annotated[CurrentUser, Depends(require_roles(UserType.END_USER, UserType.ADMIN))],
    service: Annotated[OrderService, Depends(get_order_service)],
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
