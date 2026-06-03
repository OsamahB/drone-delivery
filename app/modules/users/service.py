from typing import Annotated

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.modules.users.models import User, UserType


class AuthenticationError(Exception):
    """Raised when a login cannot be matched to a provisioned user.

    This is a domain-level error: the router is responsible for translating it
    into an HTTP 401 response so the service stays transport-agnostic.
    """


class UserAlreadyExistsError(Exception):
    """Raised when provisioning a user whose ``name`` is already taken.

    Like :class:`AuthenticationError`, this is a domain-level error the router maps to an HTTP 409 response.
    """


class UserService:
    """Persistence operations backing the login flow."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def authenticate(self, *, name: str, type: UserType, ip_address: str) -> User:
        """Look up an already-provisioned user for login.

        Users are created out-of-band by an admin, so a login is accepted only when ``name``, ``type`` and the caller's
        ``ip_address`` all match an existing record; any mismatch raises :class:`AuthenticationError`.
        """
        user = (
            await self.db.execute(
                select(User).where(
                    User.name == name,
                    User.type == type,
                    User.ip_address == ip_address,
                )
            )
        ).scalar_one_or_none()

        if user is None:
            raise AuthenticationError("Unknown user or incorrect user type")
        return user

    async def create_user(self, *, name: str, ip_address: str, type: UserType) -> User:
        """Provision a new user.

        ``name`` is unique, so a clash with an existing record raises :class:`UserAlreadyExistsError` rather than surfacing a
        raw DB error.
        """
        user = User(name=name, ip_address=ip_address, type=type)
        self.db.add(user)
        try:
            await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            raise UserAlreadyExistsError(f"A user named {name!r} already exists") from exc

        await self.db.refresh(user)
        return user


async def get_user_service(db: Annotated[AsyncSession, Depends(get_db)]) -> UserService:
    """FastAPI dependency providing a request-scoped :class:`UserService`."""
    return UserService(db)
