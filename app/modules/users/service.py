from typing import Annotated

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.modules.drones.models import Drone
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


class DroneAlreadyExistsError(Exception):
    """Raised when provisioning a DRONE user whose ``serial_number`` is already taken.

    Like :class:`UserAlreadyExistsError`, the router maps this to an HTTP 409 response.
    """


class UserService:
    """Persistence operations backing the login flow."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def authenticate(self, *, name: str, type: UserType, ip_address: str, serial_number: str | None = None) -> User:
        """Look up an already-provisioned user for login.

        Users are created out-of-band by an admin, so a login is accepted only when ``name`` and ``type`` match an
        existing record alongside a per-type allow-list credential:

        * a ``DRONE`` is whitelisted by its hardware ``serial_number`` (joined from its backing :class:`Drone` row),
          which stands in for the IP check since a drone may roam between networks;
        * every other user is whitelisted by the caller's ``ip_address``.

        Any mismatch raises :class:`AuthenticationError`.
        """
        if type is UserType.DRONE:
            stmt = (
                select(User)
                .join(Drone, Drone.user_id == User.id)
                .where(
                    User.name == name,
                    User.type == type,
                    Drone.serial_number == serial_number,
                )
            )
        else:
            stmt = select(User).where(
                User.name == name,
                User.type == type,
                User.ip_address == ip_address,
            )

        user = (await self.db.execute(stmt)).scalar_one_or_none()

        if user is None:
            raise AuthenticationError("Unknown user or incorrect user type")
        return user

    async def create_user(self, *, name: str, ip_address: str, type: UserType, serial_number: str | None = None) -> User:
        """Provision a new user.

        For a ``DRONE`` user we also create the backing :class:`Drone` row (identified by ``serial_number``) in the same
        transaction, so a drone is never left half-provisioned without its login.

        ``name`` and a drone's ``serial_number`` are both unique; a clash raises :class:`UserAlreadyExistsError` or
        :class:`DroneAlreadyExistsError` respectively rather than surfacing a raw DB error.
        """
        user = User(name=name, ip_address=ip_address, type=type)
        self.db.add(user)
        try:
            await self.db.flush()
        except IntegrityError as exc:
            await self.db.rollback()
            raise UserAlreadyExistsError(f"A user named {name!r} already exists") from exc

        if type is UserType.DRONE:
            self.db.add(Drone(serial_number=serial_number, user_id=user.id))
            try:
                await self.db.commit()
            except IntegrityError as exc:
                await self.db.rollback()
                raise DroneAlreadyExistsError(f"A drone with serial number {serial_number!r} already exists") from exc
        else:
            await self.db.commit()

        await self.db.refresh(user)
        return user


async def get_user_service(db: Annotated[AsyncSession, Depends(get_db)]) -> UserService:
    """FastAPI dependency providing a request-scoped :class:`UserService`."""
    return UserService(db)
