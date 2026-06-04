from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.security import decode_access_token
from app.modules.users.models import UserType
from app.modules.users.schemas import CurrentUser

bearer_scheme = HTTPBearer(auto_error=False, description="Self-signed JWT issued by /auth/login")

_CREDENTIALS_EXCEPTION = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Could not validate credentials",
    headers={"WWW-Authenticate": "Bearer"},
)


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> CurrentUser:
    """Validate the bearer JWT and return the caller's identity from its claims.

    Identity and role are read straight from the signed token, so authenticated requests don't require a database round-trip.
    """
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise _CREDENTIALS_EXCEPTION

    try:
        payload = decode_access_token(credentials.credentials)
        return CurrentUser(
            id=UUID(payload["sub"]),
            name=payload["name"],
            type=UserType(payload["type"]),
        )
    except (jwt.InvalidTokenError, KeyError, ValueError):
        raise _CREDENTIALS_EXCEPTION from None


def require_roles(*allowed: UserType) -> Callable[[CurrentUser], Awaitable[CurrentUser]]:
    """Build a dependency that allows only the given user types (else 403)."""

    async def checker(current_user: CurrentUserDep) -> CurrentUser:
        if current_user.type not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to access this resource",
            )
        return current_user

    return checker


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]

# Concrete role guards built from the factory above. Defined after CurrentUserDep
# so the inner checker's annotation resolves at construction time.
require_admin = require_roles(UserType.ADMIN)
require_end_user = require_roles(UserType.END_USER)
require_drone = require_roles(UserType.DRONE)
# Order reads are shared: an end user sees their own orders, an admin sees any
# (the service branches on the caller's role).
require_end_user_or_admin = require_roles(UserType.END_USER, UserType.ADMIN)
