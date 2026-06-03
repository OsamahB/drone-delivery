from datetime import datetime
from ipaddress import ip_address as parse_ip_address
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.modules.users.models import UserType


class LoginRequest(BaseModel):
    """Credentials handed to the token endpoint."""

    name: str = Field(min_length=1, max_length=128, examples=["alice"])
    type: UserType = Field(examples=["ADMIN"])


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

    @field_validator("ip_address")
    @classmethod
    def _normalize_ip(cls, value: str) -> str:
        """Validate and canonicalise the address.

        Login matches the stored ``ip_address`` against the caller's address by exact string equality, so we reject anything
        that isn't a valid IP and normalise it (e.g. compacting IPv6) to a single canonical form. The runtime side is
        normalised identically in ``router._client_ip``.
        """
        try:
            return str(parse_ip_address(value.strip()))
        except ValueError as exc:
            raise ValueError("ip_address must be a valid IPv4 or IPv6 address") from exc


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
