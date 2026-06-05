from datetime import datetime
from ipaddress import ip_address as parse_ip_address
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.drones.schemas import DroneSnapshot
from app.modules.users.models import UserType


class LoginRequest(BaseModel):
    """Credentials handed to the token endpoint."""

    name: str = Field(min_length=1, max_length=128, examples=["alice"])
    type: UserType = Field(examples=["ADMIN"])
    serial_number: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        examples=["DRN-0001"],
        description=(
            "Hardware serial of the drone. Required when ``type`` is ``DRONE`` and rejected otherwise; "
            "for a drone it replaces the IP allow-list as the whitelisted credential."
        ),
    )

    @model_validator(mode="after")
    def _check_serial_number(self) -> "LoginRequest":
        """Tie ``serial_number`` to the user ``type`` (mirrors :class:`UserCreate`)."""
        if self.type is UserType.DRONE and self.serial_number is None:
            raise ValueError("serial_number is required when type is DRONE")
        if self.type is not UserType.DRONE and self.serial_number is not None:
            raise ValueError("serial_number is only allowed when type is DRONE")
        return self


class UserCreate(BaseModel):
    """Fields an admin supplies to provision a new user."""

    name: str = Field(min_length=1, max_length=128, examples=["alice"])
    ip_address: str = Field(
        min_length=1,
        max_length=45,
        examples=["203.0.113.7"],
        description="Source address the user is expected to authenticate from.",
    )
    type: UserType = Field(examples=["END_USER"])
    serial_number: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        examples=["DRN-0001"],
        description="Hardware serial of the drone. Required when ``type`` is ``DRONE`` and rejected otherwise.",
    )

    @field_validator("ip_address")
    @classmethod
    def _normalize_ip(cls, value: str) -> str:
        """Validate and canonicalise the address."""
        try:
            return str(parse_ip_address(value.strip()))
        except ValueError as exc:
            raise ValueError("ip_address must be a valid IPv4 or IPv6 address") from exc

    @model_validator(mode="after")
    def _check_serial_number(self) -> "UserCreate":
        """Tie ``serial_number`` to the user ``type``."""
        if self.type is UserType.DRONE and self.serial_number is None:
            raise ValueError("serial_number is required when type is DRONE")
        if self.type is not UserType.DRONE and self.serial_number is not None:
            raise ValueError("serial_number is only allowed when type is DRONE")
        return self


class UserRead(BaseModel):
    """A provisioned user as returned by the management API."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    ip_address: str
    type: UserType
    created_at: datetime


class Token(BaseModel):
    """OAuth2-style bearer token response."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int = Field(description="Token lifetime in seconds.")


class CurrentUser(BaseModel):
    """Authenticated identity derived from a validated JWT's claims."""

    id: UUID
    name: str
    type: UserType


class CurrentIdentity(CurrentUser):
    """The current token's identity, plus the drone snapshot when the caller is a drone."""

    drone: DroneSnapshot | None = Field(
        default=None, description="The caller's drone and its in-flight order; present only when ``type`` is ``DRONE``."
    )
