from ipaddress import ip_address as parse_ip_address
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.core.config import settings
from app.core.logging import get_logger
from app.core.security import create_access_token
from app.dependencies import CurrentUserDep, require_admin
from app.modules.drones.schemas import DroneSnapshot
from app.modules.drones.service import DroneService, get_drone_service
from app.modules.users.models import UserType
from app.modules.users.schemas import CurrentIdentity, LoginRequest, Token, UserCreate, UserRead
from app.modules.users.service import (
    AuthenticationError,
    DroneAlreadyExistsError,
    UserAlreadyExistsError,
    UserService,
    get_user_service,
)

router = APIRouter(prefix="/auth", tags=["auth"])
users_router = APIRouter(prefix="/users", tags=["users"])

logger = get_logger(__name__)


def _client_ip(request: Request) -> str:
    """Best-effort client IP, honouring a proxy's first X-Forwarded-For hop."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        raw = forwarded.split(",")[0].strip()
    else:
        raw = request.client.host if request.client else "unknown"
    try:
        return str(parse_ip_address(raw))
    except ValueError:
        return raw


@router.post(
    "/login",
    response_model=Token,
    summary="Issue a JWT bearer token",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Unknown user or incorrect user type"},
    },
)
async def login(
    payload: LoginRequest,
    request: Request,
    service: Annotated[UserService, Depends(get_user_service)],
) -> Token:
    """Hand out a self-signed JWT for a provisioned ``name`` + user ``type``.

    No password is required: the API is assumed to sit behind an allow list.
    Users are provisioned by an admin, so logins for unknown names are rejected.
    """
    ip_address = _client_ip(request)
    logger.info("Login attempt for user %r of type %r from IP %r", payload.name, payload.type, ip_address)
    try:
        user = await service.authenticate(
            name=payload.name,
            type=payload.type,
            ip_address=ip_address,
            serial_number=payload.serial_number,
        )
    except AuthenticationError as exc:
        logger.warning("Login failed for user %r of type %r from IP %r: %s", payload.name, payload.type, ip_address, str(exc))
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    access_token = create_access_token(
        subject=str(user.id),
        claims={"name": user.name, "type": user.type.value},
    )
    return Token(
        access_token=access_token,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.get("/me", response_model=CurrentIdentity, summary="Inspect the current token's identity")
async def read_me(
    current_user: CurrentUserDep,
    drone_service: Annotated[DroneService, Depends(get_drone_service)],
) -> CurrentIdentity:
    """Return the identity encoded in the supplied bearer token.

    For a drone caller the response also carries the drone's current snapshot (status, location and any in-flight order).
    """
    drone = None
    if current_user.type is UserType.DRONE:
        drone_row, job, order = await drone_service.get_drone_snapshot(current_user.id)
        drone = DroneSnapshot.from_models(drone_row, job, order)
    return CurrentIdentity(**current_user.model_dump(), drone=drone)


@users_router.post(
    "",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
    summary="Provision a new user",
    responses={
        status.HTTP_401_UNAUTHORIZED: {"description": "Missing or invalid bearer token"},
        status.HTTP_403_FORBIDDEN: {"description": "Caller is not an admin"},
        status.HTTP_409_CONFLICT: {"description": "A user with that name, or a drone with that serial number, already exists"},
    },
)
async def create_user(
    payload: UserCreate,
    service: Annotated[UserService, Depends(get_user_service)],
) -> UserRead:
    """Create a new user.

    Restricted to admins via the ``require_admin`` guard.     Users are provisioned out-of-band here so that ``/auth/login``
    can later     match a caller against an existing ``name`` + ``type`` + ``ip_address``.
    """
    logger.info("Creating user with name %r, type %r, and IP %r", payload.name, payload.type, payload.ip_address)
    try:
        user = await service.create_user(
            name=payload.name,
            ip_address=payload.ip_address,
            type=payload.type,
            serial_number=payload.serial_number,
        )
    except (UserAlreadyExistsError, DroneAlreadyExistsError) as exc:
        logger.warning("Failed to create user with name %r and type %r: %s", payload.name, payload.type, str(exc))
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    logger.info("Created user with name %r, type %r, and IP %r", payload.name, payload.type, payload.ip_address)
    return UserRead.model_validate(user)
